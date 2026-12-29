"""The control panel for the day of an exam."""
from __future__ import annotations

import json
from datetime import timedelta

import pytest

from app.db import utcnow
from app.models.analytics import DailyActivity, TopicMastery
from app.models.attempt import Attempt, AttemptAnswer
from app.models.control import AttemptPresence, ExamAlert, ExamExtraTime, SiteMinute
from app.models.enums import AttemptStatus, ExamMode, ExamStatus, Role
from app.models.security import AuditLog
from app.models.user import School
from app.services import control, exam_engine, presence
from tests.conftest import make_exam, make_question, make_topic, make_user, sign_in


@pytest.fixture(autouse=True)
def fresh():
    control.forget()
    presence._seen.clear()
    presence._counts.clear()


@pytest.fixture()
def exam(db):
    topic = make_topic(db)
    exam = make_exam(db, [make_question(db, topic=topic) for _ in range(3)], slug="round-1", duration_minutes=60)
    exam.closes_at = utcnow() + timedelta(minutes=90)
    exam.show_feedback_immediately = False
    db.commit()
    return exam


@pytest.fixture()
def admin(db):
    return make_user(db, "boss", role=Role.ADMIN)


@pytest.fixture()
def school(db):
    school = School(name="School 1")
    db.add(school)
    db.commit()
    return school


def begin(db, exam, name, school=None) -> Attempt:
    user = make_user(db, name)
    user.school_id = school.id if school else None
    db.commit()
    attempt = exam_engine.start_attempt(db, user, exam, ip="testclient", fingerprint=None)
    db.commit()
    return attempt


def left(db, attempt) -> int:
    db.expire_all()
    return round(db.get(Attempt, attempt.id).seconds_remaining(utcnow()) / 60)


# --- More time -------------------------------------------------------------- #
def test_a_school_gets_ten_minutes_and_its_students_see_it(client, db, exam, admin, school):
    inside, outside = begin(db, exam, "in", school), begin(db, exam, "out")
    sign_in(client, admin)
    reply = client.post(f"/admin/exams/{exam.id}/time", data={
        "minutes": 10, "who": "school", "school_id": school.id, "reason": "power cut"}, follow_redirects=False)
    assert "done=time&n=1" in reply.headers["location"]
    assert (left(db, inside), left(db, outside)) == (70, 60)
    sign_in(client, inside.user)
    body = client.post(f"/survival/attempt/{inside.id}/sync", json={}).json()
    assert body["extra"] == 10 and 69 * 60 < body["seconds_remaining"] <= 70 * 60
    late = begin(db, exam, "late", school)  # starts afterwards
    assert left(db, late) == 70 and late.extra_minutes == 10
    assert db.query(AuditLog).filter_by(action="exam_time_given").one().payload["reason"] == "power cut"


def test_times_add_up_and_can_be_taken_back(db, exam, admin, school):
    one, two = begin(db, exam, "one", school), begin(db, exam, "two")
    control.give_time(db, exam, 5, admin)
    entry, changed = control.give_time(db, exam, 100, admin, school=school)
    assert changed == 1
    control.give_time(db, exam, 7, admin, user=one.user)
    assert (left(db, one), left(db, two)) == (172, 65)
    assert control.apply_extra(db, exam) == 0  # again: nothing happens
    assert control.take_time_back(db, exam, entry) == 1
    assert (left(db, one), left(db, two)) == (72, 65)


def test_time_can_be_given_beforehand_and_goes_beyond_the_closing(db, exam, admin):
    user = make_user(db, "slow")
    control.give_time(db, exam, 30, admin, user=user)
    exam.closes_at = utcnow() + timedelta(minutes=20)
    db.commit()
    attempt = exam_engine.start_attempt(db, user, exam, ip="x", fingerprint=None)
    db.commit()
    assert left(db, attempt) == 50


def test_finished_sittings_and_other_exams_stay_as_they_are(db, exam, admin):
    done = begin(db, exam, "done")
    exam_engine.submit_attempt(db, done)
    other = make_exam(db, [exam.questions[0].question], slug="other")
    elsewhere = begin(db, other, "elsewhere")
    ends = done.expires_at, elsewhere.expires_at
    assert control.give_time(db, exam, 10, admin)[1] == 0
    db.expire_all()
    assert (db.get(Attempt, done.id).expires_at, db.get(Attempt, elsewhere.id).expires_at) == ends


@pytest.mark.parametrize("minutes", [0, -5, 601])
def test_impossible_times_are_refused(client, db, exam, admin, minutes):
    sign_in(client, admin)
    reply = client.post(f"/admin/exams/{exam.id}/time", data={"minutes": minutes, "who": "all"}, follow_redirects=False)
    assert "error=minutes" in reply.headers["location"]
    assert db.query(ExamExtraTime).count() == 0 and db.query(AuditLog).count() == 0


