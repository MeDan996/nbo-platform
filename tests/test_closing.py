"""Closing an exam in the background gives the results the old way gave."""
from __future__ import annotations

import random
import statistics
from collections import defaultdict
from datetime import timedelta
from math import sqrt

import pytest

from app.config import settings
from app.db import utcnow
from app.models.analytics import ExamClosing, ExamStatistics, RatingChange
from app.models.attempt import Attempt
from app.models.enums import AttemptStatus, ExamMode, ExamStatus, QuestionType, Role
from app.services import closing, exam_engine, rating, stats
from app.services.rating import Competitor, compute_ratings
from tests.conftest import make_exam, make_question, make_topic, make_user, sign_in


# --- Ratings: the plain method, adding up everybody for everybody ----------- #
def plain_ratings(competitors):
    n = len(competitors)
    rating.assign_ranks(competitors)
    ratings, deltas = [c.rating for c in competitors], []
    for i, c in enumerate(competitors):
        others = ratings[:i] + ratings[i + 1:]
        c.seed = rating._seed(c.rating, others)
        need = rating._rating_for_seed(sqrt(c.seed * c.rank), others)
        c.performance = rating._clamp_performance(
            rating._rating_for_seed(float(c.rank), others), others)
        deltas.append((need - c.rating) / 2.0)
    shift = -sum(deltas) / n - 1.0
    deltas = [d + shift for d in deltas]
    top = sorted(range(n), key=lambda i: -competitors[i].rating)[: min(n, int(round(4 * sqrt(n))))]
    shift = max(min(-sum(deltas[i] for i in top) / len(top), 0.0), -10.0)
    for c, d in zip(competitors, deltas):
        new = max(rating.RATING_FLOOR, c.rating + int(round(d + shift)))
        c.delta, c.new_rating = new - c.rating, new


FIELDS = {
    "a first round": lambda r: [(1200, r.randint(0, 100) / 5) for _ in range(500)],
    "a later round": lambda r: [(int(r.gauss(1500, 300)), r.randint(0, 200) / 5) for _ in range(500)],
    "two": lambda r: [(1200, 1), (1900, 5)],
    "all equal": lambda r: [(1200, 3)] * 20,
    "extremes": lambda r: [(300, 9), (3900, 1), (1200, 5), (1200, 5), (301, 0), (3899, 9)],
    "one far ahead": lambda r: [(2800, 0)] + [(1200, i) for i in range(1, 40)],
}


@pytest.mark.parametrize("name", FIELDS)
def test_ratings_are_exactly_those_of_the_plain_method(name):
    people = FIELDS[name](random.Random(5))
    fast = [Competitor(i, r, s) for i, (r, s) in enumerate(people)]
    plain = [Competitor(i, r, s) for i, (r, s) in enumerate(people)]
    compute_ratings(fast)
    plain_ratings(plain)
    for f, p in zip(fast, plain):
        assert (f.rank, f.delta, f.new_rating, f.performance) == (p.rank, p.delta, p.new_rating, p.performance)
        assert f.seed == pytest.approx(p.seed, abs=1e-6)


# --- An exam to close ------------------------------------------------------- #
@pytest.fixture()
def exam(db):
    topics = [make_topic(db, slug=f"t{i}", name=f"T{i}") for i in range(2)]
    questions = [make_question(db, topic=topics[i % 2]) for i in range(6)]
    questions[2].question_type = QuestionType.MCQ_MULTI
    questions[3].question_type = QuestionType.OPEN_RESPONSE
    db.commit()
    return make_exam(db, questions, is_rated=True)


def sit(db, exam, name, skill, rng, submit=True, **user):
    attempt = exam_engine.start_attempt(db, make_user(db, name, **user), exam, ip="", fingerprint=None)
    db.commit()
    db.refresh(attempt)
    for answer in attempt.answers:
        if rng.random() < 0.9:
            answer.response = {
                str(s.id): s.is_true if rng.random() < skill else not s.is_true
                for s in answer.exam_question.question.statements}
    if submit:
        exam_engine.submit_attempt(db, attempt)
    db.commit()
    return attempt


@pytest.fixture()
def field(db, exam):
    rng = random.Random(8)
    return [sit(db, exam, f"s{i:02}", 0.4 + i * 0.03, rng, rating=1100 + 40 * i) for i in range(12)]


