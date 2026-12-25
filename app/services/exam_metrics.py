"""Measures of how an exam was taken, computed from the event stream.

`measure` is a pure function of one sitting: events in, numbers out. It knows nothing of
other students and judges nobody. Raise VERSION whenever a formula changes: the worker
then computes every sitting again.

All times are milliseconds since the attempt started. "Visible" time leaves out the time
the student was away from the page.
"""
from __future__ import annotations

import logging
import statistics
import threading
from dataclasses import dataclass

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.db import utcnow
from app.models.analytics import AttemptMetrics
from app.models.attempt import Attempt, AttemptEvent
from app.models.enums import AttemptStatus, EventKind, ExamMode, QuestionType
from app.models.exam import Exam
from app.services.anticheat import event_ms, find_departures
from app.services.telemetry import GRACE, elapsed_ms

log = logging.getLogger("nbo")

VERSION = 1
SLOT = 15_000  # the player reports activity every 15 seconds
AFTER_RETURN = 30_000  # an answer this soon after coming back counts as "just after"
SHORT_GAP = 3_000  # a glance away; not long enough to look something up
READING = 30  # characters a second, faster than nearly anyone reads a question

FINISHED = (
    AttemptStatus.SUBMITTED, AttemptStatus.EXPIRED, AttemptStatus.GRADED, AttemptStatus.VOIDED,
)
CHOICES = (QuestionType.MCQ_SINGLE, QuestionType.MCQ_MULTI)


@dataclass
class PaperQuestion:
    kind: QuestionType
    # {statement id: True, False, or None if the key is not known}
    truths: dict[int, bool | None]
    # {language: number of characters to read}
    length: dict[str, int]


def read_paper(exam: Exam) -> dict[int, PaperQuestion]:
    paper = {}
    for eq in exam.questions:
        question = eq.question
        length = {}
        for locale in ("ru", "ky", "en"):
            tr = question.tr(locale)
            length[locale] = len((tr.stem if tr else "") or "") + sum(
                len(s.text(locale) or "") for s in question.statements
            )
        paper[eq.id] = PaperQuestion(
            QuestionType(question.question_type),
            {s.id: None if s.needs_answer else s.is_true for s in question.statements},
            length,
        )
    return paper


def _median(values: list) -> float | None:
    return statistics.median(values) if values else None


