"""The figures of a student follow from the sittings that count now, and from nothing else."""
from __future__ import annotations

import random
from collections import defaultdict
from datetime import timedelta

import pytest
from sqlalchemy import event

from app.db import utcnow
from app.models.analytics import AttemptTopic, RatingChange
from app.models.attempt import Attempt
from app.models.enums import AttemptStatus, ExamMode, QuestionType, Role
from app.models.content import Question
from app.models.user import User
from app.services import control, exam_engine, marking, stats
from tests.conftest import make_exam, make_question, make_topic, make_user, sign_in

HOUR = timedelta(hours=1)


@pytest.fixture(autouse=True)
def _nothing_failed():
    marking._failed.clear()
    control.forget()


@pytest.fixture()
def topics(db):
    return [make_topic(db, slug=f"topic-{n}", name=f"Topic {n}") for n in range(3)]


@pytest.fixture()
def paper(db, topics):
    return [make_question(db, topic=topics[n % 3]) for n in range(7)]


@pytest.fixture()
def admin(db):
    return make_user(db, "boss", role=Role.ADMIN)


def over(**kwargs):
    """An exam whose results are published."""
    return {"opens_at": utcnow() - 5 * HOUR, "closes_at": utcnow() - HOUR, **kwargs}


def sit(db, user, exam, rng=None, mark=True, days_ago=0, seconds=20):
    """Answers at random, or everything right."""
    attempt = exam_engine.start_attempt(db, user, exam, ip="1.1.1.1", fingerprint=None)
    db.commit()
    db.refresh(attempt)
    for answer in attempt.answers:
        fill(answer, rng)
        answer.seconds_spent = seconds
    exam_engine.submit_attempt(db, attempt)
    attempt.submitted_at = utcnow() - timedelta(days=days_ago)
    if mark:
        exam_engine.mark_attempt(db, attempt)
    db.commit()
    return attempt


def fill(answer, rng):
    if rng and rng.random() < 0.2:
        answer.response = {}
        return
    answer.response = {
        str(s.id): s.is_true if rng is None or rng.random() < 0.6 else not s.is_true
        for s in answer.exam_question.question.statements
    }


def shown(db, user):
    """Everything the pages show about a student."""
    db.expire_all()
    stats._baseline.clear()
    found, summary = stats.topic_insights(db, user, "en"), stats.participant_summary(db, user)
    return {
        "topics": {
            (kind, i.topic_id): (i.questions_seen, i.statements_seen, i.statements_correct,
                                 round(i.recent_accuracy, 9), i.avg_seconds, i.cohort_accuracy)
            for kind in ("exams", "practice") for i in getattr(found, kind)
        },
        "summary": (summary.attempts, summary.questions_answered, summary.exam_accuracy,
                    summary.practice_accuracy, summary.avg_percent, summary.streak_days),
        "days": {d["date"]: d["count"] for d in stats.activity_calendar(db, user) if d["count"]},
        "wrong": [(e["question_id"], e["wrong"], e["seen"]) for e in stats.weakest_statements(db, user)],
    }


def worked_out(db, user):
    """The same, from the answers themselves and in the plainest way."""
    db.expire_all()
    truth = lambda answer: {str(s.id): s.is_true for s in answer.exam_question.question.statements}  # noqa: E731

    def tally(attempts):
        found = defaultdict(lambda: [0, 0, 0, None, 0])
        for a in attempts:
            here = defaultdict(lambda: [0, 0])
            for answer in a.answers:
                key = "practice" if a.exam.mode is ExamMode.PRACTICE else "exams", answer.exam_question.question.topic_id
                right = sum(answer.response.get(k) == v for k, v in truth(answer).items())
                found[key][0] += 1
                found[key][1] += 4
                found[key][2] += right
                found[key][4] += answer.seconds_spent
                here[key][0] += right
                here[key][1] += 4
            for key, (right, seen) in here.items():
                before = found[key][3]
                found[key][3] = right / seen if before is None else 0.35 * right / seen + 0.65 * before
        return found

    def counting(attempts):
        return sorted((a for a in attempts if a.graded_at and a.status is not AttemptStatus.VOIDED
                       and a.status is not AttemptStatus.IN_PROGRESS), key=lambda a: (a.submitted_at, a.id))

    everyone = tally(counting([a for a in db.query(Attempt) if a.exam.results_released()]))
    active = counting(user.attempts)
    mine = [a for a in active if a.exam.results_released()]
    found = tally(mine)
    answered = lambda a: sum(bool(x.response) for x in a.answers)  # noqa: E731
    share = {}
    for kind in ("exams", "practice"):
        rows = [v for (k, _), v in found.items() if k == kind]
        share[kind] = sum(r[2] for r in rows) / sum(r[1] for r in rows) if rows else None
    days = defaultdict(int)
    for a in active:
        days[a.submitted_at.date()] += answered(a)
    streak, day = 0, utcnow().date()
    if day not in days:
        day -= timedelta(days=1)
    while day in days:
        streak, day = streak + 1, day - timedelta(days=1)
    wrong = defaultdict(lambda: [0, 0])
    for a in mine:
        for x in a.answers:
            misses = sum(x.response.get(k) != v for k, v in truth(x).items())
            if misses:
                wrong[x.question_id][0] += misses
                wrong[x.question_id][1] += 4
    return {
        "topics": {key: (q, s, c, round(recent, 9), secs / q, everyone[key][2] / everyone[key][1])
                   for key, (q, s, c, recent, secs) in found.items()},
        "summary": (len(mine), sum(map(answered, mine)), share["exams"], share["practice"],
                    round(sum(a.percent for a in mine) / len(mine), 2) if mine else 0.0, streak),
        "days": {d.isoformat(): n for d, n in days.items() if n},
        "wrong": {q: tuple(v) for q, v in wrong.items()},
    }