def plain_statistics(attempts):
    """What was computed before from every loaded answer."""
    totals = [a.raw_score for a in attempts]
    sd, mean = statistics.pstdev(totals), statistics.fmean(totals)
    pairs, topics = defaultdict(list), defaultdict(lambda: [0, 0])
    for a in attempts:
        for answer in a.answers:
            pairs[answer.question_id].append((answer.awarded_points / answer.max_points, a.raw_score))
            hits = answer.per_statement_correct or {}
            topics[answer.exam_question.question.topic_id][0] += sum(1 for h in hits.values() if h)
            topics[answer.exam_question.question.topic_id][1] += len(hits)
    questions = {}
    for q, rows in pairs.items():
        f = [x for x, _ in rows]
        item_sd, d = statistics.pstdev(f), None
        if item_sd > 0:
            m = statistics.fmean(f)
            d = round(statistics.fmean([(x - m) * (t - mean) for x, t in rows]) / (item_sd * sd), 4)
        questions[str(q)] = {"p": round(statistics.fmean(f), 4), "d": d, "n": len(rows)}
    return questions, {str(t): {"accuracy": round(c / s, 4) if s else 0.0, "n": s} for t, (c, s) in topics.items()}


def test_statistics_are_those_of_the_plain_method(db, exam, field):
    exam_engine.finalise_exam(db, exam)
    db.commit()
    row = stats.stored_statistics(db, exam)
    questions, topics = plain_statistics(field)
    assert set(row.question_stats) == set(questions)
    for q, expected in questions.items():
        assert row.question_stats[q] == {
            "p": pytest.approx(expected["p"], abs=2e-4), "n": expected["n"],
            "d": None if expected["d"] is None else pytest.approx(expected["d"], abs=2e-4)}
    assert row.topic_breakdown == topics
    assert row.participants == 12 and sum(row.histogram) == 12
    assert row.max_score == max(a.raw_score for a in field)


def test_closing_ranks_and_rates_everybody_once(db, exam, field):
    exam_engine.finalise_exam(db, exam)
    db.commit()
    by_score = sorted(field, key=lambda a: -a.raw_score)
    assert [a.rank for a in by_score] == sorted(a.rank for a in field)
    assert by_score[0].rank == 1 and by_score[0].percentile == 100
    changes = db.query(RatingChange).all()
    assert len(changes) == 12
    for change in changes:
        attempt = db.get(Attempt, change.attempt_id)
        assert attempt.rating_after == change.rating_after == attempt.user.rating
        assert attempt.user.rated_contests == 1 and attempt.user.peak_rating >= attempt.user.rating
    before = {a.id: a.user.rating for a in field}
    exam_engine.finalise_exam(db, exam)
    db.commit()
    assert before == {a.id: a.user.rating for a in field}
    assert db.query(RatingChange).count() == 12


# --- The request and the worker --------------------------------------------- #
@pytest.fixture()
def background(monkeypatch):
    monkeypatch.setattr(settings, "closing_workers", 1)


def test_the_organiser_does_not_wait(client, db, exam, field, background):
    sign_in(client, make_user(db, "boss", role=Role.ADMIN))
    for _ in range(2):  # pressing twice asks once
        page = client.post(f"/admin/exams/{exam.id}/finalise?lang=en")
        assert page.status_code == 200
    page = client.get(f"/admin/exams/{exam.id}/closing?lang=en").text
    assert "is being closed" in page and 'http-equiv="refresh"' in page
    job = db.query(ExamClosing).one()
    assert job.finished_at is None and exam.status is not ExamStatus.CLOSED

    assert closing.close_next(db) is True
    assert closing.close_next(db) is False
    db.expire_all()
    assert exam.status is ExamStatus.CLOSED and job.report["participants"] == 12
    page = client.get(f"/admin/exams/{exam.id}/closing").text
    assert 'http-equiv="refresh"' not in page


def test_a_closing_that_was_interrupted_is_done_again(db, exam, field, background, monkeypatch):
    job = closing.request(db, exam, True, None)
    db.commit()

    class SwitchedOff(BaseException):
        pass

    def dies(*_):
        raise SwitchedOff

    real = stats.compute_exam_statistics
    monkeypatch.setattr(stats, "compute_exam_statistics", dies)
    with pytest.raises(SwitchedOff):
        closing.close_next(db)
    db.rollback()
    assert db.query(RatingChange).count() == 12  # got as far as this
    assert closing.close_next(db) is False  # somebody may still be working on it

    monkeypatch.setattr(stats, "compute_exam_statistics", real)
    db.refresh(job)
    job.lease_until = utcnow() - timedelta(seconds=1)
    db.commit()
    assert closing.close_next(db) is True
    db.expire_all()
    assert job.finished_at and job.error is None and exam.status is ExamStatus.CLOSED
    assert db.query(RatingChange).count() == 12
    assert all(a.user.rated_contests == 1 for a in field)


def test_a_closing_that_keeps_failing_ends_and_says_so(client, db, exam, field, background, monkeypatch):
    monkeypatch.setattr(stats, "rank_attempts", lambda *_: 1 / 0)
    closing.request(db, exam, True, None)
    db.commit()
    for _ in range(closing.MAX_TRIES):
        assert closing.close_next(db) is True
        db.query(ExamClosing).update({"lease_until": None})
        db.commit()
    assert closing.close_next(db) is False
    sign_in(client, make_user(db, "boss", role=Role.ADMIN))
    assert "could not be closed" in client.get(f"/admin/exams/{exam.id}/closing?lang=en").text


