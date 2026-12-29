"""Performance analytics.

Two audiences:

* **Participants** want to know where they are weak. The unit that matters for
  that is the *statement*, not the question: a four-statement IBO block scored
  0.2 tells you almost nothing, but "you get plant water transport statements
  right 41% of the time, against a cohort average of 68%" is actionable.
* **Organisers** want item analysis - which questions discriminated between
  strong and weak candidates, and which were simply broken.

**A student's figures are not stored.** Marking writes down what one sitting says about each
topic (`attempt_topics`, `Attempt.questions_answered`), and pages add up the sittings that count
now: marked, not voided, and with published results. So voiding, restoring, reopening, marking
again and moving the date of the results need no corrections, in whatever order they happen.
"""
from __future__ import annotations

import statistics
import threading
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from math import sqrt

from sqlalchemy import and_, case, delete, func, insert, select, update
from sqlalchemy.orm import Session, joinedload, lazyload

from app.db import utcnow
from app.models.analytics import AttemptTopic, ExamStatistics, RatingChange
from app.models.attempt import Attempt, AttemptAnswer
from app.models.content import Question, Topic
from app.models.enums import AttemptStatus, ExamMode, QuestionType
from app.models.exam import Exam, ExamQuestion
from app.models.user import User

SCORED_STATUSES = (AttemptStatus.SUBMITTED, AttemptStatus.EXPIRED, AttemptStatus.GRADED)
# Finished and marked. One that is still waiting to be marked has no score, not a score of 0.
MARKED = and_(Attempt.status.in_(SCORED_STATUSES), Attempt.graded_at.is_not(None))
# Weight given to the newest sitting when updating the rolling accuracy figure.
EMA_ALPHA = 0.35


# --------------------------------------------------------------------------- #
# What one sitting says about its topics
# --------------------------------------------------------------------------- #
# Before 24 December 2026 only the longest visit to a question was stored as its time (error M1).
# The correction reached production in the afternoon of that day (UTC), but a page that was open
# already went on in the old way. So only sittings that began on a later day are trusted.
TIMES_RIGHT_SINCE = datetime(2026, 12, 25, tzinfo=timezone.utc)


def times_known(started_at: datetime | None) -> bool:
    return started_at is not None and started_at >= TIMES_RIGHT_SINCE


def record_topics(db: Session, attempt: Attempt) -> None:
    """Write down what a marked sitting says about each topic, in place of what was there.

    The caller holds a lock on the attempt, so two of them never write at once."""
    questions = {
        question_id: (topic_id, kind) for question_id, topic_id, kind in db.execute(
            select(Question.id, Question.topic_id, Question.question_type)
            .where(Question.id.in_([a.question_id for a in attempt.answers]))
        )
    }
    timed = times_known(attempt.started_at)
    rows: dict[int, dict] = {}
    for answer in attempt.answers:
        topic_id, kind = questions.get(answer.question_id, (None, None))
        if topic_id is None:
            continue
        row = rows.setdefault(topic_id, {
            "attempt_id": attempt.id, "topic_id": topic_id, "questions": 0, "statements": 0,
            "correct": 0, "timed_questions": 0, "seconds": 0,
        })
        correctness = answer.per_statement_correct or {}
        row["questions"] += 1
        if correctness:
            row["statements"] += len(correctness)
            row["correct"] += sum(1 for hit in correctness.values() if hit)
        elif kind is not QuestionType.OPEN_RESPONSE:  # that one waits for a person to judge it
            row["statements"] += answer.statement_count
            row["correct"] += answer.correct_count
        if timed and answer.seconds_spent:
            row["timed_questions"] += 1
            row["seconds"] += answer.seconds_spent
    db.execute(delete(AttemptTopic).where(AttemptTopic.attempt_id == attempt.id))
    if rows:
        db.execute(insert(AttemptTopic), list(rows.values()))
    attempt.questions_answered = sum(1 for a in attempt.answers if a.is_answered)


# --------------------------------------------------------------------------- #
# Which sittings count
# --------------------------------------------------------------------------- #
def _unpublished(db: Session, *where) -> list[int]:
    """Exams whose results students may not know yet. The rule is Exam.results_released."""
    return [
        exam.id for exam in db.scalars(
            select(Exam)
            .where(Exam.mode != ExamMode.PRACTICE, Exam.show_feedback_immediately.is_(False), *where)
            .options(lazyload(Exam.sections))
        ) if not exam.results_released()
    ]


