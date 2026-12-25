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


def whole_number(value) -> int | None:
    return _int(value)


def clean_events(events, statements: dict[int, set[int]], detail: bool, limit: int) -> list[dict]:
    """The columns of the events that can be stored. Leaves out what a browser may not claim.

    `statements` is {exam question id: its statements}, `limit` the time that has passed.
    """
    allowed = CLIENT_KINDS | (DETAIL_KINDS if detail else set())
    rows, here = [], set()
    for raw in events[:MAX_BATCH]:
        if not isinstance(raw, dict):
            continue
        page, seq = str(raw.get("p") or "")[:16].replace("\x00", ""), _int(raw.get("n"))
        try:
            kind = EventKind(raw.get("k"))
        except ValueError:
            continue
        at_ms = _int(raw.get("ms"))
        if kind not in allowed or not page or seq is None or at_ms is None or (page, seq) in here:
            continue
        here.add((page, seq))
        question = _int(raw.get("q"))
        question = question if question in statements else None
        statement = _int(raw.get("s"))
        if statement not in statements.get(question, ()):
            statement = None
        rows.append({
            "kind": kind, "page_id": page, "seq": seq,
            # Nothing can have happened later than now.
            "client_ms": min(at_ms, limit),
            "exam_question_id": question, "statement_id": statement,
            "payload": clean_details(raw.get("d")),
        })
    return rows


def note_device(attempt: Attempt, events: list[tuple[EventKind, dict]]) -> None:
    """The first page of an attempt says on what it is taken."""
    for kind, details in events:
        if kind is EventKind.PAGE_OPEN:
            attempt.screen = attempt.screen or details.get("screen")
            if attempt.timezone_offset is None:
                attempt.timezone_offset = details.get("tz")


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

    statements = {
        entry["eq"]: set(entry.get("statements", [])) for entry in attempt.question_order or []
    }
    rows = clean_events(events, statements, keeps_detail(attempt), elapsed_ms(attempt))
    if not rows:
        return 0
    seen = {
        (page, seq)
        for page, seq in db.execute(
            select(AttemptEvent.page_id, AttemptEvent.seq).where(
                AttemptEvent.attempt_id == attempt.id,
                AttemptEvent.page_id.in_({row["page_id"] for row in rows}),
            )
        )
    }
    room = MAX_PER_ATTEMPT - int(
        db.scalar(
            select(func.count(AttemptEvent.id)).where(AttemptEvent.attempt_id == attempt.id)
        )
        or 0
    )
    now = utcnow()
    stored = [
        AttemptEvent(attempt_id=attempt.id, at=now, ip_address=ip, **row)
        for row in rows if (row["page_id"], row["seq"]) not in seen
    ][:max(0, room)]
    if stored:
        db.add_all(stored)
        db.flush()
        new = [(e.kind, e.payload) for e in stored]
        note_device(attempt, new)
        anticheat.apply_rules(db, attempt, new, ip)
    return len(stored)
