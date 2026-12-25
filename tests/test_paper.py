"""The paper of an exam: one file for everybody, locked, and without the key."""
from __future__ import annotations

import json
import re
from datetime import timedelta

import pytest
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import event

from app.db import utcnow
from app.models.attempt import Attempt
from app.models.enums import ExamMode, ExamStatus, QuestionType, Role
from app.models.exam import ExamPaper, ExamQuestion
from app.services import exam_engine, paper
from tests.conftest import make_exam, make_question, make_topic, make_user, sign_in


@pytest.fixture()
def exam(db):
    topic = make_topic(db)
    questions = [make_question(db, topic=topic, stem=f"Secret stem {i}") for i in range(4)]
    questions[1].question_type = QuestionType.MCQ_SINGLE
    questions[2].question_type = QuestionType.NUMERIC
    questions[2].answer_spec = {"value": 98765.25, "tolerance": 0, "unit": "mm"}
    questions[3].question_type = QuestionType.SHORT_TEXT
    questions[3].answer_spec = {"accept": ["mitochondrion"]}
    db.commit()
    return make_exam(db, questions, slug="round-1")


def open_player(client, user):
    client.cookies.clear()  # each student has their own browser
    sign_in(client, user)
    start = client.post("/survival/round-1/start", follow_redirects=False)
    page = client.get(start.headers["location"])
    found = re.search(r'id="exam-data">(.*?)</script>', page.text, re.S)
    return page, json.loads(found.group(1))


def unlock(content: bytes, key: str) -> dict:
    return json.loads(AESGCM(bytes.fromhex(key)).decrypt(content[:12], content[12:], None))


# --- Secrecy ---------------------------------------------------------------- #
def test_the_exam_never_tells_what_is_right(client, db, exam):
    """Turning every key round must not change a single byte of what a student gets."""
    user = make_user(db)
    page, data = open_player(client, user)
    before = (unlock(client.get(data["file"]).content, data["key"]), client.get(data["plain"]).text)
    assert "Secret stem 0" in before[1]

    for eq in exam.questions:
        eq.question.answer_spec = {"value": 1, "unit": "mm"} if eq.question.answer_spec else None
        for s in eq.question.statements:
            s.is_true = not s.is_true
            for tr in s.translations:
                tr.explanation = "Turned round"
    db.commit()
    paper.forget()
    _, again = open_player(client, user)
    assert again["file"] == data["file"]
    assert client.get(data["plain"]).text == before[1]
    for text in (page.text, before[1], json.dumps(before[0])):
        for word in ("is_true", "Because", "98765", "mitochondrion"):
            assert word not in text


def test_the_file_is_locked_until_the_start(client, db, exam):
    name = paper.locked(db, exam, "en")
    content = client.get(f"/survival/paper/{name}").content
    assert b"Secret" not in content and b"stem" not in content
    with pytest.raises(InvalidTag):
        unlock(content, "00" * 32)

    # Neither the page before the start nor another student's attempt gives the key.
    one, two = make_user(db, "one"), make_user(db, "two")
    _, data = open_player(client, one)
    attempt = db.query(Attempt).filter_by(user_id=one.id).one()
    sign_in(client, two)
    waiting = client.get("/survival/round-1").text
    assert name not in data["key"] and data["key"] not in waiting and "Secret stem" not in waiting
    assert client.get(f"/survival/attempt/{attempt.id}/paper").status_code == 403
    assert client.get(f"/survival/attempt/{attempt.id}").status_code == 403


def test_the_questions_are_not_given_again_after_the_exam(client, db, exam):
    _, data = open_player(client, make_user(db))
    exam_engine.submit_attempt(db, db.query(Attempt).one())
    db.commit()
    assert client.get(data["plain"]).status_code == 409


# --- One file for everybody -------------------------------------------------- #
def test_all_students_get_the_same_file_and_their_own_order(client, db, exam):
    exam.shuffle_questions = exam.shuffle_statements = True
    db.commit()
    seen = [open_player(client, make_user(db, f"s{i}"))[1] for i in range(5)]
    assert len({(d["file"], d["key"]) for d in seen}) == 1
    assert len({json.dumps(d["order"]) for d in seen}) > 1
    questions = unlock(client.get(seen[0]["file"]).content, seen[0]["key"])["questions"]
    for d in seen:
        assert {str(o["eq"]) for o in d["order"]} == set(questions)
        for o in d["order"]:
            assert {str(s) for s in o["statements"]} == set(questions[str(o["eq"])]["statements"])
    assert db.query(ExamPaper).count() == 1

    response = client.get(seen[0]["file"])
    assert "immutable" in response.headers["cache-control"]
    missing = client.get("/survival/paper/" + "0" * 40)
    assert missing.status_code == 404


