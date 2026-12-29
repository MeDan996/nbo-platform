"""The control panel for the day of an exam: more time, reopening, announcements, live numbers.

**More time.** `ExamExtraTime` says who gets how much; `Attempt.extra_minutes` says how much of it
is in the deadline already. `apply_extra` brings the two together and can be repeated in any
order, so a process that dies half way does no harm. Nobody is missed who starts in the same
moment: giving time locks the exam's row, and a new sitting holds a share of that lock (through
its foreign key) before it reads what applies to it. The lock is given back before sittings are
changed, because saving holds a sitting and may then need the exam.

**Results wait** for the last student: extra time can go beyond `closes_at`, and the answers must
not appear while somebody is still writing. `Exam.latest_end` holds them back.
"""
from __future__ import annotations

import threading
import time
from datetime import timedelta

from sqlalchemy import Integer, and_, case, cast, exists, func, or_, select, update
from sqlalchemy.orm import Session, lazyload

from app.db import utcnow
from app.models.analytics import AttemptMetrics, ExamClosing
from app.models.attempt import Attempt
from app.models.control import AttemptPresence, ExamAlert, ExamExtraTime, ExamNotice, SiteMinute
from app.models.enums import AttemptStatus, ExamMode, ExamStatus
from app.models.exam import Exam
from app.models.user import School, User
from app.services import closing, stats

MOST_MINUTES = 600
ACTIVE = timedelta(seconds=120)  # the exam page speaks up about every 30 seconds
NOTICE_SECONDS = 10.0  # how long a process may not know of a new announcement
NUMBERS_SECONDS = 5.0

WRITING = Attempt.status == AttemptStatus.IN_PROGRESS


class ControlError(ValueError):
    """The message is a key of the texts."""


# --------------------------------------------------------------------------- #
# More time
# --------------------------------------------------------------------------- #
def _applies(user_id, school_id):
    return or_(
        ExamExtraTime.user_id == user_id,
        ExamExtraTime.school_id == school_id,
        and_(ExamExtraTime.user_id.is_(None), ExamExtraTime.school_id.is_(None)),
    )


def extra_for(db: Session, exam_id: int, user: User) -> int:
    """Minutes for somebody who starts now. Call it after the sitting was inserted."""
    return int(db.scalar(
        select(func.coalesce(func.sum(ExamExtraTime.minutes), 0))
        .where(ExamExtraTime.exam_id == exam_id, _applies(user.id, user.school_id))
    ))


def _take_turns(db: Session, exam_id: int) -> None:
    """Two organisers must not change the time of one exam at once: each could wait for rows of
    the other for ever. Until the end of the transaction; always the first lock taken."""
    if db.get_bind().dialect.name == "postgresql":
        db.execute(select(func.pg_advisory_xact_lock(70, exam_id)))


def give_time(
    db: Session, exam: Exam, minutes: int, by: User,
    user: User | None = None, school: School | None = None, reason: str = "",
) -> tuple[ExamExtraTime, int]:
    """Returns the entry and how many running sittings got longer. Commits."""
    if exam.mode is ExamMode.PRACTICE or exam.status in (ExamStatus.CLOSED, ExamStatus.ARCHIVED):
        raise ControlError("live.error_over")
    if not 1 <= minutes <= MOST_MINUTES:
        raise ControlError("live.error_minutes")
    _take_turns(db, exam.id)
    db.execute(select(Exam.id).where(Exam.id == exam.id).with_for_update())
    entry = ExamExtraTime(
        exam_id=exam.id, user_id=user.id if user else None, school_id=school.id if school else None,
        minutes=minutes, reason=reason.strip()[:300] or None, given_by_id=by.id,
    )
    db.add(entry)
    db.commit()
    return entry, apply_extra(db, exam)


def take_time_back(db: Session, exam: Exam, entry: ExamExtraTime) -> int:
    """For a mistake. Commits."""
    _take_turns(db, exam.id)
    db.execute(select(Exam.id).where(Exam.id == exam.id).with_for_update())
    db.delete(entry)
    db.commit()
    return apply_extra(db, exam)