def agree(db, user):
    page, plain = shown(db, user), worked_out(db, user)
    plain_wrong = plain.pop("wrong")
    assert {q: (w, s) for q, w, s in page.pop("wrong")} == plain_wrong
    assert page["topics"].keys() == plain["topics"].keys()
    for key, row in plain["topics"].items():
        assert page["topics"][key] == pytest.approx(row), key
    assert page["summary"] == pytest.approx(plain["summary"])
    assert page["days"] == plain["days"]


@pytest.mark.parametrize("seed", range(6))
def test_figures_are_right_after_any_sequence_of_decisions(client, db, paper, admin, seed):
    rng = random.Random(seed)
    one, two = make_user(db, "one"), make_user(db, "two")
    open_exam = {"opens_at": utcnow() - HOUR, "closes_at": utcnow() + 3 * HOUR}
    for n in range(8):
        practice = n % 2 == 0
        exam = make_exam(
            db, rng.sample(paper, 5), slug=f"e{n}",
            mode=ExamMode.PRACTICE if practice else ExamMode.OFFICIAL,
            # Some have published results; the others can be reopened.
            **(open_exam if practice or n % 4 == 1 else {**open_exam, "show_feedback_immediately": True}),
        )
        for user in (one, two):
            sit(db, user, exam, rng, mark=practice or rng.random() < 0.7, days_ago=rng.randint(0, 4))
    agree(db, one)

    sign_in(client, admin)
    done = set()
    for _ in range(40):
        attempt = db.get(Attempt, rng.choice([a.id for a in db.query(Attempt)]))
        action = rng.choice(["void", "restore", "reopen", "hand in", "mark", "publish"])
        if action in ("void", "restore"):
            client.post(f"/admin/attempts/{attempt.id}/{action}", data={"reason": "x"})
        elif action == "reopen":
            client.post(f"/admin/attempts/{attempt.id}/reopen", data={"minutes": 15})
        elif action == "hand in" and attempt.status is AttemptStatus.IN_PROGRESS:
            for answer in attempt.answers:
                fill(answer, rng)
            exam_engine.submit_attempt(db, attempt)
        elif action == "mark":
            marking.mark_next(db)
        elif action == "publish" and attempt.exam.mode is not ExamMode.PRACTICE:
            attempt.exam.show_feedback_immediately = not attempt.exam.show_feedback_immediately
        else:
            continue
        done.add(action)
        db.commit()
        agree(db, one)
        agree(db, two)
    assert len(done) >= 5, done


def test_voiding_and_restoring_leads_there_and_back(client, db, paper, admin):
    user = make_user(db)
    sit(db, user, make_exam(db, paper[:3], slug="a", mode=ExamMode.PRACTICE), random.Random(1), days_ago=1)
    without = shown(db, user)
    attempt = sit(db, user, make_exam(db, paper, slug="b", show_feedback_immediately=True), random.Random(2))
    before = shown(db, user)
    assert before["topics"] != without["topics"] and before["days"] != without["days"]
    assert (without["summary"][-1], before["summary"][-1]) == (1, 2)  # the streak

    sign_in(client, admin)
    client.post(f"/admin/attempts/{attempt.id}/void", data={"reason": "x"})
    assert shown(db, user) == without
    for _ in range(2):
        client.post(f"/admin/attempts/{attempt.id}/restore")
    assert shown(db, user) == before
    db.delete(db.get(Attempt, attempt.id))
    db.commit()
    assert shown(db, user) == without


