"""Closing exams, and keeping the figures of an exam up to date, in the background.

Closing an exam of 20,000 students takes minutes, so a page only asks for it: the request is
a row in `exam_closings`. A thread takes it under a lease and does it step by step. Every
step can be repeated, so if the process dies, the next one starts the closing again.

Exams that nobody closes by hand still need ranks and statistics when their results appear.
The same thread computes them once the exam is over, and again when marks have changed.
"""
from __future__ import annotations

import logging
import threading
from datetime import timedelta

from sqlalchemy import exists, or_, select, update
from sqlalchemy.orm import Session, lazyload

from app.config import settings
from app.db import utcnow
from app.models.analytics import ExamClosing, ExamStatistics
from app.models.attempt import Attempt
from app.models.enums import AttemptStatus, ExamMode, ExamStatus
from app.models.exam import Exam
from app.services import exam_engine, stats

log = logging.getLogger("nbo")

LEASE = timedelta(minutes=5)
MAX_TRIES = 3
REFRESH = timedelta(minutes=5)
IDLE_SECONDS = 15.0
SWEEP_AFTER = timedelta(seconds=90)
SWEEP_AT_ONCE = 100

_stop = threading.Event()
_wake = threading.Event()


class Stopped(BaseException):
    """The process is told to stop. Not an Exception: nothing on the way may swallow it."""


# --------------------------------------------------------------------------- #
# Closing by hand
# --------------------------------------------------------------------------- #
def latest(db: Session, exam_id: int) -> ExamClosing | None:
    return db.scalars(
        select(ExamClosing).where(ExamClosing.exam_id == exam_id).order_by(ExamClosing.id.desc())
    ).first()


def request(db: Session, exam: Exam, apply_ratings: bool, user_id: int | None) -> ExamClosing:
    """Ask for an exam to be closed. The caller commits, and then calls `wake`."""
    db.execute(select(Exam.id).where(Exam.id == exam.id).with_for_update())
    job = latest(db, exam.id)
    if job is None or job.finished_at is not None:
        job = ExamClosing(
            exam_id=exam.id, apply_ratings=apply_ratings, requested_by_id=user_id,
            requested_at=utcnow(),
        )
        db.add(job)
        db.flush()
    if not settings.closing_workers:
        run(db, job)
    return job


def run(db: Session, job: ExamClosing) -> None:
    """Do a closing. Commits after each step."""
    job_id = job.id

    def step(name: str) -> None:
        db.commit()
        if _stop.is_set():
            raise Stopped
        db.execute(
            update(ExamClosing).where(ExamClosing.id == job_id)
            .values(step=name, lease_until=utcnow() + LEASE)
        )
        db.commit()

    try:
        report = exam_engine.finalise_exam(
            db, db.get(Exam, job.exam_id), apply_ratings=job.apply_ratings, step=step,
            # If the process died every time, it may have been this step that needs the most memory.
            compare=job.tries <= MAX_TRIES,
        )
        job.report = vars(report)
        job.finished_at, job.error = utcnow(), None
        db.commit()
    except Stopped:
        # Every step can be repeated: the next process begins again, now and not when the lease ends.
        db.rollback()
        db.execute(
            update(ExamClosing).where(ExamClosing.id == job_id)
            .values(lease_until=None, tries=ExamClosing.tries - 1)
        )
        db.commit()
    except Exception:
        db.rollback()
        log.exception("could not close exam %s", job.exam_id)
        job = db.get(ExamClosing, job_id, populate_existing=True)
        job.error = "failed"
        if job.tries >= MAX_TRIES or not settings.closing_workers:
            job.finished_at = utcnow()
        else:
            job.lease_until = utcnow() + timedelta(seconds=30 * job.tries)
        db.commit()


def close_next(db: Session) -> bool:
    """Take a closing that waits, or whose worker died, and do it."""
    now = utcnow()
    free = (
        ExamClosing.finished_at.is_(None),
        or_(ExamClosing.lease_until.is_(None), ExamClosing.lease_until < now),
    )
    job_id = db.scalar(select(ExamClosing.id).where(*free).order_by(ExamClosing.id).limit(1))
    if job_id is None:
        return False
    taken = db.execute(
        update(ExamClosing).where(ExamClosing.id == job_id, *free)
        .values(lease_until=now + LEASE, tries=ExamClosing.tries + 1)
        .execution_options(synchronize_session=False)
    ).rowcount
    db.commit()
    if taken:
        run(db, db.get(ExamClosing, job_id, populate_existing=True))
    return True


