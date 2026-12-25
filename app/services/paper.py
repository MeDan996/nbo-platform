"""The questions of an exam as pages show them, prepared once for all its students.

Reading 50 questions with their statements, translations and figures takes 300 queries, and
turning their text into HTML as long again. None of it depends on the student, so each
process keeps the finished paper of an exam for a minute. A correction by an author appears
after at most that long.

It holds the key and the explanations: only for students whose results are released.
"""
from __future__ import annotations

import threading
import time

from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload, selectinload

from app.models.content import Figure, Question, Topic
from app.models.enums import ExamMode
from app.models.exam import Exam, ExamQuestion
from app.services import markup

KEEP_SECONDS = 60
MOST_KEPT = 30  # exams times languages

_kept: dict[tuple, tuple[float, dict]] = {}
_lock = threading.Lock()


def _html(text: str | None) -> str:
    return str(markup.render(text)) if text else ""


def _prepare(db: Session, exam: Exam, locale: str) -> dict[int, dict]:
    rows = db.scalars(
        select(ExamQuestion)
        .where(ExamQuestion.exam_id == exam.id)
        .options(
            selectinload(ExamQuestion.question).options(
                joinedload(Question.topic).selectinload(Topic.translations),
                selectinload(Question.figures).selectinload(Figure.versions),
            )
        )
    )
    paper = {}
    for eq in rows:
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
    if exam.mode is ExamMode.PRACTICE:  # one student's own set
        return _prepare(db, exam, locale)
    key, now = (str(db.get_bind().url), exam.id, locale), time.monotonic()
    known = _kept.get(key)
    if known and now - known[0] < KEEP_SECONDS:
        return known[1]
    # One request prepares it; the others that came at the same moment wait and use it.
    with _lock:
        known = _kept.get(key)
        if known is None or now - known[0] >= KEEP_SECONDS:
            if len(_kept) >= MOST_KEPT:
                del _kept[min(_kept, key=lambda k: _kept[k][0])]
            known = _kept[key] = (time.monotonic(), _prepare(db, exam, locale))
    return known[1]


def forget() -> None:
    _kept.clear()
