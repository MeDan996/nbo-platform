"""Changing your own password."""
from __future__ import annotations

import pytest
from sqlalchemy import select

from app.models.security import AuditLog
from app.services.auth import verify_password
from tests.conftest import make_user, sign_in

OLD = "correct-horse-battery"  # what make_user sets
NEW = "a-brand-new-passphrase"


def change(client, current=OLD, new=NEW, confirm=None):
    return client.post(
        "/auth/password",
        data={
            "current_password": current,
            "new_password": new,
            "new_password_confirm": new if confirm is None else confirm,
        },
        follow_redirects=False,
    )


def test_the_page_needs_a_signed_in_user(client):
    response = client.get("/auth/password", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/auth/login?next=/auth/password"
    assert change(client).headers["location"].startswith("/auth/login")


def test_signed_in_user_sees_the_form_and_a_link_from_statistics(client, db):
    sign_in(client, make_user(db))
    page = client.get("/auth/password?lang=en")
    assert page.status_code == 200
    assert 'name="current_password"' in page.text
    assert 'href="/auth/password"' in client.get("/stats").text


def test_change_replaces_the_password_and_keeps_this_browser_signed_in(client, db):
    user = make_user(db)
    sign_in(client, user)

    response = change(client)

    assert response.status_code == 303
    assert response.headers["location"] == "/auth/password?changed=1"
    db.refresh(user)
    assert verify_password(NEW, user.password_hash)
    assert not verify_password(OLD, user.password_hash)
    assert client.get("/auth/password", follow_redirects=False).status_code == 200
    entry = db.scalars(select(AuditLog).where(AuditLog.action == "password_changed")).one()
    assert entry.actor_id == user.id
    assert not entry.payload


def test_change_signs_out_other_sessions(client, db):
    sign_in(client, make_user(db))
    other_session = client.cookies.get("nbo_session")

    change(client)

    client.cookies.clear()
    client.cookies.set("nbo_session", other_session)
    assert client.get("/auth/password", follow_redirects=False).status_code == 303


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"current": "not-the-password"}, "The current password is wrong."),
        ({"confirm": "something-else-entirely"}, "The passwords do not match."),
        ({"new": "short"}, "Use at least 8 characters."),
        ({"new": "1234567890"}, "Do not use only digits."),
        ({"new": "nbo-demo-2024"}, "That password is too common."),
        ({"new": OLD}, "The new password must differ from the current one."),
    ],
)
def test_rejected_changes_leave_the_password_alone(client, db, fields, message):
    user = make_user(db)
    before = user.password_hash
    sign_in(client, user)
    client.cookies.set("nbo_lang", "en")

    response = change(client, **fields)

    assert response.status_code == 400
    assert message in response.text
    db.refresh(user)
    assert user.password_hash == before


@pytest.mark.parametrize("path", ["/auth/login", "/auth/register"])
def test_pages_with_password_fields_load_the_eye_button(client, path):
    page = client.get(path + "?lang=en")
    assert "static/js/password-eye.js" in page.text
    assert 'data-label="Show password"' in page.text
    assert client.get("/static/js/password-eye.js").status_code == 200
