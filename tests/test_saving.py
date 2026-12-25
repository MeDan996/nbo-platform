"""The request that carries a student's answers. Nothing here may lose one."""
from __future__ import annotations

import html
import json
import random
import re
import shutil
import subprocess
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import event

from app.db import utcnow
from app.models.attempt import Attempt, AttemptAnswer, AttemptEvent
from app.models.enums import AttemptStatus, EventKind, ExamMode, QuestionType, Role
from app.models.security import CheatFlag
from app.services import exam_engine, paper, saving
from tests.conftest import make_exam, make_question, make_topic, make_user, sign_in


@pytest.fixture()
def exam(db):
    topic = make_topic(db)
    questions = [make_question(db, topic=topic) for _ in range(5)]
    for q, kind in zip(questions[1:], (QuestionType.MCQ_SINGLE, QuestionType.NUMERIC, QuestionType.OPEN_RESPONSE)):
        q.question_type = kind
    db.commit()
    return make_exam(db, questions, slug="round-1", duration_minutes=60)


@pytest.fixture()
def sitting(client, db, exam):
    user = make_user(db, "one")
    sign_in(client, user)
    attempt = exam_engine.start_attempt(db, user, exam, ip="testclient", fingerprint=None)
    attempt.started_at = utcnow() - timedelta(minutes=10)
    db.commit()
    return attempt


def send(client, attempt, answers=(), events=(), **kwargs):
    return client.post(
        f"/survival/attempt/{attempt.id}/sync", json={"answers": list(answers), "events": list(events)}, **kwargs)


def entry(attempt, i):
    """(exam question id, statement ids as text) of a question as the student sees it."""
    e = attempt.question_order[i]
    return e["eq"], [str(s) for s in e["statements"]]


def answer(attempt, i, response, n=1, p="page", **more):
    return {"exam_question_id": entry(attempt, i)[0], "response": response, "p": p, "n": n, **more}


def stored(db, attempt, i) -> AttemptAnswer:
    db.expire_all()
    return db.query(AttemptAnswer).filter_by(
        attempt_id=attempt.id, exam_question_id=entry(attempt, i)[0]).one()


def ev(n, kind, ms=1000, p="page", **more):
    return {"p": p, "n": n, "k": kind, "ms": ms, **more}


# --- Answers ---------------------------------------------------------------- #
def test_answers_of_every_kind_in_one_request(client, db, sitting):
    _, tf = entry(sitting, 0)
    _, mc = entry(sitting, 1)
    reply = send(client, sitting, [
        answer(sitting, 0, {tf[0]: True, tf[1]: False, tf[2]: None}, seconds_spent=40, flagged=True),
        answer(sitting, 1, {mc[0]: False, mc[2]: True}),
        answer(sitting, 2, {"value": 12.5}),
        answer(sitting, 3, {"text": "Жооп 🧬"}),
    ])
    assert reply.status_code == 200
    body = reply.json()
    assert set(body["saved"]) == {entry(sitting, i)[0] for i in range(4)} and body["refused"] == []
    assert 0 < body["seconds_remaining"] <= 3600 and 600_000 <= body["elapsed_ms"] < 660_000
    first = stored(db, sitting, 0)
    assert first.response == {tf[0]: True, tf[1]: False, tf[2]: None}
    assert (first.seconds_spent, first.flagged_for_review, first.revision_count) == (40, True, 1)
    assert first.answered_at is not None
    assert stored(db, sitting, 1).response == {mc[0]: False, mc[2]: True}
    assert stored(db, sitting, 2).response == {"value": 12.5}
    assert stored(db, sitting, 3).response == {"text": "Жооп 🧬"}
    assert stored(db, sitting, 4).response == {}
    assert db.query(AttemptEvent).filter_by(kind=EventKind.ANSWER_CHANGE).count() == 4


