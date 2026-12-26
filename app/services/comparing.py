"""Finds students of one exam whose answers agree more than chance and ability explain.

It is the last step of closing an exam (services/closing.py). The arithmetic, and what it can
and cannot find, is in services/similarity.py. Here the answers are read, and the pairs that
stand out become flags for a person to look at. A flag is a reason to look, never a finding:
it does not say who took answers from whom, or that anyone did, and nothing follows from it
by itself.

Every part can be repeated. Flags are written at the very end in one transaction, so a process
that dies half way leaves nothing behind.
"""
from __future__ import annotations

import logging
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session, lazyload

from app.models.attempt import Attempt, AttemptAnswer, AttemptEvent
from app.models.enums import AttemptStatus, EventKind, ExamMode, FlagSeverity, QuestionType
from app.models.exam import Exam
from app.models.security import CheatFlag
from app.models.user import User
from app.services import similarity, stats
from app.services.anticheat import OLD_SAME_ANSWERS, SAME_ANSWERS, raise_flag, recompute_risk
from app.services.auth import is_private_ip
from app.services.scoring import _norm_bool

log = logging.getLogger("nbo")

MOST_FLAGS = 200  # pairs in one exam; more than that nobody can look at
STRONG = 2.0  # this far above the limit, a pair comes first in the queue
MOST_VALUES = 6  # different answers to a question with a number, a word or several choices
SAME_MOMENT = 60  # seconds
LEAST_TIMED = 10
READ = 200  # sittings at a time
REPORT_SECONDS = 30


# --------------------------------------------------------------------------- #
# Reading the answers
# --------------------------------------------------------------------------- #
@dataclass
class Question:
    kind: QuestionType
    first: int  # its first item
    options: dict[str, int]  # {statement id: which item, or which answer}
    truths: tuple = ()


@dataclass
class Sheet:
    """The answers of all sittings of an exam as numbers."""

    codes: np.ndarray
    items: list[similarity.Item]
    attempts: np.ndarray
    people: np.ndarray
    places: list[np.ndarray]  # school, network
    item_of: dict[tuple[int, int | None], int] = field(default_factory=dict)


def _questions(exam: Exam) -> tuple[dict[int, Question], list[similarity.Item], dict]:
    """What can be compared. Answers a person has to mark cannot."""
    found: dict[int, Question] = {}
    items: list[similarity.Item] = []
    item_of: dict[tuple[int, int | None], int] = {}
    for eq in sorted(exam.questions, key=lambda eq: (eq.order, eq.id)):
        kind = QuestionType(eq.question.question_type)
        statements = list(eq.question.statements)
        first = len(items)
        if kind is QuestionType.TF_BLOCK:
            options = {str(s.id): first + n for n, s in enumerate(statements)}
            item_of.update({(eq.id, s.id): first + n for n, s in enumerate(statements)})
            items += [similarity.Item(2, None if s.needs_answer else int(s.is_true)) for s in statements]
        elif kind is QuestionType.OPEN_RESPONSE or (
            kind is QuestionType.MCQ_SINGLE and len(statements) < 2
        ):
            continue
        else:
            options = {str(s.id): n for n, s in enumerate(statements)}
            item_of[(eq.id, None)] = first
            right = [n for n, s in enumerate(statements) if s.is_true and not s.needs_answer]
            if kind is QuestionType.MCQ_SINGLE:
                items.append(similarity.Item(len(statements), right[0] if len(right) == 1 else None))
            else:
                items.append(similarity.Item(1, 0, other=True))  # see `_name_values`
        found[eq.id] = Question(kind, first, options, tuple(bool(s.is_true) for s in statements))
    return found, items, item_of


RIGHT = "\x00right"


def _value(question: Question, response: dict, correct: int) -> str | None:
    """An answer that is not one of a fixed list, in a form that can be compared."""
    if question.kind is QuestionType.MCQ_MULTI:
        ticked = [n for s, n in question.options.items() if _norm_bool(response.get(s))]
        if not ticked:
            return None
        if ticked == [n for n, truth in enumerate(question.truths) if truth]:
            return RIGHT
        return ",".join(map(str, sorted(ticked)))
    given = response.get("value") if question.kind is QuestionType.NUMERIC else response.get("text")
    given = "" if given is None else " ".join(str(given).split()).casefold()[:100]
    if not given:
        return None
    return RIGHT if correct else given


def _name_values(codes: np.ndarray, items: list[similarity.Item], values: dict[int, list]) -> None:
    """Number the answers that were not one of a list: the right one first, then the usual
    ones. What only one person wrote is "something else", which agrees with nothing."""
    for item, given in values.items():
        count = Counter(value for _, value in given)
        count.pop(RIGHT, None)
        usual = [v for v, times in count.most_common(MOST_VALUES) if times > 1]
        number = {RIGHT: 0, **{v: n for n, v in enumerate(usual, start=1)}}
        items[item] = similarity.Item(len(number), 0, other=True)
        for row, value in given:
            codes[row, item] = number.get(value, len(number))


