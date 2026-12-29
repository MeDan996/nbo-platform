"""The background work of an import.

Each request to the model is a row in `import_tasks`. A few threads in the process that
does the background work (app/services/background.py) take waiting rows one at a time, so a
job continues where it was after a deployment, and two copies of the site never do the same
work twice.

A task is taken by setting `lease_until`. Whoever holds the lease stores the
result; if the process dies, the lease runs out and the task is taken again.
"""
from __future__ import annotations

import logging
import re
import threading
from datetime import timedelta

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.orm import Session

from app.config import settings
from app.db import utcnow
from app.models.archive import Olympiad
from app.models.enums import FileRole, ImportStatus, TaskKind, TaskStatus
from app.models.imports import ImportFile, ImportJob, ImportPicture, ImportQuestion, ImportTask
from app.services import llm
from app.services.imports import assemble, extract, readers
from app.services.imports.pictures import figure_png
from app.services.imports.publish import find_in_archive
from app.services.imports.similar import mark_similar

log = logging.getLogger("nbo")

LEASE = timedelta(seconds=extract.TIMEOUT + 60)
MAX_ATTEMPTS = 4
PAGES_AT_ONCE = 4
BLOCKS_AT_ONCE = 1  # a block of table rows is as long as several pages
SUGGEST_AT_ONCE = 6
_IDLE_SECONDS = 5.0

_wake = threading.Event()
_stop = threading.Event()
_held: dict[int, object] = {}  # the tasks this process is working on, and their leases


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


def give_back(session_factory) -> None:
    """The process ends: let another one have the tasks now, and not when the lease runs out.
    A reply that still comes is thrown away, because the lease is not ours any more."""
    held = dict(_held)
    if not held:
        return
    with session_factory() as db:
        for task_id, lease in held.items():
            db.execute(
                update(ImportTask)
                .where(ImportTask.id == task_id, ImportTask.lease_until == lease,
                       ImportTask.status == TaskStatus.RUNNING)
                .values(status=TaskStatus.WAITING, lease_until=None, attempts=ImportTask.attempts - 1)
                .execution_options(synchronize_session=False)
            )
        db.commit()


def wake() -> None:
    """There is new work: do not wait for the next look. Another process finds it by itself
    within some seconds."""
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
    _held[taken[0]] = taken[1]
    try:
        return _do(session_factory, *taken)
    finally:
        _held.pop(taken[0], None)


def _do(session_factory, task_id: int, lease) -> bool:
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
            pages = pages_of_file(file, 1, file.page_count, images=False)
            if file.kind == "pdf":
                # Scans have no text, so the plan is made from pictures: more of them.
                shown = 1 if any(p.text.strip() for p in pages) else 8
                for page, picture in zip(pages, pages_of_file(file, 1, shown)):
                    page.image = picture.image
            files.append((number, file.filename, pages, file.outline or ""))
        olympiads = [(o.code, o.name) for o in db.scalars(select(Olympiad).order_by(Olympiad.code))]
        return lambda: extract.ask_plan(files, olympiads, notes)

    if task.kind is TaskKind.SUGGEST:
        questions, pictures = [], []
        for row in db.scalars(select(ImportQuestion).where(ImportQuestion.id.in_(spec["questions"]))
                              .order_by(ImportQuestion.position)):
            questions.append(_for_suggestion(row))
            for index, block in enumerate(row.data["stem"]):
                png = figure_png(db, row, block) if block["kind"] == "figure" else None
                if png:
                    pictures.append((f"Figure in question {row.id}, block {index}:", png))
        return lambda: extract.ask_suggestions(questions, pictures)

    file, plan = db.get(ImportFile, spec["file"]), job.plan or {}
    first, last = spec["first"], spec["last"]
    if task.kind is TaskKind.ANSWERS:
        pages = pages_of_file(file, first, last)
        pictures = _pictures(db, file, pages)
        return lambda: extract.ask_answers(pages, plan, notes, pictures)
    # One page more, for a question that runs over, unless a question starts there.
    pages = pages_of_file(file, first, last + 1)
    if file.kind != "pdf" and pages[-1].number > last and pages[-1].clean:
        pages.pop()
    pictures = _pictures(db, file, pages)
    return lambda: extract.ask_questions(pages, first, last, plan, notes, pictures)


