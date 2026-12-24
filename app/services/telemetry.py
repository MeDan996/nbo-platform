"""How an exam is taken: the ordered stream of events the player sends.

The browser writes every event with the time into the exam and a sequence number, and
sends them in batches that are retried until they arrive. The pair (page, sequence) is
unique for an attempt, so a batch that arrives twice is stored once, and one that arrives
late still says when things happened.

The browser can lie. This is evidence for a person to read, never a fact about a student.
"""
from __future__ import annotations

from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db import utcnow
from app.models.attempt import Attempt, AttemptEvent
from app.models.enums import AttemptStatus, EventKind, ExamMode
from app.services import anticheat

MAX_BATCH = 500
MAX_PER_ATTEMPT = 20_000
# Events still on their way when the exam ended are accepted for this long.
GRACE = timedelta(minutes=10)

# Everything a browser may report. The start, resume, saved answers and the submission
# are recorded by the server itself, so a browser cannot claim them.
CLIENT_KINDS = {
    EventKind.PAGE_OPEN, EventKind.PAGE_CLOSE,
    EventKind.WINDOW_BLUR, EventKind.WINDOW_FOCUS,
    EventKind.TAB_HIDDEN, EventKind.TAB_VISIBLE,
    EventKind.FULLSCREEN_ENTER, EventKind.FULLSCREEN_EXIT, EventKind.FULLSCREEN_UNAVAILABLE,
    EventKind.COPY, EventKind.PASTE, EventKind.CONTEXT_MENU, EventKind.RESIZE,
    EventKind.NETWORK_DROP, EventKind.NETWORK_BACK,
}
# The detailed trail. Not kept for practice sets.
DETAIL_KINDS = {
    EventKind.QUESTION_SHOWN, EventKind.QUESTION_LEFT,
    EventKind.STATEMENT_ANSWERED, EventKind.STATEMENT_CLEARED,
    EventKind.TEXT_CHANGED, EventKind.ACTIVITY,
}
# The only details kept: numbers, yes/no, and these two short labels. Text a student
# typed, copied or pasted has no way in.
NUMBERS = {"length", "ms", "visit", "pointer", "touch", "scroll", "keys", "w", "h", "tz"}
LABELS = {"screen": 40, "reason": 40}


def keeps_detail(attempt: Attempt) -> bool:
    return attempt.exam.mode is not ExamMode.PRACTICE


def elapsed_ms(attempt: Attempt) -> int:
    """Milliseconds since the attempt started, by the server's clock."""
    if attempt.started_at is None:
        return 0
    return max(0, int((utcnow() - attempt.started_at).total_seconds() * 1000))


def _int(value, low: int = 0, high: int = 2_000_000_000) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = int(value)
    except (ValueError, OverflowError):  # NaN and infinity
        return None
    return number if low <= number <= high else None


def clean_details(data) -> dict:
    if not isinstance(data, dict):
        return {}
    kept: dict = {}
    for key, value in data.items():
        if key in NUMBERS:
            number = _int(value, low=-2_000_000)
            if number is not None:
                kept[key] = number
        elif key in LABELS and isinstance(value, str):
            kept[key] = value.replace("\x00", "")[: LABELS[key]]
        elif key == "value" and isinstance(value, bool):
            kept[key] = value
    return kept


def accepts_events(attempt: Attempt) -> bool:
    if attempt.status is AttemptStatus.IN_PROGRESS:
        return True
    return bool(attempt.submitted_at and utcnow() - attempt.submitted_at <= GRACE)


def record_batch(db: Session, attempt: Attempt, events, ip: str) -> int:
    """Store what is new in a batch and run the rules once. Returns the number stored.

    A malformed event is skipped rather than refused: the player would otherwise send the
    same batch for ever.
    """
    if not isinstance(events, list) or not accepts_events(attempt):
        return 0

    # Two batches of one attempt can arrive together (the last one is sent while the page
    # closes). Taking them in turn keeps the check for repeats correct.
    db.execute(select(Attempt.id).where(Attempt.id == attempt.id).with_for_update())
    db.flush()

    batch = [e for e in events[:MAX_BATCH] if isinstance(e, dict)]
    pages = {str(e.get("p") or "")[:16] for e in batch}
    seen = {
        (page, seq)
        for page, seq in db.execute(
            select(AttemptEvent.page_id, AttemptEvent.seq).where(
                AttemptEvent.attempt_id == attempt.id, AttemptEvent.page_id.in_(pages)
            )
        )
    }
    room = MAX_PER_ATTEMPT - int(
        db.scalar(
            select(func.count(AttemptEvent.id)).where(AttemptEvent.attempt_id == attempt.id)
        )
        or 0
    )
    statements = {
        entry["eq"]: set(entry.get("statements", [])) for entry in attempt.question_order or []
    }
    on_paper = {a.exam_question_id for a in attempt.answers}
    allowed = CLIENT_KINDS | (DETAIL_KINDS if keeps_detail(attempt) else set())
    now, limit = utcnow(), elapsed_ms(attempt)

    stored: list[AttemptEvent] = []
    for raw in batch:
        page, seq = str(raw.get("p") or "")[:16].replace("\x00", ""), _int(raw.get("n"))
        try:
            kind = EventKind(raw.get("k"))
        except ValueError:
            continue
        at_ms = _int(raw.get("ms"))
        if kind not in allowed or not page or seq is None or at_ms is None:
            continue
        if (page, seq) in seen or len(stored) >= room:
            continue
        seen.add((page, seq))
        question = _int(raw.get("q"))
        question = question if question in on_paper else None
        statement = _int(raw.get("s"))
        if statement not in statements.get(question, ()):
            statement = None
        stored.append(
            AttemptEvent(
                attempt_id=attempt.id,
                kind=kind,
                at=now,
                ip_address=ip,
                page_id=page,
                seq=seq,
                # Nothing can have happened later than now.
                client_ms=min(at_ms, limit),
                exam_question_id=question,
                statement_id=statement,
                payload=clean_details(raw.get("d")),
            )
        )
    db.add_all(stored)

    for event in stored:
        if event.kind is EventKind.PAGE_OPEN:
            attempt.screen = attempt.screen or event.payload.get("screen")
            if attempt.timezone_offset is None:
                attempt.timezone_offset = event.payload.get("tz")

    if stored:
        db.flush()
        anticheat.apply_rules(db, attempt, [(e.kind, e.payload) for e in stored], ip)
    return len(stored)