# --------------------------------------------------------------------------- #
# Sittings that nobody handed in
# --------------------------------------------------------------------------- #
def sweep_next(db: Session) -> bool:
    """Close sittings whose time is over and whose page did not do it: a flat battery, a lost
    connection. Not at once: the page does it itself, with the last answers."""
    late = list(db.scalars(
        select(Attempt)
        .join(Exam, Exam.id == Attempt.exam_id)
        .where(
            Exam.mode != ExamMode.PRACTICE, Attempt.status == AttemptStatus.IN_PROGRESS,
            Attempt.expires_at < utcnow() - SWEEP_AFTER,
        )
        .options(lazyload(Attempt.answers))
        .order_by(Attempt.id).limit(SWEEP_AT_ONCE)
        .with_for_update(skip_locked=True, of=Attempt)
    ))
    for attempt in late:
        exam_engine.submit_attempt(db, attempt, auto=True)
    db.commit()
    return len(late) == SWEEP_AT_ONCE


# --------------------------------------------------------------------------- #
# Figures that follow by themselves
# --------------------------------------------------------------------------- #
def refresh_next(db: Session) -> bool:
    """Bring the figures of one exam up to date, if there is one that needs it."""
    now = utcnow()
    over = Exam.closes_at < now
    visible = or_(
        over, Exam.status == ExamStatus.CLOSED, Exam.show_feedback_immediately.is_(True),
        Exam.results_visible_at <= now,
    )
    unfinished = exists().where(
        Attempt.exam_id == Exam.id, Attempt.status == AttemptStatus.IN_PROGRESS,
        Attempt.expires_at < now,
    )
    newly_marked = exists().where(
        Attempt.exam_id == Exam.id,
        Attempt.graded_at > ExamStatistics.computed_at,
    )
    never = exists().where(Attempt.exam_id == Exam.id, stats.MARKED)
    exam = db.scalars(
        select(Exam)
        .outerjoin(ExamStatistics, ExamStatistics.exam_id == Exam.id)
        .where(
            Exam.mode != ExamMode.PRACTICE,
            Exam.status.not_in([ExamStatus.DRAFT, ExamStatus.ARCHIVED]),
            visible,
            or_(
                unfinished & over,
                ExamStatistics.computed_at.is_(None) & never,
                (ExamStatistics.computed_at < now - REFRESH) & newly_marked,
            ),
            # A closing that is waiting or running will do it.
            ~exists().where(ExamClosing.exam_id == Exam.id, ExamClosing.finished_at.is_(None)),
        )
        .order_by(Exam.id)
        .limit(1)
        .with_for_update(skip_locked=True, of=Exam)
    ).first()
    if exam is None:
        db.rollback()
        return False
    for attempt in db.scalars(
        select(Attempt).where(
            Attempt.exam_id == exam.id, Attempt.status == AttemptStatus.IN_PROGRESS,
            Attempt.expires_at < now,
        ).limit(1000)
    ).all():
        exam_engine.submit_attempt(db, attempt, auto=True)
    stats.rank_attempts(db, exam)
    stats.compute_exam_statistics(db, exam)
    db.commit()
    return True


def figures_changed(db: Session, exam_id: int) -> None:
    """A decision about a sitting changed them. The caller commits."""
    db.execute(
        update(ExamStatistics).where(ExamStatistics.exam_id == exam_id).values(computed_at=None)
    )


# --------------------------------------------------------------------------- #
# The thread
# --------------------------------------------------------------------------- #
def wake() -> None:
    _wake.set()


def start(session_factory) -> threading.Thread:
    _stop.clear()

    def loop() -> None:
        while not _stop.is_set():
            busy = False
            for work in (close_next, sweep_next, refresh_next):
                try:
                    with session_factory() as db:
                        busy = work(db) or busy
                except Exception:
                    log.exception("closing exams: %s failed", work.__name__)
            if not busy:
                _wake.wait(IDLE_SECONDS)
                _wake.clear()

    thread = threading.Thread(target=loop, name="exam-closing", daemon=True)
    thread.start()
    return thread


def stop() -> None:
    _stop.set()
    _wake.set()
