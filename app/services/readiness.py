"""Whether the paper of an exam is ready for students.

`check` reads the paper and returns its problems. Those that `block` stop an exam from being
published; the others are for a person to look at. Nothing is changed or closed here: an exam
that is already open stays open, and its page shows what is wrong with it.

A paper has to be complete in the languages of the exam (`Exam.languages`, all of them unless
somebody chose otherwise). A student who reads another language gets one of these.

A practice set shows each question in the languages it has, so there missing languages only warn.

The kinds of problems are the texts `ready.<kind>` in app/locales. Problems never contain text of
a question: they are shown to people who may work on the exam but not open that question.
"""
from __future__ import annotations

import math
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import UPLOAD_DIR, settings
from app.db import utcnow
from app.models.content import Question
from app.models.enums import ExamMode, ExamStatus, QuestionStatus, QuestionType
from app.models.exam import Exam
from app.models.media import MediaFile
from app.services.i18n import LOCALE_NAMES

LIVE = (ExamStatus.SCHEDULED, ExamStatus.OPEN)
WITH_STATEMENTS = (QuestionType.TF_BLOCK, QuestionType.MCQ_SINGLE, QuestionType.MCQ_MULTI)

# Reading a scientific text slowly. Only for a warning about a plainly wrong duration.
WORDS_PER_MINUTE = 100

_PICTURE_IN_TEXT = re.compile(r"!\[[^\]]*\]\(/media/([^)\s]+)\)")


@dataclass(frozen=True)
class Problem:
    kind: str
    blocks: bool = True
    number: int | None = None  # of the question on the paper; None: the exam itself
    question_id: int | None = None
    values: dict = field(default_factory=dict)

    def text(self, t) -> str:
        return t(f"ready.{self.kind}", **self.values)


@dataclass
class Report:
    problems: list[Problem]

    @property
    def blocking(self) -> list[Problem]:
        return [p for p in self.problems if p.blocks]

    @property
    def warnings(self) -> list[Problem]:
        return [p for p in self.problems if not p.blocks]

    @staticmethod
    def by_question(problems: list[Problem]) -> list[tuple[int | None, int | None, list[Problem]]]:
        """[(number, question id, its problems)], those of the exam itself first."""
        rows: dict[tuple, list[Problem]] = defaultdict(list)
        for p in problems:
            rows[(p.number, p.question_id)].append(p)
        return [(*key, rows[key]) for key in sorted(rows, key=lambda k: k[0] or 0)]


def languages(exam: Exam) -> list[str]:
    """In which languages the paper has to be complete."""
    return [loc for loc in settings.locales if loc in (exam.languages or [])] or list(settings.locales)


