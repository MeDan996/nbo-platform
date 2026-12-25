"""Anti-cheat: access control before an exam, and forensics after it.

Two ideas shape this module.

**Nobody is refused for looking like somebody else.** A school or a mobile operator
puts thousands of people behind one public address, and two phones of one model have
the same fingerprint. An account is refused for its own reasons only (attempts used up,
not enrolled, banned) or because an admin blocked an address by hand. Everything else is
recorded and goes to a human review queue.

**Nothing is voided automatically.** Rules fire, evidence accumulates, an admin
decides. `ExamAccessDenial` records every refusal so a participant wrongly blocked
can be found and granted an override instead of silently losing their sitting.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.orm import Session

from app.config import settings
from app.db import utcnow
from app.models.attempt import Attempt, AttemptAnswer, AttemptEvent
from app.models.enums import AttemptStatus, EventKind, ExamMode, FlagSeverity, FlagStatus
from app.models.exam import Exam
from app.models.security import (
    CheatFlag,
    DeviceRecord,
    ExamAccessDenial,
    ExamAccessGrant,
    IpRecord,
    UserDeviceLink,
    UserIpLink,
)
from app.models.user import School, User
from app.services.auth import ip_in_cidrs, is_private_ip


# --------------------------------------------------------------------------- #
# Identity bookkeeping
# --------------------------------------------------------------------------- #
def _add_if_new(db: Session, model, **values) -> bool:
    """Insert a row unless its unique key exists. True if it was new.

    A class signs in at the same moment from one address, so looking first and inserting
    then is not enough: all look before the first has inserted.
    """
    dialect = postgresql if db.get_bind().dialect.name == "postgresql" else sqlite
    db.flush()
    # Not `rowcount`: on Postgres it does not say whether the row was new.
    return db.execute(
        dialect.insert(model).values(**values).on_conflict_do_nothing().returning(model.id)
    ).first() is not None


def _seen(db: Session, model, key: str, value: str, now: datetime, **counts) -> object:
    """The record of an address or device, brought up to date. The database adds up the
    counts, so that none is lost between people who come at the same moment."""
    column = getattr(model, key)
    _add_if_new(db, model, **{key: value}, first_seen=now, last_seen=now)
    db.execute(
        update(model)
        .where(column == value)
        .values(last_seen=now, **{name: getattr(model, name) + n for name, n in counts.items()})
        .execution_options(synchronize_session=False)
    )
    return db.scalars(
        select(model).where(column == value).execution_options(populate_existing=True)
    ).one()


def touch_ip(db: Session, ip: str, user: User | None = None, is_registration: bool = False) -> IpRecord:
    """Record that we have seen this address, and keep its account count current."""
    now = utcnow()
    new = user is not None and _add_if_new(
        db, UserIpLink, user_id=user.id, ip_address=ip, first_seen=now, last_seen=now
    )
    record = _seen(
        db, IpRecord, "ip_address", ip, now,
        login_count=1, registration_count=int(is_registration), distinct_user_count=int(new),
    )
    if user is not None and not new:
        db.execute(
            update(UserIpLink)
            .where(UserIpLink.user_id == user.id, UserIpLink.ip_address == ip)
            .values(last_seen=now, use_count=UserIpLink.use_count + 1)
            .execution_options(synchronize_session=False)
        )

    # An address inside a verified school's declared range is trusted by default.
    if not record.is_allowlisted and record.school_id is None:
        school = _school_owning_ip(db, ip)
        if school is not None:
            record.school_id = school.id
            record.is_allowlisted = True
    return record


def touch_device(
    db: Session, fingerprint: str, user: User | None = None, components: dict | None = None
) -> DeviceRecord:
    now = utcnow()
    new = user is not None and _add_if_new(
        db, UserDeviceLink, user_id=user.id, fingerprint=fingerprint, first_seen=now, last_seen=now
    )
    record = _seen(
        db, DeviceRecord, "fingerprint", fingerprint, now, distinct_user_count=int(new)
    )
    if components:
        record.components = components
    if user is not None and not new:
        db.execute(
            update(UserDeviceLink)
            .where(UserDeviceLink.user_id == user.id, UserDeviceLink.fingerprint == fingerprint)
            .values(last_seen=now, use_count=UserDeviceLink.use_count + 1)
            .execution_options(synchronize_session=False)
        )
    return record


def _count_users_for_device(db: Session, fingerprint: str) -> int:
    return int(
        db.scalar(
            select(func.count(UserDeviceLink.id)).where(
                UserDeviceLink.fingerprint == fingerprint
            )
        )
        or 0
    )


def _school_owning_ip(db: Session, ip: str) -> School | None:
    for school in db.scalars(select(School).where(School.is_verified.is_(True))):
        if ip_in_cidrs(ip, school.allowlisted_cidrs or []):
            return school
    return None


# --------------------------------------------------------------------------- #
# Pre-exam access control
# --------------------------------------------------------------------------- #
@dataclass
class AccessDecision:
    allowed: bool
    rule: str = ""
    message: str = ""
    # Signals gathered while deciding, carried into the attempt for later review.
    context: dict = field(default_factory=dict)

    @property
    def denied(self) -> bool:
        return not self.allowed


def _waived(db: Session, exam: Exam, user: User, rule: str) -> bool:
    grant = db.scalars(
        select(ExamAccessGrant).where(
            ExamAccessGrant.exam_id == exam.id, ExamAccessGrant.user_id == user.id
        )
    ).first()
    if grant is None:
        return False
    waived = grant.waived_rules or []
    return not waived or rule in waived


def _others_in_browser(
    db: Session, exam_id: int, user_id: int, browser: str, limit: int
) -> list[Attempt]:
    """Sittings of an exam by other people in this very browser."""
    return list(
        db.scalars(
            select(Attempt)
            .where(
                Attempt.exam_id == exam_id,
                Attempt.browser_mark == browser,
                Attempt.user_id != user_id,
                Attempt.status != AttemptStatus.VOIDED,
            )
            .order_by(Attempt.id)
            .limit(limit)
        )
    )


def _on_school_network(db: Session, ip: str | None) -> bool:
    if not ip:
        return False
    record = db.scalars(select(IpRecord).where(IpRecord.ip_address == ip)).first()
    return bool(record and record.is_allowlisted) or _school_owning_ip(db, ip) is not None


def check_exam_access(
    db: Session,
    user: User,
    exam: Exam,
    ip: str,
    fingerprint: str | None,
    browser: str | None = None,
) -> AccessDecision:
    """Decide whether `user` may start (or resume) `exam` from this IP/device.

    `browser` is the random mark of the browser, see `auth.browser_mark`."""
    context = {"ip": ip, "fingerprint": fingerprint}

    if user.is_banned:
        return AccessDecision(False, "account_banned", "account_banned", context)

    if not exam.is_open_at():
        return AccessDecision(False, "exam_closed", "exam_not_open", context)

    if exam.allowed_grades and user.grade not in exam.allowed_grades:
        return AccessDecision(False, "grade_restricted", "grade_not_eligible", context)

    if exam.allowed_school_ids and user.school_id not in exam.allowed_school_ids:
        return AccessDecision(False, "school_restricted", "school_not_eligible", context)

    if exam.registration_required:
        from app.models.exam import ExamEnrollment

        enrolled = db.scalars(
            select(ExamEnrollment).where(
                ExamEnrollment.exam_id == exam.id,
                ExamEnrollment.user_id == user.id,
                ExamEnrollment.approved.is_(True),
            )
        ).first()
        if enrolled is None and not _waived(db, exam, user, "registration_required"):
            return AccessDecision(False, "not_enrolled", "registration_required", context)

    # --- Retake prevention -------------------------------------------------- #
    own_attempts = list(
        db.scalars(
            select(Attempt).where(Attempt.exam_id == exam.id, Attempt.user_id == user.id)
        )
    )
    live = next((a for a in own_attempts if a.status is AttemptStatus.IN_PROGRESS), None)
    if live is not None:
        # Resuming is always allowed; the deadline is enforced server-side.
        return AccessDecision(True, "resume", "", {**context, "attempt_id": live.id})

    finished = [a for a in own_attempts if a.status is not AttemptStatus.VOIDED]
    if len(finished) >= exam.max_attempts and not _waived(db, exam, user, "max_attempts"):
        return AccessDecision(
            False, "max_attempts", "already_attempted", {**context, "attempts": len(finished)}
        )

    # Practice exams stop here: they are unrated and meant to be repeatable.
    if exam.mode is ExamMode.PRACTICE:
        return AccessDecision(True, "", "", context)

    # --- Addresses and devices ---------------------------------------------- #
    # Neither refuses anyone by itself. A mobile operator or a school puts thousands of
    # people behind one address, and two phones of one model have the same fingerprint.
    # Only an address or device that an admin has blocked by hand is turned away.
    if fingerprint:
        device = db.scalars(
            select(DeviceRecord).where(DeviceRecord.fingerprint == fingerprint)
        ).first()
        if device is not None and device.is_blocked:
            return AccessDecision(False, "device_blocked", "device_blocked", context)
    if not is_private_ip(ip):
        record = db.scalars(select(IpRecord).where(IpRecord.ip_address == ip)).first()
        if record is not None and record.is_blocked:
            return AccessDecision(False, "ip_blocked", "ip_blocked", context)

    # The same browser already sat this exam as somebody else: siblings, a school
    # computer, or one person twice. The student is asked who they are, and may go on.
    context["browser_used_by_other"] = bool(
        browser and _others_in_browser(db, exam.id, user.id, browser, limit=1)
    )
    return AccessDecision(True, "", "", context)


def record_denial(
    db: Session, user: User, exam: Exam, decision: AccessDecision
) -> ExamAccessDenial:
    denial = ExamAccessDenial(
        exam_id=exam.id,
        user_id=user.id,
        at=utcnow(),
        rule=decision.rule,
        message=decision.message,
        ip_address=decision.context.get("ip"),
        fingerprint=decision.context.get("fingerprint"),
    )
    db.add(denial)
    return denial


# --------------------------------------------------------------------------- #
# Flags
# --------------------------------------------------------------------------- #
def raise_flag(
    db: Session,
    *,
    attempt: Attempt | None,
    user_id: int | None,
    exam_id: int | None,
    rule: str,
    severity: FlagSeverity,
    message: str,
    details: dict | None = None,
    related_user_id: int | None = None,
) -> CheatFlag:
    """Add a flag unless an identical open one already exists for this attempt."""
    # The session runs with autoflush off, so pending inserts are invisible to a
    # SELECT until they are flushed explicitly. Without this, a rule that fires
    # twice in one request would insert a duplicate flag.
    db.flush()

    if attempt is not None:
        existing = db.scalars(
            select(CheatFlag).where(
                CheatFlag.attempt_id == attempt.id,
                CheatFlag.rule == rule,
                CheatFlag.related_user_id == related_user_id,
            )
        ).first()
        if existing is not None:
            existing.details = {**(existing.details or {}), **(details or {})}
            return existing

    flag = CheatFlag(
        attempt_id=attempt.id if attempt else None,
        user_id=user_id,
        exam_id=exam_id,
        related_user_id=related_user_id,
        rule=rule,
        severity=severity,
        status=FlagStatus.OPEN,
        message=message,
        details=details or {},
    )
    db.add(flag)
    db.flush()
    return flag


def recompute_risk(db: Session, attempt: Attempt) -> int:
    """Risk is the sum of open/confirmed flag severities, capped at 100."""
    db.flush()
    flags = list(
        db.scalars(
            select(CheatFlag).where(
                CheatFlag.attempt_id == attempt.id,
                CheatFlag.status.in_([FlagStatus.OPEN, FlagStatus.REVIEWING, FlagStatus.CONFIRMED]),
            )
        )
    )
    total = sum(FlagSeverity(f.severity).score for f in flags)
    attempt.risk_score = min(100, total)
    attempt.is_flagged = attempt.risk_score > 0
    return attempt.risk_score


# --------------------------------------------------------------------------- #
# Live monitoring, called as telemetry arrives
# --------------------------------------------------------------------------- #
AWAY_KINDS = {EventKind.WINDOW_BLUR, EventKind.TAB_HIDDEN}
BACK_KINDS = {
    EventKind.WINDOW_FOCUS, EventKind.TAB_VISIBLE, EventKind.PAGE_OPEN, EventKind.SUBMIT,
}
PRESENCE_KINDS = AWAY_KINDS | BACK_KINDS | {EventKind.PAGE_CLOSE}
# A page closed and opened again within this time was reloaded, not left.
RELOAD_MS = 10_000


def event_ms(attempt: Attempt, event: AttemptEvent) -> int:
    """When an event happened, in milliseconds since the attempt started."""
    if event.client_ms is not None:
        return event.client_ms
    if event.at is None or attempt.started_at is None:
        return 0
    return int((event.at - attempt.started_at).total_seconds() * 1000)


def departures(db: Session, attempt: Attempt) -> list[tuple[int, int | None]]:
    """Each time the participant left the exam page: (left, returned) in milliseconds.

    Switching tabs makes the browser report both a lost focus and a hidden page. That is
    one departure, which ends when the page is seen or focused again. `returned` is None
    while the participant is still away.
    """
    db.flush()
    return find_departures(attempt, db.scalars(
        select(AttemptEvent).where(
            AttemptEvent.attempt_id == attempt.id, AttemptEvent.kind.in_(PRESENCE_KINDS)
        )
    ))


def find_departures(attempt: Attempt, events) -> list[tuple[int, int | None]]:
    """The same from events that are already loaded."""
    timeline = sorted(
        (event_ms(attempt, e), e.id, e.kind) for e in events if e.kind in PRESENCE_KINDS
    )
    found: list[tuple[int, int | None]] = []
    left: int | None = None
    closed = False
    for ms, _, kind in timeline:
        if kind in BACK_KINDS:
            if left is not None and not (closed and ms - left < RELOAD_MS):
                found.append((left, ms))
            left, closed = None, False
        elif left is None:
            left, closed = ms, kind is EventKind.PAGE_CLOSE
    if left is not None and not closed:
        found.append((left, None))
    return found


def seconds_away(gaps: list[tuple[int, int | None]]) -> int:
    return round(sum(back - left for left, back in gaps if back is not None) / 1000)


def handle_event(db: Session, attempt: Attempt, kind: EventKind, payload: dict, ip: str) -> None:
    """Persist one event and fire any rule it trips."""
    db.add(
        AttemptEvent(
            attempt_id=attempt.id, kind=kind, at=utcnow(), payload=payload or {}, ip_address=ip
        )
    )
    apply_rules(db, attempt, [(kind, payload or {})], ip)


def apply_rules(
    db: Session, attempt: Attempt, events: list[tuple[EventKind, dict]], ip: str
) -> None:
    """Fire the live rules once for a group of events that has just been stored."""
    exam = attempt.exam
    kinds = {kind for kind, _ in events}

    if kinds & PRESENCE_KINDS:
        gaps = departures(db, attempt)
        attempt.focus_losses = len(gaps)
        limit = int(exam.policy("max_focus_losses", 5))
        if exam.policy("track_focus_loss", True) and attempt.focus_losses > limit:
            raise_flag(
                db,
                attempt=attempt,
                user_id=attempt.user_id,
                exam_id=attempt.exam_id,
                rule="excessive_focus_loss",
                severity=FlagSeverity.MEDIUM,
                message="left_exam_window_repeatedly",
                details={
                    "count": attempt.focus_losses,
                    "limit": limit,
                    "seconds_away": seconds_away(gaps),
                },
            )

    if EventKind.PASTE in kinds and exam.policy("block_copy_paste", True):
        raise_flag(
            db,
            attempt=attempt,
            user_id=attempt.user_id,
            exam_id=attempt.exam_id,
            rule="paste_detected",
            severity=FlagSeverity.LOW,
            message="content_pasted_into_answer",
            details={
                "length": max(p.get("length") or 0 for k, p in events if k is EventKind.PASTE)
            },
        )

    if EventKind.FULLSCREEN_EXIT in kinds and exam.policy("require_fullscreen", False):
        raise_flag(
            db,
            attempt=attempt,
            user_id=attempt.user_id,
            exam_id=attempt.exam_id,
            rule="fullscreen_exit",
            severity=FlagSeverity.MEDIUM,
            message="left_fullscreen_mode",
        )

    check_network(db, attempt, ip)
    recompute_risk(db, attempt)


def check_network(db: Session, attempt: Attempt, ip: str) -> None:
    # An address change mid-exam can be a phone switching towers, or it can be a
    # second person picking up the session. Low severity; the review queue sorts it.
    if ip and attempt.ip_address and ip != attempt.ip_address:
        seen = list(attempt.seen_ips or [])
        if ip not in seen:
            seen.append(ip)
            attempt.seen_ips = seen
        if len(seen) > 2:
            raise_flag(
                db,
                attempt=attempt,
                user_id=attempt.user_id,
                exam_id=attempt.exam_id,
                rule="ip_hopping",
                severity=FlagSeverity.LOW,
                message="multiple_networks_during_attempt",
                details={"ips": seen},
            )
            recompute_risk(db, attempt)


# --------------------------------------------------------------------------- #
# Post-submission forensics
# --------------------------------------------------------------------------- #
def analyse_attempt(db: Session, attempt: Attempt) -> list[CheatFlag]:
    """Run every after-the-fact rule over a finished attempt."""
    flags: list[CheatFlag] = []
    answers = list(attempt.answers)

    # 1. Superhuman pace: answered questions far faster than the floor.
    answered = [a for a in answers if a.is_answered]
    if answered:
        too_fast = [a for a in answered if 0 < a.seconds_spent < settings.min_seconds_per_question]
        if len(too_fast) >= max(5, len(answered) // 3):
            flags.append(
                raise_flag(
                    db,
                    attempt=attempt,
                    user_id=attempt.user_id,
                    exam_id=attempt.exam_id,
                    rule="impossible_pace",
                    severity=FlagSeverity.MEDIUM,
                    message="many_questions_answered_implausibly_fast",
                    details={
                        "fast_answers": len(too_fast),
                        "answered": len(answered),
                        "floor_seconds": settings.min_seconds_per_question,
                    },
                )
            )

    # 2. A high score delivered in a small fraction of the allotted time.
    if attempt.started_at and attempt.submitted_at and attempt.max_score:
        elapsed = (attempt.submitted_at - attempt.started_at).total_seconds()
        allotted = attempt.exam.duration_minutes * 60
        if allotted and elapsed < allotted * 0.2 and attempt.percent >= 80:
            flags.append(
                raise_flag(
                    db,
                    attempt=attempt,
                    user_id=attempt.user_id,
                    exam_id=attempt.exam_id,
                    rule="fast_high_score",
                    severity=FlagSeverity.HIGH,
                    message="high_score_in_very_short_time",
                    details={"elapsed_seconds": int(elapsed), "percent": attempt.percent},
                )
            )

    # 3. The same browser as another sitting of this exam. A school computer serves one
    # class after another, so there it is only a note. A matching fingerprint or address
    # raises nothing: phones of one model and people on one mobile network share them.
    if attempt.browser_mark:
        siblings = _others_in_browser(
            db, attempt.exam_id, attempt.user_id, attempt.browser_mark, limit=20
        )
        severity = FlagSeverity.HIGH
        if siblings and _on_school_network(db, attempt.ip_address):
            severity = FlagSeverity.LOW
        for sibling in siblings:
            flags.append(
                raise_flag(
                    db,
                    attempt=attempt,
                    user_id=attempt.user_id,
                    exam_id=attempt.exam_id,
                    related_user_id=sibling.user_id,
                    rule="shared_browser",
                    severity=severity,
                    message="same_browser_as_another_participant",
                    details={"other_attempt_id": sibling.id},
                )
            )

    recompute_risk(db, attempt)
    return [f for f in flags if f is not None]


def _response_vector(answers: list[AttemptAnswer]) -> dict[str, tuple]:
    """Flatten an attempt into {statement_id: (given, was_correct)} pairs."""
    vector: dict[str, tuple] = {}
    for answer in answers:
        correctness = answer.per_statement_correct or {}
        for statement_id, given in (answer.response or {}).items():
            if given is None:
                continue
            vector[str(statement_id)] = (given, bool(correctness.get(str(statement_id))))
    return vector


def similarity_index(a: dict[str, tuple], b: dict[str, tuple]) -> dict:
    """Harpp-Hogan style index over two response vectors.

    Two strong students agreeing on every correct answer proves nothing. What
    does carry signal is *matching wrong answers*: the same specific error made
    by both. The index is

        H = (exact errors in common) / (number of answers that differ)

    A value at or above 1.0 alongside a meaningful count of shared errors is the
    published threshold for "worth investigating by hand". This is evidence for a
    human reviewer, never a verdict on its own.
    """
    shared = set(a) & set(b)
    if not shared:
        return {"errors_in_common": 0, "differences": 0, "index": 0.0, "overlap": 0}

    errors_in_common = 0
    differences = 0
    for key in shared:
        given_a, correct_a = a[key]
        given_b, correct_b = b[key]
        if given_a == given_b:
            if not correct_a and not correct_b:
                errors_in_common += 1
        else:
            differences += 1

    index = errors_in_common / differences if differences else float(errors_in_common)
    return {
        "errors_in_common": errors_in_common,
        "differences": differences,
        "index": round(index, 3),
        "overlap": len(shared),
    }


# Comparing everybody with everybody takes four times as long for twice as many students, and
# the index finds too many coincidences in a large exam. Issue 84 brings a better method.
MOST_COMPARED = 300


def compare_sittings(db: Session, exam: Exam, min_errors: int = 6) -> bool:
    """Look for matching wrong answers among all sittings of an exam that is being closed.

    Of each pair the later sitting gets the flag. Safe to run again. Returns False if the
    exam is too large.
    """
    if not exam.policy("detect_collusion", True):
        return True
    finished = [
        Attempt.exam_id == exam.id,
        Attempt.status.in_([AttemptStatus.SUBMITTED, AttemptStatus.EXPIRED, AttemptStatus.GRADED]),
    ]
    if (db.scalar(select(func.count(Attempt.id)).where(*finished)) or 0) > MOST_COMPARED:
        return False

    earlier: list[tuple[Attempt, dict]] = []
    for attempt in db.scalars(
        select(Attempt).where(*finished).order_by(Attempt.submitted_at, Attempt.id)
    ):
        mine = _response_vector(list(attempt.answers))
        if len(mine) < 8:
            continue
        found = False
        for other, theirs in earlier:
            stats = similarity_index(mine, theirs)
            if stats["errors_in_common"] < min_errors or stats["index"] < 1.0:
                continue
            found = True
            severity = FlagSeverity.HIGH if stats["index"] >= 2.0 else FlagSeverity.MEDIUM
            # Neighbours on one mobile network share an address, so only the browser counts.
            same_browser = bool(attempt.browser_mark and attempt.browser_mark == other.browser_mark)
            if same_browser:
                severity = FlagSeverity.CRITICAL
            raise_flag(
                db,
                attempt=attempt,
                user_id=attempt.user_id,
                exam_id=attempt.exam_id,
                related_user_id=other.user_id,
                rule="answer_similarity",
                severity=severity,
                message="matching_wrong_answers_with_another_participant",
                details={**stats, "other_attempt_id": other.id, "shared_context": same_browser},
            )
        if found:
            recompute_risk(db, attempt)
        earlier.append((attempt, mine))
    return True


def registration_signals(db: Session, ip: str, fingerprint: str | None) -> list[dict]:
    """Warnings shown to an admin about a newly created account."""
    signals: list[dict] = []
    window_start = utcnow() - timedelta(days=1)

    if not is_private_ip(ip):
        recent = int(
            db.scalar(
                select(func.count(UserIpLink.id)).where(
                    UserIpLink.ip_address == ip, UserIpLink.first_seen >= window_start
                )
            )
            or 0
        )
        if recent >= settings.ip_shared_account_threshold:
            signals.append(
                {"rule": "ip_registration_burst", "count": recent, "ip": ip, "severity": "low"}
            )

    if fingerprint:
        count = _count_users_for_device(db, fingerprint)
        if count >= 2:
            signals.append(
                {"rule": "device_multi_account", "count": count, "severity": "low"}
            )
    return signals
