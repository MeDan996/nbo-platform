"""The background work of an import.

Each request to the model is a row in `import_tasks`. A few threads in the web
process take waiting rows one at a time, so a job continues where it was after a
deployment, and two copies of the site never do the same work twice.

A task is taken by setting `lease_until`. Whoever holds the lease stores the
result; if the process dies, the lease runs out and the task is taken again.
"""
from __future__ import annotations

import logging
import threading
from datetime import timedelta

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.orm import Session

from app.config import settings
from app.db import utcnow
from app.models.archive import Olympiad
from app.models.enums import FileRole, ImportStatus, TaskKind, TaskStatus
from app.models.imports import ImportFile, ImportJob, ImportQuestion, ImportTask
from app.services import llm
from app.services.imports import assemble, extract, readers

log = logging.getLogger("nbo")

LEASE = timedelta(seconds=extract.TIMEOUT + 60)
MAX_ATTEMPTS = 4
PAGES_AT_ONCE = 4
BLOCKS_AT_ONCE = 1  # a block of table rows is as long as several pages
SUGGEST_AT_ONCE = 6
_IDLE_SECONDS = 5.0

_wake = threading.Event()
_stop = threading.Event()


# --------------------------------------------------------------------------- #
# Threads
# --------------------------------------------------------------------------- #
def start(session_factory) -> list[threading.Thread]:
    _stop.clear()
    threads = [
        threading.Thread(target=_loop, args=(session_factory,), name=f"import-{n}", daemon=True)
        for n in range(settings.import_workers)
    ]
    for thread in threads:
        thread.start()
    return threads


def stop() -> None:
    _stop.set()
    _wake.set()


def wake() -> None:
    """There is new work: do not wait for the next look."""
    _wake.set()


def _loop(session_factory) -> None:
    while not _stop.is_set():
        try:
            busy = run_one(session_factory)
        except Exception:
            log.exception("import: the worker failed")  # the task's lease will run out
            busy = False
        if not busy:
            _wake.wait(_IDLE_SECONDS)
            _wake.clear()


# --------------------------------------------------------------------------- #
# One task
# --------------------------------------------------------------------------- #
def run_one(session_factory) -> bool:
    """Take a task, do it, store the result. False if there was nothing to do."""
    with session_factory() as db:
        taken = _take(db)
    if taken is None:
        return False
    task_id, lease = taken

    result, error = None, None
    try:
        with session_factory() as db:
            request = _prepare(db, db.get(ImportTask, task_id))
        # No database connection is held while the model works, which takes minutes.
        result = request()
    except llm.LLMError as exc:
        error = exc.reason
    except Exception:
        log.exception("import task %s failed", task_id)
        error = "failed"

    with session_factory() as db:
        task = db.get(ImportTask, task_id)
        if task is None or task.lease_until != lease or task.status is not TaskStatus.RUNNING:
            return True  # the job was deleted, or someone else took over
        task.lease_until = None
        if error is None:
            task.status, task.result, task.error = TaskStatus.DONE, result, None
        else:
            _handle_failure(db, task, error)
        job_id = task.job_id
        db.commit()
        advance(db, job_id)
    return True


def _take(db: Session) -> tuple[int, object] | None:
    now = utcnow()
    free = and_(
        ImportTask.status.in_([TaskStatus.WAITING, TaskStatus.RUNNING]),
        or_(ImportTask.lease_until.is_(None), ImportTask.lease_until < now),
    )
    for task_id in db.scalars(select(ImportTask.id).where(free).order_by(ImportTask.id).limit(10)).all():
        lease = now + LEASE
        won = db.execute(
            update(ImportTask).where(ImportTask.id == task_id, free)
            .values(status=TaskStatus.RUNNING, lease_until=lease, attempts=ImportTask.attempts + 1)
            .execution_options(synchronize_session=False)
        ).rowcount
        db.commit()
        if won:
            return task_id, lease
    return None


