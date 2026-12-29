"""What the exam page sends while a student works: changed answers and events, together.

This runs hundreds of times a second in a large exam, so it reads and writes only the rows it
needs, without loading the attempt. Three things matter more than speed:

* An answer is confirmed only after the database has stored it.
* An entry without a `response` carries only the time on a question. The page sends it when a
  question is left unchanged, because an old tab must not repeat its old answer.
* A late request never replaces a newer answer. Each answer says which load of the page it
  comes from and carries a number that grows there. Between two loads of the page nothing is
  refused: a clock or a counter that is wrong must not cost an answer.

Rare things (leaving the page, pasting, a new network, the end of the time) are handed to the
code that handles them everywhere else.
"""
from __future__ import annotations

import random
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import func, select, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.orm import Session, lazyload

from app.db import utcnow
from app.models.attempt import Attempt, AttemptAnswer, AttemptEvent
from app.models.enums import AttemptStatus, EventKind, ExamMode
from app.models.exam import Exam
from app.models.user import User
from app.services import anticheat, control, exam_engine, paper, presence, telemetry

MAX_ANSWERS = 60
# Kinds that have consequences beyond being stored.
NOTABLE = anticheat.PRESENCE_KINDS | {EventKind.PASTE, EventKind.FULLSCREEN_EXIT}


@dataclass
class Saved:
    """`refused` answers will never be accepted; sending them again is useless."""

    live: bool
    answers: list[int] = field(default_factory=list)
    refused: list[int] = field(default_factory=list)
    events: int = 0
    seconds_remaining: int = 0
    elapsed_ms: int = 0
    extra_minutes: int = 0  # given by an organiser
    notices: list[dict] = field(default_factory=list)


@dataclass
class _Exam:
    """As much of an exam as `paper.outline` needs, without reading it."""

    id: int
    mode: ExamMode


class NotYours(Exception):
    """`status` is what the page should be told."""

    def __init__(self, status: int) -> None:
        self.status = status


def _attempt_row(db: Session, attempt_id: int, session: dict | None):
    """The few facts about the attempt, its student and its exam. Locks the attempt, so that
    two requests of one student, and a submission, take turns."""
    if not session:
        raise NotYours(401)
    row = db.execute(
        select(
            Attempt.id, Attempt.user_id, Attempt.exam_id, Attempt.status, Attempt.started_at,
            Attempt.expires_at, Attempt.extra_minutes, Attempt.ip_address, Attempt.seen_ips,
            User.password_hash, User.is_active, User.is_banned, Exam.mode,
        )
        .join(User, User.id == Attempt.user_id)
        .join(Exam, Exam.id == Attempt.exam_id)
        .where(Attempt.id == attempt_id)
        .with_for_update(of=Attempt)
    ).first()
    if row is None:
        raise NotYours(404)
    if row.user_id != session.get("uid"):
        raise NotYours(403)
    if not row.is_active or row.is_banned or session.get("v") != row.password_hash[-12:]:
        raise NotYours(401)
    return row


def save(
    db: Session, attempt_id: int, session: dict | None, answers, events, ip: str,
    most: int = MAX_ANSWERS, arrived: datetime | None = None,
) -> Saved:
    """Store what is new, at most `most` answers. Commits.

    What counts is when the request reached the site (`arrived`, see gate.py), not when its turn
    came: at the end of a large exam many wait for a few seconds."""
    row = _attempt_row(db, attempt_id, session)
    now = arrived or utcnow()
    answers = [a for a in answers if isinstance(a, dict)][:most] if isinstance(answers, list) else []
    events = events if isinstance(events, list) else []

    over = row.expires_at is not None and now >= row.expires_at
    if row.status is not AttemptStatus.IN_PROGRESS or over:
        attempt = _load(db, attempt_id)
        exam_engine.enforce_deadline(db, attempt)
        telemetry.record_batch(db, attempt, events, ip)  # for a few minutes after the end
        db.commit()
        return Saved(live=False)

    elapsed = max(0, int((now - row.started_at).total_seconds() * 1000)) if row.started_at else 0
    known = {entry.eq: entry for entry in paper.outline(db, _Exam(row.exam_id, row.mode))}
    result = Saved(
        live=True, elapsed_ms=elapsed, extra_minutes=row.extra_minutes,
        notices=control.notices(db, row.exam_id),
        seconds_remaining=max(0, int((row.expires_at - now).total_seconds())) if row.expires_at else 0,
    )
    changed = _save_answers(db, row, answers, known, now, elapsed, result) if answers else []
    kinds = _save_events(db, row, events, changed, known, now, elapsed, ip, result)

    moved = bool(ip and row.ip_address and ip != row.ip_address and ip not in (row.seen_ips or []))
    if moved or any(kind in NOTABLE for kind, _ in kinds):
        attempt = _load(db, attempt_id)
        telemetry.note_device(attempt, kinds)
        anticheat.apply_rules(db, attempt, kinds, ip)
    db.commit()
    presence.seen(row.id, row.exam_id)
    return result