def test_the_same_request_twice_changes_nothing(client, db, sitting):
    _, tf = entry(sitting, 0)
    payload = [answer(sitting, 0, {tf[0]: True}, seconds_spent=5)], [ev(0, "question_shown"), ev(1, "copy")]
    send(client, sitting, *payload)
    count = db.query(AttemptEvent).count()
    again = send(client, sitting, *payload).json()
    assert again["saved"] == [entry(sitting, 0)[0]] and again["stored"] == 0
    assert db.query(AttemptEvent).count() == count
    assert stored(db, sitting, 0).revision_count == 1


def test_a_late_request_does_not_undo_a_newer_answer(client, db, sitting):
    _, tf = entry(sitting, 0)
    send(client, sitting, [answer(sitting, 0, {tf[0]: True, tf[1]: True}, n=7)])
    late = send(client, sitting, [answer(sitting, 0, {tf[0]: True}, n=6)])
    assert late.json()["saved"] == [entry(sitting, 0)[0]]  # do not send it again
    assert stored(db, sitting, 0).response == {tf[0]: True, tf[1]: True}

    # Changed and changed back, while the change in between is still on its way.
    send(client, sitting, [answer(sitting, 0, {tf[0]: True, tf[1]: True}, n=9)])
    send(client, sitting, [answer(sitting, 0, {tf[0]: False, tf[1]: True}, n=8)])
    assert stored(db, sitting, 0).response == {tf[0]: True, tf[1]: True}


def test_a_new_page_is_never_refused_because_of_its_numbers(client, db, sitting):
    """After a reload, or on another device, counting starts again."""
    _, tf = entry(sitting, 0)
    send(client, sitting, [answer(sitting, 0, {tf[0]: True}, n=500, p="old")])
    send(client, sitting, [answer(sitting, 0, {tf[0]: False}, n=1, p="new")])
    assert stored(db, sitting, 0).response == {tf[0]: False}
    without = {k: v for k, v in answer(sitting, 0, {tf[0]: True}).items() if k not in "pn"}
    send(client, sitting, [without])
    assert stored(db, sitting, 0).response == {tf[0]: True}


def test_any_order_of_arrival_ends_with_the_last_answer(client, db, sitting):
    _, tf = entry(sitting, 0)
    rng = random.Random(2)
    for round_ in range(10):
        states = [{s: rng.choice([True, False, None]) for s in tf} for _ in range(5)]
        order = list(range(5))
        rng.shuffle(order)
        for n in order:
            send(client, sitting, [answer(sitting, 0, states[n], n=n + 1, p=f"round{round_}")])
        assert stored(db, sitting, 0).response == states[-1]


def test_what_does_not_belong_is_refused_or_left_out(client, db, exam, sitting):
    eq, tf = entry(sitting, 0)
    other = entry(sitting, 4)[1]
    reply = send(client, sitting, [
        "junk", {}, {"exam_question_id": "1"}, {"exam_question_id": 99999, "response": {}, "p": "x", "n": 1},
        {"exam_question_id": entry(sitting, 1)[0], "response": "text"},
        answer(sitting, 0, {tf[0]: True, other[0]: True, tf[1]: "yes", "is_true": True}, seconds_spent=10**9),
        answer(sitting, 2, {"value": {"a": 1}}),
    ]).json()
    assert reply["saved"] == [eq, entry(sitting, 2)[0]]
    assert set(reply["refused"]) == {99999, entry(sitting, 1)[0]}
    row = stored(db, sitting, 0)
    assert row.response == {tf[0]: True}
    assert 600 <= row.seconds_spent <= 605  # not longer than the attempt has lasted
    assert stored(db, sitting, 2).response in ({}, {"value": None})


@pytest.mark.parametrize("body", [{}, {"answers": None, "events": None}, {"answers": {}, "events": "x"}])
def test_an_empty_request_brings_the_clock(client, sitting, body):
    reply = client.post(f"/survival/attempt/{sitting.id}/sync", json=body)
    assert reply.status_code == 200 and reply.json()["seconds_remaining"] > 0