def test_a_school_that_was_not_chosen_does_not_mean_everyone(client, db, exam, admin):
    attempt = begin(db, exam, "one")
    sign_in(client, admin)
    for data in ({"who": "school", "school_id": ""}, {"who": "user", "user_id": "99999"}, {"who": "x"}):
        reply = client.post(f"/admin/exams/{exam.id}/time", data={"minutes": 10, **data}, follow_redirects=False)
        assert "error=who" in reply.headers["location"]
    assert left(db, attempt) == 60


# --- Results wait ----------------------------------------------------------- #
def test_nobody_sees_answers_while_somebody_is_writing(client, db, exam, admin):
    early, slow = begin(db, exam, "early"), begin(db, exam, "slow")
    exam_engine.submit_attempt(db, early)
    control.give_time(db, exam, 60, admin, user=slow.user)
    exam = db.merge(exam)
    just_closed = exam.closes_at + timedelta(minutes=1)
    assert not exam.results_released(just_closed)
    exam.results_visible_at = just_closed
    assert not exam.results_released(just_closed + timedelta(minutes=1))
    assert exam.results_released(exam.closes_at + timedelta(minutes=61))


def test_without_extra_time_results_come_as_before(db, exam):
    begin(db, exam, "one")
    control.set_latest_end(db, exam)
    assert exam.latest_end is None
    assert exam.results_released(exam.closes_at + timedelta(seconds=1))


def test_closing_an_exam_does_not_cut_anybody_off_by_a_slip(client, db, exam, admin):
    attempt = begin(db, exam, "one")
    sign_in(client, admin)
    reply = client.post(f"/admin/exams/{exam.id}/finalise", follow_redirects=False)
    assert "/live?writing=1" in reply.headers["location"]
    page = client.get(f"/admin/exams/{exam.id}/live?writing=1").text
    assert 'name="anyway"' in page
    db.expire_all()
    assert db.get(Attempt, attempt.id).status is AttemptStatus.IN_PROGRESS
    reply = client.post(f"/admin/exams/{exam.id}/finalise", data={"anyway": "1"}, follow_redirects=False)
    assert reply.headers["location"].endswith("/closing")


# --- The clock of the page runs out ----------------------------------------- #
def submit(client, attempt, **payload):
    return client.post(f"/survival/attempt/{attempt.id}/submit", data={"payload": json.dumps(payload)},
                       headers={"accept": "application/json"}, follow_redirects=False)


def test_a_page_that_does_not_know_of_more_time_does_not_end_the_exam(client, db, exam, admin):
    attempt = begin(db, exam, "one")
    control.give_time(db, exam, 10, admin)
    sign_in(client, attempt.user)
    eq = attempt.question_order[0]["eq"]
    sid = str(attempt.question_order[0]["statements"][0])
    answer = {"exam_question_id": eq, "response": {sid: True}, "p": "a", "n": 1}
    reply = submit(client, attempt, answers=[answer], events=[], by_time=True).json()
    assert "redirect" not in reply and reply["extra"] == 10 and reply["seconds_remaining"] > 3000
    db.expire_all()
    assert db.get(Attempt, attempt.id).status is AttemptStatus.IN_PROGRESS
    assert db.query(AttemptAnswer).filter_by(attempt_id=attempt.id, exam_question_id=eq).one().response == {sid: True}
    assert "redirect" in submit(client, attempt, answers=[], events=[]).json()  # the student wants to
    db.expire_all()
    assert db.get(Attempt, attempt.id).status is AttemptStatus.SUBMITTED


def test_at_the_real_end_it_is_submitted(client, db, exam):
    attempt = begin(db, exam, "one")
    attempt.expires_at = utcnow() + timedelta(seconds=2)
    db.commit()
    sign_in(client, attempt.user)
    assert "redirect" in submit(client, attempt, answers=[], events=[], by_time=True).json()


# --- Reopening -------------------------------------------------------------- #
def finish(db, attempt):
    attempt = db.get(Attempt, attempt.id)
    for answer in attempt.answers:
        answer.response = {str(s.id): s.is_true for s in db.get(type(answer), answer.id).attempt.exam.questions[0].question.statements}
    exam_engine.submit_attempt(db, attempt)
    exam_engine.mark_attempt(db, attempt)
    db.commit()


