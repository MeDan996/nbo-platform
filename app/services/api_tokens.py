"""Creating API tokens and checking them on /api requests."""
from __future__ import annotations

import hashlib
import secrets
from datetime import timedelta

from fastapi import Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_db, utcnow
from app.models.api_token import ApiToken
from app.models.user import User

TOKEN_PREFIX = "nbo_"
DEFAULT_DAYS = 90
MAX_DAYS = 365
# Everything a token can be allowed to do. Each is explained on the admin page
# by the text "tokens.scope.<name>".
SCOPES = ("issues:read", "issues:write")
# "Last used" is only a hint, so it is not written on every request.
_LAST_USED_EVERY = timedelta(minutes=1)


def _hash(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def create_token(
    db: Session, owner: User, name: str, scopes: list[str], days: int
) -> tuple[ApiToken, str]:
    """Return the stored row and the token itself, which cannot be read again."""
    raw = TOKEN_PREFIX + secrets.token_urlsafe(32)
    token = ApiToken(
        name=name,
        owner=owner,
        token_hash=_hash(raw),
        prefix=raw[: len(TOKEN_PREFIX) + 8],
        scopes=[s for s in SCOPES if s in scopes],
        expires_at=utcnow() + timedelta(days=days),
    )
    db.add(token)
    db.flush()
    return token, raw


def require_scope(scope: str):
    """Dependency factory: the request must carry a live token with this scope.

    Only the Authorization header counts. A signed-in browser's cookie does not,
    so another site cannot make a visitor's browser use the API.
    """

    def _dep(request: Request, db: Session = Depends(get_db)) -> ApiToken:
        kind, _, raw = request.headers.get("authorization", "").partition(" ")
        raw = raw.strip()
        token = None
        if kind.lower() == "bearer" and raw:
            token = db.scalars(select(ApiToken).where(ApiToken.token_hash == _hash(raw))).first()
        if token is None or token.state != "active":
            raise HTTPException(
                status_code=401, detail="invalid_token", headers={"WWW-Authenticate": "Bearer"}
            )
        if scope not in token.scopes:
            raise HTTPException(status_code=403, detail=f"missing_scope:{scope}")
        now = utcnow()
        if token.last_used_at is None or now - token.last_used_at > _LAST_USED_EVERY:
            token.last_used_at = now
            db.commit()
        return token

    return _dep
