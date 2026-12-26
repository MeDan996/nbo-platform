"""Performance analytics.

Two audiences:

* **Participants** want to know where they are weak. The unit that matters for
  that is the *statement*, not the question: a four-statement IBO block scored
  0.2 tells you almost nothing, but "you get plant water transport statements
  right 41% of the time, against a cohort average of 68%" is actionable.
* **Organisers** want item analysis - which questions discriminated between
  strong and weak candidates, and which were simply broken.
"""
from __future__ import annotations

import statistics
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from math import sqrt

from sqlalchemy import and_, case, func, select, update
from sqlalchemy.orm import Session, joinedload, lazyload

from app.db import utcnow
from app.models.analytics import DailyActivity, ExamStatistics, RatingChange, TopicMastery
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
# Ingestion: fold a finished attempt into the participant's rolling stats
# --------------------------------------------------------------------------- #
def update_mastery_from_attempt(db: Session, attempt: Attempt, undo: bool = False) -> None:
    """Fold one graded attempt into the participant's per-topic mastery rows.

    `undo` takes the same attempt out again, before a reopened sitting is marked anew."""
    sign = -1 if undo else 1
    per_topic: dict[int, dict] = defaultdict(
        lambda: {"seen": 0, "stmts": 0, "correct": 0, "earned": 0.0, "possible": 0.0, "secs": 0}
    )

    for answer in attempt.answers:
        question = db.get(Question, answer.question_id)
        if question is None or question.topic_id is None:
            continue
        bucket = per_topic[question.topic_id]
        bucket["seen"] += 1
        correctness = answer.per_statement_correct or {}
        bucket["stmts"] += len(correctness) or answer.statement_count
        bucket["correct"] += sum(1 for hit in correctness.values() if hit)
        bucket["earned"] += answer.awarded_points
        bucket["possible"] += answer.max_points
        bucket["secs"] += answer.seconds_spent

    now = utcnow()
    for topic_id, bucket in per_topic.items():
        row = db.scalars(
            select(TopicMastery).where(
                TopicMastery.user_id == attempt.user_id, TopicMastery.topic_id == topic_id
            )
        ).first()
        if row is None:
            row = TopicMastery(user_id=attempt.user_id, topic_id=topic_id)
            db.add(row)
            db.flush()

        row.questions_seen += sign * bucket["seen"]
        row.statements_seen += sign * bucket["stmts"]
        row.statements_correct += sign * bucket["correct"]
        row.points_earned += sign * bucket["earned"]
        row.points_possible += sign * bucket["possible"]
        row.accuracy = (
            row.statements_correct / row.statements_seen if row.statements_seen else 0.0
        )

        session_accuracy = bucket["correct"] / bucket["stmts"] if bucket["stmts"] else 0.0
        if undo:
            left = row.questions_seen
            row.avg_seconds = (
                max(0.0, (row.avg_seconds * (left + bucket["seen"]) - bucket["secs"]) / left) if left else 0.0
            )
            # Right if nothing was practised in between, and close to it otherwise.
            row.recent_accuracy = (
                min(1.0, max(0.0, (row.recent_accuracy - EMA_ALPHA * session_accuracy) / (1 - EMA_ALPHA)))
                if left else 0.0
            )
            continue
        row.recent_accuracy = (
            session_accuracy
            if row.recent_accuracy == 0.0
            else EMA_ALPHA * session_accuracy + (1 - EMA_ALPHA) * row.recent_accuracy
        )
        if bucket["seen"]:
            row.avg_seconds = (
                (row.avg_seconds * (row.questions_seen - bucket["seen"]) + bucket["secs"])
                / row.questions_seen
            )
        row.last_practiced_at = now

    _bump_daily_activity(db, attempt, sign)