def test_reopening_a_marked_sitting_counts_it_once(client, db, exam, admin):
    attempt = begin(db, exam, "one")
    finish(db, attempt)

    def figures():
        db.expire_all()
        m, d = db.query(TopicMastery).one(), db.query(DailyActivity).one()
        return (m.questions_seen, m.statements_seen, m.statements_correct, round(m.points_earned, 6),
                round(m.accuracy, 6), round(m.recent_accuracy, 6), d.questions_answered, round(d.points_earned, 6))

    before = figures()
    sign_in(client, admin)
    reply = client.post(f"/admin/attempts/{attempt.id}/reopen", data={"minutes": 15}, follow_redirects=False)
    assert "done=reopened" in reply.headers["location"]
    assert left(db, attempt) == 15
    again = db.get(Attempt, attempt.id)
    assert (again.status, again.submitted_at, again.graded_at, again.raw_score) == (AttemptStatus.IN_PROGRESS, None, None, 0)
    assert any(a.response for a in again.answers)  # nothing that was written is gone
    assert db.query(TopicMastery).one().questions_seen == 0
    assert db.query(AuditLog).filter_by(action="attempt_reopened").one().payload["minutes"] == 15
    sign_in(client, again.user)
    assert client.get(f"/survival/attempt/{attempt.id}").status_code == 200
    exam_engine.submit_attempt(db, again)
    exam_engine.mark_attempt(db, again)
    db.commit()
    assert figures() == before


@pytest.mark.parametrize("change, error", [
    (lambda exam, a: setattr(exam, "results_visible_at", utcnow() - timedelta(minutes=1)), "released"),
    (lambda exam, a: setattr(exam, "status", ExamStatus.CLOSED), "over"),
    (lambda exam, a: setattr(a, "status", AttemptStatus.VOIDED), "not_finished"),
    (lambda exam, a: setattr(a, "status", AttemptStatus.IN_PROGRESS), "not_finished"),
])
def test_when_a_sitting_cannot_be_reopened(client, db, exam, admin, change, error):
    attempt = begin(db, exam, "one")
    finish(db, attempt)
    change(exam, attempt)
    db.commit()
    status = attempt.status
    sign_in(client, admin)
    reply = client.post(f"/admin/attempts/{attempt.id}/reopen", data={"minutes": 5}, follow_redirects=False)
    assert f"error={error}" in reply.headers["location"]
    db.expire_all()
    assert db.get(Attempt, attempt.id).status is status


# --- Announcements ---------------------------------------------------------- #
def test_an_announcement_reaches_the_page_and_can_be_withdrawn(client, db, exam, admin):
    attempt = begin(db, exam, "one")
    url = f"/survival/attempt/{attempt.id}/sync"
    sign_in(client, attempt.user)
    assert client.post(url, json={}).json()["notices"] == []
    sign_in(client, admin)
    client.post(f"/admin/exams/{exam.id}/notices", data={"text__ru": "Вопрос 3: <b>см</b>", "text__ky": " "})
    sign_in(client, attempt.user)
    [notice] = client.post(url, json={}).json()["notices"]
    assert notice["texts"] == {"ru": "Вопрос 3: <b>см</b>"}
    assert "Вопрос 3: <b>" not in client.get(f"/survival/attempt/{attempt.id}").text  # escaped in the page
    sign_in(client, admin)
    client.post(f"/admin/exams/{exam.id}/notices/{notice['id']}/withdraw")
    sign_in(client, attempt.user)
    assert client.post(url, json={}).json()["notices"] == []


def test_an_empty_announcement_is_refused(client, db, exam, admin):
    sign_in(client, admin)
    reply = client.post(f"/admin/exams/{exam.id}/notices", data={"text__ru": "  "}, follow_redirects=False)
    assert "error=empty" in reply.headers["location"]


# --- Live numbers ----------------------------------------------------------- #
def test_who_is_writing_and_who_is_silent(client, db, exam, admin, school):
    long_ago = utcnow() - timedelta(minutes=10)
    quiet, active, done, over = (begin(db, exam, n, school) for n in ("quiet", "active", "done", "over"))
    for a in (quiet, active, done, over):
        a.started_at = long_ago
    over.expires_at = utcnow() - timedelta(minutes=1)
    exam_engine.submit_attempt(db, done)
    db.commit()
    sign_in(client, active.user)
    client.post(f"/survival/attempt/{active.id}/sync", json={})
    presence.flush(db)
    presence.seen(active.id, exam.id)
    presence.flush(db)  # a second time: the same row
    assert db.query(AttemptPresence).count() == 1
    sign_in(client, admin)
    n = client.get(f"/admin/exams/{exam.id}/live.json").json()
    assert [n[k] for k in ("started", "writing", "active", "silent", "overdue", "submitted")] == [4, 2, 1, 1, 1, 1]
    assert n["schools"] == [{"id": school.id, "name": "School 1", "writing": 2, "silent": 1}]
    page = client.get(f"/admin/exams/{exam.id}/live?q=qui").text
    assert "Quiet" in page and 'name="user_id"' in page


