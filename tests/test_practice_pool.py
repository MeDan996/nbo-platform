"""Students practise only on questions a reviewer has opened."""
from __future__ import annotations

from datetime import timedelta

import pytest

from app.db import utcnow
from app.models.attempt import AttemptAnswer
from app.models.enums import ExamMode, ExamStatus, QuestionStatus, Role
from app.models.security import AuditLog
from app.services.practice_pool import set_open
from app.services.reserved import held
from tests.conftest import make_exam, make_question, make_topic, make_user, sign_in


@pytest.fixture()
def topic(db):
    return make_topic(db)


@pytest.fixture()
def reviewer(client, db):
    user = make_user(db, "reviewer", role=Role.REVIEWER)
    sign_in(client, user)
    return user


def test_an_approved_question_is_closed_until_it_is_opened(client, db, topic):
    closed, opened = make_question(db, topic=topic), make_question(db, topic=topic)
    assert closed.open_for_practice is False
    sign_in(client, make_user(db))

    page = client.get("/practice?lang=en")
    assert "No questions are open for practice yet." in page.text
    assert "No questions are open" in client.post("/practice/start?lang=en").text

    opened.open_for_practice = True
    db.commit()
    assert "No questions are open" not in client.get("/practice?lang=en").text
    start = client.post("/practice/start", data={"count": "10"}, follow_redirects=False)
    assert start.status_code == 303
    assert [a.question_id for a in db.query(AttemptAnswer)] == [opened.id]


@pytest.mark.parametrize("status", [s for s in QuestionStatus if s is not QuestionStatus.APPROVED])
def test_an_open_question_that_is_not_approved_is_not_offered(client, db, topic, status):
    question = make_question(db, topic=topic)
    question.open_for_practice, question.status = True, status
    db.commit()
    sign_in(client, make_user(db))
    assert "No questions are open" in client.get("/practice?lang=en").text


@pytest.mark.parametrize("ticked", [True, False])
def test_the_reviewer_decides_while_approving(client, db, topic, reviewer, ticked):
    question = make_question(db, topic=topic)
    question.status, question.review_locales = QuestionStatus.IN_REVIEW, ["en"]
    question.open_for_practice = not ticked  # what was decided last time does not matter
    db.commit()
    data = {"decision": "approve", **({"open_for_practice": "1"} if ticked else {})}
    client.post(f"/creative/questions/{question.id}/review", data=data)
    db.refresh(question)
    assert question.status is QuestionStatus.APPROVED
    assert question.open_for_practice is ticked


def test_many_questions_at_once(client, db, topic, reviewer):
    good = [make_question(db, topic=topic) for _ in range(3)]
    draft, planned = make_question(db, topic=topic), make_question(db, topic=topic)
    draft.status = QuestionStatus.DRAFT
    make_exam(db, [planned], owner_id=reviewer.id)
    ids = [str(q.id) for q in (*good, draft, planned)]

    response = client.post("/creative/practice-pool", follow_redirects=False, data={
        "question": ids, "action": "open", "back": "status=approved&q=a%26b&opened=9&evil=1"})
    assert response.headers["location"] == (
        "/creative/questions?status=approved&q=a%26b&opened=3&skipped=2")
    page = client.get("/creative/questions?opened=3&skipped=2&lang=en").text
    assert "Open for practice: 3." in page and "Skipped: 2" in page
    db.expire_all()
    assert [q.open_for_practice for q in (*good, draft, planned)] == [True] * 3 + [False] * 2
    assert db.query(AuditLog).filter_by(action="practice_opened").count() == 3

    client.post("/creative/practice-pool", data={"question": ids, "action": "close"})
    db.expire_all()
    assert not any(q.open_for_practice for q in good)


def test_the_bank_can_be_filtered(client, db, topic, reviewer):
    a, b = make_question(db, topic=topic, stem="Alpha"), make_question(db, topic=topic, stem="Beta")
    a.open_for_practice = True
    db.commit()
    shown = client.get("/creative/questions?practice=open").text
    assert "Alpha" in shown and "Beta" not in shown
    shown = client.get("/creative/questions?practice=closed").text
    assert "Beta" in shown and "Alpha" not in shown


def test_one_question_from_its_own_page(client, db, topic, reviewer):
    question = make_question(db, topic=topic)
    url = f"/creative/questions/{question.id}"
    assert 'value="open"' in client.get(url).text
    client.post(f"{url}/practice", data={"action": "open"})
    db.refresh(question)
    assert question.open_for_practice
    assert 'value="close"' in client.get(url).text

    make_exam(db, [question], owner_id=reviewer.id)
    client.post(f"{url}/practice", data={"action": "close"})
    assert "Not opened." in client.post(f"{url}/practice?lang=en", data={"action": "open"}).text \
        or "practice=refused" in client.post(
            f"{url}/practice", data={"action": "open"}, follow_redirects=False).headers["location"]
    db.refresh(question)
    assert not question.open_for_practice


def test_an_author_cannot_open_even_their_own_question(client, db, topic):
    author = make_user(db, "author", role=Role.AUTHOR)
    question = make_question(db, topic=topic)
    question.author_id = author.id
    db.commit()
    sign_in(client, author)
    assert client.post(f"/creative/questions/{question.id}/practice", data={"action": "open"}).status_code == 403
    assert client.post("/creative/practice-pool", data={"question": question.id, "action": "open"}).status_code == 403
    assert "practice-form" not in client.get("/creative/questions").text
    db.refresh(question)
    assert not question.open_for_practice


def test_an_exam_holds_its_questions_until_they_are_released(db, topic):
    qs = [make_question(db, topic=topic) for _ in range(5)]
    make_exam(db, [qs[0]], slug="coming", status=ExamStatus.SCHEDULED)
    make_exam(db, [qs[1]], slug="draft", status=ExamStatus.DRAFT, closes_at=None)
    make_exam(db, [qs[2]], slug="past", closes_at=utcnow() - timedelta(minutes=1))
    make_exam(db, [qs[3]], slug="released", status=ExamStatus.CLOSED, questions_released_at=utcnow())
    make_exam(db, [qs[4]], slug="set", mode=ExamMode.PRACTICE)
    assert held(db, [q.id for q in qs]) == {q.id for q in qs[:3]}
    assert set_open(db, qs, True, make_user(db), "") == 2