def test_restoring_only_touches_what_was_voided(client, db, paper, admin):
    running = exam_engine.start_attempt(db, make_user(db), make_exam(db, paper), ip="1.1.1.1", fingerprint=None)
    db.commit()
    sign_in(client, admin)
    client.post(f"/admin/attempts/{running.id}/restore")
    db.refresh(running)
    assert running.status is AttemptStatus.IN_PROGRESS
    client.post(f"/admin/attempts/{running.id}/void", data={"reason": "x"})
    client.post(f"/admin/attempts/{running.id}/restore")
    db.refresh(running)
    assert running.status is AttemptStatus.SUBMITTED and running.submitted_at
    marking.mark_next(db)  # or the page of the sitting has done it
    db.refresh(running)
    assert running.graded_at


# --- Results that are not published ----------------------------------------- #
def test_nothing_about_the_marks_is_shown_before_the_results(client, db, paper, topics):
    user, other = make_user(db), make_user(db, "other")
    exam = make_exam(db, paper, title="Round 1", is_rated=True)
    attempt = sit(db, user, exam, random.Random(3))
    sit(db, other, exam)
    exam_engine.finalise_exam(db, exam)  # closed and rated early; published when the window ends
    db.commit()
    assert attempt.graded_at and db.query(RatingChange).count() == 2 and not exam.results_released()

    found = shown(db, user)
    assert found["topics"] == {} and found["wrong"] == []
    assert found["summary"][:5] == (0, 0, None, None, 0.0)
    assert found["days"]  # that there was an exam today is no secret
    assert stats.participant_summary(db, user).rating_history == []
    assert stats.cohort_topic_accuracy(db) == {}

    sign_in(client, user)
    slug = topics[0].slug
    score = f"{attempt.raw_score:.2f}".rstrip("0").rstrip(".") + " / 7"
    for path in ("/", "/stats", f"/u/{user.username}", f"/stats/topic/{slug}", "/stats/rating"):
        page = client.get(f"{path}?lang=en").text
        assert f"/stats/topic/{topics[1].slug}" not in page and score not in page, path
        assert "bar-fill" not in page and "Statement A" not in page and "/standings" not in page, path
    listed = client.get("/stats?lang=en").text
    assert "Round 1" in listed and "Results are not published yet" in listed

    exam.closes_at, exam.opens_at = utcnow() - HOUR, utcnow() - 5 * HOUR
    db.commit()
    assert exam.results_released()
    assert len(shown(db, user)["topics"]) == 3
    page = client.get("/stats?lang=en").text
    assert score in page and "Results are not published yet" not in page
    assert "/standings" in client.get("/stats/rating").text


def test_extra_time_of_somebody_else_holds_the_figures_back(db, paper):
    user = make_user(db)
    exam = make_exam(db, paper, **over(latest_end=utcnow() + HOUR))
    sit(db, user, exam)
    assert shown(db, user)["topics"] == {}
    exam.latest_end = None
    db.commit()
    assert len(shown(db, user)["topics"]) == 3


# --- What is counted -------------------------------------------------------- #
def test_exams_and_practice_are_told_apart(client, db, paper, topics):
    user = make_user(db)
    good = make_exam(db, paper[:3], slug="good", mode=ExamMode.PRACTICE)
    bad = make_exam(db, paper[:3], slug="bad", mode=ExamMode.MOCK, show_feedback_immediately=True)
    sit(db, user, good)
    attempt = exam_engine.start_attempt(db, user, bad, ip="1.1.1.1", fingerprint=None)
    exam_engine.submit_attempt(db, attempt)
    exam_engine.mark_attempt(db, attempt)
    db.commit()
    summary = stats.participant_summary(db, user)
    assert (summary.exam_accuracy, summary.practice_accuracy) == (0.0, 1.0)
    assert set(stats.cohort_topic_accuracy(db).values()) == {0.0, 1.0}
    found = stats.topic_insights(db, user, "en")
    assert [i.accuracy for i in found.exams] == [0.0] * 3 and [i.accuracy for i in found.practice] == [1.0] * 3
    assert found.main is found.practice  # four statements a topic are not enough to judge by

    sign_in(client, user)
    for lang, exams, practice in (("en", "exams", "practice"), ("ru", "экзамены", "практика"),
                                  ("ky", "экзамендер", "көнүгүү")):
        for path in ("/", "/stats", f"/u/{user.username}", f"/stats/topic/{topics[0].slug}"):
            page = client.get(f"{path}?lang={lang}")
            assert page.status_code == 200
            text = page.text.lower()
            assert exams in text and practice in text and "stats." not in text.replace("/stats", ""), (lang, path)
    assert "100%" in client.get("/practice").text


