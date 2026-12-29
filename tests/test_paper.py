"""The paper of an exam: prepared once, only for students who have started, without the key."""
from __future__ import annotations

import json
import re

import pytest
from sqlalchemy import event

from app.models.attempt import Attempt
from app.models.enums import ExamMode, ExamStatus, QuestionType, Role
from app.models.exam import ExamQuestion
from app.services import exam_engine, paper
from tests.conftest import make_exam, make_question, make_topic, make_user, sign_in


@pytest.fixture()
def exam(db):
    topic = make_topic(db)
    questions = [make_question(db, topic=topic, stem=f"Secret stem {i}") for i in range(4)]
    questions[1].question_type = QuestionType.MCQ_SINGLE
    questions[1].statements[2].is_true = False  # one right option, or it cannot be published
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


# --- Secrecy ---------------------------------------------------------------- #
def test_the_exam_never_tells_what_is_right(client, db, exam):
    """Turning every key round must not change a single byte of what a student gets."""
    user = make_user(db)
    page, data = open_player(client, user)
    before = client.get(data["paper"]).text
    assert "Secret stem 0" in before

    for eq in exam.questions:
        eq.question.answer_spec = {"value": 1, "unit": "mm"} if eq.question.answer_spec else None
        for s in eq.question.statements:
            s.is_true = not s.is_true
            for tr in s.translations:
                tr.explanation = "Turned round"
    db.commit()
    paper.forget()
    assert client.get(data["paper"]).text == before
    for text in (page.text, before):
        for word in ("is_true", "Because", "98765", "mitochondrion"):
            assert word not in text


def test_nobody_gets_the_questions_before_starting(client, db, exam):
    exam.status = ExamStatus.DRAFT
    db.commit()
    sign_in(client, make_user(db, "boss", role=Role.ADMIN))
    client.post(f"/creative/exams/{exam.id}/publish")  # prepares them in every language
    one, two = make_user(db, "one"), make_user(db, "two")
    _, data = open_player(client, one)
    attempt = db.query(Attempt).filter_by(user_id=one.id).one()

    client.cookies.clear()
    assert client.get(data["paper"]).status_code == 403  # not signed in
    sign_in(client, two)
    assert client.get(data["paper"]).status_code == 403  # another student's
    assert client.get(f"/survival/attempt/{attempt.id}").status_code == 403
    waiting = client.get("/survival/round-1").text
    assert "Secret stem" not in waiting and "/paper" not in waiting
    assert client.get("/survival/paper/" + "0" * 40).status_code == 404  # there are no files


def test_the_questions_are_not_given_again_after_the_exam(client, db, exam):
    _, data = open_player(client, make_user(db))
    exam_engine.submit_attempt(db, db.query(Attempt).one())
    db.commit()
    assert client.get(data["paper"]).status_code == 409


# --- Prepared once ---------------------------------------------------------- #
def test_all_students_get_the_same_questions_and_their_own_order(client, db, exam):
    exam.shuffle_questions = exam.shuffle_statements = True
    db.commit()
    orders, papers = [], []
    for i in range(5):
        _, data = open_player(client, make_user(db, f"s{i}"))
        orders.append(data["order"])
        response = client.get(data["paper"])
        assert response.headers["cache-control"] == "no-store"
        papers.append(response.json()["questions"])
    assert all(p == papers[0] for p in papers)
    assert len({json.dumps(o) for o in orders}) > 1
    for order in orders:
        assert {str(o["eq"]) for o in order} == set(papers[0])
        for o in order:
            assert {str(s) for s in o["statements"]} == set(papers[0][str(o["eq"])]["statements"])


def test_a_browser_that_cannot_unpack_gets_it_unpacked(client, db, exam):
    _, data = open_player(client, make_user(db))
    packed = client.get(data["paper"], headers={"accept-encoding": "gzip"})
    plain = client.get(data["paper"], headers={"accept-encoding": "identity"})
    assert packed.headers["content-encoding"] == "gzip" and "content-encoding" not in plain.headers
    assert packed.json() == plain.json()


def test_a_correction_is_seen_at_once(client, db, exam):
    user = make_user(db)
    _, data = open_player(client, user)
    assert "Corrected" not in client.get(data["paper"]).text
    sign_in(client, make_user(db, "boss", role=Role.ADMIN))
    question = exam.questions[0].question
    client.post(f"/creative/questions/{question.id}", data={"stem__en": "Corrected", "question_type": "tf_block"})
    sign_in(client, user)
    assert "Corrected" in client.get(data["paper"] .replace("lang=ru", "lang=en")).text


# --- Work ------------------------------------------------------------------- #
def test_opening_an_exam_does_not_depend_on_its_length(client, db):
    topic = make_topic(db)
    counts = {}
    for size in (5, 25):
        exam = make_exam(db, [make_question(db, topic=topic) for _ in range(size)], slug=f"e{size}")
        for loc in ("ru", "ky", "en"):
            paper.questions(db, exam, loc)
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


def test_practice_works_the_same_way(client, db, exam):
    exam.mode = ExamMode.PRACTICE
    db.commit()
    _, data = open_player(client, make_user(db))
    assert len(client.get(data["paper"]).json()["questions"]) == 4


def test_counting_the_questions_does_not_load_them(db, exam):
    db.expunge_all()
    again = db.get(type(exam), exam.id)
    assert (again.question_count, again.total_points) == (4, 4.0)
    assert not [x for x in db.identity_map.values() if isinstance(x, ExamQuestion)]
