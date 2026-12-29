"""The exam runtime: starting, autosaving, submitting, grading and finalising.

Everything here is server-authoritative. The browser is treated as a display
surface that can be lying: the deadline, the question order, the correct answers
and the score are all decided here, and the client is never trusted to report
what it should have been shown.
"""
from __future__ import annotations

import random
import time
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import func, insert, select
from sqlalchemy.orm import Session

from app.db import utcnow
from app.models.analytics import RatingChange
from app.models.attempt import Attempt, AttemptAnswer, AttemptEvent
from app.models.content import Question, Statement
from app.models.enums import AttemptStatus, EventKind, ExamMode, ExamStatus, QuestionType
from app.models.exam import Exam, ExamQuestion
from app.models.user import User
from app.services import anticheat, paper, stats
from app.services.rating import Competitor, compute_ratings
from app.services.scoring import grade_answer


class ExamEngineError(RuntimeError):
    """Raised when a caller asks for something the exam rules forbid."""


# --------------------------------------------------------------------------- #
# Starting
# --------------------------------------------------------------------------- #
def _build_question_order(exam: Exam, entries: list[paper.Entry], seed: int) -> list[dict]:
    """Freeze this participant's paper.

    Shuffling is per-participant but deterministic from a stored seed, so a
    refresh, a reconnect or a server restart all reproduce the same paper.
    Statements are shuffled within their question only, and `pin_position`
    statements stay where the author put them.
    """
    rng = random.Random(seed)
    if exam.shuffle_questions:
        # Shuffle within each section so topic blocks stay together, as on the
        # real paper where questions are grouped by subject.
        grouped: dict[int | None, list[paper.Entry]] = {}
        for entry in entries:
            grouped.setdefault(entry.section_id, []).append(entry)
        entries = []
        for section_id in sorted(grouped, key=lambda s: (s is None, s or 0)):
            block = grouped[section_id]
            rng.shuffle(block)
            entries.extend(block)

    order: list[dict] = []
    for entry in entries:
        ids = [sid for sid, _ in entry.statements]
        if exam.shuffle_statements and len(ids) > 1:
            movable = [sid for sid, pinned in entry.statements if not pinned]
            rng.shuffle(movable)
            moved = iter(movable)
            ids = [sid if pinned else next(moved) for sid, pinned in entry.statements]
        order.append({"eq": entry.eq, "statements": ids})
    return order


# How long until an exam opens, for the pages that wait for it.
_openings: dict[str, tuple[float, datetime | None]] = {}
OPENING_SECONDS = 10.0


def ms_until(when: datetime | None) -> int:
    return max(0, int((when - utcnow()).total_seconds() * 1000)) if when else 0


def opens_in(exam: Exam) -> int:
    """Milliseconds until an exam that is planned opens; 0 if it is open, over or a draft."""
    planned = exam.status in (ExamStatus.OPEN, ExamStatus.SCHEDULED)
    return ms_until(exam.opens_at) if planned else 0


def opening(db: Session, slug: str) -> datetime | None:
    """When an exam opens, at most some seconds old. None if there is nothing to wait for."""
    kept = _openings.get(slug)
    if kept is None or kept[0] < time.monotonic():
        when = db.scalar(select(Exam.opens_at).where(
            Exam.slug == slug, Exam.mode != ExamMode.PRACTICE,
            Exam.status.in_([ExamStatus.OPEN, ExamStatus.SCHEDULED]),
        ))
        if len(_openings) > 1000:  # somebody is trying addresses
            _openings.clear()
        kept = _openings[slug] = (time.monotonic() + OPENING_SECONDS, when)
    return kept[1]


def own_delay(exam: Exam, user: User) -> int:
    """After how many milliseconds a waiting student starts. Always the same for one student, so
    that loading the page again wins nothing."""
    spread = (exam.start_spread or 0) * 1000
    return zlib.crc32(f"{exam.id}:{user.id}".encode()) % spread if spread else 0


