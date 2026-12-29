"""The questions of an exam, prepared once for all its students.

Reading 50 questions with their statements, translations and figures takes 300 queries, and
turning their text into HTML as long again. None of it depends on the student. Three things
are made from them, and each process keeps them for a minute:

* `outline`: which questions and statements there are. Starting an exam needs no more.
* `questions`: the paper as students see it during the exam. The same for everybody; the
  browser puts in the student's order and answers. **It never contains the right answers, and
  is only given to a student who has started**: the owner does not want students to be able to
  download a paper, not even a locked one.
* `reviewed`: the questions with the right answers and explanations. **Only for students whose
  results are released.**

A correction by an author appears after at most a minute, or at once in the process that saved
it. Which questions there are is known after at most 5 seconds in all processes, and a student
always gets every question of their own order: see `wanted`.
"""
from __future__ import annotations

import gzip
import json
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload, selectinload

from app.models.content import Figure, Question, Statement, Topic
from app.models.enums import ExamMode, QuestionType
from app.models.exam import Exam, ExamQuestion
from app.services import markup

KEEP_SECONDS = 60
OUTLINE_SECONDS = 5
MOST_KEPT = 60  # exams times languages times what is kept of them


class _Shelf:
    """Has a lock of its own, so that saving, which needs outlines, never waits for a paper."""

    def __init__(self) -> None:
        self.kept: dict[tuple, tuple[float, object]] = {}
        self.lock = threading.Lock()


_outlines, _papers = _Shelf(), _Shelf()


def _keep(db: Session, exam: Exam, what: str, make: Callable[[], object], shelf=_papers, seconds=KEEP_SECONDS):
    """What was made less than `seconds` ago, or made now."""
    if exam.mode is ExamMode.PRACTICE:  # one student's own set
        return make()
    key, now = (str(db.get_bind().url), exam.id, what), time.monotonic()
    known = shelf.kept.get(key)
    if known and now - known[0] < seconds:
        return known[1]
    # One request prepares it; the others that came at the same moment wait and use it.
    with shelf.lock:
        kept = shelf.kept
        known = kept.get(key)
        if known is None or now - known[0] >= seconds:
            if len(kept) >= MOST_KEPT:
                del kept[min(kept, key=lambda k: kept[k][0])]
            known = kept[key] = (time.monotonic(), make())
    return known[1]


def forget() -> None:
    """An author has changed something: read it again. The other processes notice by themselves."""
    _outlines.kept.clear()
    _papers.kept.clear()


# --------------------------------------------------------------------------- #
# What is on the paper
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Entry:
    eq: int
    question_id: int
    section_id: int | None
    points: float
    kind: QuestionType
    statements: tuple[tuple[int, bool], ...]  # (id, keeps its position)


def outline(db: Session, exam: Exam, wanted: Iterable[int] = ()) -> list[Entry]:
    """The questions in the order of the author. If one of `wanted` (exam question ids) is not
    among those in memory, they are read again: it was added through another process."""
    def make() -> list[Entry]:
        statements: dict[int, list] = {}
        for sid, question_id, pinned in db.execute(
            select(Statement.id, Statement.question_id, Statement.pin_position)
            .join(ExamQuestion, ExamQuestion.question_id == Statement.question_id)
            .where(ExamQuestion.exam_id == exam.id)
            .order_by(Statement.order, Statement.id)
        ):
            statements.setdefault(question_id, []).append((sid, bool(pinned)))
        return [
            Entry(eq, question_id, section_id, points, kind, tuple(statements.get(question_id, ())))
            for eq, question_id, section_id, points, kind in db.execute(
                select(ExamQuestion.id, ExamQuestion.question_id, ExamQuestion.section_id,
                       ExamQuestion.points, Question.question_type)
                .join(Question, Question.id == ExamQuestion.question_id)
                .where(ExamQuestion.exam_id == exam.id)
                .order_by(ExamQuestion.order, ExamQuestion.id)
            )
        ]

    entries = _keep(db, exam, "outline", make, _outlines, OUTLINE_SECONDS)
    if set(wanted) - {entry.eq for entry in entries}:
        return make()
    return entries


def _questions(db: Session, exam: Exam):
    return db.scalars(
        select(ExamQuestion)
        .where(ExamQuestion.exam_id == exam.id)
        .order_by(ExamQuestion.order, ExamQuestion.id)
        .options(
            joinedload(ExamQuestion.section),
            selectinload(ExamQuestion.question).options(
                joinedload(Question.topic).selectinload(Topic.translations),
                selectinload(Question.figures).selectinload(Figure.versions),
            ),
        )
    )


# --------------------------------------------------------------------------- #
# During the exam
# --------------------------------------------------------------------------- #
def shown(db: Session, exam: Exam, locale: str) -> dict:
    """The paper as the exam page gets it: HTML for each question and statement, without the
    student's own order, answers and numbers. Those are put in by the browser."""
    from app.services.i18n import translator
    from app.templating import templates

    env, t = templates.engine.env, translator(locale)
    card = env.get_template("survival/_paper_question.html")
    line = env.get_template("survival/_paper_statement.html")
    questions = {}
    for eq in _questions(db, exam):
        q = eq.question
        about = {"t": t, "locale": locale, "q": q, "eq": eq, "tr": q.tr(locale)}
        questions[str(eq.id)] = {
            "html": card.render(**about),
            "statements": {
                str(s.id): line.render(id=s.id, text=s.text(locale), **about) for s in q.statements
            },
        }
    return {"questions": questions}


def questions(db: Session, exam: Exam, locale: str, wanted: Iterable[int] = ()) -> bytes:
    """`shown` as compressed JSON, ready to be sent. `wanted`: the questions of the student."""
    def make() -> bytes:
        plain = json.dumps(shown(db, exam, locale), ensure_ascii=False).encode()
        return gzip.compress(plain, mtime=0)

    # The browser leaves out a question it gets no text for, without a word. So a paper that was
    # prepared before a question was added must not be used after that.
    return _keep(db, exam, f"questions {locale} {hash(tuple(outline(db, exam, wanted)))}", make)


# --------------------------------------------------------------------------- #
# After the exam
# --------------------------------------------------------------------------- #
def _html(text: str | None) -> str:
    return str(markup.render(text)) if text else ""


def _prepare(db: Session, exam: Exam, locale: str) -> dict[int, dict]:
    paper = {}
    for eq in _questions(db, exam):
        q = eq.question
        tr, shown = q.tr(locale), q.display_locale(locale) or locale
        paper[eq.id] = {
            "topic": None if q.topic is None else {
                "id": q.topic.id, "slug": q.topic.slug, "color": q.topic.color,
                "name": q.topic.name(locale),
            },
            "stem": _html(tr.stem if tr else ""),
            "explanation": _html(tr.general_explanation if tr else ""),
            "figures": [
                {"path": f.path_for(shown), "alt": f.alt(locale), "caption": f.caption(locale)}
                for f in q.figures
            ],
            "statements": {
                s.id: {"id": str(s.id), "text": _html(s.text(locale)), "is_true": s.is_true,
                       "explanation": _html(s.explanation(locale))}
                for s in q.statements
            },
        }
    return paper


def reviewed(db: Session, exam: Exam, locale: str) -> dict[int, dict]:
    """{exam question id: what the review of a sitting shows of it}. Do not change it."""
    return _keep(db, exam, f"reviewed {locale}", lambda: _prepare(db, exam, locale))
