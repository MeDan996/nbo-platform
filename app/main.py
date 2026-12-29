"""FastAPI application factory."""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from sqlalchemy.orm import Session
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.config import UPLOAD_DIR, settings
from app.db import SessionLocal, engine, get_db
from app.gate import Gate
from app.routers import admin, api, api_tokens, archive, archive_transfer, auth, creative, imports, issues, live, media, practice, public, sittings, survival, userstats
from app.templating import templates

log = logging.getLogger("nbo")

BASE_DIR = Path(__file__).resolve().parent


@asynccontextmanager
async def lifespan(_app: FastAPI):
    from app import release
    from app.services import background

    if settings.migrate_on_start or settings.database_url.startswith("sqlite"):
        release.prepare()
    else:
        release.check_tables()
    release.check_connections()
    background.start(SessionLocal)
    log.info("NBO platform ready (role=%s, db=%s)", settings.role, engine.url)
    yield
    # The server has stopped taking requests and has finished those it had.
    background.stop(SessionLocal)


class OnlyHealth:
    """The background service shows no pages. It only tells the host that it is alive."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http" and scope["path"] != "/healthz":
            await PlainTextResponse("This service shows no pages.", status_code=404)(scope, receive, send)
            return
        await self.app(scope, receive, send)


def create_app() -> FastAPI:
    app = FastAPI(
        title="NBO Platform",
        description="Authoring and sitting IBO-style biology olympiad exams.",
        version="0.1.0",
        docs_url="/api/docs" if settings.debug else None,
        redoc_url=None,
        lifespan=lifespan,
    )

    app.add_middleware(Gate, slots=settings.request_slots)
    if settings.role == "worker":
        app.add_middleware(OnlyHealth)
    app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    app.include_router(media.router)

    app.include_router(public.router)
    app.include_router(auth.router)
    app.include_router(survival.router)
    app.include_router(practice.router)
    app.include_router(archive.router)
    app.include_router(archive_transfer.router)
    app.include_router(creative.router)
    app.include_router(imports.router)
    app.include_router(userstats.router)
    app.include_router(issues.router)
    app.include_router(admin.router)
    app.include_router(sittings.router)
    app.include_router(live.router)
    app.include_router(api_tokens.router)
    app.include_router(api.router)

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException):
        # HTMX partials and the exam player's fetch() calls want JSON; a browser
        # navigating to a bad URL wants a page.
        wants_json = (
            request.headers.get("hx-request")
            or "application/json" in (request.headers.get("accept") or "")
            or request.url.path.startswith("/api")
        )
        if exc.status_code == 401 and not wants_json:
            from fastapi.responses import RedirectResponse

            return RedirectResponse(f"/auth/login?next={request.url.path}", status_code=303)
        if wants_json:
            return JSONResponse(
                {"error": exc.detail}, status_code=exc.status_code, headers=exc.headers or {}
            )
        try:
            return templates.error_page(request, exc.status_code, str(exc.detail))
        except Exception:  # pragma: no cover - the error page must never itself 500
            return PlainTextResponse(str(exc.detail), status_code=exc.status_code)

    @app.get("/healthz", response_class=PlainTextResponse, include_in_schema=False)
    def healthz(db: Session = Depends(get_db)):
        """Liveness plus database reachability.

        A plain `def` so the blocking query runs in the thread pool. Railway uses
        this to decide whether a new deployment may go live, so a build that cannot
        reach its database is held back instead of replacing a working one.
        """
        try:
            db.execute(text("SELECT 1"))
        except Exception:
            log.exception("health check: database unreachable")
            return PlainTextResponse("database unavailable", status_code=503)
        return PlainTextResponse("ok")

    return app


app = create_app()
