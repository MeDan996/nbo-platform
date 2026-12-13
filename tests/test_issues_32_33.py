"""Dev's issues 32 (sending a question again) and 33 (the "What's new" page)."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine, text

from app.models.enums import IssueStatus, QuestionStatus, Role
from app.models.issue import Issue
from app.services.issues import stamp_resolved
from tests.conftest import make_question, make_topic, make_user, sign_in
from tests.test_archive_papers import _alembic


@pytest.fixture()
def published(client, db):
    """An approved question sent in English only, with its author signed in."""
    question = make_question(db, topic=make_topic(db))
    author = make_user(db, "writer", role=Role.AUTHOR)
    question.author_id = author.id
    question.review_locales = ["en"]
    db.commit()
    sign_in(client, author)
    return question


@pytest.mark.parametrize("status", [
    QuestionStatus.DRAFT, QuestionStatus.CHANGES_REQUESTED,
    QuestionStatus.IN_REVIEW, QuestionStatus.APPROVED,
])
def test_a_question_can_be_sent_whatever_its_state(client, db, published, status):
    published.status = status
    db.commit()

    page = client.get(f"/creative/questions/{published.id}?lang=en").text
    assert 'name="then" value="submit"' in page

    response = client.post(f"/creative/questions/{published.id}/submit",
                           data={"languages": ["en", "ru"]}, follow_redirects=False)

    db.refresh(published)
    assert response.status_code == 303
    assert published.status is QuestionStatus.IN_REVIEW
    assert published.review_locales == ["ru", "en"]


@pytest.mark.parametrize("status, note", [
    (QuestionStatus.APPROVED, "takes it out of practice"),
    (QuestionStatus.IN_REVIEW, "already waiting for review"),
])
def test_the_author_is_told_what_sending_again_does(client, db, published, status, note):
    published.status = status
    db.commit()

    assert note in client.get(f"/creative/questions/{published.id}/submit?lang=en").text


def test_submit_saves_the_form_first(client, db, published):
    response = client.post(
        f"/creative/questions/{published.id}",
        data={"stem__en": "Edited wording", "topic_id": published.topic_id, "then": "submit"},
        follow_redirects=False,
    )

    db.expire_all()
    assert response.headers["location"].startswith(f"/creative/questions/{published.id}/submit")
    assert published.tr("en").stem == "Edited wording"


def add_issue(db, description, status=IssueStatus.DONE, resolved=None):
    issue = Issue(description=description, status=status, resolved_at=resolved)
    db.add(issue)
    db.commit()
    return issue


def test_whats_new_lists_resolved_issues_newest_first(client, db):
    add_issue(db, "Older fix", resolved=datetime(2026, 11, 2, 9, 30, tzinfo=timezone.utc))
    add_issue(db, "Newer fix", resolved=datetime(2026, 12, 13, 14, 41, tzinfo=timezone.utc))
    add_issue(db, "Still open", status=IssueStatus.SUBMITTED)
    sign_in(client, make_user(db, "writer", role=Role.AUTHOR))

    page = client.get("/issues/whats-new?lang=en").text

    assert page.index("Newer fix") < page.index("Older fix")
    assert "Still open" not in page
    assert 'datetime="2026-12-13T14:41:00Z"' in page
    assert 'href="/issues/whats-new"' in client.get("/issues?lang=en").text


def test_whats_new_is_for_staff(client, db):
    sign_in(client, make_user(db, "student"))

    assert client.get("/issues/whats-new").status_code == 403


def test_changing_the_status_dates_and_undates_an_issue(client, db):
    issue = add_issue(db, "Fix me", status=IssueStatus.SUBMITTED)
    sign_in(client, make_user(db, "writer", role=Role.AUTHOR))

    def set_status(value):
        client.post(f"/issues/{issue.id}/status", data={"status": value})
        db.refresh(issue)
        return issue.resolved_at

    first = set_status("done")
    assert first is not None
    assert set_status("done") == first
    assert set_status("working_on") is None


def test_startup_dates_what_a_migration_marked_done(db):
    old = datetime(2026, 11, 2, tzinfo=timezone.utc)
    dated = add_issue(db, "Dated", resolved=old)
    fresh = add_issue(db, "Just marked done")
    open_issue = add_issue(db, "Open", status=IssueStatus.SUBMITTED)

    assert stamp_resolved(db) == 1
    db.commit()
    for issue in (dated, fresh, open_issue):
        db.refresh(issue)
    assert dated.resolved_at == old
    assert fresh.resolved_at is not None
    assert open_issue.resolved_at is None


def test_migration_dates_earlier_fixes_and_closes_dev_32_and_33(tmp_path):
    url = f"sqlite:///{(tmp_path / 'm.db').as_posix()}"
    _alembic(url, "c7d8e9f0a1b2")
    engine = create_engine(url)
    insert = text(
        "INSERT OR REPLACE INTO issues (id, description, issue_type, status, created_at, updated_at) "
        "VALUES (:id, :d, 'bug', :s, '2026-12-01 00:00:00', '2026-12-02 00:00:00')"
    )
    rows = [
        (44, "In creative mode, I want to add a feature to edit image with LLM.", "done"),
        (90, "Closed by hand", "done"),
        (32, "if I submit some versions, I can't resubmit them", "submitted"),
        (33, 'Add "what\'s new" section that will list all', "submitted"),
    ]
    with engine.begin() as conn:
        for id_, description, status in rows:
            conn.execute(insert, {"id": id_, "d": description, "s": status})

    _alembic(url, "head")

    with engine.connect() as conn:
        found = {
            row[0]: (row[1], str(row[2])[:16] if row[2] else None)
            for row in conn.execute(text("SELECT id, status, resolved_at FROM issues"))
        }
    engine.dispose()
    assert found[44] == ("done", "2026-12-13 14:41")
    assert found[90] == ("done", "2026-12-02 00:00")
    # Undated until the site starts and stamps them with the deployment time.
    assert found[32] == ("done", None) and found[33] == ("done", None)