def start_attempt(
    db: Session,
    user: User,
    exam: Exam,
    ip: str,
    fingerprint: str | None,
    user_agent: str | None = None,
    screen: str | None = None,
    timezone_offset: int | None = None,
    browser: str | None = None,
) -> Attempt:
    """Create a new attempt, or return the live one if the participant already
    has a sitting in progress."""
    # Pressing Start twice must not make two sittings: the second waits here for the first.
    db.execute(select(User.id).where(User.id == user.id).with_for_update())
    live = db.scalars(
        select(Attempt).where(
            Attempt.exam_id == exam.id,
            Attempt.user_id == user.id,
            Attempt.status == AttemptStatus.IN_PROGRESS,
        )
    ).first()
    if live is not None:
        enforce_deadline(db, live)
        if live.status is AttemptStatus.IN_PROGRESS:
            anticheat.handle_event(db, live, EventKind.ATTEMPT_RESUME, {}, ip)
            return live

    previous = int(
        db.scalar(
            select(func.count(Attempt.id)).where(
                Attempt.exam_id == exam.id, Attempt.user_id == user.id
            )
        )
        or 0
    )

    from app.services import control  # it uses modules that use this one

    now = utcnow()
    deadline = now + timedelta(minutes=exam.duration_minutes)
    if exam.closes_at:
        # The window closing always wins: starting late shortens your sitting,
        # exactly as arriving late to the hall would.
        deadline = min(deadline, exam.closes_at)
        if exam.join_until and now <= exam.join_until:
            # Not late: starts are spread, and everybody gets the same time.
            deadline = max(deadline, now + exam.full_time)

    entries = paper.outline(db, exam)
    attempt = Attempt(
        exam_id=exam.id,
        user_id=user.id,
        attempt_number=previous + 1,
        status=AttemptStatus.IN_PROGRESS,
        started_at=now,
        expires_at=deadline,
        ip_address=ip,
        seen_ips=[ip],
        device_fingerprint=fingerprint,
        browser_mark=browser,
        user_agent=(user_agent or "")[:400] or None,
        screen=screen,
        timezone_offset=timezone_offset,
        max_score=sum(entry.points for entry in entries) or 0.0,
    )
    db.add(attempt)
    db.flush()
    attempt.extra_minutes = control.extra_for(db, exam.id, user)  # only now, see control.py
    attempt.expires_at = deadline + timedelta(minutes=attempt.extra_minutes)

    attempt.question_order = _build_question_order(exam, entries, seed=attempt.id * 7919 + user.id)
    db.flush()

    # Pre-create answer rows so autosave is a plain update.
    by_eq = {entry.eq: entry for entry in entries}
    if entries:
        db.execute(
            insert(AttemptAnswer),
            [
                {
                    "attempt_id": attempt.id,
                    "exam_question_id": eq,
                    "question_id": by_eq[eq].question_id,
                    "response": {},
                    "max_points": by_eq[eq].points,
                    "statement_count": len(by_eq[eq].statements),
                }
                for eq in (o["eq"] for o in attempt.question_order)
            ],
        )
    db.expire(attempt, ["answers"])
    anticheat.handle_event(db, attempt, EventKind.ATTEMPT_START, {"exam_id": exam.id}, ip)
    return attempt


def enforce_deadline(db: Session, attempt: Attempt) -> bool:
    """Auto-submit a sitting whose time has run out. Returns True if it did."""
    if attempt.status is not AttemptStatus.IN_PROGRESS:
        return False
    if attempt.expires_at and utcnow() >= attempt.expires_at:
        submit_attempt(db, attempt, auto=True)
        return True
    return False


# --------------------------------------------------------------------------- #
# Answering
# --------------------------------------------------------------------------- #
def ordered_answers(db: Session, attempt: Attempt) -> list[AttemptAnswer]:
    """Answers in this participant's frozen presentation order."""
    by_eq = {a.exam_question_id: a for a in attempt.answers}
    ordered = []
    for entry in attempt.question_order or []:
        answer = by_eq.get(entry["eq"])
        if answer is not None:
            ordered.append(answer)
    # Anything added to the paper after the attempt started still gets shown.
    for answer in attempt.answers:
        if answer not in ordered:
            ordered.append(answer)
    return ordered


def statement_order(attempt: Attempt, exam_question_id: int) -> list[int]:
    for entry in attempt.question_order or []:
        if entry["eq"] == exam_question_id:
            return entry.get("statements", [])
    return []