# --------------------------------------------------------------------------- #
# One question. The page for reviewers uses these too.
# --------------------------------------------------------------------------- #
def _number(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def key_problems(question: Question) -> list[tuple[str, dict]]:
    """Why the site could not mark the question."""
    kind, spec = QuestionType(question.question_type), question.answer_spec or {}
    found: list[tuple[str, dict]] = []
    if kind in WITH_STATEMENTS:
        if len(question.statements) < 2:
            found.append(("few_statements", {}))
        without = [s.label for s in question.statements if s.needs_answer]
        if without:
            found.append(("no_answer", {"labels": ", ".join(without)}))
        right = sum(1 for s in question.statements if s.is_true)
        if kind is QuestionType.MCQ_SINGLE and right != 1:
            found.append(("one_right", {"count": right}))
        if kind is QuestionType.MCQ_MULTI and not right:
            found.append(("no_right", {}))
    elif kind is QuestionType.NUMERIC:
        if _number(spec.get("value")) is None:
            found.append(("no_value", {}))
        tolerance = spec.get("tolerance") or 0
        if _number(tolerance) is None or _number(tolerance) < 0:
            found.append(("bad_tolerance", {}))
    elif kind is QuestionType.SHORT_TEXT:
        if not any(str(a).strip() for a in spec.get("accept") or []):
            found.append(("no_accept", {}))
    return found


def missing_texts(question: Question, locale: str) -> tuple[bool, list[str]]:
    """(the question text is missing in this language, labels of the statements without text)"""
    tr = next((t for t in question.translations if t.locale == locale), None)
    labels = []
    if QuestionType(question.question_type) in WITH_STATEMENTS:
        labels = [
            s.label for s in question.statements
            if not any(t.locale == locale and (t.text or "").strip() for t in s.translations)
        ]
    return not (tr and (tr.stem or "").strip()), labels


def same_answers(question: Question) -> bool:
    """Every statement of a block has the same answer, so the block can be guessed."""
    if QuestionType(question.question_type) is not QuestionType.TF_BLOCK:
        return False
    if any(s.needs_answer for s in question.statements):
        return False
    return len(question.statements) > 2 and len({s.is_true for s in question.statements}) == 1


def _names(locales) -> str:
    return ", ".join(LOCALE_NAMES.get(loc, loc) for loc in locales)


# --------------------------------------------------------------------------- #
# The paper
# --------------------------------------------------------------------------- #
def check(db: Session, exam: Exam) -> Report:
    required = languages(exam)
    practice = exam.mode is ExamMode.PRACTICE
    problems: list[Problem] = []
    paper = [(n, eq, eq.question) for n, eq in enumerate(exam.questions, start=1)]
    pictures = {q.id: _pictures(q, required) for _, _, q in paper}
    lost = _lost(db, {path for used in pictures.values() for path in used})
    twins = _twins([(n, q) for n, _, q in paper])

    if not paper:
        problems.append(Problem("no_questions"))
    else:
        problems += _dates(exam)
        if not practice:
            problems += _time(exam, [q for _, _, q in paper], required)
            problems += [
                Problem("no_title", False, values={"language": _names([loc])})
                for loc in required if exam.title_i18n and not exam.title_i18n.get(loc)
            ]

    for number, eq, q in paper:
        def add(kind: str, blocks: bool = True, **values) -> None:
            problems.append(Problem(kind, blocks, number, q.id, values))

        approved = q.status is QuestionStatus.APPROVED
        if not approved:
            add("not_approved")
        elif not q.review_locales:
            add("languages_unknown", False)
        # In practice one complete language is enough.
        needed = not practice or not any(missing_texts(q, loc) == (False, []) for loc in settings.locales)
        missing = {loc: missing_texts(q, loc) for loc in required}
        empty = [loc for loc in required if missing[loc][0]]
        if empty:
            add("no_stem", needed, languages=_names(empty))
        for loc in required:
            if missing[loc][1]:
                add("no_statement_text", needed, language=_names([loc]), labels=", ".join(missing[loc][1]))
        unseen = [loc for loc in required if missing[loc] == (False, []) and loc not in (q.review_locales or [])]
        if approved and q.review_locales and unseen:
            add("not_approved_in", not practice, languages=_names(unseen))
        gone = {loc for path, used_in in pictures[q.id].items() if path in lost for loc in used_in}
        if gone:
            add("no_picture", languages=_names(loc for loc in required if loc in gone))
        for kind, values in key_problems(q):
            add(kind, **values)
        if not (eq.points or 0) > 0:
            add("no_points")
        for kind, values in _doubts(q, required):
            add(kind, False, **values)
        if number in twins:
            add("twin", False, numbers=", ".join(map(str, twins[number])))
    return Report(problems)


def _doubts(q: Question, required: list[str]) -> list[tuple[str, dict]]:
    """What a person should look at in one question."""
    found: list[tuple[str, dict]] = []
    kind, spec = QuestionType(q.question_type), q.answer_spec or {}
    if kind is QuestionType.OPEN_RESPONSE:
        found.append(("open_answer", {}))
    if kind is QuestionType.NUMERIC and not spec.get("tolerance"):
        value = _number(spec.get("value"))
        if value is not None and value != int(value):
            found.append(("no_tolerance", {}))
    if same_answers(q):
        found.append(("same_truth", {}))
    if q.topic_id is None:
        found.append(("no_topic", {}))

    texts = {t.locale: t for t in q.translations}
    for loc in required:
        if missing_texts(q, loc)[0]:
            continue  # said already
        others = [t for other, t in texts.items() if other != loc]
        if any(getattr(t, name) and not getattr(texts[loc], name)
               for t in others for name in ("title", "instructions")):
            found.append(("less_text", {"language": _names([loc])}))
        captions = [{t.locale for t in f.translations if t.caption} for f in q.figures]
        if any(having and loc not in having for having in captions):
            found.append(("no_caption", {"language": _names([loc])}))
    # The original picture is right for one language, which is not recorded. If more than one
    # has no picture of its own while another has, a translation is probably missing.
    original = set()
    for f in q.figures:
        plain = {loc for loc in settings.locales if not f.own_path(loc)}
        if 1 < len(plain) < len(settings.locales):
            original |= plain & set(required)
    if original:
        found.append(("figure_not_translated", {"languages": _names(
            loc for loc in required if loc in original)}))
    return found


# --------------------------------------------------------------------------- #
# Pictures
# --------------------------------------------------------------------------- #
def _pictures(q: Question, required: list[str]) -> dict[str, set[str]]:
    """{path: the languages that show it}"""
    used: dict[str, set[str]] = defaultdict(set)
    for loc in required:
        for figure in q.figures:
            used[figure.path_for(loc)].add(loc)
        texts = [x for t in q.translations if t.locale == loc for x in (t.stem, t.instructions)]
        texts += [t.text for s in q.statements for t in s.translations if t.locale == loc]
        for text in texts:
            for path in _PICTURE_IN_TEXT.findall(text or ""):
                used[path].add(loc)
    return used


def _lost(db: Session, paths: set[str]) -> set[str]:
    """Those whose file is gone. Old files may still be on the disk."""
    if not paths:
        return set()
    stored = set(db.scalars(
        select(MediaFile.path).where(MediaFile.path.in_(sorted(paths)), MediaFile.size > 0)))
    root = UPLOAD_DIR.resolve()

    def on_disk(path: str) -> bool:
        file = (UPLOAD_DIR / path).resolve()
        return root in file.parents and file.is_file()

    return {path for path in paths - stored if not on_disk(path)}


# --------------------------------------------------------------------------- #
# The same question twice
# --------------------------------------------------------------------------- #
def _twins(questions: list[tuple[int, Question]]) -> dict[int, list[int]]:
    """{number: numbers of the questions with exactly the same words in some language}"""
    def plain(text: str | None) -> str:
        return " ".join(re.findall(r"\w+", (text or "").casefold()))

    same: dict[tuple, set[int]] = defaultdict(set)
    for number, q in questions:
        for tr in q.translations:
            if plain(tr.stem):
                rows = sorted(plain(t.text) for s in q.statements for t in s.translations
                              if t.locale == tr.locale)
                same[(plain(tr.stem), *rows)].add(number)
    twins: dict[int, set[int]] = defaultdict(set)
    for numbers in same.values():
        for number in numbers:
            twins[number] |= numbers - {number}
    return {number: sorted(others) for number, others in twins.items() if others}


# --------------------------------------------------------------------------- #
# Dates and time
# --------------------------------------------------------------------------- #
def _dates(exam: Exam) -> list[Problem]:
    now, opens, closes = utcnow(), exam.opens_at, exam.closes_at
    live = exam.status in LIVE
    found: list[Problem] = []
    if opens and closes and closes <= opens:
        return [Problem("closes_before_opening")]
    if closes and closes <= now and not live:
        return [Problem("already_over")]
    duration = timedelta(minutes=exam.duration_minutes)
    if closes and opens and closes - opens < duration:
        found.append(Problem("window_short", values={
            "window": int((closes - opens).total_seconds() // 60), "duration": exam.duration_minutes}))
    elif closes and not live and closes - now < duration:
        # Published late: time runs, which is no mistake in the dates.
        found.append(Problem("little_left", False, values={
            "window": int((closes - now).total_seconds() // 60), "duration": exam.duration_minutes}))
    if not live and (opens is None or opens <= now):
        found.append(Problem("opens_now", False))
    if exam.mode is ExamMode.OFFICIAL:
        if closes is None:
            found.append(Problem("no_end", False))
        elif exam.show_feedback_immediately or (exam.results_visible_at and exam.results_visible_at < closes):
            found.append(Problem("results_early", False))
    return found


def _time(exam: Exam, questions: list[Question], required: list[str]) -> list[Problem]:
    """Only plain mistakes: nobody can say how long a paper really takes before it was sat."""
    def words(q: Question, loc: str) -> int:
        texts = [t.stem for t in q.translations if t.locale == loc]
        texts += [t.text for s in q.statements for t in s.translations if t.locale == loc]
        return sum(len((text or "").split()) for text in texts)

    found = []
    duration = exam.duration_minutes
    reading = math.ceil(max(sum(words(q, loc) for q in questions) for loc in required) / WORDS_PER_MINUTE)
    if reading * 2 > duration:
        found.append(Problem("time_reading", False, values={
            "reading": reading, "words": WORDS_PER_MINUTE, "duration": duration}))
    planned = math.ceil(sum(q.estimated_seconds or 0 for q in questions) / 60)
    if planned > duration:
        found.append(Problem("time_short", False, values={"planned": planned, "duration": duration}))
    elif planned and duration > planned * 3:
        found.append(Problem("time_long", False, values={"planned": planned, "duration": duration}))
    return found