def apply_extra(db: Session, exam: Exam) -> int:
    """Bring the deadlines of the running sittings in line with what was given. Commits."""
    _take_turns(db, exam.id)
    due = (
        select(func.coalesce(func.sum(ExamExtraTime.minutes), 0))
        .join(User, User.id == Attempt.user_id)
        .where(ExamExtraTime.exam_id == Attempt.exam_id, _applies(User.id, User.school_id))
        .correlate(Attempt).scalar_subquery()
    )
    where = (Attempt.exam_id == exam.id, WRITING, Attempt.extra_minutes != due)
    if db.get_bind().dialect.name == "postgresql":
        changed = len(db.execute(
            update(Attempt).where(*where)
            .values(
                expires_at=Attempt.expires_at
                + func.make_interval(0, 0, 0, 0, 0, cast(due - Attempt.extra_minutes, Integer)),
                extra_minutes=due,
            )
            .returning(Attempt.id).execution_options(synchronize_session=False)
        ).all())
    else:  # SQLite, in tests only. After a change here try Postgres by hand as well.
        rows = db.execute(select(Attempt.id, Attempt.expires_at, Attempt.extra_minutes, due).where(*where)).all()
        for attempt_id, end, had, has in rows:
            db.execute(
                update(Attempt).where(Attempt.id == attempt_id)
                .values(expires_at=end + timedelta(minutes=has - had), extra_minutes=has)
                .execution_options(synchronize_session=False)
            )
        changed = len(rows)
    set_latest_end(db, exam)
    db.commit()
    db.expire_all()
    _forget(exam.id)
    return changed


def set_latest_end(db: Session, exam: Exam) -> None:
    """Until when somebody may still be writing, if that is later than the exam closes. To be
    called when extra time, a reopened sitting or the dates of the exam change it."""
    db.flush()
    last = db.scalar(select(func.max(Attempt.expires_at)).where(Attempt.exam_id == exam.id, WRITING))
    if exam.closes_at:
        def most(*conditions) -> int:
            per_group = (
                select(func.sum(ExamExtraTime.minutes).label("sum"))
                .where(ExamExtraTime.exam_id == exam.id, *conditions)
                .group_by(ExamExtraTime.user_id, ExamExtraTime.school_id).subquery()
            )
            return int(db.scalar(select(func.max(per_group.c.sum))) or 0)

        extra = (
            most(ExamExtraTime.user_id.is_(None), ExamExtraTime.school_id.is_(None))
            + most(ExamExtraTime.school_id.is_not(None)) + most(ExamExtraTime.user_id.is_not(None))
        )
        end = max(exam.closes_at, exam.full_time_end or exam.closes_at) + timedelta(minutes=extra)
        last = max(end, last) if last else end
        if last <= exam.closes_at:
            last = None
    exam.latest_end = last
    db.flush()


def still_writing(db: Session, exam_id: int) -> int:
    return int(db.scalar(select(func.count(Attempt.id)).where(
        Attempt.exam_id == exam_id, WRITING, Attempt.expires_at > utcnow())) or 0)


