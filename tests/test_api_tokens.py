"""API tokens: the admin page, and what a token may and may not do."""
from __future__ import annotations

import re
from datetime import timedelta

import pytest
from sqlalchemy import create_engine, select, text

from app.db import utcnow
from app.models.api_token import ApiToken
from app.models.enums import IssueStatus, IssueType, Role
from app.models.issue import Issue, IssueAttachment
from app.models.security import AuditLog
from app.services.api_tokens import create_token
from tests.conftest import make_user, sign_in
from tests.test_archive_papers import _alembic

PNG = b"\x89PNG\r\n\x1a\nrest"


@pytest.fixture()
def admin(db):
    return make_user(db, "boss", Role.ADMIN)


@pytest.fixture()
def use(client, db, admin):
    """Make a token with the given scopes; returns (row, headers)."""

    def _make(*scopes, owner=None, days=90):
        token, raw = create_token(db, owner or admin, "Claude", list(scopes), days)
        db.commit()
        return token, {"Authorization": f"Bearer {raw}"}

    return _make


@pytest.fixture()
def issues(db, admin):
    db.add_all([
        Issue(description="fixed", issue_type=IssueType.BUG, status=IssueStatus.DONE, reporter_id=admin.id),
        Issue(description="waiting", issue_type=IssueType.CHANGE, reporter_id=admin.id),
        Issue(description="started", issue_type=IssueType.FEATURE, status=IssueStatus.WORKING_ON),
    ])
    db.flush()
    db.add(IssueAttachment(issue_id=2, filename="shot.png", mime_type="image/png", size=len(PNG), data=PNG))
    db.commit()


# --------------------------------------------------------------------------- #
# Admin page
# --------------------------------------------------------------------------- #
def form(owner, **changes):
    return {"name": "Claude", "owner_id": owner.id, "days": 90, "scopes": ["issues:read"], **changes}


def test_token_is_shown_once_and_only_its_hash_is_stored(client, db, admin):
    sign_in(client, admin)
    response = client.post("/admin/api-tokens", data=form(admin))
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    raw = re.search(r'id="new-token"[^>]*value="([^"]+)"', response.text).group(1)

    token = db.scalars(select(ApiToken)).one()
    assert token.token_hash != raw and raw.startswith(token.prefix)
    assert timedelta(days=89) < token.expires_at - utcnow() <= timedelta(days=90)

    later = client.get("/admin/api-tokens").text
    assert raw not in later and token.prefix in later
    assert raw not in str([(a.action, a.payload) for a in db.scalars(select(AuditLog))])
    assert client.get("/api/v1/issues", headers={"Authorization": f"Bearer {raw}"}).status_code == 200


@pytest.mark.parametrize("changes", [
    {"name": "  "}, {"days": 0}, {"days": 366}, {"scopes": []}, {"scopes": ["issues:read", "users:write"]},
])
def test_bad_token_requests_are_refused(client, db, admin, changes):
    sign_in(client, admin)
    response = client.post("/admin/api-tokens", data=form(admin, **changes))
    assert response.status_code == 400
    assert 'role="alert"' in response.text and "tokens.error" not in response.text
    assert db.scalars(select(ApiToken)).first() is None


def test_a_participant_cannot_own_a_token(client, db, admin):
    sign_in(client, admin)
    assert client.post("/admin/api-tokens", data=form(make_user(db))).status_code == 400


def test_only_admins_manage_tokens(client, db, use):
    token, headers = use("issues:read")
    sign_in(client, make_user(db, "rev", Role.REVIEWER))
    assert client.get("/admin/api-tokens").status_code == 403
    assert client.post("/admin/api-tokens", data=form(token.owner)).status_code == 403
    assert client.post(f"/admin/api-tokens/{token.id}/revoke").status_code == 403
    assert client.get("/api/v1/issues", headers=headers).status_code == 200


def test_revoking_stops_the_token(client, db, admin, use):
    token, headers = use("issues:read")
    sign_in(client, admin)
    assert client.post(f"/admin/api-tokens/{token.id}/revoke", follow_redirects=False).status_code == 303
    assert client.get("/api/v1/issues", headers=headers).status_code == 401
    assert "api_token_revoked" in [a.action for a in db.scalars(select(AuditLog))]


@pytest.mark.parametrize("lang", ["en", "ru", "ky"])
def test_page_is_translated(client, admin, use, lang):
    use("issues:read", "issues:write")
    sign_in(client, admin)
    page = client.get(f"/admin/api-tokens?lang={lang}").text
    assert not re.search(r">\s*tokens\.", page)
    assert "/admin/api-tokens" in client.get("/admin").text