def _handle_failure(db: Session, task: ImportTask, error: str) -> None:
    task.error = error
    first, last = task.spec.get("first"), task.spec.get("last")
    if error in ("too_long", "refused") and first is not None and last > first:
        # Smaller pieces: a reply that fits, or only the page that was refused lost.
        middle = (first + last) // 2
        for a, b in ((first, middle), (middle + 1, last)):
            db.add(ImportTask(job_id=task.job_id, kind=task.kind, spec={**task.spec, "first": a, "last": b}))
        db.delete(task)
        wake()
    elif error in ("key", "refused", "too_long") or task.attempts >= MAX_ATTEMPTS:
        task.status = TaskStatus.FAILED
    else:
        task.status = TaskStatus.WAITING
        task.lease_until = utcnow() + timedelta(seconds=30 * 2 ** task.attempts)


# --------------------------------------------------------------------------- #
# What each kind of task asks
# --------------------------------------------------------------------------- #
def _prepare(db: Session, task: ImportTask):
    """Read what the task needs, and return the request to make."""
    job, spec, notes = task.job, task.spec, task.job.notes or ""
    if task.kind is TaskKind.PLAN:
        files = []
        for number, file in enumerate(job.files, 1):
            pages = readers.read_pages(file.kind, file.data, 1, file.page_count, images=False)
            pages[0].image = readers.read_pages(file.kind, file.data, 1, 1)[0].image
            files.append((number, file.filename, pages))
        olympiads = [(o.code, o.name) for o in db.scalars(select(Olympiad).order_by(Olympiad.code))]
        return lambda: extract.ask_plan(files, olympiads, notes)

    if task.kind is TaskKind.SUGGEST:
        questions, pictures = [], []
        for row in db.scalars(select(ImportQuestion).where(ImportQuestion.id.in_(spec["questions"]))
                              .order_by(ImportQuestion.position)):
            questions.append(_for_suggestion(row))
            for index, block in enumerate(row.data["stem"]):
                if block["kind"] == "figure" and row.file and row.file.kind == "pdf":
                    pictures.append((f"Figure in question {row.id}, block {index}:",
                                     readers.crop_figure(row.file.data, block["page"], block["box"])[0]))
        return lambda: extract.ask_suggestions(questions, pictures)

    file, plan = db.get(ImportFile, spec["file"]), job.plan or {}
    first, last = spec["first"], spec["last"]
    if task.kind is TaskKind.ANSWERS:
        pages = readers.read_pages(file.kind, file.data, first, last)
        return lambda: extract.ask_answers(pages, plan, notes)
    # One page more, for a question that runs over. Rows of a table never do.
    pages = readers.read_pages(file.kind, file.data, first, last + (file.kind == "pdf"))
    return lambda: extract.ask_questions(pages, first, last, plan, notes)


def _for_suggestion(row: ImportQuestion) -> dict:
    return {
        "id": row.id,
        "stem": [b.get("text") or b.get("rows") or "(figure)" for b in row.data["stem"]],
        "items": [
            {"position": n, "label": i["label"], "type": i["type"], "text": i["text"], "options": i["options"],
             "answer": i["answer"] or None}
            for n, i in enumerate(row.data["items"])
        ],
    }


# --------------------------------------------------------------------------- #
# From one stage to the next
# --------------------------------------------------------------------------- #
def advance(db: Session, job_id: int) -> None:
    """Move the job on if all its tasks have ended. Safe to call at any time."""
    left = db.scalar(select(func.count(ImportTask.id)).where(
        ImportTask.job_id == job_id, ImportTask.status.in_([TaskStatus.WAITING, TaskStatus.RUNNING])))
    if left:
        return
    # Two threads can end the last two tasks at once. The lock lets one of them
    # through at a time, and the second finds the status already changed.
    job = db.scalars(select(ImportJob).where(ImportJob.id == job_id).with_for_update()
                     .execution_options(populate_existing=True)).first()
    if job is None:
        return
    tasks = db.scalars(select(ImportTask).where(ImportTask.job_id == job_id)
                       .execution_options(populate_existing=True)).all()
    failed = any(t.status is TaskStatus.FAILED for t in tasks if t.kind is not TaskKind.SUGGEST)
    if job.status is ImportStatus.PLANNING:
        if failed:
            job.status = ImportStatus.PLAN_FAILED
        else:
            job.plan = tasks[-1].result
            job.status = ImportStatus.PLANNED
    elif job.status is ImportStatus.EXTRACTING:
        if failed:
            job.status = ImportStatus.INCOMPLETE
        else:
            collect(db, job)
    elif job.status is ImportStatus.SUGGESTING:
        _use_suggestions(db, job, tasks)
        job.status = ImportStatus.READY
    db.commit()


