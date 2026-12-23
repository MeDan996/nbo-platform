"""Admin page for issuing and revoking API tokens."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Form, HTTPException
from sqlalchemy import select

from app.db import utcnow
from app.models.api_token import ApiToken
from app.models.enums import Role
from app.models.security import AuditLog
from app.models.user import User
from app.responses import redirect
from app.services.api_tokens import DEFAULT_DAYS, MAX_DAYS, SCOPES, create_token
from app.services.auth import require_admin
from app.templating import PageContext, get_context, templates

router = APIRouter(prefix="/admin/api-tokens", tags=["admin"])


def _audit(ctx: PageContext, admin: User, action: str, token: ApiToken) -> None:
    ctx.db.add(
        AuditLog(
            actor_id=admin.id,
            action=action,
            entity_type="api_token",
            entity_id=token.id,
            payload={"name": token.name, "owner_id": token.owner_id, "scopes": token.scopes},
            ip_address=ctx.ip,
        )
    )


def _page(ctx: PageContext, admin: User, status_code: int = 200, **extra):
    owners = ctx.db.scalars(
        select(User)
        .where(User.role != Role.PARTICIPANT, User.is_active.is_(True), User.is_banned.is_(False))
        .order_by(User.full_name, User.id)
    )
    response = templates.page(
        ctx,
        "admin/api_tokens.html",
        status_code=status_code,
        nav="admin",
        tokens=list(ctx.db.scalars(select(ApiToken).order_by(ApiToken.id.desc()))),
        owners=list(owners),
        scopes=SCOPES,
        default_days=DEFAULT_DAYS,
        max_days=MAX_DAYS,
        me=admin,
        **extra,
    )
    # The page may show a new token: keep it out of the browser's cache.
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("")
def token_list(ctx: PageContext = Depends(get_context), admin: User = Depends(require_admin)):
    return _page(ctx, admin)


@router.post("")
def issue_token(
    name: str = Form(""),
    owner_id: int = Form(...),
    days: int = Form(DEFAULT_DAYS),
    scopes: list[str] = Form(default=[]),
    ctx: PageContext = Depends(get_context),
    admin: User = Depends(require_admin),
):
    name = name.strip()[:80]
    if not name:
        return _page(ctx, admin, status_code=400, error="common.required")
    if not 1 <= days <= MAX_DAYS:
        return _page(ctx, admin, status_code=400, error="tokens.error.days")
    if not scopes or set(scopes) - set(SCOPES):
        return _page(ctx, admin, status_code=400, error="tokens.error.scopes")
    owner = ctx.db.get(User, owner_id)
    if owner is None or not owner.is_staff or not owner.is_active or owner.is_banned:
        return _page(ctx, admin, status_code=400, error="tokens.error.owner")
    token, raw = create_token(ctx.db, owner, name, scopes, days)
    _audit(ctx, admin, "api_token_created", token)
    ctx.db.commit()
    # Shown in this response only. A redirect would have to carry the token.
    return _page(ctx, admin, new_token=raw, new_name=token.name)


@router.post("/{token_id}/revoke")
def revoke_token(
    token_id: int,
    ctx: PageContext = Depends(get_context),
    admin: User = Depends(require_admin),
):
    token = ctx.db.get(ApiToken, token_id)
    if token is None:
        raise HTTPException(status_code=404, detail="common.not_found")
    if token.revoked_at is None:
        token.revoked_at = utcnow()
        _audit(ctx, admin, "api_token_revoked", token)
    return redirect(ctx, "/admin/api-tokens")