def _bump_daily_activity(db: Session, attempt: Attempt, sign: int = 1) -> None:
    day = (attempt.submitted_at or utcnow()).date()
    row = db.scalars(
        select(DailyActivity).where(
            DailyActivity.user_id == attempt.user_id, DailyActivity.day == day
        )
    ).first()
    if row is None:
        row = DailyActivity(user_id=attempt.user_id, day=day)
        db.add(row)
        db.flush()
    row.questions_answered += sign * sum(1 for a in attempt.answers if a.is_answered)
    row.points_earned += sign * attempt.raw_score
    if attempt.started_at and attempt.submitted_at:
        row.seconds_active += sign * int((attempt.submitted_at - attempt.started_at).total_seconds())

    _refresh_streak(db, attempt.user_id)


def _refresh_streak(db: Session, user_id: int) -> None:
    """Consecutive days ending today (or yesterday) with any activity."""
    user = db.get(User, user_id)
    if user is None:
        return
    days = set(
        db.scalars(
            select(DailyActivity.day)
            .where(DailyActivity.user_id == user_id)
            .order_by(DailyActivity.day.desc())
            .limit(400)
        )
    )
    if not days:
        user.streak_days = 0
        return

    today = utcnow().date()
    cursor = today if today in days else today - timedelta(days=1)
    streak = 0
    while cursor in days:
        streak += 1
        cursor -= timedelta(days=1)
    user.streak_days = streak
    user.last_active_date = utcnow()


# --------------------------------------------------------------------------- #
# Participant-facing views
# --------------------------------------------------------------------------- #
@dataclass
class TopicInsight:
    topic_id: int
    slug: str
    name: str
    color: str
    accuracy: float
    recent_accuracy: float
    cohort_accuracy: float | None
    statements_seen: int
    questions_seen: int
    avg_seconds: float

    @property
    def delta(self) -> float | None:
        if self.cohort_accuracy is None:
            return None
        return round(self.accuracy - self.cohort_accuracy, 4)

    @property
    def trend(self) -> float:
        return round(self.recent_accuracy - self.accuracy, 4)


# Everybody's figure is asked for on every student's page, and adds up all students.
BASELINE_SECONDS = 300
_baseline: dict[str, tuple[float, dict[int, float]]] = {}


def cohort_topic_accuracy(db: Session) -> dict[int, float]:
    """Platform-wide accuracy per topic, used as the comparison baseline. Up to five
    minutes old."""
    key = str(db.get_bind().url)
    known = _baseline.get(key)
    if known and time.monotonic() - known[0] < BASELINE_SECONDS:
        return known[1]
    rows = db.execute(
        select(
            TopicMastery.topic_id,
            func.sum(TopicMastery.statements_correct),
            func.sum(TopicMastery.statements_seen),
        ).group_by(TopicMastery.topic_id)
    ).all()
    baseline: dict[int, float] = {}
    for topic_id, correct, seen in rows:
        seen = float(seen or 0)
        if seen > 0:
            baseline[topic_id] = float(correct or 0) / seen
    _baseline[key] = (time.monotonic(), baseline)
    return baseline


def topic_insights(db: Session, user: User, locale: str = "ru") -> list[TopicInsight]:
    cohort = cohort_topic_accuracy(db)
    rows = list(
        db.scalars(select(TopicMastery).where(TopicMastery.user_id == user.id))
    )
    insights: list[TopicInsight] = []
    for row in rows:
        topic = row.topic or db.get(Topic, row.topic_id)
        if topic is None:
            continue
        insights.append(
            TopicInsight(
                topic_id=row.topic_id,
                slug=topic.slug,
                name=topic.name(locale),
                color=topic.color,
                accuracy=round(row.accuracy, 4),
                recent_accuracy=round(row.recent_accuracy, 4),
                cohort_accuracy=round(cohort.get(row.topic_id), 4)
                if row.topic_id in cohort
                else None,
                statements_seen=row.statements_seen,
                questions_seen=row.questions_seen,
                avg_seconds=round(row.avg_seconds, 1),
            )
        )
    insights.sort(key=lambda i: i.accuracy)
    return insights


