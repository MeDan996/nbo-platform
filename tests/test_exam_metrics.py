"""Measures of a sitting, checked against numbers worked out by hand."""
from __future__ import annotations

from datetime import timedelta

import pytest

from app.db import utcnow
from app.models.analytics import AttemptMetrics
from app.models.attempt import AttemptEvent
from app.models.enums import AttemptStatus, ExamMode, QuestionType, Role
from app.services import exam_engine, exam_metrics
from tests.conftest import make_exam, make_question, make_topic, make_user, sign_in

S = 1000


def sat(db, exam, user, script, minutes=10, ago=60):
    """A finished sitting with events given as (second, kind, question no., statement no., value)."""
    attempt = exam_engine.start_attempt(db, user, exam, ip="212.42.100.1", fingerprint="fp")
    db.commit()
    db.refresh(attempt)
    attempt.started_at = utcnow() - timedelta(minutes=ago + minutes)
    page = "one"
    for seq, (second, kind, *rest) in enumerate(script):
        q, s, value = (*rest, None, None, None)[:3]
        entry = attempt.question_order[q - 1] if q else None
        if kind == "page_open" and seq:
            page = "two"
        payload = value if isinstance(value, dict) else {} if value is None else {"value": value}
        db.add(AttemptEvent(
            attempt_id=attempt.id, kind=kind, at=utcnow(), page_id=page, seq=seq,
            client_ms=second * S, payload=payload,
            exam_question_id=entry["eq"] if entry else None,
            statement_id=entry["statements"][s] if entry and s is not None else None,
        ))
    attempt.status = AttemptStatus.SUBMITTED
    attempt.submitted_at = attempt.graded_at = attempt.started_at + timedelta(minutes=minutes)
    db.commit()
    db.refresh(attempt)
    return attempt


@pytest.fixture()
def exam(db):
    topic = make_topic(db)
    # The key of every question is True, False, True, False.
    return make_exam(db, [make_question(db, topic=topic) for _ in range(3)], duration_minutes=60)


HAND = [
    (0, "page_open"),
    (0, "question_shown", 1),
    (20, "statement_answered", 1, 0, True),   # right
    (22, "statement_answered", 1, 1, True),   # wrong
    (24, "statement_answered", 1, 2, True),   # right
    (30, "statement_answered", 1, 3, False),  # right; pauses 2, 2 and 6 s
    (40, "question_left", 1),
    (40, "question_shown", 2),
    (50, "window_blur", 2),
    (50, "tab_hidden", 2),
    (110, "tab_visible", 2),                  # away for 60 s
    (120, "statement_answered", 2, 0, True),  # right, 10 s after coming back
    (130, "statement_answered", 2, 1, False),  # right, 20 s after
    (150, "statement_answered", 2, 2, False),  # wrong, 40 s after: not "just after"
    (160, "question_left", 2),
    (160, "question_shown", 1),               # goes back
    (170, "statement_answered", 1, 1, False),  # wrong to right
    (175, "statement_answered", 1, 0, False),  # right to wrong
    (180, "activity", 1, None, {"pointer": 5, "keys": 2}),
    (180, "question_left", 1),
]