# --------------------------------------------------------------------------- #
# The API
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("headers", [
    {}, {"Authorization": "Bearer "}, {"Authorization": "Bearer nbo_wrong"}, {"Authorization": "Basic nbo_wrong"},
])
def test_no_or_wrong_token(client, headers):
    response = client.get("/api/v1/issues", headers=headers, follow_redirects=False)
    assert response.status_code == 401
    assert response.json() == {"error": "invalid_token"}
    assert response.headers["www-authenticate"] == "Bearer"


def test_a_browser_session_is_not_enough(client, admin):
    sign_in(client, admin)
    assert client.get("/api/v1/issues").status_code == 401


def test_a_token_does_not_open_the_site(client, use):
    _, headers = use("issues:read", "issues:write")
    assert client.get("/admin", headers=headers, follow_redirects=False).status_code == 303
    assert client.get("/issues", headers=headers, follow_redirects=False).status_code == 303


def test_expired_token(client, db, use):
    token, headers = use("issues:read")
    token.expires_at = utcnow() - timedelta(seconds=1)
    db.commit()
    assert client.get("/api/v1/issues", headers=headers).status_code == 401


@pytest.mark.parametrize("change", [{"is_banned": True}, {"is_active": False}, {"role": Role.PARTICIPANT}])
def test_token_stops_when_its_owner_loses_access(client, db, use, change):
    owner = make_user(db, "writer", Role.AUTHOR)
    _, headers = use("issues:read", owner=owner)
    assert client.get("/api/v1/issues", headers=headers).status_code == 200
    for field, value in change.items():
        setattr(owner, field, value)
    db.commit()
    assert client.get("/api/v1/issues", headers=headers).status_code == 401


@pytest.mark.parametrize("query, numbers", [
    ("", [3, 2, 1]), ("?status=open", [3, 2]), ("?status=done", [1]), ("?status=submitted", [2]),
])
def test_listing_issues(client, db, use, issues, query, numbers):
    token, headers = use("issues:read")
    response = client.get(f"/api/v1/issues{query}", headers=headers)
    assert [i["number"] for i in response.json()["issues"]] == numbers
    assert "@example.test" not in response.text  # no email addresses
    assert token.last_used_at is not None


def test_unknown_status_is_an_error(client, use):
    _, headers = use("issues:read")
    assert client.get("/api/v1/issues?status=nope", headers=headers).status_code == 400


def test_reading_one_issue_and_its_file(client, use, issues):
    _, headers = use("issues:read")
    issue = client.get("/api/v1/issues/2", headers=headers).json()
    assert issue["description"] == "waiting" and issue["type"] == "change"
    file = client.get(issue["attachments"][0]["url"], headers=headers)
    assert file.content == PNG and file.headers["content-type"] == "image/png"
    assert client.get(issue["attachments"][0]["url"]).status_code == 401
    assert client.get("/api/v1/issues/99", headers=headers).status_code == 404


def test_read_only_token_cannot_write(client, db, use, issues):
    _, headers = use("issues:read")
    assert client.post("/api/v1/issues", headers=headers, json={"description": "x"}).status_code == 403
    assert client.post("/api/v1/issues/2/status", headers=headers, json={"status": "done"}).status_code == 403
    assert db.get(Issue, 2).status is IssueStatus.SUBMITTED


def test_write_token_cannot_read(client, use):
    _, headers = use("issues:write")
    assert client.get("/api/v1/issues", headers=headers).status_code == 403


def test_reporting_and_finishing_an_issue(client, db, admin, use):
    _, headers = use("issues:write")
    made = client.post("/api/v1/issues", headers=headers, json={"description": " New one ", "type": "feature"})
    assert made.status_code == 201
    issue = db.get(Issue, made.json()["number"])
    assert issue.description == "New one" and issue.reporter_id == admin.id
    url = f"/api/v1/issues/{issue.id}/status"
    assert client.post(url, headers=headers, json={"status": "done"}).json()["resolved_at"]
    assert client.post(url, headers=headers, json={"status": "working_on"}).json()["resolved_at"] is None
    assert client.post(url, headers=headers, json={"status": "nope"}).status_code == 422
    assert client.post("/api/v1/issues", headers=headers, json={"description": " "}).status_code == 400


def test_migration_matches_the_model(tmp_path):
    url = f"sqlite:///{(tmp_path / 'm.db').as_posix()}"
    _alembic(url, "head")
    with create_engine(url).connect() as c:
        columns = {r[1] for r in c.execute(text("PRAGMA table_info(api_tokens)"))}
        done = c.execute(text("SELECT status FROM issues WHERE description LIKE 'Added API tokens%'")).scalar()
    assert columns == set(ApiToken.__table__.columns.keys())
    assert done == "done"