# --- Who and when ----------------------------------------------------------- #
def test_only_the_student_can_save(client, db, sitting):
    eq, tf = entry(sitting, 0)
    body = [answer(sitting, 0, {tf[0]: True})]
    owner = sitting.user
    for user in (make_user(db, "other"), make_user(db, "boss", role=Role.ADMIN)):
        sign_in(client, user)
        assert send(client, sitting, body).status_code == 403
    client.cookies.clear()
    assert send(client, sitting, body).status_code == 401
    sign_in(client, owner)
    owner.is_banned = True
    db.commit()
    assert send(client, sitting, body).status_code == 401
    owner.is_banned = False
    owner.password_hash = "changed" * 5  # signs out every browser
    db.commit()
    assert send(client, sitting, body).status_code == 401
    assert client.post("/survival/attempt/99999/sync", json={}).status_code == 404
    assert stored(db, sitting, 0).response == {}


def test_after_the_time_nothing_is_saved_and_the_page_is_sent_on(client, db, sitting):
    _, tf = entry(sitting, 0)
    send(client, sitting, [answer(sitting, 0, {tf[0]: True})])
    sitting.expires_at = utcnow() - timedelta(seconds=1)
    db.commit()
    reply = send(client, sitting, [answer(sitting, 0, {tf[0]: False}, n=2)], [ev(3, "tab_hidden")])
    assert reply.status_code == 409 and reply.json()["redirect"].endswith("/result")
    assert stored(db, sitting, 0).response == {tf[0]: True}
    assert db.get(Attempt, sitting.id).status is AttemptStatus.EXPIRED
    assert db.query(AttemptEvent).filter_by(kind=EventKind.TAB_HIDDEN).count() == 1


def test_it_is_stored_before_it_is_confirmed(client, db, sitting, monkeypatch):
    """If the database fails at the very end, the page must not be told that all is well."""
    _, tf = entry(sitting, 0)
    real = db.commit
    monkeypatch.setattr(db, "commit", lambda: (_ for _ in ()).throw(RuntimeError("the database is gone")))
    with pytest.raises(RuntimeError):
        send(client, sitting, [answer(sitting, 0, {tf[0]: True})])
    monkeypatch.setattr(db, "commit", real)
    assert stored(db, sitting, 0).response == {}


def test_a_question_added_a_moment_ago_can_be_answered(client, db, exam, sitting):
    paper.outline(db, exam)  # kept without the new question
    from app.models.exam import ExamQuestion

    question = make_question(db)
    new = ExamQuestion(exam_id=exam.id, question_id=question.id, order=9, points=1)
    db.add(new)
    db.flush()
    db.add(AttemptAnswer(attempt_id=sitting.id, exam_question_id=new.id, question_id=question.id, response={}))
    db.commit()
    sid = str(question.statements[0].id)
    reply = send(client, sitting, [{"exam_question_id": new.id, "response": {sid: True}, "p": "a", "n": 1}])
    assert reply.json()["saved"] == [new.id]
    db.expire_all()
    assert db.query(AttemptAnswer).filter_by(exam_question_id=new.id).one().response == {sid: True}


# --- Events ----------------------------------------------------------------- #
def test_events_have_the_same_consequences_as_before(client, db, exam, sitting):
    eq, tf = entry(sitting, 0)
    batch = [ev(0, "page_open", 0, d={"screen": "390x844", "tz": -360}),
             ev(1, "statement_answered", 5000, q=eq, s=int(tf[0]), d={"value": True, "secret": "x"}),
             ev(2, "submit"), ev(3, "paste", d={"length": 9})]
    for i in range(6):
        batch += [ev(10 + 2 * i, "tab_hidden", 60_000 * i + 10_000), ev(11 + 2 * i, "tab_visible", 60_000 * i + 30_000)]
    assert send(client, sitting, events=batch).json()["stored"] == 15
    db.expire_all()
    attempt = db.get(Attempt, sitting.id)
    assert (attempt.screen, attempt.timezone_offset, attempt.focus_losses) == ("390x844", -360, 6)
    assert {f.rule for f in db.query(CheatFlag)} == {"excessive_focus_loss", "paste_detected"}
    assert attempt.risk_score > 0
    row = db.query(AttemptEvent).filter_by(kind=EventKind.STATEMENT_ANSWERED).one()
    assert (row.client_ms, row.exam_question_id, row.statement_id, row.payload) == (5000, eq, int(tf[0]), {"value": True})


