"""Submitting closes a sitting; marking follows, and nothing is lost or counted twice."""
from __future__ import annotations

import json
import random

import pytest
from sqlalchemy import event

from app.models.analytics import AttemptTopic
from app.models.attempt import Attempt, AttemptEvent
from app.models.enums import AttemptStatus, EventKind, ExamMode, Role
from app.models.security import CheatFlag
from app.services import anticheat, exam_engine, marking, stats
from tests.conftest import make_exam, make_question, make_topic, make_user, sign_in


@pytest.fixture(autouse=True)
def _nothing_failed():
    marking._failed.clear()


@pytest.fixture()
def exam(db):
    topic = make_topic(db)
    return make_exam(db, [make_question(db, topic=topic) for _ in range(10)])


def sit(db, exam, name, right=lambda n: True, submit=True):
    """A sitting where statement n of the paper is answered rightly or not."""
    attempt = exam_engine.start_attempt(db, make_user(db, name), exam, ip="212.42.100.1", fingerprint=None)
    db.commit()
    db.refresh(attempt)
    n = 0
    for answer in sorted(attempt.answers, key=lambda a: a.exam_question_id):
        response = {}
        for s in answer.exam_question.question.statements:
            response[str(s.id)] = s.is_true if right(n) else not s.is_true
            n += 1
        answer.response = response
    if submit:
        exam_engine.submit_attempt(db, attempt)
    db.commit()
    return attempt


def test_submitting_leaves_the_marking_for_later(db, exam):
    attempt = sit(db, exam, "one")
    assert attempt.status is AttemptStatus.SUBMITTED and attempt.submitted_at
    assert attempt.graded_at is None and attempt.raw_score == 0
    assert stats.participant_summary(db, attempt.user).attempts == 0  # not a score of 0

    assert marking.mark_next(db) is True
    assert attempt.graded_at and attempt.raw_score == 10
    assert stats.participant_summary(db, attempt.user).attempts == 0  # not published yet
    exam.show_feedback_immediately = True
    db.commit()
    assert stats.participant_summary(db, attempt.user).best_percent == 100
    assert marking.mark_next(db) is False


def test_everyone_does_the_same_work_to_submit(db, exam):
    """The point of it all: the number of finished students must not matter."""
    counts = []

    def counted(*_):
        counts[-1] += 1

    waiting = [sit(db, exam, f"s{i}", submit=False) for i in range(12)]
    event.listen(db.get_bind(), "before_cursor_execute", counted)
    for attempt in waiting:
        counts.append(0)
        exam_engine.submit_attempt(db, attempt)
        db.commit()
    assert len(set(counts)) == 1 and counts[0] < 10, counts


def test_a_failure_half_way_loses_nothing_and_counts_nothing_twice(db, exam, monkeypatch):
    first, second = sit(db, exam, "first"), sit(db, exam, "second")
    real = stats.record_topics

    def breaks(session, attempt):
        real(session, attempt)
        if attempt.id == first.id:
            raise RuntimeError("the server was switched off")

    monkeypatch.setattr(stats, "record_topics", breaks)
    assert marking.mark_next(db) is True
    db.expire_all()
    assert first.graded_at is None and first.raw_score == 0
    assert db.query(AttemptTopic).count() == 0

    assert marking.mark_next(db) is True  # the next one is not held up
    assert second.graded_at is not None
    assert marking.mark_next(db) is False

    monkeypatch.setattr(stats, "record_topics", real)
    marking._failed.clear()  # as after a restart
    assert marking.mark_next(db) is True
    db.expire_all()
    assert first.raw_score == 10
    row = db.query(AttemptTopic).filter_by(attempt_id=first.id).one()
    assert row.statements == 40
    assert exam_engine.mark_attempt(db, first) is False
    assert db.query(AttemptTopic).filter_by(attempt_id=first.id).one().statements == 40


def test_submitting_twice_closes_it_once(client, db, exam):
    attempt = sit(db, exam, "one", submit=False)
    sign_in(client, attempt.user)
    for _ in range(2):
        client.post(f"/survival/attempt/{attempt.id}/submit", data={"payload": json.dumps({})})
    assert db.query(AttemptEvent).filter_by(kind=EventKind.SUBMIT).count() == 1


def test_practice_shows_its_result_at_once(db, exam):
    practice = make_exam(db, [q.question for q in exam.questions[:2]], slug="p", mode=ExamMode.PRACTICE)
    attempt = sit(db, practice, "one")
    assert attempt.graded_at and attempt.raw_score == 2 and attempt.rank == 1


def test_a_result_opened_early_is_marked_on_the_spot(client, db, exam):
    exam.show_feedback_immediately = True
    attempt = sit(db, exam, "one")
    sign_in(client, attempt.user)
    page = client.get(f"/survival/attempt/{attempt.id}/result")
    assert page.status_code == 200 and "100" in page.text
    db.expire_all()
    assert attempt.raw_score == 10


def test_an_admin_never_sees_an_unmarked_sitting(client, db, exam):
    one, two = sit(db, exam, "one"), sit(db, exam, "two")
    sign_in(client, make_user(db, "boss", role=Role.ADMIN))
    assert client.get(f"/admin/attempt/{one.id}").status_code == 200
    assert client.get(f"/admin/attempt/{two.id}/timeline").status_code == 200
    db.expire_all()
    assert one.raw_score == two.raw_score == 10


def test_closing_an_exam_marks_and_ranks_everyone(db, exam):
    good, poor = sit(db, exam, "good"), sit(db, exam, "poor", right=lambda n: n % 4 == 0)
    absent = sit(db, exam, "absent", submit=False)
    report = exam_engine.finalise_exam(db, exam)
    assert report.participants == 3 and report.comparison["state"] == "few"
    assert all(a.graded_at for a in (good, poor, absent))
    assert (good.rank, absent.rank, poor.rank) == (1, 1, 3)


def test_an_unmarked_voided_sitting_gets_marks_but_no_topic_figures(db, exam):
    attempt = sit(db, exam, "one")
    exam_engine.void_attempt(db, attempt, "x")
    db.commit()
    assert marking.mark_next(db) is True
    found = stats.topic_insights(db, attempt.user)
    assert attempt.raw_score == 10 and not found.exams and not found.practice