# --------------------------------------------------------------------------- #
# Reopening
# --------------------------------------------------------------------------- #
def reopen(db: Session, attempt: Attempt, minutes: int) -> None:
    """Let a student go on who has handed in, or whose time ran out. The caller commits."""
    exam = attempt.exam
    if not 1 <= minutes <= MOST_MINUTES:
        raise ControlError("live.error_minutes")
    db.flush()
    db.refresh(attempt, with_for_update=True)
    if attempt.status not in (AttemptStatus.SUBMITTED, AttemptStatus.EXPIRED, AttemptStatus.GRADED):
        raise ControlError("live.error_not_finished")
    if exam.mode is ExamMode.PRACTICE or exam.status in (ExamStatus.CLOSED, ExamStatus.ARCHIVED) or db.scalar(
        select(exists().where(ExamClosing.exam_id == exam.id))
    ):
        raise ControlError("live.error_over")
    if exam.results_released():
        raise ControlError("live.error_released")  # the student may have seen the answers
    if db.scalar(select(exists().where(
        Attempt.exam_id == exam.id, Attempt.user_id == attempt.user_id, WRITING))):
        raise ControlError("live.error_other_running")

    if attempt.graded_at is not None:
        stats.update_mastery_from_attempt(db, attempt, undo=True)
    db.query(AttemptMetrics).filter_by(attempt_id=attempt.id).delete(synchronize_session=False)
    attempt.status = AttemptStatus.IN_PROGRESS
    attempt.submitted_at = attempt.graded_at = attempt.rank = attempt.percentile = None
    attempt.raw_score = attempt.percent = 0.0
    attempt.expires_at = utcnow() + timedelta(minutes=minutes)
    set_latest_end(db, exam)
    closing.figures_changed(db, exam.id)
    _forget(exam.id)


# --------------------------------------------------------------------------- #
# Announcements
# --------------------------------------------------------------------------- #
_notices: dict[int, tuple[float, list[dict]]] = {}


def notices(db: Session, exam_id: int) -> list[dict]:
    """Those that students see now. Kept in memory: every save asks for them."""
    kept = _notices.get(exam_id)
    now = time.monotonic()
    if kept is None or kept[0] < now:
        rows = db.execute(
            select(ExamNotice.id, ExamNotice.texts)
            .where(ExamNotice.exam_id == exam_id, ExamNotice.withdrawn_at.is_(None))
            .order_by(ExamNotice.id)
        )
        kept = _notices[exam_id] = (now + NOTICE_SECONDS, [{"id": r.id, "texts": r.texts} for r in rows])
    return kept[1]


def announce(db: Session, exam: Exam, texts: dict[str, str], by: User) -> ExamNotice:
    """The caller commits, and then calls `forget_notices`."""
    texts = {locale: text.strip()[:1000] for locale, text in texts.items() if text.strip()}
    if not texts:
        raise ControlError("live.error_empty")
    notice = ExamNotice(exam_id=exam.id, texts=texts, written_by_id=by.id)
    db.add(notice)
    db.flush()
    return notice


def forget_notices(exam_id: int) -> None:
    _notices.pop(exam_id, None)


# --------------------------------------------------------------------------- #
# Live numbers
# --------------------------------------------------------------------------- #
_numbers: dict[int, tuple[float, dict]] = {}
_one_at_a_time = threading.Lock()


def _forget(exam_id: int) -> None:
    _numbers.pop(exam_id, None)


def forget() -> None:
    """For tests."""
    _numbers.clear()
    _notices.clear()


def numbers(db: Session, exam: Exam) -> dict:
    """What the panel shows. Computed at most every few seconds, however many people look."""
    with _one_at_a_time:
        kept = _numbers.get(exam.id)
        if kept is None or kept[0] < time.monotonic():
            counted = _count(db, exam)
            kept = _numbers[exam.id] = (time.monotonic() + NUMBERS_SECONDS, counted)
        return kept[1]


def schools(db: Session, exam_id: int, now) -> list[dict]:
    """How many are writing in each school, and how many of them were not heard of lately."""
    active = _is_active(now)
    rows = db.execute(
        select(School.id, School.name, func.count(Attempt.id), func.sum(case((active, 1), else_=0)))
        .select_from(Attempt)
        .join(User, User.id == Attempt.user_id)
        .outerjoin(School, School.id == User.school_id)
        .outerjoin(AttemptPresence, AttemptPresence.attempt_id == Attempt.id)
        .where(Attempt.exam_id == exam_id, WRITING, Attempt.expires_at > now)
        .group_by(School.id, School.name)
    )
    return [
        {"id": r[0], "name": r[1], "writing": r[2], "silent": r[2] - int(r[3] or 0)} for r in rows
    ]