def hidden_exams(db: Session, user: User) -> list[int]:
    """Exams this student has sat and whose results are not published. No page may show anything
    that follows from the marks: not in the topics, nor in the questions to repeat."""
    return _unpublished(db, Exam.id.in_(select(Attempt.exam_id).where(Attempt.user_id == user.id)))


def _results_of(db: Session, user: User) -> tuple:
    """Conditions for the sittings that a student's figures are made of."""
    return Attempt.user_id == user.id, MARKED, Attempt.exam_id.not_in(hidden_exams(db, user))


# --------------------------------------------------------------------------- #
# Participant-facing views
# --------------------------------------------------------------------------- #
@dataclass
class TopicInsight:
    topic_id: int
    slug: str
    name: str
    color: str
    cohort_accuracy: float | None
    recent_accuracy: float = 0.0
    questions_seen: int = 0
    statements_seen: int = 0
    statements_correct: int = 0
    timed_questions: int = 0
    seconds: int = 0

    @property
    def accuracy(self) -> float:
        return self.statements_correct / self.statements_seen if self.statements_seen else 0.0

    @property
    def avg_seconds(self) -> float | None:
        """None if the time of no question is known."""
        return self.seconds / self.timed_questions if self.timed_questions else None

    @property
    def delta(self) -> float | None:
        if self.cohort_accuracy is None:
            return None
        return round(self.accuracy - self.cohort_accuracy, 4)


@dataclass
class TopicInsights:
    """Exams and practice are never added up: one is sat once and in earnest, the other with
    questions a student chose and may have seen before. Each list has the weakest topic first."""

    exams: list[TopicInsight] = field(default_factory=list)
    practice: list[TopicInsight] = field(default_factory=list)

    @property
    def main_is_exams(self) -> bool:
        return any(i.statements_seen >= ENOUGH_STATEMENTS for i in self.exams)

    @property
    def main(self) -> list[TopicInsight]:
        """The ones to judge strengths and weaknesses by: exams, once there is enough of them."""
        return self.exams if self.main_is_exams else self.practice


ENOUGH_STATEMENTS = 8

# Everybody's figure is asked for on every student's page, and adds up all students.
BASELINE_SECONDS = 300
_baseline: dict[str, tuple[float, dict[tuple[bool, int], float]]] = {}
_baseline_lock = threading.Lock()


def cohort_topic_accuracy(db: Session) -> dict[tuple[bool, int], float]:
    """Accuracy of all students by (is it practice, topic). Up to five minutes old, or a little
    more while somebody else computes it anew."""
    key = str(db.get_bind().url)

    def fresh():
        known = _baseline.get(key)
        return known[1] if known and time.monotonic() - known[0] < BASELINE_SECONDS else None

    known = fresh()
    if known is not None:
        return known
    if not _baseline_lock.acquire(blocking=key not in _baseline):
        return _baseline[key][1]
    try:
        known = fresh()  # somebody did it while this one waited
        if known is None:
            sums: dict[tuple[bool, int], list[int]] = defaultdict(lambda: [0, 0])
            for mode, topic_id, correct, seen in db.execute(
                select(Exam.mode, AttemptTopic.topic_id,
                       func.sum(AttemptTopic.correct), func.sum(AttemptTopic.statements))
                .join(Attempt, Attempt.id == AttemptTopic.attempt_id)
                .join(Exam, Exam.id == Attempt.exam_id)
                .where(MARKED, Exam.id.not_in(_unpublished(db)))
                .group_by(Exam.mode, AttemptTopic.topic_id)
            ):
                both = sums[mode is ExamMode.PRACTICE, topic_id]
                both[0] += int(correct)
                both[1] += int(seen)
            known = {key: correct / seen for key, (correct, seen) in sums.items() if seen}
            _baseline[key] = (time.monotonic(), known)
        return known
    finally:
        _baseline_lock.release()