def test_a_sitting_worked_out_by_hand(db, exam):
    summary, (one, two, three) = exam_metrics.compute(db, sat(db, exam, make_user(db), HAND))

    assert one["visits"] == [[0, 40 * S, False], [160 * S, 180 * S, False]]
    assert (one["time"], one["to_answer"], one["returns"]) == (60 * S, 20 * S, 1)
    assert (one["changes"], one["to_right"], one["to_wrong"]) == (2, 1, 1)
    assert one["pauses"] == [2 * S, 2 * S, 6 * S]
    assert one["answers"][1] == [22 * S, "B", False]
    # Open for 120 s, of which 60 s away. The first answer after 80 s, of which 60 s away.
    assert (two["time"], two["to_answer"], two["returns"]) == (60 * S, 20 * S, 0)
    assert two["pauses"] == [10 * S, 20 * S]
    assert (three["visits"], three["time"], three["to_answer"]) == ([], 0, None)

    assert summary["duration"] == 600 * S and summary["allowed"] == 3600 * S
    assert (summary["away_count"], summary["away_total"], summary["away_longest"]) == (1, 60 * S, 60 * S)
    assert (summary["answered"], summary["returns"], summary["changes"]) == (2, 1, 2)
    assert summary["to_answer"] == 20 * S
    assert summary["pause"] == 6 * S  # the middle of 2, 2, 6, 10, 20
    # Pauses 2, 2, 6: mean 10/3, deviation 1.886.
    assert summary["rhythm"] == pytest.approx(0.566, abs=0.001)
    # Nine answers. Two of them just after coming back, both right. Of the other seven,
    # right are: 1A, 1C, 1D and the corrected 1B.
    assert summary["after_return"] == 2
    assert summary["after_return_share"] == pytest.approx(2 / 9, abs=0.001)
    assert summary["after_return_right"] == 1
    assert summary["other_right"] == pytest.approx(4 / 7, abs=0.001)
    # Of 40 slots of 15 s, active are 0 (question 1), 1 (20-24 s), 2 (30, 40 s), 8 (120,
    # 130 s), 10 (150, 160 s) and 11 (170, 175 s and the report sent at 180 s).
    assert summary["active_share"] == pytest.approx(6 / 40, abs=0.001)
    assert summary["work_window"] == 12 / 40
    assert (summary["idle_from"], summary["idle_longest"]) == (180 * S, 420 * S)
    assert summary["activity"][11] == 7


def test_a_reload_is_not_a_return(db, exam):
    summary, (one, *_) = exam_metrics.compute(db, sat(db, exam, make_user(db), [
        (0, "page_open"), (0, "question_shown", 1), (5, "statement_answered", 1, 0, True),
        (10, "question_left", 1), (10, "question_shown", 2), (20, "page_close", 2),
        (22, "page_open"), (22, "question_shown", 1), (23, "question_left", 1),
        (23, "question_shown", 2),
    ]))
    assert one["visits"][1] == [22 * S, 23 * S, True]
    assert one["returns"] == 0 and summary["away_count"] == 0


def test_a_choice_that_moves_is_one_change(db):
    question = make_question(db, truths=(False, True, False))
    question.question_type = QuestionType.MCQ_SINGLE
    db.commit()
    _, (one,) = exam_metrics.compute(db, sat(db, make_exam(db, [question]), make_user(db), [
        (0, "question_shown", 1), (5, "statement_answered", 1, 0, True),
        (9, "statement_answered", 1, 1, True), (12, "statement_answered", 1, 1, True),
    ]))
    assert (one["changes"], one["to_right"], one["to_wrong"], one["pauses"]) == (1, 1, 0, [])


def test_a_sitting_without_a_record_says_so(db, exam):
    summary, questions = exam_metrics.compute(db, sat(db, exam, make_user(db), [(5, "window_blur")]))
    assert summary["recorded"] is False and questions == []


def test_the_worker_measures_finished_sittings_once(db, exam, monkeypatch):
    done = sat(db, exam, make_user(db, "done"), HAND)
    sat(db, exam, make_user(db, "just"), HAND, ago=5)  # late events can still arrive
    exam_engine.start_attempt(db, make_user(db, "live"), exam, ip="", fingerprint=None)
    practice = make_exam(db, [exam.questions[0].question], slug="p", mode=ExamMode.PRACTICE)
    sat(db, practice, make_user(db, "practising"), HAND[:4])

    assert exam_metrics.compute_pending(db) == 1
    row = db.query(AttemptMetrics).one()
    assert (row.attempt_id, row.version) == (done.id, exam_metrics.VERSION)
    assert row.summary["returns"] == 1
    assert exam_metrics.compute_pending(db) == 0

    monkeypatch.setattr(exam_metrics, "VERSION", exam_metrics.VERSION + 1)
    assert exam_metrics.compute_pending(db) == 1  # a new formula: once more
    assert db.query(AttemptMetrics).count() == 1