def _places(rows) -> list[np.ndarray]:
    """The same number for the same school, and for the same network. -1 if not known."""
    schools = [
        ("listed", r.school_id) if r.school_id
        else ("typed", " ".join(r.school_name.split()).casefold()) if (r.school_name or "").strip()
        else None
        for r in rows
    ]
    networks = [r.ip_address if r.ip_address and not is_private_ip(r.ip_address) else None for r in rows]
    result = []
    for names in (schools, networks):
        number: dict = {}
        result.append(np.array(
            [-1 if name is None else number.setdefault(name, len(number)) for name in names], np.int64
        ))
    return result


def read(db: Session, exam: Exam, breathe=lambda seconds: None) -> Sheet:
    """The marked sittings that were not voided and hold enough answers to be compared."""
    questions, items, item_of = _questions(exam)
    rows = db.execute(
        select(Attempt.id, Attempt.user_id, Attempt.ip_address, User.school_id, User.school_name)
        .join(User, User.id == Attempt.user_id)
        .where(Attempt.exam_id == exam.id, stats.MARKED)
        .order_by(Attempt.submitted_at, Attempt.id)
    ).all()
    row_of = {r.id: n for n, r in enumerate(rows)}
    ids = list(row_of)
    codes = np.full((len(rows), len(items)), -1, np.int16)
    values: dict[int, list] = {}
    for at in range(0, len(ids), READ):
        began = time.perf_counter()
        for attempt_id, eq, response, correct in db.execute(
            select(AttemptAnswer.attempt_id, AttemptAnswer.exam_question_id,
                   AttemptAnswer.response, AttemptAnswer.correct_count)
            .where(AttemptAnswer.attempt_id.in_(ids[at:at + READ]))
        ):
            question = questions.get(eq)
            if question is None or not response:
                continue
            row = row_of[attempt_id]
            if question.kind is QuestionType.TF_BLOCK:
                for statement, item in question.options.items():
                    given = _norm_bool(response.get(statement))
                    if given is not None:
                        codes[row, item] = given
            elif question.kind is QuestionType.MCQ_SINGLE:
                chosen = [n for s, n in question.options.items() if _norm_bool(response.get(s))]
                if len(chosen) == 1:
                    codes[row, question.first] = chosen[0]
            else:
                value = _value(question, response, correct)
                if value is not None:
                    values.setdefault(question.first, []).append((row, value))
        breathe(time.perf_counter() - began)
    _name_values(codes, items, values)

    enough = (codes >= 0).sum(1) >= similarity.LEAST_COMMON
    rows = [r for r, kept in zip(rows, enough) if kept]
    return Sheet(
        codes[enough], items, np.array([r.id for r in rows], np.int64),
        np.array([r.user_id for r in rows], np.int64), _places(rows), item_of,
    )


# --------------------------------------------------------------------------- #
# What a person sees about a pair
# --------------------------------------------------------------------------- #
def _moments(db: Session, sheet: Sheet, attempt_id: int, started: datetime | None) -> dict[int, datetime]:
    """When each answer got its last value. Empty if the browser did not say (or the sitting
    is from before times were recorded properly)."""
    if started is None:
        return {}
    moments: dict[int, datetime] = {}
    for eq, statement, ms in db.execute(
        select(AttemptEvent.exam_question_id, AttemptEvent.statement_id, AttemptEvent.client_ms)
        .where(
            AttemptEvent.attempt_id == attempt_id, AttemptEvent.client_ms.is_not(None),
            AttemptEvent.kind.in_([EventKind.STATEMENT_ANSWERED, EventKind.TEXT_CHANGED]),
        )
        .order_by(AttemptEvent.client_ms, AttemptEvent.id)
    ):
        item = sheet.item_of.get((eq, statement), sheet.item_of.get((eq, None)))
        if item is not None:
            moments[item] = started + timedelta(milliseconds=ms)
    return moments


def _timing(mine: dict[int, datetime], theirs: dict[int, datetime], same: list, other: list) -> dict:
    """How often two people answered within a minute of each other. The answers in which they
    differ show how much of that comes from working through the paper side by side."""
    def apart(items: list) -> list[float]:
        return [(mine[i] - theirs[i]).total_seconds() for i in items if i in mine and i in theirs]

    agreeing, differing = apart(same), apart(other)
    if len(agreeing) < LEAST_TIMED:
        return {"timed": 0}
    return {
        "timed": len(agreeing), "close": sum(abs(s) <= SAME_MOMENT for s in agreeing),
        "timed_other": len(differing), "close_other": sum(abs(s) <= SAME_MOMENT for s in differing),
        "later": sum(s > 0 for s in agreeing),
    }