def topic_insights(
    db: Session, user: User, locale: str = "ru", topic_id: int | None = None
) -> TopicInsights:
    """Each topic a student has met, or only one."""
    query = (
        select(AttemptTopic, Exam.mode)
        .join(Attempt, Attempt.id == AttemptTopic.attempt_id)
        .join(Exam, Exam.id == Attempt.exam_id)
        .where(*_results_of(db, user))
        .order_by(Attempt.submitted_at, Attempt.id)  # the newest sitting weighs most
    )
    if topic_id is not None:
        query = query.where(AttemptTopic.topic_id == topic_id)
    sittings = db.execute(query).all()
    if not sittings:
        return TopicInsights()

    topics = {t.id: t for t in db.scalars(
        select(Topic).where(Topic.id.in_({row.topic_id for row, _ in sittings})))}
    everyone = cohort_topic_accuracy(db)
    found: dict[tuple[bool, int], TopicInsight] = {}
    for row, mode in sittings:
        key = (mode is ExamMode.PRACTICE, row.topic_id)
        insight = found.get(key)
        if insight is None:
            topic = topics[row.topic_id]
            insight = found[key] = TopicInsight(
                topic_id=topic.id, slug=topic.slug, name=topic.name(locale), color=topic.color,
                cohort_accuracy=everyone.get(key),
            )
        if row.statements:
            accuracy = row.correct / row.statements
            insight.recent_accuracy = (
                EMA_ALPHA * accuracy + (1 - EMA_ALPHA) * insight.recent_accuracy
                if insight.statements_seen else accuracy
            )
        insight.questions_seen += row.questions
        insight.statements_seen += row.statements
        insight.statements_correct += row.correct
        insight.timed_questions += row.timed_questions
        insight.seconds += row.seconds

    ranked = sorted(found.items(), key=lambda item: item[1].accuracy)
    return TopicInsights(
        exams=[i for (practice, _), i in ranked if not practice],
        practice=[i for (practice, _), i in ranked if practice],
    )


def strengths_and_weaknesses(
    insights: list[TopicInsight], min_statements: int = ENOUGH_STATEMENTS, count: int = 3
) -> tuple[list[TopicInsight], list[TopicInsight]]:
    """Split topics into what to celebrate and what to work on.

    Topics with too little data are excluded from both: telling a student they
    are weak at ethology on the strength of two statements is noise, not insight.
    """
    eligible = [i for i in insights if i.statements_seen >= min_statements]
    weakest = eligible[:count]
    strongest = list(reversed(eligible[-count:])) if eligible else []
    return strongest, weakest


@dataclass
class ParticipantSummary:
    attempts: int = 0
    rated_attempts: int = 0
    questions_answered: int = 0
    # Over all topics; None if there is nothing to go by.
    exam_accuracy: float | None = None
    practice_accuracy: float | None = None
    best_percent: float = 0.0
    avg_percent: float = 0.0
    best_rank: int | None = None
    rating: int = 1200
    peak_rating: int = 1200
    streak_days: int = 0
    rating_history: list[dict] = field(default_factory=list)


def participant_summary(db: Session, user: User) -> ParticipantSummary:
    results = _results_of(db, user)
    summary = ParticipantSummary(
        rating=user.rating, peak_rating=user.peak_rating, streak_days=streak(db, user)
    )
    sittings = db.execute(
        select(Attempt.percent, Attempt.rank, Attempt.questions_answered).where(*results)
    ).all()
    if sittings:
        summary.attempts = len(sittings)
        summary.questions_answered = sum(s.questions_answered or 0 for s in sittings)
        summary.best_percent = round(max(s.percent for s in sittings), 2)
        summary.avg_percent = round(statistics.fmean(s.percent for s in sittings), 2)
        summary.best_rank = min((s.rank for s in sittings if s.rank is not None), default=None)

    sums = {True: [0, 0], False: [0, 0]}  # is it practice: right statements, all statements
    for mode, correct, seen in db.execute(
        select(Exam.mode, func.sum(AttemptTopic.correct), func.sum(AttemptTopic.statements))
        .join(Attempt, Attempt.id == AttemptTopic.attempt_id)
        .join(Exam, Exam.id == Attempt.exam_id)
        .where(*results).group_by(Exam.mode)
    ):
        sums[mode is ExamMode.PRACTICE][0] += int(correct)
        sums[mode is ExamMode.PRACTICE][1] += int(seen)
    summary.practice_accuracy, summary.exam_accuracy = (
        correct / seen if seen else None for correct, seen in (sums[True], sums[False])
    )

    changes = rating_changes(db, user)
    summary.rated_attempts = len(changes)
    summary.rating_history = [
        {
            "at": c.at.isoformat() if c.at else None,
            "rating": c.rating_after,
            "delta": c.delta,
            "rank": c.rank,
            "participants": c.participants,
            "exam_id": c.exam_id,
        }
        for c in changes
    ]
    return summary


