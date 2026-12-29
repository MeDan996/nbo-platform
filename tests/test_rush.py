"""Everybody starts, and finishes, in the same minutes."""
from __future__ import annotations

import asyncio
import json
from datetime import timedelta

import httpx
import pytest

from app import gate
from app.db import utcnow
from app.models.attempt import Attempt, AttemptAnswer
from app.models.enums import AttemptStatus, ExamMode, ExamStatus
from app.models.security import ExamAccessDenial
from app.services import closing, control, exam_engine
from tests.conftest import make_exam, make_question, make_topic, make_user, sign_in

JSON = {"accept": "application/json"}


@pytest.fixture()
def exam(db):
    topic = make_topic(db)
    exam = make_exam(db, [make_question(db, topic=topic) for _ in range(3)], slug="round-1", duration_minutes=60)
    exam.show_feedback_immediately = False
    opens(db, exam, 10)
    return exam


def opens(db, exam, minutes):
    """The exam opens in so many minutes, and closes after exactly its duration."""
    exam.status = ExamStatus.SCHEDULED
    exam.opens_at = utcnow() + timedelta(minutes=minutes)
    exam.closes_at = exam.opens_at + timedelta(minutes=60)
    db.commit()
    exam_engine._openings.clear()


def begin(db, exam, name="one") -> Attempt:
    attempt = exam_engine.start_attempt(db, make_user(db, name), exam, ip="testclient", fingerprint=None)
    db.commit()
    return attempt


# --- Waiting ---------------------------------------------------------------- #
@pytest.mark.parametrize("locale", ["ru", "ky", "en"])
def test_early_students_wait(client, db, exam, locale):
    sign_in(client, make_user(db))
    client.cookies.set("nbo_lang", locale)
    page = client.get("/survival/round-1").text
    assert 'id="waiting"' in page and "waiting.js" in page and "<form method=\"post\" action=\"/survival/round-1/start\"" not in page
    assert "waiting." not in page.replace("waiting.js", "")
    assert "Stem" not in page


def test_who_may_not_take_part_hears_it_before_the_exam(client, db, exam):
    exam.allowed_grades = [11]
    db.commit()
    sign_in(client, make_user(db, grade=9))
    page = client.get("/survival/round-1").text
    assert 'id="waiting"' not in page and "panel-warn" in page


def test_nobody_waits_for_an_exam_that_is_open_over_or_a_draft(client, db, exam):
    sign_in(client, make_user(db))
    opens(db, exam, -1)
    assert "/survival/round-1/start" in client.get("/survival/round-1").text
    opens(db, exam, -600)
    assert 'id="waiting"' not in client.get("/survival/round-1").text


def test_the_clock_of_the_waiting_page(client, db, exam):
    reply = client.get("/survival/round-1/clock").json()
    assert 590_000 < reply["opens_in_ms"] <= 600_000 and reply["signed_in"] is False
    sign_in(client, make_user(db))
    assert client.get("/survival/round-1/clock").json()["signed_in"] is True
    opens(db, exam, 20)  # postponed
    assert client.get("/survival/round-1/clock").json()["opens_in_ms"] > 1_190_000
    exam.status = ExamStatus.DRAFT
    db.commit()
    exam_engine._openings.clear()
    assert client.get("/survival/round-1/clock").status_code == 404


def test_the_page_starts_the_exam(client, db, exam):
    user = make_user(db)
    assert client.post("/survival/round-1/start", headers=JSON).status_code == 401
    sign_in(client, user)
    early = client.post("/survival/round-1/start", headers=JSON).json()
    assert early["opens_in_ms"] > 0 and "redirect" not in early
    assert db.query(ExamAccessDenial).count() == 0 and db.query(Attempt).count() == 0
    opens(db, exam, 0)
    first = client.post("/survival/round-1/start", headers=JSON).json()
    again = client.post("/survival/round-1/start", headers=JSON).json()  # the answer was lost
    assert first == again == {"redirect": f"/survival/attempt/{db.query(Attempt).one().id}"}


def test_the_page_shows_why_somebody_cannot_start(client, db, exam):
    user = make_user(db)
    sign_in(client, user)
    opens(db, exam, 0)
    exam.allowed_grades = [11]
    db.commit()
    assert client.post("/survival/round-1/start", headers=JSON).json() == {"redirect": "/survival/round-1"}


def test_delays_are_spread_and_stay_the_same(db, exam):
    class Someone:
        def __init__(self, i):
            self.id = i

    delays = [exam_engine.own_delay(exam, Someone(i)) for i in range(20_000)]
    assert delays == [exam_engine.own_delay(exam, Someone(i)) for i in range(20_000)]
    seconds = [sum(s * 1000 <= d < (s + 1) * 1000 for d in delays) for s in range(60)]
    assert min(seconds) > 200 and max(seconds) < 480  # 333 on average
    exam.start_spread = 0
    assert exam_engine.own_delay(exam, Someone(7)) == 0


# --- The same time for everybody -------------------------------------------- #
@pytest.mark.parametrize("ago, minutes", [(0, 60), (1, 60), (2.9, 60), (3.1, 56.9), (20, 40)])
def test_who_starts_in_the_first_minutes_has_the_full_time(db, exam, ago, minutes):
    opens(db, exam, -ago)
    attempt = begin(db, exam)
    assert attempt.seconds_remaining(utcnow()) / 60 == pytest.approx(minutes, abs=0.05)