def _load(db: Session, attempt_id: int) -> Attempt:
    return db.get(Attempt, attempt_id, options=[lazyload(Attempt.answers)], populate_existing=True)


def _save_answers(db, row, answers, known, now: datetime, elapsed: int, result: Saved) -> list[tuple]:
    """Returns [(exam question id, changes)] for the answers that are different now."""
    wanted = {}
    for item in answers:
        eq = item.get("exam_question_id")
        if isinstance(eq, int) and not isinstance(eq, bool):
            wanted[eq] = item  # of two for one question, the later one
    rows = {
        r.exam_question_id: r
        for r in db.execute(
            select(
                AttemptAnswer.id, AttemptAnswer.exam_question_id, AttemptAnswer.response,
                AttemptAnswer.seconds_spent, AttemptAnswer.revision_count,
                AttemptAnswer.flagged_for_review, AttemptAnswer.save_page, AttemptAnswer.save_seq,
            ).where(
                AttemptAnswer.attempt_id == row.id, AttemptAnswer.exam_question_id.in_(wanted)
            )
        )
    }
    changed = []
    for eq, item in wanted.items():
        stored, entry, response = rows.get(eq), known.get(eq), item.get("response")
        if stored is None or ("response" in item and not isinstance(response, dict)):
            result.refused.append(eq)
            continue
        seconds = telemetry.whole_number(item.get("seconds_spent"))
        longer = {}
        if seconds is not None and min(seconds, elapsed // 1000 + 1) > stored.seconds_spent:
            longer = {"seconds_spent": min(seconds, elapsed // 1000 + 1)}
        if "response" not in item:
            result.answers.append(eq)
            _update(db, stored.id, longer)
            continue
        if entry is None:
            # Put on the paper a moment ago by an author. Not worth being fast.
            exam_engine.save_answer(
                db, _load(db, row.id), eq, response, telemetry.whole_number(item.get("seconds_spent")),
                item.get("flagged") if isinstance(item.get("flagged"), bool) else None)
            result.answers.append(eq)
            continue
        result.answers.append(eq)

        page, seq = str(item.get("p") or "")[:16].replace("\x00", ""), telemetry.whole_number(item.get("n"))
        if page and seq is not None:
            if stored.save_page == page and stored.save_seq is not None and seq < stored.save_seq:
                continue  # a newer one from this page is here already
        # The number is kept also if nothing else changes: somebody can change an answer and
        # change it back, and the request in between can still be on its way.
        values: dict = {"save_page": page, "save_seq": seq} if page and seq is not None else {}
        cleaned = exam_engine.clean_response(entry.kind, {str(sid) for sid, _ in entry.statements}, response)
        changes = exam_engine.changes_between(stored.response or {}, cleaned, entry.kind)
        if changes:
            values.update(response=cleaned, answered_at=now, revision_count=stored.revision_count + 1)
            changed.append((eq, changes))
        values.update(longer)
        if isinstance(item.get("flagged"), bool) and item["flagged"] != stored.flagged_for_review:
            values["flagged_for_review"] = item["flagged"]
        _update(db, stored.id, values)
    return changed


def _update(db: Session, answer_id: int, values: dict) -> None:
    if values:
        db.execute(
            update(AttemptAnswer).where(AttemptAnswer.id == answer_id).values(**values)
            .execution_options(synchronize_session=False)
        )


def _save_events(db, row, events, changed, known, now, elapsed: int, ip: str, result: Saved) -> list[tuple]:
    """Returns [(kind, details)] of the events that are new."""
    statements = {eq: {sid for sid, _ in entry.statements} for eq, entry in known.items()}
    rows = telemetry.clean_events(
        events, statements, detail=row.mode is not ExamMode.PRACTICE, limit=elapsed)
    # Nobody needs this many. Looked at now and then, because counting costs as much as saving.
    if rows and random.random() < 0.05:
        stored = db.scalar(select(func.count(AttemptEvent.id)).where(AttemptEvent.attempt_id == row.id))
        if stored >= telemetry.MAX_PER_ATTEMPT:
            rows = []
    rows += [
        {"kind": EventKind.ANSWER_CHANGE, "payload": {"exam_question_id": eq, "changes": changes},
         "page_id": None, "seq": None, "client_ms": None, "exam_question_id": None, "statement_id": None}
        for eq, changes in changed
    ]
    if not rows:
        return []
    dialect = postgresql if db.get_bind().dialect.name == "postgresql" else sqlite
    new = db.execute(
        # The rows as parameters, not as .values([...]): only then is the statement reused.
        dialect.insert(AttemptEvent)
        .on_conflict_do_nothing()
        .returning(AttemptEvent.kind, AttemptEvent.payload),
        [{**r, "attempt_id": row.id, "at": now, "ip_address": ip} for r in rows],
    ).all()
    result.events = len(new) - len(changed)
    return [(kind, payload or {}) for kind, payload in new]