def _is_active(now):
    # Somebody who has just started has not been heard of yet.
    return or_(AttemptPresence.seen_at > now - ACTIVE, Attempt.started_at > now - ACTIVE)


def site(db: Session, now, minutes: int = 5) -> dict:
    """How the site has answered in the last minutes, over all its processes."""
    row = db.execute(
        select(func.sum(SiteMinute.requests), func.sum(SiteMinute.errors), func.sum(SiteMinute.refused),
               func.sum(SiteMinute.slow), func.sum(SiteMinute.seconds))
        .where(SiteMinute.kind == "save", SiteMinute.minute > now - timedelta(minutes=minutes + 1))
    ).one()
    requests, errors, refused, slow = (int(v or 0) for v in row[:4])
    return {
        "saves": requests, "errors": errors, "refused": refused, "slow": slow,
        "mean_ms": round(float(row[4] or 0) / requests * 1000) if requests else None,
    }


def _count(db: Session, exam: Exam) -> dict:
    now = utcnow()
    by_status = dict(db.execute(
        select(Attempt.status, func.count(Attempt.id)).where(Attempt.exam_id == exam.id).group_by(Attempt.status)
    ).all())
    groups = schools(db, exam.id, now)
    writing = sum(g["writing"] for g in groups)
    silent = sum(g["silent"] for g in groups)
    running = by_status.get(AttemptStatus.IN_PROGRESS, 0)
    last = db.scalar(select(func.max(Attempt.expires_at)).where(Attempt.exam_id == exam.id, WRITING))
    quiet = [g for g in groups if g["silent"] and g["id"] is not None]
    return {
        "at": now.isoformat(),
        "started": sum(by_status.values()),
        "writing": writing, "active": writing - silent, "silent": silent,
        # Their time is over, and their page has not handed in.
        "overdue": running - writing,
        "submitted": by_status.get(AttemptStatus.SUBMITTED, 0) + by_status.get(AttemptStatus.GRADED, 0),
        "expired": by_status.get(AttemptStatus.EXPIRED, 0),
        "voided": by_status.get(AttemptStatus.VOIDED, 0),
        "last_end": last.isoformat() if last and last > now else None,
        "schools": sorted(quiet, key=lambda g: (-g["silent"] / g["writing"], -g["silent"]))[:10],
        "site": site(db, now),
        "alerts": [
            {"id": a.id, "kind": a.kind.split(":")[0], "details": a.details,
             "at": a.created_at.isoformat(), "sent": a.sent_at is not None}
            for a in db.scalars(
                select(ExamAlert).where(ExamAlert.exam_id == exam.id).order_by(ExamAlert.id.desc()).limit(10)
            )
        ],
    }


def find(db: Session, exam: Exam, text: str, most: int = 20) -> list[dict]:
    """Students by name, with their latest sitting if they have one."""
    text = text.strip()
    if not text:
        return []
    like = f"%{text}%"
    people = list(db.scalars(
        select(User).where(or_(User.full_name.ilike(like), User.username.ilike(like), User.email.ilike(like)))
        .order_by(exists().where(Attempt.user_id == User.id, Attempt.exam_id == exam.id).desc(),
                  User.full_name, User.id)
        .limit(most)
    ))
    ids = [u.id for u in people]
    attempts = {a.user_id: a for a in db.scalars(
        select(Attempt).options(lazyload(Attempt.answers))
        .where(Attempt.exam_id == exam.id, Attempt.user_id.in_(ids)).order_by(Attempt.id)
    )}
    seen = dict(db.execute(
        select(AttemptPresence.attempt_id, AttemptPresence.seen_at)
        .where(AttemptPresence.attempt_id.in_([a.id for a in attempts.values()]))
    ).all())
    now = utcnow()
    return [
        {"user": user, "attempt": (a := attempts.get(user.id)), "seen_at": seen.get(a.id) if a else None,
         "left": a.seconds_remaining(now) if a and a.is_live else None}
        for user in people
    ]