def rating_changes(db: Session, user: User) -> list[RatingChange]:
    """Oldest first. An exam can be closed, and rated, before its results are published; the
    place in it must not be read here."""
    return list(db.scalars(
        select(RatingChange)
        .where(RatingChange.user_id == user.id,
               RatingChange.exam_id.not_in(hidden_exams(db, user)))
        .order_by(RatingChange.at)
    ))


def _active_days(db: Session, user: User, since: date) -> dict[date, int]:
    """Days with a sitting, and how many questions were answered. This says nothing about marks,
    so a sitting counts before its results are published."""
    days: dict[date, int] = defaultdict(int)
    for submitted_at, answered in db.execute(
        select(Attempt.submitted_at, Attempt.questions_answered).where(
            Attempt.user_id == user.id, MARKED,
            Attempt.submitted_at >= datetime(since.year, since.month, since.day, tzinfo=timezone.utc),
        )
    ):
        days[submitted_at.date()] += answered or 0
    return days


def streak(db: Session, user: User) -> int:
    """Consecutive days ending today (or yesterday) with any activity, at most 400."""
    today = utcnow().date()
    days = _active_days(db, user, today - timedelta(days=400))
    cursor = today if today in days else today - timedelta(days=1)
    length = 0
    while cursor in days:
        length += 1
        cursor -= timedelta(days=1)
    return length


