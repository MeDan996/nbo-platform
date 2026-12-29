"""Results are public, but who is behind a username is not (the owner's decision, 29 Dec 2026)."""
from __future__ import annotations

from datetime import timedelta

import pytest

from app.db import utcnow
from app.models.enums import ExamStatus, Role
from app.models.issue import Issue
from app.models.user import School
from app.services import exam_engine
from tests.conftest import make_exam, make_question, make_topic, make_user, sign_in

SECRETS = ("Realname", "Realsurname", "realmail", "Secret School", "Free Text School")


@pytest.fixture()
def pages(db):
    school = School(name="Secret School", city="Osh")
    db.add(school)
    db.flush()
    topic = make_topic(db)
    exam = make_exam(db, [make_question(db, topic=topic)], slug="round-1")
    for i, extra in enumerate(({"school_id": school.id}, {"school_name": "Free Text School"})):
        student = make_user(
            db, f"nick{i}", full_name="Realname Realsurname", email=f"realmail{i}@example.test", grade=11,
            first_name="Realname", last_name="Realsurname", rated_contests=1, **extra)
        attempt = exam_engine.start_attempt(db, student, exam, ip="1.1.1.1", fingerprint=None)
        exam_engine.submit_attempt(db, attempt)
        exam_engine.mark_attempt(db, attempt)
        db.add(Issue(description=f"Reported {i}", reporter_id=student.id))
    exam.opens_at, exam.closes_at = utcnow() - timedelta(days=2), utcnow() - timedelta(days=1)
    exam.status = ExamStatus.CLOSED
    db.commit()
    return ["/", "/leaderboard", f"/leaderboard?school_id={school.id}", "/survival", "/survival/round-1",
            "/survival/round-1/standings", "/u/nick0", "/u/nick1", "/issues"]


@pytest.mark.parametrize("viewer", [None, Role.PARTICIPANT, Role.AUTHOR, Role.REVIEWER])
def test_others_see_only_the_username(client, db, pages, viewer):
    if viewer:
        sign_in(client, make_user(db, "viewer", role=viewer))
    for url in pages:
        if url == "/issues" and viewer in (Role.AUTHOR, Role.REVIEWER):
            continue  # staff work on them together
        text = client.get(url).text
        assert [s for s in SECRETS if s in text] == [], url
    assert "nick0" in client.get("/survival/round-1/standings").text
    assert "nick0" in client.get("/leaderboard").text


def test_a_list_of_one_school_does_not_tell_who_belongs_to_it(client, db, pages):
    sign_in(client, make_user(db, "viewer"))
    text = client.get(pages[2]).text
    assert "nick0" in text and "nick1" in text and 'name="school_id"' not in text


def test_admins_see_names_and_schools(client, db, pages):
    sign_in(client, make_user(db, "boss", role=Role.ADMIN))
    for url in ("/leaderboard", "/survival/round-1/standings", "/u/nick0", "/admin/users"):
        assert "Realname" in client.get(url).text, url
    text = client.get(pages[2]).text
    assert "nick0" in text and "nick1" not in text


def test_results_by_topic_stay_public(client, pages):
    assert "Genetics" in client.get("/u/nick0").text


def test_registration_says_that_the_username_is_public(client):
    client.cookies.set("nbo_lang", "en")
    assert "Do not use your real name" in client.get("/auth/register").text