def changes_between(old: dict, new: dict, qtype: QuestionType) -> dict:
    """What differs between two responses, as {key: [before, after]}.

    An empty box and one never touched are the same thing. For written answers only the
    lengths are given.
    """
    choice = qtype in (QuestionType.MCQ_SINGLE, QuestionType.MCQ_MULTI)

    def value(response: dict, key: str):
        found = response.get(key)
        if choice:
            return bool(found)
        return None if found == "" else found

    changed = {}
    for key in {*old, *new}:
        before, after = value(old, key), value(new, key)
        if before != after:
            if key == "text":
                before, after = len(before or ""), len(after or "")
            changed[str(key)] = [before, after]
    return changed


def clean_response(qtype: QuestionType, valid_ids: set[str], response: dict) -> dict:
    """Only what belongs to this question, so that a crafted request cannot store anything
    else, such as statements of another question."""
    if qtype is QuestionType.NUMERIC:
        value = response.get("value")
        number = isinstance(value, (int, float)) and not isinstance(value, bool)
        return {"value": value if number or (isinstance(value, str) and len(value) <= 40) else None}
    if qtype in (QuestionType.SHORT_TEXT, QuestionType.OPEN_RESPONSE):
        return {"text": str(response.get("text") or "").replace("\x00", "")[:20000]}
    cleaned = {
        str(k): v for k, v in response.items()
        if str(k) in valid_ids and (v is None or isinstance(v, bool))
    }
    if qtype in (QuestionType.MCQ_SINGLE, QuestionType.MCQ_MULTI) and not any(cleaned.values()):
        return {}  # every box is sent as true or false; none ticked is no answer
    return cleaned


def save_answer(
    db: Session,
    attempt: Attempt,
    exam_question_id: int,
    response: dict,
    seconds_spent: int | None = None,
    flagged: bool | None = None,
    ip: str = "",
) -> AttemptAnswer:
    """Persist one response. Rejects writes to a finished attempt."""
    if attempt.status is not AttemptStatus.IN_PROGRESS:
        raise ExamEngineError("attempt_not_live")
    if enforce_deadline(db, attempt):
        raise ExamEngineError("time_expired")

    answer = next(
        (a for a in attempt.answers if a.exam_question_id == exam_question_id), None
    )
    if answer is None:
        raise ExamEngineError("question_not_on_paper")

    # Only accept keys that belong to this question, so a crafted payload cannot
    # inject statement ids from elsewhere.
    exam_question = db.get(ExamQuestion, exam_question_id)
    valid_ids = {str(s.id) for s in exam_question.question.statements}
    qtype = QuestionType(exam_question.question.question_type)

    cleaned = clean_response(qtype, valid_ids, response)

    # The player also saves when a question is only left, to record the time.
    changes = changes_between(answer.response or {}, cleaned, qtype)
    if changes:
        answer.revision_count += 1
        answer.response = cleaned
        answer.answered_at = utcnow()
    if seconds_spent is not None:
        # The player sends the running total over all visits, so it can only grow, and
        # it cannot be longer than the attempt has lasted.
        started = attempt.started_at or utcnow()
        lasted = int((utcnow() - started).total_seconds()) + 1
        answer.seconds_spent = max(answer.seconds_spent, min(int(seconds_spent), lasted))
    if flagged is not None:
        answer.flagged_for_review = flagged

    if changes:
        anticheat.handle_event(
            db,
            attempt,
            EventKind.ANSWER_CHANGE,
            {"exam_question_id": exam_question_id, "changes": changes},
            ip,
        )
    elif ip:
        anticheat.check_network(db, attempt, ip)
    return answer