def test_practice_keeps_no_detailed_trail(client, db, exam, sitting):
    exam.mode = ExamMode.PRACTICE
    db.commit()
    assert send(client, sitting, events=[ev(0, "question_shown"), ev(1, "activity"), ev(2, "copy")]).json()["stored"] == 1


def test_a_new_network_is_noticed(client, db, sitting):
    sitting.ip_address, sitting.seen_ips = "212.42.100.1", ["212.42.100.1", "212.42.100.2"]
    db.commit()
    send(client, sitting)
    db.expire_all()
    assert len(db.get(Attempt, sitting.id).seen_ips) == 3
    assert db.query(CheatFlag).one().rule == "ip_hopping"


def test_the_number_of_events_is_limited(client, db, sitting, monkeypatch):
    monkeypatch.setattr(saving.random, "random", lambda: 0.0)
    monkeypatch.setattr(saving.telemetry, "MAX_PER_ATTEMPT", 3)
    for n in range(10):
        send(client, sitting, events=[ev(n, "copy")])
    assert db.query(AttemptEvent).filter_by(kind=EventKind.COPY).count() <= 3


# --- Work ------------------------------------------------------------------- #
def test_saving_takes_few_queries_however_much_is_answered(client, db, exam, sitting):
    paper.outline(db, exam)
    _, tf = entry(sitting, 0)
    for i in (0, 4):
        send(client, sitting, [answer(sitting, i, {s: True for s in entry(sitting, i)[1]})])
    count = [0]
    db.expunge_all()
    event.listen(db.get_bind(), "before_cursor_execute", lambda *_: count.__setitem__(0, count[0] + 1))
    attempt_id = sitting.id
    reply = client.post(f"/survival/attempt/{attempt_id}/sync", json={
        "answers": [{"exam_question_id": sitting.question_order[0]["eq"], "response": {tf[0]: False}, "p": "z", "n": 2}],
        "events": [ev(50, "statement_answered"), ev(51, "activity")]})
    assert reply.status_code == 200
    assert count[0] <= 5


# --- What a page could not send (issue 69) ---------------------------------- #
def test_time_without_an_answer_leaves_the_answer_alone(client, db, sitting):
    """An old tab that is only left again must not repeat its old answer, or claim the last word."""
    eq, tf = entry(sitting, 0)
    send(client, sitting, [answer(sitting, 0, {tf[0]: True}, n=3, p="new", seconds_spent=10, flagged=True)])
    late = {"exam_question_id": eq, "seconds_spent": 25, "p": "old", "n": 99}
    assert send(client, sitting, [late]).json()["saved"] == [eq]
    row = stored(db, sitting, 0)
    assert row.response == {tf[0]: True} and row.flagged_for_review
    assert (row.seconds_spent, row.save_page, row.save_seq, row.revision_count) == (25, "new", 3, 1)
    assert send(client, sitting, [{"exam_question_id": 99999, "seconds_spent": 1}]).json()["refused"] == [99999]


def test_the_page_learns_which_change_of_an_answer_it_shows(client, db, sitting):
    eq, tf = entry(sitting, 0)
    send(client, sitting, [answer(sitting, 0, {tf[0]: True}, n=3, p="laptop")])
    page = client.get(f"/survival/attempt/{sitting.id}").text
    data = json.loads(re.search(r'id="exam-data">(.*?)</script>', page, re.S).group(1))
    entries = {e["eq"]: e for e in data["order"]}
    assert (entries[eq]["page"], entries[eq]["seq"]) == ("laptop", 3)
    assert entries[entry(sitting, 1)[0]]["page"] is None
    assert f'data-user-id="{sitting.user_id}"' in page


def submit(client, attempt, answers=(), events=()):
    return client.post(
        f"/survival/attempt/{attempt.id}/submit", headers={"Accept": "application/json"},
        data={"payload": json.dumps({"answers": list(answers), "events": list(events)})})


