"""How an exam is taken: time on questions, departures and the event stream."""
from __future__ import annotations

import json
from datetime import timedelta

import pytest

from app.db import utcnow
from app.models.attempt import AttemptEvent
from app.models.enums import AttemptStatus, EventKind, ExamMode, QuestionType, Role
from app.models.security import CheatFlag
from app.services import exam_engine, telemetry
from app.services.anticheat import departures, seconds_away
from tests.conftest import make_exam, make_question, make_topic, make_user, sign_in

IP = "91.213.10.5"


@pytest.fixture()
def sitting(db):
    topic = make_topic(db)
    exam = make_exam(db, [make_question(db, topic=topic) for _ in range(2)])
    user = make_user(db)
    attempt = exam_engine.start_attempt(db, user, exam, ip=IP, fingerprint="fp")
    attempt.started_at = utcnow() - timedelta(minutes=30)
    db.commit()
    db.refresh(attempt)
    return attempt


def event(n, kind, ms=0, p="page1", **more):
    return {"p": p, "n": n, "k": kind, "ms": ms, **more}


def rows(db, attempt, kind=None):
    query = db.query(AttemptEvent).filter(AttemptEvent.attempt_id == attempt.id)
    if kind:
        query = query.filter(AttemptEvent.kind == kind)
    return query.order_by(AttemptEvent.id).all()


def first(attempt):
    answer = attempt.answers[0]
    return answer, [str(s.id) for s in answer.exam_question.question.statements]


# --- Answers ---------------------------------------------------------------- #
def test_only_a_changed_answer_counts_as_a_change(db, sitting):
    answer, ids = first(sitting)
    eq = answer.exam_question_id
    blank = {i: None for i in ids}
    exam_engine.save_answer(db, sitting, eq, blank, seconds_spent=5, ip=IP)
    assert (answer.revision_count, answer.answered_at) == (0, None)
    exam_engine.save_answer(db, sitting, eq, {**blank, ids[1]: True}, seconds_spent=40, ip=IP)
    exam_engine.save_answer(db, sitting, eq, {**blank, ids[1]: True}, seconds_spent=90, ip=IP)
    exam_engine.save_answer(db, sitting, eq, {**blank, ids[1]: False}, seconds_spent=95, ip=IP)
    db.flush()

    changes = [e.payload["changes"] for e in rows(db, sitting, EventKind.ANSWER_CHANGE)]
    assert changes == [{ids[1]: [None, True]}, {ids[1]: [True, False]}]
    assert answer.revision_count == 2
    assert answer.seconds_spent == 95


def test_time_on_a_question_cannot_exceed_the_attempt(db, sitting):
    answer, _ = first(sitting)
    exam_engine.save_answer(db, sitting, answer.exam_question_id, {}, seconds_spent=10**7)
    assert 1800 <= answer.seconds_spent <= 1810


def test_a_visited_choice_question_is_not_an_answered_one(db):
    question = make_question(db)
    question.question_type = QuestionType.MCQ_SINGLE
    db.commit()
    attempt = exam_engine.start_attempt(
        db, make_user(db), make_exam(db, [question]), ip=IP, fingerprint="fp"
    )
    db.refresh(attempt)
    answer, ids = first(attempt)
    exam_engine.save_answer(db, attempt, answer.exam_question_id, {i: False for i in ids})
    assert not answer.is_answered and answer.revision_count == 0
    exam_engine.save_answer(
        db, attempt, answer.exam_question_id, {i: i == ids[2] for i in ids}
    )
    assert answer.is_answered and answer.revision_count == 1
    # Unticking it again leaves no answer.
    exam_engine.save_answer(db, attempt, answer.exam_question_id, {i: False for i in ids})
    assert answer.response == {} and not answer.is_answered