def activity_calendar(db: Session, user: User, days: int = 119) -> list[dict]:
    """A Khan-Academy-style contribution grid for the last ~17 weeks."""
    start = utcnow().date() - timedelta(days=days)
    active = _active_days(db, user, start)
    out = []
    for offset in range(days + 1):
        day = start + timedelta(days=offset)
        count = active.get(day, 0)
        out.append(
            {
                "date": day.isoformat(),
                "count": count,
                "level": 0 if count == 0 else min(4, 1 + count // 8),
            }
        )
    return out


def weakest_statements(db: Session, user: User, limit: int = 10) -> list[dict]:
    """Individual statements the participant keeps getting wrong, newest first.
    Gives the review page something concrete to link to."""
    answers = db.execute(
        select(AttemptAnswer.question_id, AttemptAnswer.attempt_id, AttemptAnswer.per_statement_correct)
        .join(Attempt, Attempt.id == AttemptAnswer.attempt_id)
        .where(*_results_of(db, user))
        .order_by(AttemptAnswer.id.desc())
        .limit(400)
    )
    misses: dict[int, dict] = {}
    for question_id, attempt_id, correctness in answers:
        wrong = sum(1 for hit in (correctness or {}).values() if not hit)
        if not wrong:
            continue
        entry = misses.setdefault(
            question_id, {"question_id": question_id, "wrong": 0, "seen": 0, "attempt_id": attempt_id}
        )
        entry["wrong"] += wrong
        entry["seen"] += len(correctness)
    ranked = sorted(misses.values(), key=lambda e: -e["wrong"])[:limit]
    for entry in ranked:
        entry["accuracy"] = round(1 - entry["wrong"] / entry["seen"], 3) if entry["seen"] else 0.0
    return ranked


def topic_answers(db: Session, user: User, topic_id: int) -> list[dict]:
    """A student's answers to the questions of a topic, from the newest 200, worst first."""
    rows = []
    for answer, attempt, question in db.execute(
        select(AttemptAnswer, Attempt, Question)
        .join(Attempt, Attempt.id == AttemptAnswer.attempt_id)
        .join(Question, Question.id == AttemptAnswer.question_id)
        .where(*_results_of(db, user), Question.topic_id == topic_id)
        .options(lazyload(Attempt.answers))
        .order_by(Attempt.submitted_at.desc(), AttemptAnswer.id)
        .limit(200)
    ):
        correctness = answer.per_statement_correct or {}
        if correctness:
            rows.append({
                "question": question,
                "attempt": attempt,
                "correct": sum(1 for hit in correctness.values() if hit),
                "total": len(correctness),
                "points": answer.awarded_points,
                "max_points": answer.max_points,
                "seconds": answer.seconds_spent if times_known(attempt.started_at) else None,
            })
    rows.sort(key=lambda r: r["correct"] / r["total"])
    return rows


# --------------------------------------------------------------------------- #
# Exam-level item analysis
# --------------------------------------------------------------------------- #
def stored_statistics(db: Session, exam: Exam) -> ExamStatistics | None:
    """What pages show. Computed in the background (services/closing.py), except for a
    practice set, which has one sitting."""
    if exam.mode is ExamMode.PRACTICE:
        return compute_exam_statistics(db, exam)
    return db.scalars(select(ExamStatistics).where(ExamStatistics.exam_id == exam.id)).first()


def compute_exam_statistics(db: Session, exam: Exam) -> ExamStatistics:
    """Cohort summary plus classical item analysis, stored for the exam.

    The database adds up the answers: 20,000 sittings have a million of them. Never call
    this from a page of a student.
    """
    db.flush()
    row = db.scalars(select(ExamStatistics).where(ExamStatistics.exam_id == exam.id)).first()
    if row is None:
        row = ExamStatistics(exam_id=exam.id)
        db.add(row)
        db.flush()

    row.computed_at = utcnow()
    results = db.execute(
        select(Attempt.raw_score, Attempt.percent).where(Attempt.exam_id == exam.id, MARKED)
    ).all()
    row.participants = len(results)
    if not results:
        row.mean_score = row.median_score = row.stdev_score = row.max_score = row.min_score = 0.0
        row.histogram = [0] * 21
        row.topic_breakdown = {}
        row.question_stats = {}
        return row

    scores = [score for score, _ in results]
    total_sd = statistics.pstdev(scores) if len(scores) > 1 else 0.0
    row.mean_score = round(statistics.fmean(scores), 3)
    row.median_score = round(statistics.median(scores), 3)
    row.stdev_score = round(total_sd, 3)
    row.max_score = round(max(scores), 3)
    row.min_score = round(min(scores), 3)

    histogram = [0] * 21
    for _, percent in results:
        histogram[min(20, max(0, int(percent // 5)))] += 1
    row.histogram = histogram

    # Item analysis. `p` is the mean fraction of available marks; `d` is the
    # point-biserial correlation between scoring on this item and scoring
    # overall, which is the standard measure of whether an item separates strong
    # candidates from weak ones. Negative `d` means the item is misbehaving.
    fraction = case(
        (AttemptAnswer.max_points > 0, AttemptAnswer.awarded_points / AttemptAnswer.max_points),
        else_=0.0,
    )
    of_exam = (Attempt.exam_id == exam.id, MARKED)
    sums = db.execute(
        select(
            AttemptAnswer.question_id,
            func.count(),
            func.avg(fraction),
            func.avg(fraction * fraction),
            func.avg(fraction * Attempt.raw_score),
            func.avg(Attempt.raw_score),
            func.sum(AttemptAnswer.correct_count),
            func.sum(AttemptAnswer.statement_count),
        )
        .join(Attempt, Attempt.id == AttemptAnswer.attempt_id)
        .where(*of_exam)
        .group_by(AttemptAnswer.question_id)
    ).all()
    questions = {
        q.id: q for q in db.scalars(select(Question).where(Question.id.in_([r[0] for r in sums])))
    }

    question_stats: dict[str, dict] = {}
    topic_hits: dict[int, list[int]] = defaultdict(lambda: [0, 0])  # [correct, seen]
    choices = []
    for question_id, n, mean, square, product, mean_total, correct, seen in sums:
        mean = float(mean)
        spread = float(square) - mean * mean
        discrimination = None
        # Below this the spread is only the rounding of equal marks.
        if total_sd > 0 and n > 2 and spread > 1e-12:
            covariance = float(product) - mean * float(mean_total)
            discrimination = round(covariance / (sqrt(spread) * total_sd), 4)
        question_stats[str(question_id)] = {"p": round(mean, 4), "d": discrimination, "n": n}
        question = questions.get(question_id)
        if question is None:
            continue
        question.p_value = round(mean, 4)
        question.discrimination = discrimination
        question.times_used = n
        if question.topic_id and question.question_type is QuestionType.TF_BLOCK:
            topic_hits[question.topic_id][0] += int(correct or 0)
            topic_hits[question.topic_id][1] += int(seen or 0)
        elif question.topic_id and question.question_type in (
            QuestionType.MCQ_SINGLE, QuestionType.MCQ_MULTI,
        ):
            choices.append(question_id)

    # For choice questions the counts are of marks. Whether each box was right is only in
    # the answer itself.
    if choices:
        for question_id, correctness in db.execute(
            select(AttemptAnswer.question_id, AttemptAnswer.per_statement_correct)
            .join(Attempt, Attempt.id == AttemptAnswer.attempt_id)
            .where(*of_exam, AttemptAnswer.question_id.in_(choices))
            .execution_options(yield_per=5000)
        ):
            bucket = topic_hits[questions[question_id].topic_id]
            bucket[0] += sum(1 for hit in (correctness or {}).values() if hit)
            bucket[1] += len(correctness or {})

    row.question_stats = question_stats
    row.topic_breakdown = {
        str(topic_id): {"accuracy": round(correct / seen, 4) if seen else 0.0, "n": seen}
        for topic_id, (correct, seen) in topic_hits.items()
    }
    db.flush()
    return row


def update_many(db: Session, model, rows: list[dict]) -> None:
    """Update rows by primary key without loading them; loaded ones are read again."""
    for at in range(0, len(rows), 2000):
        db.execute(update(model), rows[at:at + 2000])
    changed = {row["id"] for row in rows}
    for thing in list(db.identity_map.values()):
        if isinstance(thing, model) and thing.id in changed:
            db.expire(thing, [key for key in rows[0] if key != "id"])


def rank_attempts(db: Session, exam: Exam) -> int:
    """Assign rank and percentile to every scored attempt on an exam. Returns their number.

    Ties share the best rank. Percentile is the fraction of the field a
    participant finished at or above.
    """
    db.flush()
    scores = db.execute(
        select(Attempt.id, Attempt.raw_score, Attempt.rank, Attempt.percentile)
        .where(Attempt.exam_id == exam.id, MARKED)
        .order_by(Attempt.raw_score.desc())
    ).all()
    total, rank, previous, rows = len(scores), 0, None, []
    for index, (attempt_id, score, old_rank, old_percentile) in enumerate(scores, start=1):
        if score != previous:
            rank, previous = index, score
        percentile = round((total - rank + 1) / total * 100, 2)
        if (rank, percentile) != (old_rank, old_percentile):
            rows.append({"id": attempt_id, "rank": rank, "percentile": percentile})
    if rows:
        update_many(db, Attempt, rows)
    return total


def leaderboard(db: Session, limit: int = 100, school_id: int | None = None) -> list[User]:
    stmt = (
        select(User)
        .where(User.is_active.is_(True), User.is_banned.is_(False), User.rated_contests > 0)
        .order_by(User.rating.desc(), User.peak_rating.desc())
        .limit(limit)
    )
    if school_id:
        stmt = stmt.where(User.school_id == school_id)
    return list(db.scalars(stmt))


def exam_leaderboard(db: Session, exam: Exam, limit: int = 200) -> list[Attempt]:
    return list(
        db.scalars(
            select(Attempt)
            .where(Attempt.exam_id == exam.id, MARKED)
            .order_by(Attempt.raw_score.desc(), Attempt.submitted_at)
            # The answers of 200 students are not shown, so they are not read.
            .options(lazyload(Attempt.answers), joinedload(Attempt.user).joinedload(User.school))
            .limit(limit)
        )
    )


def global_platform_stats(db: Session) -> dict:
    """Numbers for the public landing page."""
    return {
        "participants": int(
            db.scalar(select(func.count(User.id)).where(User.is_active.is_(True))) or 0
        ),
        "questions": int(db.scalar(select(func.count(Question.id))) or 0),
        "exams": int(db.scalar(select(func.count(Exam.id))) or 0),
        "attempts": int(
            db.scalar(
                select(func.count(Attempt.id)).where(MARKED)
            )
            or 0
        ),
    }