def pages_of_file(file: ImportFile, first: int, last: int, images: bool = True) -> list[readers.Page]:
    if file.kind == "pdf":
        return readers.pages_of(file.data, first, last, images)
    # Files uploaded before blocks were stored are cut now, in the same way.
    return readers.blocks_of(file.blocks or readers.read_blocks(file.kind, file.data).blocks, first, last)


def _pictures(db: Session, file: ImportFile, pages: list[readers.Page]) -> list[tuple[str, bytes]]:
    wanted = {n for page in pages for n in page.pictures}
    if not wanted:
        return []
    found = db.execute(select(ImportPicture.number, ImportPicture.data).where(
        ImportPicture.file_id == file.id, ImportPicture.number.in_(wanted)).order_by(ImportPicture.number))
    return [(f"[picture {number}]:", bytes(data)) for number, data in found]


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
    # Several threads can end tasks at the same time. The lock lets them through one
    # by one, and only then are the tasks counted: the thread before may have
    # started the next stage, with tasks of its own.
    job = db.scalars(select(ImportJob).where(ImportJob.id == job_id).with_for_update()
                     .execution_options(populate_existing=True)).first()
    if job is None:
        return
    left = db.scalar(select(func.count(ImportTask.id)).where(
        ImportTask.job_id == job_id, ImportTask.status.in_([TaskStatus.WAITING, TaskStatus.RUNNING])))
    if left:
        db.rollback()  # lets go of the lock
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
        count, answers = file.page_count, file.answers_from
        if file.role is FileRole.ANSWER_KEY:
            work = [(TaskKind.ANSWERS, 1, count)]
        elif answers and 1 < answers <= count:
            # The page where the answers begin can still hold the last questions.
            work = [(TaskKind.QUESTIONS, 1, answers), (TaskKind.ANSWERS, answers, count)]
        else:
            work = [(TaskKind.QUESTIONS, 1, count)]
        step = PAGES_AT_ONCE if file.kind == "pdf" else BLOCKS_AT_ONCE
        for kind, start, end in work:
            for first in range(start, end + 1, step):
                db.add(ImportTask(job_id=job.id, kind=kind, spec={
                    "file": file.id, "first": first, "last": min(first + step - 1, end)}))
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
    texts: dict[int, dict[int, str]] = {}  # what is written over the pictures of a file
    rows = []
    found = assemble.put_together(batches, entries, (job.sources or []) if job.is_collection else None)
    for position, (file_id, question) in enumerate(found, 1):
        _fix_figures(db, files[file_id], question, texts)
        question["in_archive"] = find_in_archive(db, job, question)
        row = ImportQuestion(job_id=job.id, file_id=file_id, position=position, data=question,
                             warnings=assemble.check(question))
        db.add(row)
        rows.append(row)
    db.flush()
    db.expire(job, ["questions"])
    mark_similar(db, job)

    unanswered = [r.id for r in rows if any(not i["answer"] for i in r.data["items"])]
    for n in range(0, len(unanswered), SUGGEST_AT_ONCE):
        db.add(ImportTask(job_id=job.id, kind=TaskKind.SUGGEST,
                          spec={"questions": unanswered[n:n + SUGGEST_AT_ONCE]}))
    job.status = ImportStatus.SUGGESTING if unanswered else ImportStatus.READY
    wake()


_WRITTEN_OVER = re.compile(r"((?:\[picture \d+\]\n)+)\(written over the picture: (.*?)\)$", re.M)


def _fix_figures(db: Session, file: ImportFile, question: dict, texts: dict) -> None:
    """Adjust the boxes, and note figures that are missing or incomplete."""
    if file.kind != "pdf" and file.id not in texts:
        texts[file.id] = {
            int(n): written
            for block in file.blocks or [] for marks, written in _WRITTEN_OVER.findall(block["text"])
            for n in re.findall(r"\d+", marks)
        }
    kept = []
    for block in question["stem"]:
        if block["kind"] != "figure":
            kept.append(block)
        elif file.kind == "pdf":
            page = block.get("page") or 0
            if 1 <= page <= file.page_count:
                kept.append({**block, "box": readers.snap_box(file.data, page, block["box"])})
        elif db.scalar(select(ImportPicture.id).where(
                ImportPicture.file_id == file.id, ImportPicture.number == (block.get("picture") or 0))):
            written = texts[file.id].get(block["picture"])
            kept.append({**block, **({"written": written} if written else {})})
        else:
            kept.append({"kind": "figure", "missing": True})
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