# --- Departures ------------------------------------------------------------- #
def test_one_tab_switch_is_one_departure(db, sitting):
    telemetry.record_batch(db, sitting, [
        event(0, "page_open", 0),
        event(1, "window_blur", 10_000), event(2, "tab_hidden", 10_005),
        event(3, "tab_visible", 40_000), event(4, "window_focus", 40_010),
        event(5, "window_blur", 60_000), event(6, "window_focus", 65_000),
    ], IP)
    gaps = departures(db, sitting)
    assert gaps == [(10_000, 40_000), (60_000, 65_000)]
    assert sitting.focus_losses == 2
    assert seconds_away(gaps) == 35


def test_a_reload_is_not_a_departure_but_closing_the_page_is(db, sitting):
    telemetry.record_batch(db, sitting, [
        event(0, "page_close", 10_000), event(0, "page_open", 11_500, p="page2"),
        event(1, "page_close", 20_000, p="page2"), event(0, "page_open", 320_000, p="page3"),
    ], IP)
    assert departures(db, sitting) == [(20_000, 320_000)]


def test_events_that_arrive_late_are_put_in_their_place(db, sitting):
    telemetry.record_batch(db, sitting, [event(1, "tab_visible", 50_000)], IP)
    telemetry.record_batch(db, sitting, [event(0, "tab_hidden", 20_000)], IP)
    assert departures(db, sitting) == [(20_000, 50_000)]


def test_leaving_too_often_raises_one_flag_with_the_time_away(db, sitting):
    batch = []
    for i in range(6):
        batch += [event(2 * i, "tab_hidden", i * 60_000), event(2 * i + 1, "tab_visible", i * 60_000 + 10_000)]
    telemetry.record_batch(db, sitting, batch[:10], IP)
    assert db.query(CheatFlag).count() == 0
    telemetry.record_batch(db, sitting, batch, IP)
    flag = db.query(CheatFlag).one()
    assert flag.details == {"count": 6, "limit": 5, "seconds_away": 60}


# --- The stream ------------------------------------------------------------- #
def test_a_repeated_batch_is_stored_once(db, sitting):
    answer, ids = first(sitting)
    batch = [
        event(0, "question_shown", 1000, q=answer.exam_question_id, d={"visit": 1}),
        event(1, "statement_answered", 4000, q=answer.exam_question_id, s=int(ids[0]),
              d={"value": True}),
    ]
    assert telemetry.record_batch(db, sitting, batch, IP) == 2
    assert telemetry.record_batch(db, sitting, batch + batch, IP) == 0
    stored = rows(db, sitting, EventKind.STATEMENT_ANSWERED)[0]
    assert (stored.client_ms, stored.exam_question_id, stored.statement_id, stored.payload) == (
        4000, answer.exam_question_id, int(ids[0]), {"value": True}
    )


def test_what_a_browser_may_not_claim_is_left_out(db, sitting):
    before = len(rows(db, sitting))
    other = sitting.answers[1]
    _, ids = first(sitting)
    stored = telemetry.record_batch(db, sitting, [
        "junk", {}, event(0, "submit"), event(1, "answer_change"), event(2, "nonsense"),
        event(-1, "copy"), event(3, "copy", ms="soon"), event(True, "copy"),
        event(4, "paste", 10**9, q=999_999, d={"length": 7, "text": "secret", "reason": {"a": 1}}),
        event(5, "statement_answered", 5, q=other.exam_question_id, s=int(ids[0])),
    ], IP)
    assert stored == 2
    paste, answered = rows(db, sitting)[before:]
    assert paste.payload == {"length": 7} and paste.exam_question_id is None
    assert paste.client_ms <= 30 * 60_000 + 5000
    assert answered.exam_question_id == other.exam_question_id and answered.statement_id is None


def test_the_number_of_events_is_limited(db, sitting, monkeypatch):
    monkeypatch.setattr(telemetry, "MAX_PER_ATTEMPT", 5)
    telemetry.record_batch(db, sitting, [event(i, "copy", i) for i in range(20)], IP)
    assert len(rows(db, sitting)) == 5


def test_practice_does_not_keep_the_detailed_trail(db, sitting):
    sitting.exam.mode = ExamMode.PRACTICE
    assert telemetry.record_batch(
        db, sitting, [event(0, "question_shown"), event(1, "activity"), event(2, "tab_hidden")], IP
    ) == 1