def start_extraction(db: Session, job: ImportJob) -> None:
    """Split the files into requests. The caller commits and then calls `wake`."""
    for file in job.files:
        if file.role is FileRole.IGNORE:
            continue
        kind = TaskKind.ANSWERS if file.role is FileRole.ANSWER_KEY else TaskKind.QUESTIONS
        step = PAGES_AT_ONCE if file.kind == "pdf" else BLOCKS_AT_ONCE
        for first in range(1, file.page_count + 1, step):
            db.add(ImportTask(job_id=job.id, kind=kind, spec={
                "file": file.id, "first": first, "last": min(first + step - 1, file.page_count)}))
    job.status = ImportStatus.EXTRACTING


def collect(db: Session, job: ImportJob) -> None:
    """Make the job's questions from the replies, then ask for missing answers."""
    done = [t for t in db.scalars(select(ImportTask).where(
        ImportTask.job_id == job.id, ImportTask.status == TaskStatus.DONE))]
    done.sort(key=lambda t: (t.spec.get("file", 0), t.spec.get("first", 0)))
    batches = [(t.spec["file"], t.spec["first"], t.spec["last"], t.result)
               for t in done if t.kind is TaskKind.QUESTIONS]
    entries = [e for t in done if t.kind is TaskKind.ANSWERS for e in t.result["answers"]]

    files = {f.id: f for f in job.files}
    rows = []
    for position, (file_id, question) in enumerate(assemble.put_together(batches, entries), 1):
        _fix_figures(files[file_id], question)
        row = ImportQuestion(job_id=job.id, file_id=file_id, position=position, data=question,
                             warnings=assemble.check(question))
        db.add(row)
        rows.append(row)
    db.flush()

    unanswered = [r.id for r in rows if any(not i["answer"] for i in r.data["items"])]
    for n in range(0, len(unanswered), SUGGEST_AT_ONCE):
        db.add(ImportTask(job_id=job.id, kind=TaskKind.SUGGEST,
                          spec={"questions": unanswered[n:n + SUGGEST_AT_ONCE]}))
    job.status = ImportStatus.SUGGESTING if unanswered else ImportStatus.READY
    wake()


def _fix_figures(file: ImportFile, question: dict) -> None:
    """Keep figures that can be cut out, with their boxes adjusted."""
    kept = []
    for block in question["stem"]:
        if block["kind"] == "figure":
            if file.kind != "pdf" or not 1 <= block["page"] <= file.page_count:
                continue
            block = {**block, "box": readers.snap_box(file.data, block["page"], block["box"])}
        kept.append(block)
    question["stem"] = kept


def _use_suggestions(db: Session, job: ImportJob, tasks) -> None:
    rows = {r.id: r for r in db.scalars(select(ImportQuestion).where(ImportQuestion.job_id == job.id))}
    for task in tasks:
        if task.kind is not TaskKind.SUGGEST or task.status is not TaskStatus.DONE:
            continue
        for entry in task.result["answers"]:
            row = rows.get(entry["question"])
            if row is None or not 0 <= entry["item"] < len(row.data["items"]):
                continue
            items = [dict(i) for i in row.data["items"]]
            item = items[entry["item"]]
            if item["answer"] or not assemble.tidy(entry["answer"]):
                continue  # never replaces an answer the files give
            item.update(answer=assemble.tidy(entry["answer"]), source="suggested",
                        reason=assemble.tidy(entry["reason"]))
            row.data = {**row.data, "items": items}
            row.warnings = assemble.check(row.data)