def test_every_process_makes_the_same_file(db, exam):
    name = paper.locked(db, exam, "ru")
    data = paper.file(db, name)
    db.query(ExamPaper).delete()
    db.commit()
    paper.forget()
    assert paper.locked(db, exam, "ru") == name and paper.file(db, name) == data
    assert len({paper.locked(db, exam, loc) for loc in ("ru", "ky", "en")}) == 3


def test_a_correction_is_a_new_file_and_the_old_one_stays(client, db, exam):
    old = paper.locked(db, exam, "en")
    boss = make_user(db, "boss", role=Role.ADMIN)
    sign_in(client, boss)
    question = exam.questions[0].question
    client.post(f"/creative/questions/{question.id}", data={"stem__en": "Corrected", "question_type": "tf_block"})
    new = paper.locked(db, exam, "en")
    assert new != old
    assert "Corrected" in json.dumps(unlock(paper.file(db, new), paper.key_of(new).hex()))
    assert client.get(f"/survival/paper/{old}").status_code == 200


def test_publishing_prepares_every_language(client, db, exam):
    exam.status = ExamStatus.DRAFT
    db.commit()
    sign_in(client, make_user(db, "boss", role=Role.ADMIN))
    client.post(f"/creative/exams/{exam.id}/publish")
    assert {p.locale for p in db.query(ExamPaper)} == {"ru", "ky", "en"}


# --- Before the start -------------------------------------------------------- #
@pytest.mark.parametrize("opens, status, ahead", [
    (timedelta(hours=2), ExamStatus.SCHEDULED, True),
    (timedelta(hours=-1), ExamStatus.OPEN, True),
    (timedelta(days=3), ExamStatus.SCHEDULED, False),
])
def test_the_file_can_be_fetched_ahead(client, db, exam, opens, status, ahead):
    exam.opens_at, exam.closes_at, exam.status = utcnow() + opens, utcnow() + timedelta(days=4), status
    db.commit()
    assert "/survival/paper/" not in client.get("/survival/round-1").text
    sign_in(client, make_user(db))
    assert ("/survival/paper/" in client.get("/survival/round-1").text) is ahead


# --- Work ------------------------------------------------------------------- #
def test_opening_an_exam_does_not_depend_on_its_length(client, db):
    topic = make_topic(db)
    counts = {}
    for size in (5, 25):
        exam = make_exam(db, [make_question(db, topic=topic) for _ in range(size)], slug=f"e{size}")
        for loc in ("ru", "ky", "en"):
            paper.locked(db, exam, loc)
        paper.outline(db, exam)
        sign_in(client, make_user(db, f"u{size}"))
        client.get("/survival")  # gives the browser its mark
        db.expunge_all()
        count = [0]
        tick = lambda *_: count.__setitem__(0, count[0] + 1)  # noqa: E731
        event.listen(db.get_bind(), "before_cursor_execute", tick)
        start = client.post(f"/survival/e{size}/start", follow_redirects=False)
        db.expunge_all()
        assert client.get(start.headers["location"]).status_code == 200
        event.remove(db.get_bind(), "before_cursor_execute", tick)
        counts[size] = count[0]
    assert counts[5] == counts[25] <= 30, counts


def test_practice_makes_no_file(client, db, exam):
    exam.mode = ExamMode.PRACTICE
    db.commit()
    _, data = open_player(client, make_user(db))
    assert data["file"] == "" and data["key"] == ""
    assert len(client.get(data["plain"]).json()["questions"]) == 4
    assert db.query(ExamPaper).count() == 0


def test_counting_the_questions_does_not_load_them(db, exam):
    db.expunge_all()
    again = db.get(type(exam), exam.id)
    assert (again.question_count, again.total_points) == (4, 4.0)
    assert not [x for x in db.identity_map.values() if isinstance(x, ExamQuestion)]