# --- Over HTTP -------------------------------------------------------------- #
def test_the_first_page_tells_the_device(client, db, sitting):
    sign_in(client, sitting.user)
    page = client.get(f"/survival/attempt/{sitting.id}")
    assert page.headers["cache-control"] == "no-store"
    assert 'data-detail="1"' in page.text
    response = client.post(f"/survival/attempt/{sitting.id}/events", json={
        "events": [event(0, "page_open", 5, d={"screen": "390x844", "tz": -360})]
    })
    assert response.json()["stored"] == 1
    assert response.json()["elapsed_ms"] >= 30 * 60_000
    db.refresh(sitting)
    assert (sitting.screen, sitting.timezone_offset) == ("390x844", -360)


def test_submitting_brings_along_what_was_not_sent(client, db, sitting):
    sign_in(client, sitting.user)
    answers = [
        {"exam_question_id": a.exam_question_id, "seconds_spent": 12,
         "response": {str(s.id): s.is_true for s in a.exam_question.question.statements}}
        for a in sitting.answers
    ]
    client.post(f"/survival/attempt/{sitting.id}/submit", data={"payload": json.dumps({
        "answers": answers + ["junk", {"exam_question_id": None, "response": {}}],
        "events": [event(0, "tab_hidden", 1000), event(1, "tab_visible", 2000)],
    })})
    db.refresh(sitting)
    assert sitting.status is AttemptStatus.SUBMITTED
    exam_engine.mark_attempt(db, sitting)
    assert sitting.raw_score == 2.0 and sitting.focus_losses == 1


@pytest.mark.parametrize("payload", ["", "{", "[]", '{"answers": 3, "events": {}}'])
def test_a_broken_payload_does_not_stop_a_submission(client, db, sitting, payload):
    sign_in(client, sitting.user)
    client.post(f"/survival/attempt/{sitting.id}/submit", data={"payload": payload})
    db.refresh(sitting)
    assert sitting.status is AttemptStatus.SUBMITTED


def test_answers_after_the_deadline_do_not_count(client, db, sitting):
    sitting.expires_at = utcnow() - timedelta(seconds=1)
    db.commit()
    sign_in(client, sitting.user)
    answer, ids = first(sitting)
    client.post(f"/survival/attempt/{sitting.id}/submit", data={"payload": json.dumps({
        "answers": [{"exam_question_id": answer.exam_question_id, "response": {ids[0]: True}}],
    })})
    db.refresh(answer)
    assert answer.response == {}


def test_late_events_are_taken_only_shortly_after_the_end(db, sitting):
    exam_engine.submit_attempt(db, sitting, ip=IP)
    assert telemetry.record_batch(db, sitting, [event(0, "tab_hidden", 5)], IP) == 1
    sitting.submitted_at = utcnow() - timedelta(minutes=11)
    assert telemetry.record_batch(db, sitting, [event(1, "tab_visible", 9)], IP) == 0


def test_an_admin_can_look_but_not_add_to_a_sitting(client, db, sitting):
    answer, ids = first(sitting)
    telemetry.record_batch(db, sitting, [
        event(0, "statement_answered", 65_000, q=answer.exam_question_id, s=int(ids[1]), d={"value": False})
    ], IP)
    exam_engine.save_answer(db, sitting, answer.exam_question_id, {ids[2]: True}, ip=IP)
    db.commit()
    sign_in(client, make_user(db, "boss", role=Role.ADMIN))
    base = f"/survival/attempt/{sitting.id}"
    assert client.post(f"{base}/events", json={"events": []}).status_code == 403
    assert client.post(f"{base}/answer", json={}).status_code == 403
    assert client.post(f"{base}/submit").status_code == 403
    page = client.get(f"/admin/attempt/{sitting.id}").text
    assert "1:05" in page and "statement_answered · Q1B" in page
    assert "C: None → True" in page