def strengths_and_weaknesses(
    insights: list[TopicInsight], min_statements: int = 8, count: int = 3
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
    statements_seen: int = 0
    statements_correct: int = 0
    total_points: float = 0.0
    possible_points: float = 0.0
    best_percent: float = 0.0
    avg_percent: float = 0.0
    best_rank: int | None = None
    rating: int = 1200
    peak_rating: int = 1200
    streak_days: int = 0
    rating_history: list[dict] = field(default_factory=list)
    percent_history: list[dict] = field(default_factory=list)

    @property
    def accuracy(self) -> float:
        return self.statements_correct / self.statements_seen if self.statements_seen else 0.0


def participant_summary(db: Session, user: User) -> ParticipantSummary:
    summary = ParticipantSummary(
        rating=user.rating, peak_rating=user.peak_rating, streak_days=user.streak_days
    )

    attempts = list(
        db.scalars(
            select(Attempt)
            .where(Attempt.user_id == user.id, MARKED)
            .order_by(Attempt.submitted_at)
            .options(lazyload(Attempt.answers))
        )
    )
    summary.attempts = len(attempts)
    percents = []
    for attempt in attempts:
        summary.total_points += attempt.raw_score
        summary.possible_points += attempt.max_score
        percents.append(attempt.percent)
        if attempt.rank is not None:
            summary.best_rank = (
                attempt.rank if summary.best_rank is None else min(summary.best_rank, attempt.rank)
            )
        summary.percent_history.append(
            {
                "at": attempt.submitted_at.isoformat() if attempt.submitted_at else None,
                "percent": round(attempt.percent, 2),
                "exam": attempt.exam.title if attempt.exam else "",
            }
        )

    if percents:
        summary.best_percent = round(max(percents), 2)
        summary.avg_percent = round(statistics.fmean(percents), 2)

    mastery = list(db.scalars(select(TopicMastery).where(TopicMastery.user_id == user.id)))
    summary.statements_seen = sum(m.statements_seen for m in mastery)
    summary.statements_correct = sum(m.statements_correct for m in mastery)
    summary.questions_answered = sum(m.questions_seen for m in mastery)

    changes = list(
        db.scalars(
            select(RatingChange)
            .where(RatingChange.user_id == user.id)
            .order_by(RatingChange.at)
        )
    )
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


def activity_calendar(db: Session, user: User, days: int = 119) -> list[dict]:
    """A Khan-Academy-style contribution grid for the last ~17 weeks."""
    today = utcnow().date()
    start = today - timedelta(days=days)
    rows = {
        row.day: row
        for row in db.scalars(
            select(DailyActivity).where(
                DailyActivity.user_id == user.id, DailyActivity.day >= start
            )
        )
    }
    out = []
    for offset in range(days + 1):
        day = start + timedelta(days=offset)
        row = rows.get(day)
        count = row.questions_answered if row else 0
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
    answers = db.scalars(
        select(AttemptAnswer)
        .join(Attempt, Attempt.id == AttemptAnswer.attempt_id)
        .where(Attempt.user_id == user.id, MARKED)
        .order_by(AttemptAnswer.id.desc())
        .limit(400)
    )
    misses: dict[int, dict] = {}
    for answer in answers:
        wrong = sum(1 for hit in (answer.per_statement_correct or {}).values() if not hit)
        if not wrong:
            continue
        entry = misses.setdefault(
            answer.question_id,
            {"question_id": answer.question_id, "wrong": 0, "seen": 0, "attempt_id": answer.attempt_id},
        )
        entry["wrong"] += wrong
        entry["seen"] += len(answer.per_statement_correct or {})
    ranked = sorted(misses.values(), key=lambda e: -e["wrong"])[:limit]
    for entry in ranked:
        entry["accuracy"] = round(1 - entry["wrong"] / entry["seen"], 3) if entry["seen"] else 0.0
    return ranked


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