def test_submitting_twice_is_harmless(client, db, sitting):
    _, tf = entry(sitting, 0)
    body = [answer(sitting, 0, {tf[0]: True}, n=4)], [ev(0, "copy")]
    for _ in range(3):
        reply = submit(client, sitting, *body)
        assert reply.status_code == 200
        assert reply.json() == {"redirect": f"/survival/attempt/{sitting.id}/result"}
    assert submit(client, sitting, [answer(sitting, 0, {tf[0]: False}, n=5)]).status_code == 200
    row = stored(db, sitting, 0)
    assert row.response == {tf[0]: True} and row.revision_count == 1
    assert db.get(Attempt, sitting.id).status is AttemptStatus.SUBMITTED
    assert db.query(AttemptEvent).filter_by(kind=EventKind.SUBMIT).count() == 1
    assert db.query(AttemptEvent).filter_by(kind=EventKind.COPY).count() == 1


def test_a_submission_does_not_undo_a_newer_answer(client, db, sitting):
    """It can wait on the way while the student goes back to the questions."""
    _, tf = entry(sitting, 0)
    send(client, sitting, [answer(sitting, 0, {tf[0]: True}, n=7)])
    submit(client, sitting, [answer(sitting, 0, {tf[0]: False}, n=6)])
    assert stored(db, sitting, 0).response == {tf[0]: True}


def test_a_submission_after_the_time_brings_no_answers(client, db, sitting):
    _, tf = entry(sitting, 0)
    sitting.expires_at = utcnow() - timedelta(seconds=1)
    db.commit()
    assert submit(client, sitting, [answer(sitting, 0, {tf[0]: True})]).status_code == 200
    assert stored(db, sitting, 0).response == {}
    assert db.get(Attempt, sitting.id).status is AttemptStatus.EXPIRED


def test_a_submission_carries_a_whole_paper(client, db):
    questions = [make_question(db) for _ in range(saving.MAX_ANSWERS + 5)]
    long = make_exam(db, questions, slug="long")
    user = make_user(db, "patient")
    sign_in(client, user)
    attempt = exam_engine.start_attempt(db, user, long, ip="testclient", fingerprint=None)
    db.commit()
    submit(client, attempt, [
        answer(attempt, i, {entry(attempt, i)[1][0]: True}, n=i + 1) for i in range(len(questions))])
    db.expire_all()
    assert all(a.response for a in db.query(AttemptAnswer).filter_by(attempt_id=attempt.id))


def test_practice_is_marked_with_what_the_submission_brought(client, db, exam, sitting):
    exam.mode = ExamMode.PRACTICE
    db.commit()
    attempt_id = sitting.id
    question = next(q for q in exam.questions if q.id == entry(sitting, 0)[0]).question
    body = [answer(sitting, 0, {str(s.id): s.is_true for s in question.statements})]
    db.expunge_all()  # as in a real request
    submit(client, sitting, body)
    db.expire_all()
    assert db.get(Attempt, attempt_id).raw_score == 1.0


def test_only_the_student_can_submit(client, db, sitting):
    owner = sitting.user
    sign_in(client, make_user(db, "other"))
    assert submit(client, sitting).status_code == 403
    client.cookies.clear()
    assert submit(client, sitting).status_code == 401
    assert client.post(f"/survival/attempt/{sitting.id}/submit").status_code == 403
    assert db.get(Attempt, sitting.id).status is AttemptStatus.IN_PROGRESS
    sign_in(client, owner)
    assert submit(client, sitting).status_code == 200


def test_the_rule_for_late_answers_is_shown_before_the_start(client, db, exam):
    sign_in(client, make_user(db, "reader"))
    rule = json.loads(Path("app/locales/en.json").read_text())["survival.connection_rule"]
    client.cookies.set("nbo_lang", "en")
    page = html.unescape(client.get(f"/survival/{exam.slug}").text)
    assert rule in page and "before the time is over" in rule


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_which_kept_answers_are_put_back():
    run = subprocess.run(["node", "tests/exam_store.test.js"], capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stdout + run.stderr