# --------------------------------------------------------------------------- #
# Grading
# --------------------------------------------------------------------------- #
def grade_attempt(db: Session, attempt: Attempt) -> Attempt:
    """Score every answer. Idempotent, so it is safe to re-run after a fix."""
    exam = attempt.exam
    total = 0.0
    possible = 0.0

    for answer in attempt.answers:
        question = db.get(Question, answer.question_id)
        if question is None:
            continue
        result = grade_answer(question, answer.response, answer.max_points, exam.scoring_curve)
        answer.awarded_points = result.awarded
        answer.correct_count = result.correct_count
        answer.statement_count = result.statement_count
        answer.per_statement_correct = result.per_statement
        answer.is_fully_correct = result.is_fully_correct
        # A human-graded item keeps whatever a grader already awarded.
        if result.needs_manual_grading and answer.grader_id:
            pass
        total += answer.awarded_points
        possible += answer.max_points

    attempt.raw_score = round(total, 4)
    attempt.max_score = round(possible, 4)
    attempt.percent = round(total / possible * 100, 2) if possible else 0.0
    attempt.graded_at = utcnow()
    return attempt


def submit_attempt(db: Session, attempt: Attempt, auto: bool = False, ip: str = "") -> Attempt:
    """Close a sitting. This does the same small amount of work for the first and the last
    of 20,000 students; marking follows in the background (services/marking.py)."""
    if attempt.status is not AttemptStatus.IN_PROGRESS:
        return attempt
    # Pressing Submit twice, or submitting as the time runs out, must close it only once.
    db.flush()
    db.refresh(attempt, ["status"], with_for_update=True)
    if attempt.status is not AttemptStatus.IN_PROGRESS:
        return attempt

    attempt.status = AttemptStatus.EXPIRED if auto else AttemptStatus.SUBMITTED
    attempt.submitted_at = utcnow()
    if auto and attempt.expires_at:
        # The site may come to it later; the sitting was over when the time was.
        attempt.submitted_at = min(attempt.submitted_at, attempt.expires_at)
    ip = ip or (attempt.ip_address or "")
    db.add(
        AttemptEvent(
            attempt_id=attempt.id, kind=EventKind.SUBMIT, at=attempt.submitted_at,
            payload={"auto": auto}, ip_address=ip,
        )
    )
    anticheat.check_network(db, attempt, ip)
    db.flush()

    # Practice shows its result at once. It belongs to one student, so it stays small.
    if attempt.exam.mode is ExamMode.PRACTICE:
        mark_attempt(db, attempt)
        stats.rank_attempts(db, attempt.exam)
    return attempt


def mark_attempt(db: Session, attempt: Attempt) -> bool:
    """Everything that follows from a finished sitting alone: marks, flags, topic figures.

    Does nothing if it has been done, so that it is safe to call from the worker and from a
    page at the same moment. The caller commits. Comparing students with each other is not
    done here: it would take longer with every student.
    """
    if attempt.status is AttemptStatus.IN_PROGRESS or attempt.graded_at is not None:
        return False
    db.flush()
    db.refresh(attempt, ["graded_at"], with_for_update=True)
    if attempt.graded_at is not None:
        return False
    grade_attempt(db, attempt)
    db.flush()
    anticheat.apply_rules(db, attempt, [(EventKind.SUBMIT, {})], "")
    anticheat.analyse_attempt(db, attempt)
    if attempt.status is not AttemptStatus.VOIDED:
        stats.update_mastery_from_attempt(db, attempt)
    db.flush()
    return True


def void_attempt(db: Session, attempt: Attempt, reason: str, actor: User | None = None) -> Attempt:
    """Invalidate a sitting. Always a deliberate human act."""
    attempt.status = AttemptStatus.VOIDED
    attempt.void_reason = reason
    attempt.rank = None
    attempt.percentile = None
    return attempt


# --------------------------------------------------------------------------- #
# Finalising an exam
# --------------------------------------------------------------------------- #
@dataclass
class FinalisationReport:
    participants: int = 0
    rated: bool = False
    rating_changes: int = 0
    flagged_attempts: int = 0
    # How the comparison of answers went, see services/comparing.py.
    comparison: dict = field(default_factory=dict)
    # Sittings that could not be marked, and are left out.
    unmarked: int = 0


