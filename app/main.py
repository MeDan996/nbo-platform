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
from app.db import Base, engine, get_db
from app.gate import Gate
from app.routers import admin, api, api_tokens, archive, archive_transfer, auth, creative, imports, issues, live, media, practice, public, sittings, survival, userstats
from app.templating import templates

log = logging.getLogger("nbo")

BASE_DIR = Path(__file__).resolve().parent


def _bootstrap_admin() -> None:
    email, password = settings.bootstrap_admin_email, settings.bootstrap_admin_password
    if not (email and password):
        return
    from app.db import SessionLocal
    from app.models.enums import Role
    from app.models.user import User
    from app.services.auth import hash_password

    with SessionLocal() as db:
        if db.query(User).filter(User.email == email).one_or_none() is not None:
            return
        db.add(
            User(
                email=email,
                username=(settings.bootstrap_admin_username or email.split("@")[0])[:50],
                first_name=settings.bootstrap_admin_first_name,
                last_name=settings.bootstrap_admin_last_name,
                full_name=f"{settings.bootstrap_admin_first_name} {settings.bootstrap_admin_last_name}".strip(),
                password_hash=hash_password(password),
                role=Role.ADMIN,
            )
        )
        db.commit()
        log.info("Bootstrapped admin %s", email)


def _seed_topics() -> None:
    from app.db import SessionLocal
    from app.services.topics import ensure_topics

    with SessionLocal() as db:
        ensure_topics(db)
        db.commit()


def _seed_olympiads() -> None:
    from app.archive.olympiads import ensure_olympiads
    from app.db import SessionLocal

    with SessionLocal() as db:
        ensure_olympiads(db)
        db.commit()


def _assign_section_groups() -> None:
    from app.archive.sections import assign_section_groups
    from app.db import SessionLocal

    try:
        with SessionLocal() as db:
            changed = assign_section_groups(db)
            db.commit()
    except Exception:
        # Filing archive questions is a convenience; never stop the site starting.
        # (A local SQLite file created before the column existed is the usual cause.)
        log.exception("Could not assign archive section groups")
        return
    if changed:
        log.info("Assigned a section group to %d archive questions", changed)


def _stamp_resolved_issues() -> None:
    from app.db import SessionLocal
    from app.services.issues import stamp_resolved

    try:
        with SessionLocal() as db:
            stamp_resolved(db)
            db.commit()
    except Exception:
        # A missing date is no reason to stop the site starting.
        log.exception("Could not date resolved issues")


def _run_migrations() -> None:
    """Apply pending Alembic migrations (idempotent)."""
    from alembic import command
    from alembic.config import Config

    cfg = Config(str(BASE_DIR.parent / "alembic.ini"))
    cfg.set_main_option("script_location", str(BASE_DIR.parent / "alembic"))
    cfg.set_main_option("sqlalchemy.url", settings.database_url.replace("%", "%%"))
    command.upgrade(cfg, "head")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    from app.db import _is_sqlite

    if _is_sqlite:
        # Local dev: create_all is a fast fallback when there is no migration step.
        Base.metadata.create_all(bind=engine)
    else:
        _run_migrations()
    _stamp_resolved_issues()
    _seed_topics()
    _seed_olympiads()
    _assign_section_groups()
    _bootstrap_admin()
    from app.db import SessionLocal
    from app.services import closing, exam_metrics, marking, presence
    from app.services.imports import worker

    worker.start(SessionLocal)
    if settings.marking_workers:
        marking.start(SessionLocal)
    if settings.closing_workers:
        closing.start(SessionLocal)
    if settings.metrics_workers:
        exam_metrics.start(SessionLocal)
    if settings.presence_workers:
        presence.start(SessionLocal)
    log.info("NBO platform ready (db=%s)", engine.url)
    yield
    worker.stop()
    marking.stop()
    closing.stop()
    exam_metrics.stop()
    presence.stop()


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