def _work_window(active: list[int], slots: int) -> float | None:
    """The shortest part of the sitting that holds 90% of the active slots, as a share."""
    if not active or not slots:
        return None
    need = -(-len(active) * 9 // 10)
    shortest = min(active[i + need - 1] - active[i] + 1 for i in range(len(active) - need + 1))
    return round(shortest / slots, 4)


def _longest_idle(active: set[int], slots: int) -> tuple[int, int]:
    """(first slot, length) of the longest run without activity."""
    best, run = (0, 0), 0
    for slot in range(slots):
        run = 0 if slot in active else run + 1
        if run > best[1]:
            best = (slot - run + 1, run)
    return best


def measure(
    attempt: Attempt, events: list[AttemptEvent], paper: dict[int, PaperQuestion], end: int
) -> tuple[dict, list[dict]]:
    """Returns (measures of the sitting, measures of each question in the order shown)."""
    timeline = sorted(((event_ms(attempt, e), e.id, e) for e in events), key=lambda x: x[:2])
    timeline = [(min(ms, end), e) for ms, _, e in timeline]
    gaps = [(a, end if b is None else min(b, end)) for a, b in find_departures(attempt, events)]
    lengths = [b - a for a, b in gaps]

    def visible(a: int, b: int) -> int:
        return (b - a) - sum(max(0, min(b, y) - max(a, x)) for x, y in gaps)

    summary: dict = {
        "recorded": any(e.kind is EventKind.QUESTION_SHOWN for _, e in timeline),
        "duration": end,
        "allowed": attempt.exam.duration_minutes * 60_000,
        "away": gaps,
        "away_count": len(gaps),
        "away_total": sum(lengths),
        "away_longest": max(lengths, default=0),
        "copies": sum(e.kind is EventKind.COPY for _, e in timeline),
        "pastes": sum(e.kind is EventKind.PASTE for _, e in timeline),
    }
    if not summary["recorded"]:
        return summary, []

    # --- Visits ------------------------------------------------------------- #
    visits: dict[int, list[list]] = {}
    current: list | None = None  # [question, from, by the page itself]
    fresh = first_page = None

    def leave(ms: int) -> None:
        nonlocal current
        if current is not None:
            visits.setdefault(current[0], []).append([current[1], ms, current[2]])
            current = None

    for ms, e in timeline:
        if e.kind is EventKind.PAGE_OPEN:
            first_page = first_page or e.page_id
            fresh = e.page_id
        elif e.kind is EventKind.QUESTION_SHOWN and e.exam_question_id in paper:
            leave(ms)
            # After a reload the page opens on the first question by itself. That is not
            # the student going back to it.
            current = [e.exam_question_id, ms, fresh is not None and e.page_id != first_page]
            fresh = None
        elif e.kind in (EventKind.QUESTION_LEFT, EventKind.PAGE_CLOSE):
            leave(ms)
    leave(end)

    # --- Answers ------------------------------------------------------------ #
    given: dict[int, list[tuple]] = {}  # question: (ms, statement, value, right)
    for ms, e in timeline:
        q = paper.get(e.exam_question_id)
        if q is None:
            continue
        value = (e.payload or {}).get("value")
        if e.kind is EventKind.STATEMENT_ANSWERED and e.statement_id in q.truths:
            truth = q.truths[e.statement_id]
            right = None if truth is None else (value is truth)
            given.setdefault(e.exam_question_id, []).append((ms, e.statement_id, value, right))
        elif e.kind is EventKind.TEXT_CHANGED and (e.payload or {}).get("length"):
            given.setdefault(e.exam_question_id, []).append((ms, None, None, None))

    questions: list[dict] = []
    rows = {a.exam_question_id: a for a in attempt.answers}
    locale = attempt.user.locale if attempt.user else "ru"
    for number, entry in enumerate(attempt.question_order or [], start=1):
        eq = entry["eq"]
        if eq not in paper:
            continue
        q, stays, answers = paper[eq], visits.get(eq, []), given.get(eq, [])
        letters = dict(zip(entry.get("statements", []), "ABCDEFGHIJ"))
        first = answers[0][0] if answers else None
        row = rows.get(eq)
        item = {
            "n": number,
            "eq": eq,
            "visits": stays,
            "time": sum(visible(a, b) for a, b, _ in stays),
            "to_answer": None,
            "returns": 0,
            "changes": 0,
            "to_right": 0,
            "to_wrong": 0,
            "pauses": [],
            "length": q.length.get(locale, 0),
            "answers": [
                [ms, letters.get(s, ""), right] for ms, s, value, right in answers
                if q.kind not in CHOICES or value or s is None
            ],
            "score": round(row.awarded_points / row.max_points, 4)
            if row is not None and row.max_points else None,
        }
        if first is not None:
            item["to_answer"] = sum(
                visible(a, min(b, first)) for a, b, _ in stays if a <= first
            )
            item["returns"] = sum(a > first and not by_page for a, _, by_page in stays)

        # Changes, and whether they went from wrong to right or the other way.
        last: dict = {}
        for _, statement, value, right in answers:
            if statement is None or q.kind is QuestionType.MCQ_MULTI:
                continue
            key = "one" if q.kind is QuestionType.MCQ_SINGLE else statement
            now = statement if key == "one" else value
            if key in last and last[key][0] != now:
                item["changes"] += 1
                before = last[key][1]
                if before is not None and right is not None and before != right:
                    item["to_right" if right else "to_wrong"] += 1
            last[key] = (now, right)

        # Pauses between the first answers to the statements of a true/false block, within
        # one visit: how evenly they were ticked.
        if q.kind is QuestionType.TF_BLOCK:
            seen, moments = set(), []
            for ms, statement, _, _ in answers:
                if statement not in seen:
                    seen.add(statement)
                    moments.append(ms)
            for a, b in zip(moments, moments[1:]):
                if any(x <= a and b <= y for x, y, _ in stays):
                    item["pauses"].append(b - a)
        questions.append(item)

    # --- The sitting as a whole --------------------------------------------- #
    slots = max(1, -(-end // SLOT))
    amount = [0] * slots
    active: set[int] = set()
    acts = {EventKind.QUESTION_SHOWN, EventKind.STATEMENT_ANSWERED,
            EventKind.STATEMENT_CLEARED, EventKind.TEXT_CHANGED}
    for ms, e in timeline:
        if e.kind is EventKind.ACTIVITY:
            # It tells about the 15 seconds before it was sent.
            slot = min(slots - 1, max(0, ms - SLOT // 2) // SLOT)
            amount[slot] += sum(v for v in (e.payload or {}).values() if isinstance(v, int))
            active.add(slot)
        elif e.kind in acts:
            active.add(min(slots - 1, ms // SLOT))
    idle_from, idle_slots = _longest_idle(active, slots)

    judged = [(ms, right) for rows_ in given.values() for ms, _, _, right in rows_ if right is not None]
    back = [b for a, b in gaps if b - a >= SHORT_GAP]
    soon = [r for ms, r in judged if any(b <= ms <= b + AFTER_RETURN for b in back)]
    other = [r for ms, r in judged if not any(b <= ms <= b + AFTER_RETURN for b in back)]
    pauses = [p for q in questions for p in q["pauses"]]
    rhythms = [
        statistics.pstdev(q["pauses"]) / statistics.fmean(q["pauses"])
        for q in questions if len(q["pauses"]) >= 3 and sum(q["pauses"]) > 0
    ]
    answered = [q for q in questions if q["to_answer"] is not None]

    def share(part: list, whole: int) -> float | None:
        return round(len(part) / whole, 4) if whole else None

    rhythm = _median(rhythms)
    summary.update({
        "slot": SLOT,
        "activity": amount,
        "active_share": round(len(active) / slots, 4),
        "work_window": _work_window(sorted(active), slots),
        "idle_from": idle_from * SLOT,
        "idle_longest": min(end, (idle_from + idle_slots) * SLOT) - idle_from * SLOT,
        "answered": len(answered),
        "to_answer": _median([q["to_answer"] for q in answered]),
        "time": _median([q["time"] for q in questions if q["visits"]]),
        "too_fast": sum(
            q["length"] > 0 and q["to_answer"] < q["length"] / READING * 1000 for q in answered
        ),
        "returns": sum(q["returns"] for q in questions),
        "changes": sum(q["changes"] for q in questions),
        "to_right": sum(q["to_right"] for q in questions),
        "to_wrong": sum(q["to_wrong"] for q in questions),
        "pause": _median(pauses),
        # 0 is a perfectly even beat; people who read each statement are usually above 0.5.
        "rhythm": None if rhythm is None else round(rhythm, 3),
        "after_return": len(soon),
        "after_return_share": share(soon, len(judged)),
        "after_return_right": share([r for r in soon if r], len(soon)),
        "other_right": share([r for r in other if r], len(other)),
    })
    return summary, questions


# --------------------------------------------------------------------------- #
# Reading, storing and comparing
# --------------------------------------------------------------------------- #
def compute(db: Session, attempt: Attempt, paper: dict | None = None) -> tuple[dict, list[dict]]:
    events = list(db.scalars(select(AttemptEvent).where(AttemptEvent.attempt_id == attempt.id)))
    if attempt.submitted_at and attempt.started_at:
        end = int((attempt.submitted_at - attempt.started_at).total_seconds() * 1000)
    else:
        end = elapsed_ms(attempt)
    return measure(attempt, events, read_paper(attempt.exam) if paper is None else paper, max(1, end))


def stored(db: Session, attempt: Attempt) -> AttemptMetrics | None:
    return db.scalars(
        select(AttemptMetrics).where(AttemptMetrics.attempt_id == attempt.id)
    ).first()


def for_view(db: Session, attempt: Attempt) -> tuple[dict, list[dict]]:
    """The stored measures, or fresh ones while a sitting is new or still going on."""
    row = stored(db, attempt)
    if row is not None and row.version == VERSION and "failed" not in row.summary:
        return row.summary, row.questions
    return compute(db, attempt)


def usual(db: Session, exam_id: int, but: int, sample: int = 500, least: int = 5) -> dict:
    """The middle value of each measure among other sittings of the exam.

    Empty with fewer than `least` of them. A large exam is represented by a sample.
    """
    rows = db.scalars(
        select(AttemptMetrics.summary)
        .join(Attempt, Attempt.id == AttemptMetrics.attempt_id)
        .where(
            Attempt.exam_id == exam_id,
            Attempt.id != but,
            Attempt.status != AttemptStatus.VOIDED,
            AttemptMetrics.version == VERSION,
        )
        .order_by(AttemptMetrics.id.desc())
        .limit(sample)
    )
    rows = [s for s in rows if s.get("recorded")]
    if len(rows) < least:
        return {}
    middle = {"count": len(rows)}
    for key in rows[0]:
        values = [s.get(key) for s in rows]
        values = [v for v in values if isinstance(v, (int, float)) and not isinstance(v, bool)]
        if values:
            middle[key] = statistics.median(values)
    return middle


def compute_pending(db: Session, limit: int = 100) -> int:
    """Measure finished sittings that have no current measures. Returns how many.

    A sitting waits until its last events can no longer arrive. Rows are locked and skipped,
    so several copies of the site share the work.
    """
    attempts = list(
        db.scalars(
            select(Attempt)
            .join(Exam, Exam.id == Attempt.exam_id)
            .outerjoin(AttemptMetrics, AttemptMetrics.attempt_id == Attempt.id)
            .where(
                Attempt.status.in_(FINISHED),
                Attempt.submitted_at < utcnow() - GRACE,
                Attempt.graded_at.is_not(None),  # the marks are part of the measures
                Exam.mode != ExamMode.PRACTICE,
                or_(AttemptMetrics.id.is_(None), AttemptMetrics.version < VERSION),
            )
            .order_by(Attempt.id)
            .limit(limit)
            .with_for_update(skip_locked=True, of=Attempt)
        )
    )
    papers: dict[int, dict] = {}
    for attempt in attempts:
        try:
            if attempt.exam_id not in papers:
                papers[attempt.exam_id] = read_paper(attempt.exam)
            summary, questions = compute(db, attempt, papers[attempt.exam_id])
        except Exception:
            # Stored as failed, or it would be tried for ever and hold up the others.
            log.exception("could not measure attempt %s", attempt.id)
            summary, questions = {"failed": True, "recorded": False}, []
        row = stored(db, attempt)
        if row is None:
            row = AttemptMetrics(attempt_id=attempt.id)
            db.add(row)
        row.version, row.computed_at = VERSION, utcnow()
        row.summary, row.questions = summary, questions
    db.commit()
    return len(attempts)


# --------------------------------------------------------------------------- #
# Background work
# --------------------------------------------------------------------------- #
_stop = threading.Event()


def start(session_factory, idle_seconds: float = 30.0) -> threading.Thread:
    _stop.clear()

    def loop() -> None:
        while not _stop.is_set():
            try:
                with session_factory() as db:
                    busy = compute_pending(db)
            except Exception:
                log.exception("exam metrics: the worker failed")
                busy = 0
            if not busy:
                _stop.wait(idle_seconds)

    thread = threading.Thread(target=loop, name="exam-metrics", daemon=True)
    thread.start()
    return thread


def stop() -> None:
    _stop.set()