def test_pages_only_read_what_is_stored(client, db, exam, field, monkeypatch):
    exam.show_feedback_immediately = True
    db.commit()
    monkeypatch.setattr(stats, "compute_exam_statistics", lambda *_: pytest.fail("computed for a page"))
    sign_in(client, field[0].user)
    for url in (f"/survival/attempt/{field[0].id}/result", f"/survival/{exam.slug}/standings"):
        page = client.get(f"{url}?lang=en")
        assert page.status_code == 200 and "are being computed" in page.text
    sign_in(client, make_user(db, "boss", role=Role.ADMIN))
    assert "are being computed" in client.get(f"/admin/exams/{exam.id}/analysis?lang=en").text


# --- Figures that follow by themselves -------------------------------------- #
def mark_all(db, attempts):
    for a in attempts:
        exam_engine.mark_attempt(db, a)
    db.commit()


def test_an_exam_that_is_over_gets_its_figures_without_an_organiser(db, exam, field):
    mark_all(db, field)
    late = sit(db, exam, "late", 0.5, random.Random(1), submit=False)
    assert closing.refresh_next(db) is False  # still open, and nobody may see results

    exam.closes_at = late.expires_at = utcnow() - timedelta(minutes=1)
    db.commit()
    assert closing.refresh_next(db) is True
    db.expire_all()
    assert late.status is AttemptStatus.EXPIRED
    assert db.query(ExamStatistics).one().participants == 12
    assert all(a.rank for a in field) and exam.status is ExamStatus.OPEN
    assert db.query(RatingChange).count() == 0  # that is for the organiser
    assert closing.refresh_next(db) is False

    mark_all(db, [late])
    assert closing.refresh_next(db) is False  # not at every new mark
    db.query(ExamStatistics).update({"computed_at": utcnow() - timedelta(minutes=6)})
    late.graded_at = utcnow()
    db.commit()
    assert closing.refresh_next(db) is True
    assert db.query(ExamStatistics).one().participants == 13


def test_voiding_a_sitting_corrects_the_figures(client, db, exam, field):
    exam_engine.finalise_exam(db, exam)
    db.commit()
    best = min(field, key=lambda a: (a.rank, a.id))
    sign_in(client, make_user(db, "boss", role=Role.ADMIN))
    client.post(f"/admin/attempts/{best.id}/void", data={"reason": "x"})
    assert closing.refresh_next(db) is True
    db.expire_all()
    assert db.query(ExamStatistics).one().participants == 11
    assert min(a.rank for a in field if a.id != best.id) == 1


def test_practice_is_left_alone(db, exam):
    practice = make_exam(db, [exam.questions[0].question], slug="p", mode=ExamMode.PRACTICE,
                         closes_at=utcnow() + timedelta(hours=1))
    sit(db, practice, "one", 1, random.Random(1))
    practice.closes_at = utcnow() - timedelta(hours=1)
    db.commit()
    assert closing.refresh_next(db) is False
    assert stats.stored_statistics(db, practice).participants == 1


def test_a_result_shows_the_question_the_answer_and_the_key(client, db, field, exam):
    exam.show_feedback_immediately = True
    db.commit()
    attempt = field[-1]
    first = attempt.question_order[0]
    answer = next(a for a in attempt.answers if a.exam_question_id == first["eq"])
    answer.exam_question.question.tr("en").stem = "A **bold** <script>stem"
    db.commit()
    sign_in(client, attempt.user)
    page = client.get(f"/survival/attempt/{attempt.id}/result?lang=en").text
    assert "A <strong>bold</strong> &lt;script&gt;stem" in page
    assert page.count('class="question-card"') == 6 and "Because." in page
    assert page.count('class="statement correct"') == sum(
        sum(1 for hit in (a.per_statement_correct or {}).values() if hit) for a in attempt.answers)
    assert "T0" in page and "T1" in page
    # In another language, and for another student, from what is kept.
    sign_in(client, field[0].user)
    assert client.get(f"/survival/attempt/{field[0].id}/result?lang=ru").status_code == 200


def test_the_result_page_needs_few_queries(client, db, field, exam):
    from sqlalchemy import event

    exam.show_feedback_immediately = True
    db.commit()
    exam_engine.finalise_exam(db, exam)
    db.commit()
    sign_in(client, field[0].user)
    url = f"/survival/attempt/{field[0].id}/result"
    client.get(url)
    count = [0]
    event.listen(db.get_bind(), "before_cursor_execute", lambda *_: count.__setitem__(0, count[0] + 1))
    db.expire_all()
    db.expunge_all()
    assert client.get(url).status_code == 200
    assert count[0] <= 15
