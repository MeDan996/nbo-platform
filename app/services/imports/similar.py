"""Find questions that are already there under another name.

Banks copy from one another: the same question turns up in a collection, in the
paper it came from and in next year's paper. Questions are compared by their
wording, in runs of three words, so that changed punctuation, another order of
the options or a corrected typo does not hide a copy. A translation does.

What is asked and the options are looked at separately. Exam writers often ask
several questions about one list of options ("the light reactions alone", "the
Calvin cycle alone" ...), and those are not copies. Set on the owner's sample files:
1,369 questions, where copies had as little as 38% of their whole wording in common
and such families as much as 69%.
"""
from __future__ import annotations

import html
import re
from collections import Counter, defaultdict

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.models.archive import IboItem, IboQuestion
from app.models.enums import ImportQuestionStatus
from app.models.imports import ImportJob, ImportQuestion
from app.services.archive_templates import source_label
from app.services.imports import assemble

# The share of the wording two questions must have in common ...
STEM = 0.6         # ... in what is asked,
WHOLE = 0.35       # and in all of it, options included;
WHOLE_SHORT = 0.6  # but more if what is asked is short: "Which is true?"
SHORT = 4          # runs of three words, so up to six words
MIN_RUNS = 4       # a question with less wording than this is not compared
COMMON = 60        # a run of words in more questions than this is a set phrase
SHOWN = 3
NOT_WORDING = ("instruction", "figure", "table", "legend")


def _runs(texts: list[str]) -> frozenset:
    """Every run of three words, within each text; short texts count as one run."""
    runs = set()
    for text in texts:
        found = re.findall(r"\w+", html.unescape(re.sub(r"<[^>]+>", "", text)).lower().translate(assemble.LOOKALIKES))
        runs.update(tuple(found[i:i + 3]) for i in range(max(1, len(found) - 2)) if found)
    return frozenset(runs)


def _both(asked: list[str], options: list[str]) -> tuple[frozenset, frozenset]:
    return _runs(asked), _runs(asked + options)


def runs_of(question: dict) -> tuple[frozenset, frozenset]:
    """Of an imported question (see assemble): what is asked, and everything."""
    asked = [b["text"] for b in question["stem"] if b["kind"] == "text"] + [i["text"] for i in question["items"]]
    return _both(asked, [o["text"] for i in question["items"] for o in i["options"]])


def _archive_runs(question: IboQuestion) -> tuple[frozenset, frozenset]:
    asked = [e.text or "" for e in question.elements if e.explanation_id is None and e.role not in NOT_WORDING]
    return _both(asked + [i.text for i in question.items], [o.text for i in question.items for o in i.options])


def _share(a: frozenset, b: frozenset) -> float:
    return len(a & b) / len(a | b) if a and b else 0.0


class Index:
    def __init__(self) -> None:
        self.entries: list[tuple[dict, tuple[frozenset, frozenset]]] = []
        self.where: dict[tuple, list[int]] = defaultdict(list)

    def add(self, about: dict, runs: tuple[frozenset, frozenset]) -> None:
        for run in runs[1]:
            self.where[run].append(len(self.entries))
        self.entries.append((about, runs))

    def like(self, runs: tuple[frozenset, frozenset]) -> list[dict]:
        """The most similar entries, as {"kind", "id", "label", "score"}."""
        if len(runs[1]) < MIN_RUNS:
            return []
        shared: Counter[int] = Counter()
        for run in runs[1]:
            places = self.where.get(run, ())
            if len(places) <= COMMON:
                shared.update(places)
        found = []
        for place, _ in shared.most_common(20):
            about, other = self.entries[place]
            whole = _share(runs[1], other[1])
            short = min(len(runs[0]), len(other[0])) <= SHORT
            asked = _share(runs[0], other[0]) if runs[0] or other[0] else 1.0
            if asked >= STEM and whole >= (WHOLE_SHORT if short else WHOLE):
                found.append({**about, "score": round(100 * whole)})
        return sorted(found, key=lambda f: -f["score"])[:SHOWN]


def mark_similar(db: Session, job: ImportJob) -> None:
    """Note on every waiting question of the job what it resembles: in the
    archive, or earlier in the same job. Of two copies the first stays clean."""
    index = Index()
    archive = select(IboQuestion).options(
        selectinload(IboQuestion.elements), selectinload(IboQuestion.items).selectinload(IboItem.options),
        selectinload(IboQuestion.exam)).execution_options(yield_per=500)
    own = {q.archive_question_id for q in job.questions}
    for question in db.scalars(archive):
        if question.id not in own:
            index.add({"kind": "archive", "id": question.id, "label": source_label(question)}, _archive_runs(question))
    for row in job.questions:
        runs = runs_of(row.data)
        if row.status is ImportQuestionStatus.WAITING:
            found = [f for f in index.like(runs) if f["id"] != row.data.get("in_archive") or f["kind"] != "archive"]
            if found != (row.data.get("similar") or []):
                row.data = {**row.data, "similar": found}
                row.warnings = assemble.check(row.data)
        if row.status is not ImportQuestionStatus.REJECTED:
            index.add({"kind": "import", "id": row.id, "label": row.data["label"]}, runs)