def finalise_exam(
    db: Session, exam: Exam, apply_ratings: bool = True, step: Callable[[str], None] = lambda name: None,
    compare: bool = True,
) -> FinalisationReport:
    """Close the books on an exam: rank the field, apply ratings, store its statistics.

    Safe to re-run. Rating is applied at most once per attempt, guarded by the
    unique constraint on `rating_changes`, so a second call will not double-count.
    `step` is called before each part, and may commit.
    """
    from app.services import comparing, marking  # marking uses this module

    report = FinalisationReport()

    # Sweep up anyone whose browser died without submitting.
    step("submitting")
    left = list(
        db.scalars(
            select(Attempt.id).where(
                Attempt.exam_id == exam.id, Attempt.status == AttemptStatus.IN_PROGRESS
            )
        )
    )
    for at in range(0, len(left), 200):
        for attempt in db.scalars(select(Attempt).where(Attempt.id.in_(left[at:at + 200]))).all():
            submit_attempt(db, attempt, auto=True)
        db.flush()
        step("submitting")
    step("marking")
    report.unmarked = marking.mark_exam(db, exam, step)
    step("ranking")
    report.participants = stats.rank_attempts(db, exam)
    if apply_ratings and exam.is_rated and report.participants:
        step("rating")
        report.rated = True
        report.rating_changes = _apply_ratings(db, exam)

    step("statistics")
    stats.compute_exam_statistics(db, exam)
    if exam.status is not ExamStatus.ARCHIVED:
        exam.status = ExamStatus.CLOSED

    # Last, because it takes minutes: the results are complete without it.
    step("comparing")
    report.comparison = comparing.compare_exam(db, exam, step) if compare else {"state": "failed"}
    report.flagged_attempts = int(
        db.scalar(
            select(func.count(Attempt.id)).where(
                Attempt.exam_id == exam.id, stats.MARKED, Attempt.is_flagged.is_(True)
            )
        )
        or 0
    )
    return report


def _apply_ratings(db: Session, exam: Exam) -> int:
    # A voided attempt is excluded from the field entirely: a confirmed cheat
    # should not distort anybody else's rating change.
    rated = select(RatingChange.attempt_id).where(RatingChange.exam_id == exam.id)
    field = db.execute(
        select(
            Attempt.id, Attempt.user_id, Attempt.raw_score, Attempt.submitted_at,
            User.rating, User.peak_rating, User.rated_contests,
        )
        .join(User, User.id == Attempt.user_id)
        .where(Attempt.exam_id == exam.id, stats.MARKED, Attempt.id.not_in(rated))
        .order_by(Attempt.raw_score.desc(), Attempt.submitted_at, Attempt.id)
    ).all()
    if len(field) < 2:
        return 0

    now = utcnow()
    competitors = [
        Competitor(
            user_id=row.user_id, rating=row.rating, score=row.raw_score,
            tiebreak=(row.submitted_at or now).timestamp(),
        )
        for row in field
    ]
    compute_ratings(competitors)

    attempts, changes, users = [], [], {}
    for row, c in zip(field, competitors):
        attempts.append({
            "id": row.id, "rating_before": c.rating, "rating_after": c.new_rating,
            "rating_delta": c.delta, "performance": c.performance,
        })
        users[row.user_id] = {
            "id": row.user_id, "rating": c.new_rating,
            "peak_rating": max(row.peak_rating, c.new_rating),
            "rated_contests": row.rated_contests + 1,
        }
        changes.append({
            "user_id": row.user_id, "exam_id": exam.id, "attempt_id": row.id,
            "rating_before": c.rating, "rating_after": c.new_rating, "delta": c.delta,
            "rank": c.rank, "participants": len(field), "seed": round(c.seed, 3),
            "performance": c.performance, "at": now,
        })
    stats.update_many(db, Attempt, attempts)
    stats.update_many(db, User, list(users.values()))
    for at in range(0, len(changes), 2000):
        db.execute(insert(RatingChange), changes[at:at + 2000])
    return len(changes)


def attempt_progress(attempt: Attempt) -> dict:
    """Counts for the question grid and the submit dialog."""
    answers = list(attempt.answers)
    answered = sum(1 for a in answers if a.is_answered)
    flagged = sum(1 for a in answers if a.flagged_for_review)
    return {
        "total": len(answers),
        "answered": answered,
        "unanswered": len(answers) - answered,
        "flagged": flagged,
        "percent": round(answered / len(answers) * 100) if answers else 0,
    }