def test_numbers_count_and_open_answers_wait_for_a_person(db, topics):
    number, essay = (make_question(db, topic=topics[0], truths=()) for _ in range(2))
    number.question_type, number.answer_spec = QuestionType.NUMERIC, {"value": 5, "tolerance": 0.1}
    essay.question_type = QuestionType.OPEN_RESPONSE
    db.commit()
    exam = make_exam(db, [number, essay], show_feedback_immediately=True)
    attempt = exam_engine.start_attempt(db, make_user(db), exam, ip="1.1.1.1", fingerprint=None)
    db.refresh(attempt)
    for answer in attempt.answers:
        answer.response = {"value": 5} if answer.question_id == number.id else {"text": "An essay"}
    exam_engine.submit_attempt(db, attempt)
    exam_engine.mark_attempt(db, attempt)
    db.commit()
    row = db.query(AttemptTopic).one()
    assert (row.questions, row.statements, row.correct, attempt.questions_answered) == (2, 1, 1, 2)


def test_wrong_times_are_left_out(client, db, paper, topics):
    user = make_user(db)
    old = sit(db, user, make_exam(db, paper[:3], slug="old", mode=ExamMode.PRACTICE), seconds=999)
    old.started_at = stats.TIMES_RIGHT_SINCE - timedelta(minutes=1)
    stats.record_topics(db, old)
    db.commit()
    [insight] = stats.topic_insights(db, user, topic_id=topics[0].id).practice
    assert insight.questions_seen == 1 and insight.avg_seconds is None
    sign_in(client, user)
    page = client.get(f"/stats/topic/{topics[0].slug}").text
    assert "999" not in page and "—" in page

    sit(db, user, make_exam(db, paper[:3], slug="new", mode=ExamMode.PRACTICE), seconds=30)
    [insight] = stats.topic_insights(db, user, topic_id=topics[0].id).practice
    assert insight.questions_seen == 2 and insight.avg_seconds == 30


# --- Sittings from before --------------------------------------------------- #
def test_older_sittings_are_computed_once_in_the_background(db, paper, monkeypatch):
    users = [make_user(db, f"u{n}") for n in range(3)]
    exam = make_exam(db, paper, show_feedback_immediately=True)
    sittings = [sit(db, user, exam, random.Random(n)) for n, user in enumerate(users)]
    right = [shown(db, user) for user in users]
    voided = exam_engine.void_attempt(db, sittings[2], "x")
    for attempt in sittings:
        attempt.questions_answered = None  # as the migration leaves them
    db.query(AttemptTopic).filter(AttemptTopic.attempt_id != sittings[1].id).delete()
    db.commit()
    running = exam_engine.start_attempt(db, make_user(db, "late"), exam, ip="1.1.1.1", fingerprint=None)
    db.commit()

    real = stats.record_topics

    def breaks(session, attempt):
        real(session, attempt)
        if attempt.id == sittings[1].id:
            raise RuntimeError("the server was switched off")

    monkeypatch.setattr(stats, "record_topics", breaks)
    assert [marking.count_next(db) for _ in range(4)] == [True, True, True, False]
    db.expire_all()
    assert sittings[1].questions_answered is None
    monkeypatch.setattr(stats, "record_topics", real)
    marking._failed.clear()  # as after a restart
    assert [marking.count_next(db) for _ in range(2)] == [True, False]
    voided.status = AttemptStatus.SUBMITTED
    db.commit()
    assert [shown(db, user) for user in users] == right
    assert running.questions_answered is None


# --- Cost ------------------------------------------------------------------- #
def count(db, work) -> int:
    found = []
    listener = lambda *_: found.append(1)  # noqa: E731
    event.listen(db.get_bind(), "before_cursor_execute", listener)
    try:
        work()
    finally:
        event.remove(db.get_bind(), "before_cursor_execute", listener)
    return len(found)


def test_marking_and_pages_do_not_grow_with_the_past(client, db, paper):
    user = make_user(db)
    sign_in(client, user)
    paths = ("/", "/stats", f"/u/{user.username}")
    user_id, paper_ids, numbers = user.id, [q.id for q in paper], []
    for n in range(12):
        db.expunge_all()  # every request begins with an empty session
        questions = [db.get(Question, question_id) for question_id in paper_ids]
        exam = make_exam(db, questions, slug=f"e{n}", show_feedback_immediately=n % 2 == 0,
                         mode=ExamMode.PRACTICE if n % 3 else ExamMode.OFFICIAL)
        attempt = sit(db, db.get(User, user_id), exam, random.Random(n), mark=False)
        marks = count(db, lambda: stats.record_topics(db, attempt))
        exam_engine.mark_attempt(db, attempt)
        db.commit()
        pages = []
        for path in paths:
            db.expunge_all()
            pages.append(count(db, lambda: client.get(path)))
        numbers.append((marks, pages))
    assert {marks for marks, _ in numbers} == {3}
    assert numbers[4][1] == numbers[-1][1] and max(numbers[-1][1]) <= 45, numbers
