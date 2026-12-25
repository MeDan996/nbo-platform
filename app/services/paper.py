"""The questions of an exam, prepared once for all its students.

Reading 50 questions with their statements, translations and figures takes 300 queries, and
turning their text into HTML as long again. None of it depends on the student. Three things
are made from them, and each process keeps them for a minute:

* `outline`: which questions and statements there are. Starting an exam needs no more.
* `locked`: the paper as students see it during the exam, as a file. The same for everybody,
  so a content network can hand it out, also before the start: it is encrypted, and the key
  is only given to a student who has started. **It never contains the right answers.**
* `reviewed`: the questions with the right answers and explanations. **Only for students whose
  results are released.**

A correction by an author appears after at most a minute, or at once in the process that saved
it. A corrected paper is a new file with a new name; the old one stays for those who have it.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload, selectinload

from app.config import settings
from app.models.content import Figure, Question, Statement, Topic
from app.models.enums import ExamMode
from app.models.exam import Exam, ExamPaper, ExamQuestion
from app.services import markup

KEEP_SECONDS = 60
MOST_KEPT = 60  # exams times languages times what is kept of them

_kept: dict[tuple, tuple[float, object]] = {}
_lock = threading.Lock()


def _keep(db: Session, exam: Exam, what: str, make: Callable[[], object]):
    """What was made less than a minute ago, or made now."""
    if exam.mode is ExamMode.PRACTICE:  # one student's own set
        return make()
    key, now = (str(db.get_bind().url), exam.id, what), time.monotonic()
    known = _kept.get(key)
    if known and now - known[0] < KEEP_SECONDS:
        return known[1]
    # One request prepares it; the others that came at the same moment wait and use it.
    with _lock:
        known = _kept.get(key)
        if known is None or now - known[0] >= KEEP_SECONDS:
            if len(_kept) >= MOST_KEPT:
                del _kept[min(_kept, key=lambda k: _kept[k][0])]
            known = _kept[key] = (time.monotonic(), make())
    return known[1]


def forget() -> None:
    """An author has changed something: read it again."""
    _kept.clear()


# --------------------------------------------------------------------------- #
# What is on the paper
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Entry:
    eq: int
    question_id: int
    section_id: int | None
    points: float
    statements: tuple[tuple[int, bool], ...]  # (id, keeps its position)


def outline(db: Session, exam: Exam) -> list[Entry]:
    """The questions in the order of the author."""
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
            Entry(eq, question_id, section_id, points, tuple(statements.get(question_id, ())))
            for eq, question_id, section_id, points in db.execute(
                select(ExamQuestion.id, ExamQuestion.question_id, ExamQuestion.section_id,
                       ExamQuestion.points)
                .where(ExamQuestion.exam_id == exam.id)
                .order_by(ExamQuestion.order, ExamQuestion.id)
            )
        ]

    return _keep(db, exam, "outline", make)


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


def _mac(purpose: str, data: bytes) -> bytes:
    return hmac.new(settings.secret_key.encode(), purpose.encode() + b"\0" + data, hashlib.sha256).digest()


def key_of(name: str) -> bytes:
    """The key of a file follows from its name and the secret of the site."""
    return _mac("paper-key", name.encode())


def locked(db: Session, exam: Exam, locale: str) -> str:
    """Prepare the file of the paper, and return its name. Commits a file that is new."""
    def make() -> str:
        plain = json.dumps(shown(db, exam, locale), ensure_ascii=False, sort_keys=True).encode()
        # The same content has the same name in every process, and the name cannot be
        # guessed from the content.
        name = _mac(f"paper-name {exam.id} {locale}", plain).hex()[:40]
        if db.scalar(select(ExamPaper.id).where(ExamPaper.name == name)) is None:
            # Each key locks exactly one text, so the nonce does not have to be random.
            nonce = _mac("paper-nonce", name.encode())[:12]
            data = nonce + AESGCM(key_of(name)).encrypt(nonce, plain, None)
            try:
                with db.begin_nested():
                    db.add(ExamPaper(exam_id=exam.id, locale=locale, name=name, data=data))
            except IntegrityError:
                pass  # another process was faster, with the same file
            # The browser asks for the file as soon as it has the page.
            db.commit()
        return name

    return _keep(db, exam, f"locked {locale}", make)


def file(db: Session, name: str) -> bytes | None:
    """The locked file, also of an older version of the paper."""
    key = (str(db.get_bind().url), 0, f"file {name}")
    known = _kept.get(key)
    if known:
        return known[1]
    data = db.scalar(select(ExamPaper.data).where(ExamPaper.name == name))
    if data is not None:
        data = bytes(data)
        with _lock:
            if len(_kept) >= MOST_KEPT:
                del _kept[min(_kept, key=lambda k: _kept[k][0])]
            _kept[key] = (time.monotonic(), data)
    return data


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