def test_one_that_fails_does_not_hold_up_the_others(db, exam, monkeypatch):
    bad, good = (sat(db, exam, make_user(db, n), HAND) for n in ("bad", "good"))
    real = exam_metrics.compute
    monkeypatch.setattr(exam_metrics, "compute", lambda db, a, paper=None: (
        real(db, a, paper) if a.id == good.id else 1 / 0))
    assert exam_metrics.compute_pending(db) == 2
    assert exam_metrics.compute_pending(db) == 0
    assert db.query(AttemptMetrics).filter_by(attempt_id=bad.id).one().summary["failed"]


def test_comparison_needs_enough_other_sittings(db, exam):
    attempts = [sat(db, exam, make_user(db, f"s{i}"), HAND) for i in range(6)]
    exam_metrics.compute_pending(db, limit=5)
    assert exam_metrics.usual(db, exam.id, attempts[0].id) == {}
    exam_metrics.compute_pending(db)
    usual = exam_metrics.usual(db, exam.id, attempts[0].id)
    assert usual["count"] == 5 and usual["returns"] == 1


# --- Pages ------------------------------------------------------------------ #
def test_an_admin_finds_any_student_and_a_random_one(client, db, exam):
    first = sat(db, exam, make_user(db, "aida", full_name="Aida"), HAND)
    second = sat(db, exam, make_user(db, "bek", full_name="Bek"), HAND)
    exam_metrics.compute_pending(db)
    sign_in(client, make_user(db, "boss", role=Role.ADMIN))

    url = f"/admin/exams/{exam.id}/sittings"
    everyone = client.get(url).text
    assert "Aida" in everyone and "Bek" in everyone and "(1)" in everyone
    found = client.get(url, params={"q": "aid", "order": "name"}).text
    assert "Aida" in found and "Bek" not in found

    # "Another" never shows the same one again.
    for _ in range(5):
        go = client.get(f"{url}/random", params={"but": first.id}, follow_redirects=False)
        assert go.headers["location"] == f"/admin/attempt/{second.id}/timeline"

    page = client.get(f"/admin/attempt/{first.id}/timeline?lang=en")
    assert page.status_code == 200
    assert "2B" in page.text and "Away from 0:50" in page.text and "Path through the exam" in page.text


def test_the_list_works_whatever_is_known_about_a_sitting(client, db, exam):
    sat(db, exam, make_user(db, "old"), [])  # finished, without a detailed record
    exam_metrics.compute_pending(db)
    sat(db, exam, make_user(db, "new"), HAND, ago=1)  # not measured yet
    exam_engine.start_attempt(db, make_user(db, "live"), exam, ip="", fingerprint=None)
    db.commit()
    sign_in(client, make_user(db, "boss", role=Role.ADMIN))
    page = client.get(f"/admin/exams/{exam.id}/sittings")
    assert page.status_code == 200
    assert all(name in page.text for name in ("Old", "New", "Live"))


def test_the_page_works_without_a_record_and_during_the_exam(client, db, exam):
    old = sat(db, exam, make_user(db, "old"), [])
    live = exam_engine.start_attempt(db, make_user(db, "live"), exam, ip="", fingerprint=None)
    db.commit()
    sign_in(client, make_user(db, "boss", role=Role.ADMIN))
    for attempt in (old, live):
        page = client.get(f"/admin/attempt/{attempt.id}/timeline?lang=en")
        assert page.status_code == 200 and "not recorded in detail" in page.text
    empty = make_exam(db, [], slug="empty")
    assert client.get(f"/admin/exams/{empty.id}/sittings/random").status_code == 200


@pytest.mark.parametrize("role", [Role.PARTICIPANT, Role.AUTHOR, Role.REVIEWER])
def test_only_admins_see_how_someone_worked(client, db, exam, role):
    attempt = sat(db, exam, make_user(db), HAND)
    sign_in(client, make_user(db, "other", role=role))
    for url in (f"/admin/exams/{exam.id}/sittings", f"/admin/exams/{exam.id}/sittings/random",
                f"/admin/attempt/{attempt.id}/timeline"):
        assert client.get(url).status_code == 403