def _choose(pairs: list[similarity.Pair], most: int) -> list[similarity.Pair]:
    """The strongest pairs, but first one for everybody: in a group of thirty people there are
    435 pairs, and they would fill the queue."""
    seen: set[int] = set()
    first, rest = [], []
    for pair in pairs:
        new = pair.a not in seen or pair.b not in seen
        (first if new else rest).append(pair)
        seen |= {pair.a, pair.b}
    return (first + rest)[:most]


def _write_flags(db: Session, exam: Exam, sheet: Sheet, result: similarity.Result) -> int:
    """One flag for each pair, on the sitting that was handed in later. The page of the other
    one shows it too."""
    chosen = _choose(result.pairs, MOST_FLAGS)
    evidence = []
    moments: dict[int, dict] = {}
    ids = {int(sheet.attempts[row]) for pair in chosen for row in (pair.a, pair.b)}
    started = dict(db.execute(select(Attempt.id, Attempt.started_at).where(Attempt.id.in_(ids))).all())
    for pair in chosen:
        facts = result.comparison.facts(pair.a, pair.b)
        same, other = facts.pop("agreeing"), facts.pop("differing")
        both = [int(sheet.attempts[row]) for row in (pair.b, pair.a)]
        for attempt_id in both:
            if attempt_id not in moments:
                moments[attempt_id] = _moments(db, sheet, attempt_id, started.get(attempt_id))
        school, network = (bool(p[pair.a] == p[pair.b] >= 0) for p in sheet.places)
        evidence.append((pair, both, {
            **facts, "school": school, "network": network, "score": round(pair.score, 1),
            "limit": round(result.near_limit if pair.near else result.limit, 1),
            "sittings": len(sheet.people), "other_attempt_id": both[1],
            **_timing(moments[both[0]], moments[both[1]], same, other),
        }))
    db.commit()

    # Everything together, and one at a time for each exam.
    db.execute(select(Exam.id).where(Exam.id == exam.id).with_for_update())
    older = select(CheatFlag.attempt_id).where(
        CheatFlag.exam_id == exam.id, CheatFlag.rule == OLD_SAME_ANSWERS)
    attempts = {
        a.id: a for a in db.scalars(
            select(Attempt).where(Attempt.id.in_(ids) | Attempt.id.in_(older))
            .options(lazyload(Attempt.answers)).execution_options(populate_existing=True)
        )
    }
    written, touched = 0, set(attempts) - ids
    for pair, (later, earlier), details in evidence:
        # Somebody may have voided one of them in the meantime.
        if any(attempts[i].status is AttemptStatus.VOIDED for i in (later, earlier)):
            continue
        strong = pair.score >= result.limit + STRONG
        raise_flag(
            db, attempt=attempts[later], user_id=attempts[later].user_id, exam_id=exam.id,
            related_user_id=attempts[earlier].user_id, rule=SAME_ANSWERS,
            severity=FlagSeverity.HIGH if strong else FlagSeverity.MEDIUM,
            message="answers_agree_more_than_expected", details=details,
        )
        written += 1
        touched.add(later)
    for attempt_id in touched:
        recompute_risk(db, attempts[attempt_id])
    db.flush()
    return written


# --------------------------------------------------------------------------- #
# The step of closing an exam
# --------------------------------------------------------------------------- #
def compare_exam(db: Session, exam: Exam, step=lambda name: None, rest: float = 1.0) -> dict:
    """Compare everybody with everybody and flag what stands out. Returns what the organiser
    is told. Never raises: the results of the exam do not depend on it.

    `rest` is the pause after each piece of work, as a multiple of the time it took. The
    pages of the site are served by the same process.
    """
    if exam.mode is ExamMode.PRACTICE or not exam.policy("detect_collusion", True):
        return {"state": "off"}
    reported = time.monotonic()

    def breathe(seconds: float) -> None:
        nonlocal reported
        time.sleep(min(2.0, seconds * rest))
        if time.monotonic() - reported > REPORT_SECONDS:
            step("comparing")  # still at work: keep the lease
            reported = time.monotonic()

    try:
        sheet = read(db, exam, breathe)
        if len(sheet.people) < similarity.LEAST_SITTINGS:
            return {"state": "few", "sittings": len(sheet.people)}
        step("comparing")  # ends the transaction, so that no connection is held while computing
        result = similarity.compare(sheet.codes, sheet.items, sheet.people, sheet.places, breathe)
        flagged = _write_flags(db, exam, sheet, result)
        step("comparing")
        return {
            "state": "done", "sittings": len(sheet.people), "pairs": result.compared,
            "found": result.found, "flagged": flagged,
        }
    except Exception:
        db.rollback()
        log.exception("could not compare the answers of exam %s", exam.id)
        return {"state": "failed"}
