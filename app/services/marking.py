"""Marks finished sittings in the background.

Submitting only closes a sitting. That it still has to be marked is written in the sitting
itself (`graded_at` is empty), and marking and clearing that happen in one transaction: if
the process dies half way, the sitting is simply still waiting. Rows are locked and skipped,
so several copies of the site share the work.
"""
from __future__ import annotations

import logging
import threading
import time

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.attempt import Attempt
from app.models.content import Question
from app.models.enums import AttemptStatus
from app.models.exam import Exam, ExamQuestion
from app.services import exam_engine, stats

log = logging.getLogger("nbo")

FINISHED = (
    AttemptStatus.SUBMITTED, AttemptStatus.EXPIRED, AttemptStatus.GRADED, AttemptStatus.VOIDED,
)
IDLE_SECONDS = 5.0
RETRY_SECONDS = 600.0

_stop = threading.Event()
_wake = threading.Event()
# Sittings that could not be marked, and when to try again. They must not hold up the rest.
_failed: dict[int, float] = {}


def mark_next(db: Session, paper: dict[int, list[Question]] | None = None) -> bool:
    """Mark the sitting that has waited longest. False if there is none."""
    now = time.monotonic()
    for attempt_id in [a for a, until in _failed.items() if until <= now]:
        del _failed[attempt_id]
    query = select(Attempt).where(Attempt.graded_at.is_(None), Attempt.submitted_at.is_not(None),
                                  Attempt.status.in_(FINISHED))
    if _failed:
        query = query.where(Attempt.id.not_in(list(_failed)))
    attempt = db.scalars(
        query.order_by(Attempt.submitted_at, Attempt.id).limit(1).with_for_update(skip_locked=True)
    ).first()
    if attempt is None:
        db.rollback()
        return False
    attempt_id = attempt.id
    try:
        if paper is not None and attempt.exam_id not in paper:
            # Held on to, so that the questions are read once and not for every student.
            paper.clear()
            paper[attempt.exam_id] = list(db.scalars(
                select(Question)
                .join(ExamQuestion, ExamQuestion.question_id == Question.id)
                .where(ExamQuestion.exam_id == attempt.exam_id)
            ))
        exam_engine.mark_attempt(db, attempt)
        db.commit()
    except Exception:
        db.rollback()
        _failed[attempt_id] = now + RETRY_SECONDS
        log.exception("could not mark attempt %s", attempt_id)
    return True


def count_next(db: Session) -> bool:
    """Compute the topic figures of one sitting that was marked without them: before issue #79,
    or by the version before while a new one was starting. False if there is none."""
    query = select(Attempt).where(
        Attempt.questions_answered.is_(None), Attempt.graded_at.is_not(None))
    if _failed:
        query = query.where(Attempt.id.not_in(list(_failed)))
    attempt = db.scalars(
        query.order_by(Attempt.id.desc()).limit(1).with_for_update(skip_locked=True)
    ).first()
    if attempt is None:
        db.rollback()
        return False
    attempt_id = attempt.id
    try:
        stats.record_topics(db, attempt)
        db.commit()
    except Exception:
        db.rollback()
        _failed[attempt_id] = time.monotonic() + RETRY_SECONDS
        log.exception("could not compute the topics of attempt %s", attempt_id)
    return True


def mark_exam(db: Session, exam: Exam, step=lambda name: None) -> int:
    """Mark whatever is still waiting in one exam, now. Returns how many could not be marked.

    `step` may commit; the background worker can work on the same exam at the same time.
    """
    waiting = list(db.scalars(
        select(Attempt.id).where(
            Attempt.exam_id == exam.id, Attempt.graded_at.is_(None), Attempt.status.in_(FINISHED)
        )
    ))
    broken = 0
    questions = [eq.question for eq in exam.questions] if waiting else []  # read once
    for number, attempt_id in enumerate(waiting, start=1):
        try:
            with db.begin_nested():
                exam_engine.mark_attempt(db, db.get(Attempt, attempt_id))
        except Exception:
            broken += 1
            log.exception("could not mark attempt %s", attempt_id)
        if number % 50 == 0:
            step("marking")
    del questions
    return broken


def wake() -> None:
    """A sitting has just been finished: do not wait for the next look. This reaches only the
    thread of this process; one in another process looks every few seconds anyway."""
    _wake.set()


def start(session_factory) -> threading.Thread:
    _stop.clear()

    def loop() -> None:
        while not _stop.is_set():
            busy = False
            try:
                with session_factory() as db:
                    paper: dict = {}
                    # A session for a hundred sittings, so that it does not grow for ever.
                    for _ in range(100):
                        busy = mark_next(db, paper) or count_next(db)
                        if not busy or _stop.is_set():
                            break
                        # Students who are still submitting go first.
                        time.sleep(0.01)
            except Exception:
                log.exception("marking: the worker failed")
                busy = False
            if not busy:
                _wake.wait(IDLE_SECONDS)
                _wake.clear()

    thread = threading.Thread(target=loop, name="marking", daemon=True)
    thread.start()
    return thread


def stop() -> None:
    _stop.set()
    _wake.set()