def test_requests_are_counted(db):
    presence._counts.clear()
    for status, seconds in ((200, 0.1), (200, 1.5), (503, 0.1), (500, 0.1), (0, 0.1)):
        presence.count("/survival/attempt/1/sync", status, seconds)
    presence.count("/survival", 200, 0.1)
    presence.flush(db)
    presence.count("/survival/attempt/1/sync", 200, 0.1)
    presence.flush(db)
    site = control.site(db, utcnow())
    assert {k: site[k] for k in ("saves", "errors", "refused", "slow")} == {"saves": 6, "errors": 2, "refused": 1, "slow": 1}
    assert db.query(SiteMinute).filter_by(kind="page").one().requests == 1


GOOD = {"saves": 1000, "errors": 0, "refused": 0, "slow": 10}


@pytest.mark.parametrize("site, schools, kinds", [
    (GOOD, [(1, 100, 5)], []),
    ({**GOOD, "refused": 15, "errors": 10}, [], ["errors"]),
    ({**GOOD, "slow": 150}, [], ["slow"]),
    ({**GOOD, "saves": 20, "slow": 20}, [], []),  # too few to say anything
    (GOOD, [(1, 100, 30)], ["silent"]),
    (GOOD, [(1, 200, 0), (2, 10, 8)], ["school:2"]),
    (GOOD, [(1, 200, 0), (None, 10, 8), (3, 4, 4)], []),
])
def test_what_is_trouble(site, schools, kinds):
    rows = [{"id": i, "name": f"S{i}", "writing": w, "silent": s} for i, w, s in schools]
    assert [k for k, _ in presence.trouble(site, rows)] == kinds


def test_an_alert_is_raised_once_and_sent(db, exam, school, monkeypatch):
    for i in range(6):
        begin(db, exam, f"s{i}", school).started_at = utcnow() - timedelta(minutes=10)
    db.commit()
    db.add(AttemptPresence(attempt_id=1, exam_id=exam.id, seen_at=utcnow() - timedelta(minutes=5)))
    db.commit()
    sent = []
    monkeypatch.setattr(presence, "phones", lambda: ["1"])
    monkeypatch.setattr(presence, "send", lambda text: sent.append(text))
    monkeypatch.setattr(presence, "PERIOD", 10**9)
    assert [a.kind for a in presence.look(db)] == [f"school:{school.id}"]
    assert presence.look(db) == []
    assert db.query(ExamAlert).one().sent_at is not None
    assert len(sent) == 1 and "School 1" in sent[0] and "6" in sent[0] and "S0" not in sent[0]


def test_the_token_of_the_bot_is_not_told(monkeypatch):
    import urllib.request

    monkeypatch.setattr(presence.settings, "alert_telegram_token", "SECRET")
    monkeypatch.setattr(presence.settings, "alert_telegram_chats", "1, 2")
    asked = []

    def refuse(request, timeout):
        asked.append(json.loads(request.data)["chat_id"])
        raise OSError(f"cannot reach {request.full_url}")

    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    assert "SECRET" not in presence.send("x") and asked == ["1", "2"]


# --- Who may ---------------------------------------------------------------- #
def test_only_admins(client, db, exam, school):
    attempt = begin(db, exam, "one", school)
    for role in (Role.PARTICIPANT, Role.AUTHOR, Role.REVIEWER):
        sign_in(client, make_user(db, f"u{role}", role=role))
        for method, path in (("get", f"exams/{exam.id}/live"), ("get", f"exams/{exam.id}/live.json"),
                             ("post", f"exams/{exam.id}/time"), ("post", f"attempts/{attempt.id}/reopen"),
                             ("post", f"exams/{exam.id}/notices"), ("post", f"exams/{exam.id}/alerts/test")):
            assert getattr(client, method)(f"/admin/{path}").status_code == 403


@pytest.mark.parametrize("locale", ["ru", "ky", "en"])
def test_the_panel_opens_in_every_language(client, db, exam, admin, locale):
    begin(db, exam, "one")
    control.give_time(db, exam, 5, admin)
    sign_in(client, admin)
    client.cookies.set("nbo_lang", locale)
    page = client.get(f"/admin/exams/{exam.id}/live?q=one&done=time&n=3")
    assert page.status_code == 200 and "live." not in page.text.replace("/live.", "").replace("live.js", "")
    exam.mode = ExamMode.PRACTICE
    db.commit()
    assert client.get(f"/admin/exams/{exam.id}/live").status_code == 404