def test_a_window_shorter_than_the_exam_stays_short(db, exam):
    opens(db, exam, -1)
    exam.closes_at = exam.opens_at + timedelta(minutes=30)
    db.commit()
    assert begin(db, exam).seconds_remaining(utcnow()) / 60 == pytest.approx(30, abs=0.05)


def test_results_wait_for_the_last_of_them(db, exam):
    opens(db, exam, -1)
    last = begin(db, exam).expires_at
    assert last > exam.closes_at
    assert not exam.results_released(last - timedelta(seconds=1))
    exam.results_visible_at = exam.closes_at
    assert not exam.results_released(last - timedelta(seconds=1))
    assert exam.results_released(exam.closes_at + timedelta(minutes=4))
    control.give_time(db, exam, 10, make_user(db, "boss"))
    assert not exam.results_released(exam.closes_at + timedelta(minutes=12))
    assert exam.results_released(exam.closes_at + timedelta(minutes=14))


def test_a_long_window_and_practice_are_as_before(db, exam):
    opens(db, exam, -1)
    exam.closes_at = exam.opens_at + timedelta(days=3)
    assert exam.full_time_end is None
    exam.closes_at, exam.mode = exam.opens_at + timedelta(minutes=60), ExamMode.PRACTICE
    assert exam.full_time_end is None


# --- The end ---------------------------------------------------------------- #
def answer(attempt):
    entry = attempt.question_order[0]
    return entry["eq"], {"exam_question_id": entry["eq"], "response": {str(entry["statements"][0]): True}, "p": "a", "n": 1}


@pytest.mark.parametrize("way", ["sync", "submit"])
@pytest.mark.parametrize("early, counts", [(5, True), (-5, False)])
def test_what_reached_the_site_in_time_counts(client, db, exam, monkeypatch, way, early, counts):
    """It waited in the queue of a busy site until the time was over."""
    opens(db, exam, -1)
    attempt = begin(db, exam)
    attempt.expires_at = utcnow() - timedelta(seconds=3)
    db.commit()
    eq, item = answer(attempt)
    sign_in(client, attempt.user)
    reached = attempt.expires_at - timedelta(seconds=early)
    monkeypatch.setattr(gate, "utcnow", lambda: reached)
    base = f"/survival/attempt/{attempt.id}"
    if way == "sync":
        reply = client.post(f"{base}/sync", json={"answers": [item]})
        assert reply.status_code == (200 if counts else 409)
    else:
        client.post(f"{base}/submit", headers=JSON, data={"payload": json.dumps({"answers": [item], "by_time": True})})
    db.expire_all()
    stored = db.query(AttemptAnswer).filter_by(attempt_id=attempt.id, exam_question_id=eq).one().response
    assert bool(stored) is counts


def test_a_browser_cannot_claim_when_it_came(client, db, exam):
    opens(db, exam, -1)
    attempt = begin(db, exam)
    attempt.expires_at = utcnow() - timedelta(seconds=3)
    db.commit()
    sign_in(client, attempt.user)
    early = (utcnow() - timedelta(minutes=5)).isoformat()
    reply = client.post(f"/survival/attempt/{attempt.id}/sync", json={"answers": [answer(attempt)[1]], "arrived": early},
                        headers={"nbo_arrived": early, "nbo-arrived": early})
    assert reply.status_code == 409


def test_sittings_nobody_handed_in_are_closed(db, exam):
    opens(db, exam, -1)
    gone, writing, just = (begin(db, exam, n) for n in ("gone", "writing", "just"))
    end = gone.expires_at = utcnow() - timedelta(minutes=30)
    just.expires_at = utcnow() - timedelta(seconds=20)  # its page may be sending the last answers
    db.commit()
    assert closing.sweep_next(db) is False
    db.expire_all()
    assert [db.get(Attempt, a.id).status for a in (gone, writing, just)] == [
        AttemptStatus.EXPIRED, AttemptStatus.IN_PROGRESS, AttemptStatus.IN_PROGRESS]
    assert db.get(Attempt, gone.id).submitted_at == end  # not when the site came to it


def test_many_are_closed_in_parts(db, exam, monkeypatch):
    monkeypatch.setattr(closing, "SWEEP_AT_ONCE", 2)
    opens(db, exam, -1)
    for n in range(5):
        begin(db, exam, f"s{n}").expires_at = utcnow() - timedelta(minutes=30)
    db.commit()
    rounds = 1
    while closing.sweep_next(db):
        rounds += 1
    assert rounds == 3 and db.query(Attempt).filter_by(status=AttemptStatus.EXPIRED).count() == 5


# --- Passwords -------------------------------------------------------------- #
def test_only_a_few_passwords_at_once_and_saves_go_on():
    inside, most, order = [0], [0], []

    async def app(scope, receive, send):
        password = scope["path"] == "/auth/login"
        if password:
            inside[0] += 1
            most[0] = max(most[0], inside[0])
        await asyncio.sleep(0.05 if password else 0)
        inside[0] -= password
        order.append(scope["path"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    async def go():
        guard = gate.Gate(app, slots=10)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=guard), base_url="http://x") as client:
            sent = [client.post("/auth/login") for _ in range(30)] + [client.post("/a/sync") for _ in range(5)]
            replies = await asyncio.gather(*sent)
        assert guard.slots._value == 10 and guard.passwords._value == gate.PASSWORDS_AT_ONCE
        return replies

    assert {r.status_code for r in asyncio.run(go())} == {200}
    assert most[0] == gate.PASSWORDS_AT_ONCE
    assert order[:5] == ["/a/sync"] * 5
