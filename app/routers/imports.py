"""Creative mode: import question banks and review what was found.

Who may do what:
- any staff member uploads, corrects the plan, and corrects their own questions
  until they send the job for review;
- a reviewer who is not the uploader approves or rejects; an admin always may.
"""
from __future__ import annotations

import hashlib

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import JSONResponse
from sqlalchemy import func, select
from starlette.datastructures import FormData

from app.archive.olympiads import IBO
from app.archive.sections import GROUP_SLUGS, canonical_paper
from app.db import utcnow
from app.models.archive import IboQuestion, Olympiad
from app.models.enums import FileRole, ImportQuestionStatus, ImportStatus, Role, TaskKind, TaskStatus
from app.models.imports import ImportFile, ImportJob, ImportPicture, ImportQuestion, ImportTask
from app.models.security import AuditLog
from app.responses import redirect
from app.routers.creative import _staff
from app.routers.issues import _clean_filename
from app.services import llm, markup
from app.services.archive_templates import rich_to_markdown, table_to_markdown
from app.services.imports import assemble, readers, worker
from app.services.imports.documents import as_png
from app.services.imports.extract import ITEM_TYPES
from app.services.imports.pictures import figure_png
from app.services.imports.publish import find_in_archive, paper_of, publish
from app.services.imports.similar import mark_similar
from app.templating import PageContext, get_context, templates

router = APIRouter(prefix="/creative/imports", tags=["imports"])

MAX_FILES = 30  # photos come one page at a time
MAX_FILE_MB = 25
MAX_PICTURE_MB = 10
WORKING = (ImportStatus.PLANNING, ImportStatus.EXTRACTING, ImportStatus.SUGGESTING)
SHOWN_PAGES = 4
# Warnings with which a question cannot join the archive.
BLOCKING = frozenset({"no_text", "no_items", "few_options", "same_labels", "bad_answer",
                      "in_archive", "source_unclear", "picture_missing"})


async def _form(request: Request) -> FormData:
    """The posted form, read here so that the handlers can be plain functions:
    they cut out figures, which would hold up every other request."""
    return await request.form(max_fields=5000)  # a tick for each question of a large job


# --------------------------------------------------------------------------- #
# Rights
# --------------------------------------------------------------------------- #
def _job(ctx: PageContext, job_id: int, lock: bool = False) -> ImportJob:
    user = _staff(ctx)
    job = ctx.db.get(ImportJob, job_id, with_for_update={"of": ImportJob} if lock else None)
    if job is None:
        raise HTTPException(status_code=404, detail="common.not_found")
    if job.uploader_id != user.id and not user.can(Role.REVIEWER):
        raise HTTPException(status_code=403, detail="common.forbidden")
    return job


def _manages(ctx: PageContext, job: ImportJob) -> bool:
    """Steers the import: the plan, sending for review, deleting."""
    return ctx.user.is_admin or job.uploader_id == ctx.user.id


def _decides(ctx: PageContext, job: ImportJob) -> bool:
    if job.status is not ImportStatus.IN_REVIEW:
        return False
    return ctx.user.is_admin or (ctx.user.can(Role.REVIEWER) and job.uploader_id != ctx.user.id)


def _edits(ctx: PageContext, job: ImportJob) -> bool:
    return _decides(ctx, job) or (job.status is ImportStatus.READY and _manages(ctx, job))


def _require(allowed: bool) -> None:
    if not allowed:
        raise HTTPException(status_code=403, detail="common.forbidden")


def _expect(job: ImportJob, *statuses: ImportStatus) -> None:
    """An old tab or a second click must not repeat a step."""
    if job.status not in statuses:
        raise HTTPException(status_code=409, detail="import.error.moved_on")


# --------------------------------------------------------------------------- #
# Jobs
# --------------------------------------------------------------------------- #
def _list_page(ctx: PageContext, status_code: int = 200, **extra):
    query = select(ImportJob).order_by(ImportJob.id.desc()).limit(200)
    if not ctx.user.can(Role.REVIEWER):
        query = query.where(ImportJob.uploader_id == ctx.user.id)
    jobs = list(ctx.db.scalars(query))
    counts = dict(ctx.db.execute(
        select(ImportQuestion.job_id, func.count(ImportQuestion.id)).group_by(ImportQuestion.job_id)).all())
    return templates.page(
        ctx, "creative/imports/list.html", status_code=status_code, nav="creative", jobs=jobs, counts=counts,
        accept=",".join(readers.KINDS), max_files=MAX_FILES, max_mb=MAX_FILE_MB,
        configured=llm.is_configured(), **extra,
    )


@router.get("")
def import_list(ctx: PageContext = Depends(get_context)):
    _staff(ctx)
    return _list_page(ctx)


@router.post("")
def upload(
    files: list[UploadFile] = File(default=[]),
    notes: str = Form(""),
    ctx: PageContext = Depends(get_context),
):
    user = _staff(ctx)

    def fail(reason: str, name: str = ""):
        return _list_page(ctx, 400, error=f"import.error.{reason}", error_file=name, notes=notes)

    if not llm.is_configured():
        return fail("not_configured")
    chosen = [f for f in files if f.filename]
    if not chosen:
        return fail("no_file")
    if len(chosen) > MAX_FILES:
        return fail("too_many")
    rows, photos = [], []
    for upload_ in sorted(chosen, key=lambda f: f.filename):  # photos in the order of their names
        name = _clean_filename(upload_.filename)
        data = upload_.file.read(MAX_FILE_MB * 1024 * 1024 + 1)
        if len(data) > MAX_FILE_MB * 1024 * 1024:
            return fail("too_large", name)
        try:
            kind = readers.kind_of(name)
            if kind == "image":
                readers.photos_to_pdf([data])  # to name the file that is broken
                photos.append((name, data))
            else:
                rows.append(_new_file(name, kind, data))
        except readers.UnreadableFile as exc:
            return fail(exc.reason, name)
    if photos:
        # Photos of one paper are its pages, so a question may run from one to the next.
        name = photos[0][0] + (f" (+{len(photos) - 1})" if len(photos) > 1 else "")
        rows.append(_new_file(name[:255], "pdf", readers.photos_to_pdf([data for _, data in photos])))
    files = [file for file, _ in rows]
    job = ImportJob(uploader_id=user.id, title=", ".join(f.filename for f in files)[:200],
                    notes=notes.strip()[:2000] or None, files=files, tasks=[ImportTask(kind=TaskKind.PLAN)])
    ctx.db.add(job)
    ctx.db.flush()
    for file, pictures in rows:
        for number, png in enumerate(pictures, 1):
            ctx.db.add(ImportPicture(job_id=job.id, file_id=file.id, number=number, data=png))
    response = redirect(ctx, f"/creative/imports/{job.id}")
    worker.wake()
    return response


def _new_file(name: str, kind: str, data: bytes) -> tuple[ImportFile, list[bytes]]:
    file = ImportFile(filename=name, kind=kind, sha256=hashlib.sha256(data).hexdigest(), size=len(data), data=data)
    if kind == "pdf":
        file.page_count = readers.count_pages(data)
        return file, []
    document = readers.read_blocks(kind, data)
    file.page_count, file.blocks, file.outline = len(document.blocks), document.blocks, document.outline or None
    return file, document.pictures


def _job_page(ctx: PageContext, job: ImportJob, status_code: int = 200, **extra):
    db = ctx.db
    tasks = list(db.scalars(select(ImportTask).where(ImportTask.job_id == job.id)))
    current = {ImportStatus.PLANNING: [TaskKind.PLAN], ImportStatus.PLAN_FAILED: [TaskKind.PLAN],
               ImportStatus.SUGGESTING: [TaskKind.SUGGEST]}.get(
        job.status, [TaskKind.QUESTIONS, TaskKind.ANSWERS])
    tasks = [t for t in tasks if t.kind in current]
    questions = list(job.questions)
    names = {f.id: f.filename for f in job.files}
    return templates.page(
        ctx, "creative/imports/job.html", status_code=status_code, nav="creative", job=job, plan=job.plan or {},
        working=job.status in WORKING,
        progress=(sum(t.status is TaskStatus.DONE for t in tasks), len(tasks)),
        # Taking longer than usual: the model was busy or gave an error, and is asked again.
        retrying=next((t.error for t in tasks if t.status is TaskStatus.WAITING and t.error), None),
        failed=[(names.get(t.spec.get("file")), t.spec, t.error) for t in tasks if t.status is TaskStatus.FAILED],
        questions=questions,
        waiting=sum(q.status is ImportQuestionStatus.WAITING for q in questions),
        missing=assemble.missing_numbers([q.data for q in questions]),
        olympiads=list(db.scalars(select(Olympiad).order_by(Olympiad.code))),
        roles=list(FileRole), manages=_manages(ctx, job), decides=_decides(ctx, job),
        excerpt=_excerpt, blocked=_blocked, **extra,
    )


def _blocked(row: ImportQuestion) -> bool:
    return any(w["code"] in BLOCKING for w in row.warnings)


def _excerpt(question: dict) -> str:
    texts = [b["text"] for b in question["stem"] if b["kind"] == "text"] + [i["text"] for i in question["items"]]
    return assemble.to_plain(" ".join(texts))[:160]


@router.get("/{job_id}")
def job_page(job_id: int, ctx: PageContext = Depends(get_context)):
    return _job_page(ctx, _job(ctx, job_id))


@router.post("/{job_id}/plan")
def confirm_plan(job_id: int, form: FormData = Depends(_form), ctx: PageContext = Depends(get_context)):
    """The person's version of the plan. Extraction starts from it."""
    job = _job(ctx, job_id, lock=True)
    _require(_manages(ctx, job))
    _expect(job, ImportStatus.PLANNED)

    def number(name: str) -> int:
        raw = str(form.get(name) or "").strip()
        return int(raw) if raw.isdigit() and len(raw) < 6 else 0

    olympiad = ctx.db.get(Olympiad, number("olympiad_id"))
    job.olympiad_id = olympiad.id if olympiad else None
    job.year = number("year") or None
    job.paper_code = " ".join(str(form.get("paper_code") or "").split())[:40] or None
    job.language = str(form.get("language") or "").strip().lower()[:5] or None
    job.expected_questions = number("expected_questions") or None
    job.is_collection = form.get("is_collection") == "1"
    job.sources = _sources(ctx, job, form) if job.is_collection else None
    job.notes = str(form.get("notes") or "").strip()[:2000] or None
    for file in job.files:
        answers = number(f"answers_from__{file.id}")
        file.answers_from = answers if 1 < answers <= file.page_count else None
        role = str(form.get(f"role__{file.id}") or "")
        if role in {r.value for r in FileRole}:
            file.role = FileRole(role)

    error = None
    if olympiad is None or not job.paper_code or not job.language:
        error = "incomplete"
    elif job.year is None or not 1950 <= job.year <= utcnow().year + 1:
        error = "year"
    elif not any(f.role is FileRole.QUESTIONS for f in job.files):
        error = "no_questions_file"
    elif not job.is_collection:
        exam = paper_of(ctx.db, job)
        if exam and ctx.db.scalar(select(func.count(IboQuestion.id)).where(IboQuestion.exam_id == exam.id)):
            error = "already_there"
    if error:
        ctx.db.flush()  # keep what was typed
        return _job_page(ctx, job, 400, error=f"import.error.{error}")
    job.title = f"{olympiad.code} {job.year} {job.paper_code}"[:200]
    worker.start_extraction(ctx.db, job)
    response = redirect(ctx, f"/creative/imports/{job.id}")
    worker.wake()
    return response


def _sources(ctx: PageContext, job: ImportJob, form: FormData) -> list[dict]:
    """What the names in a collection stand for, as the person confirmed it."""
    out = []
    for n, seen in enumerate((job.plan or {}).get("sources") or []):
        chosen = str(form.get(f"source__{n}") or "")
        olympiad = None
        if chosen == "new" and ctx.user.can(Role.REVIEWER):
            code = " ".join(seen["printed"].split())[:20]
            olympiad = ctx.db.scalars(select(Olympiad).where(func.lower(Olympiad.code) == code.lower())).first()
            if olympiad is None:
                olympiad = Olympiad(code=code, name=(seen["name"] or code)[:200])
                ctx.db.add(olympiad)
                ctx.db.flush()
        elif chosen.isdigit():
            olympiad = ctx.db.get(Olympiad, int(chosen))
        papers = {p["mark"]: " ".join(str(form.get(f"source__{n}__paper__{m}") or p["mark"]).split())[:40]
                  for m, p in enumerate(seen["papers"])}
        out.append({"printed": seen["printed"], "olympiad_id": olympiad and olympiad.id,
                    "code": olympiad.code if olympiad else "", "papers": papers})
    return out


@router.post("/{job_id}/retry")
def retry(job_id: int, ctx: PageContext = Depends(get_context)):
    """Ask again for what failed."""
    job = _job(ctx, job_id, lock=True)
    _require(_manages(ctx, job))
    _expect(job, ImportStatus.PLAN_FAILED, ImportStatus.INCOMPLETE)
    for task in job.tasks:
        if task.status is TaskStatus.FAILED:
            task.status, task.attempts, task.error, task.lease_until = TaskStatus.WAITING, 0, None, None
    job.status = ImportStatus.PLANNING if job.status is ImportStatus.PLAN_FAILED else ImportStatus.EXTRACTING
    response = redirect(ctx, f"/creative/imports/{job.id}")
    worker.wake()
    return response


@router.post("/{job_id}/continue")
def continue_without(job_id: int, ctx: PageContext = Depends(get_context)):
    """Go on without the pages that could not be read."""
    job = _job(ctx, job_id, lock=True)
    _require(_manages(ctx, job))
    _expect(job, ImportStatus.INCOMPLETE)
    worker.collect(ctx.db, job)
    return redirect(ctx, f"/creative/imports/{job.id}")


@router.post("/{job_id}/send")
def send_for_review(job_id: int, ctx: PageContext = Depends(get_context)):
    job = _job(ctx, job_id, lock=True)
    _require(_manages(ctx, job))
    _expect(job, ImportStatus.READY)
    if not job.questions:
        raise HTTPException(status_code=400, detail="import.error.nothing_found")
    mark_similar(ctx.db, job)  # the archive may have grown since the files were read
    job.status = ImportStatus.IN_REVIEW
    _audit(ctx, "import_sent_for_review", job.id)
    return redirect(ctx, f"/creative/imports/{job.id}")


@router.post("/{job_id}/delete")
def delete_job(job_id: int, ctx: PageContext = Depends(get_context)):
    job = _job(ctx, job_id, lock=True)
    _require(_manages(ctx, job))
    if any(q.status is ImportQuestionStatus.APPROVED for q in job.questions):
        raise HTTPException(status_code=400, detail="import.error.has_approved")
    _audit(ctx, "import_deleted", job.id, title=job.title)
    ctx.db.delete(job)
    return redirect(ctx, "/creative/imports")


def _audit(ctx: PageContext, action: str, job_id: int, **payload) -> None:
    ctx.db.add(AuditLog(actor_id=ctx.user.id, action=action, entity_type="import_job", entity_id=job_id,
                        payload=payload, ip_address=ctx.ip))


# --------------------------------------------------------------------------- #
# Pictures
# --------------------------------------------------------------------------- #
def _png(data: bytes) -> Response:
    return Response(content=data, media_type="image/png", headers={"Cache-Control": "private, max-age=3600"})


@router.get("/{job_id}/files/{file_id}/pages/{number}.png")
def page_picture(job_id: int, file_id: int, number: int, ctx: PageContext = Depends(get_context)):
    job = _job(ctx, job_id)
    file = next((f for f in job.files if f.id == file_id), None)
    if file is None or file.kind != "pdf" or not 1 <= number <= file.page_count:
        raise HTTPException(status_code=404, detail="common.not_found")
    return _png(readers.page_picture(file.data, number))


@router.get("/{job_id}/files/{file_id}/pictures/{number}.png")
def block_picture(job_id: int, file_id: int, number: int, ctx: PageContext = Depends(get_context)):
    job = _job(ctx, job_id)
    data = ctx.db.scalar(select(ImportPicture.data).where(
        ImportPicture.job_id == job.id, ImportPicture.file_id == file_id, ImportPicture.number == number))
    if data is None:
        raise HTTPException(status_code=404, detail="common.not_found")
    return _png(bytes(data))


@router.get("/{job_id}/questions/{question_id}/figures/{index}.png")
def figure_picture(job_id: int, question_id: int, index: int, ctx: PageContext = Depends(get_context)):
    row = _question(ctx, _job(ctx, job_id), question_id)
    stem = row.data["stem"]
    png = None
    if 0 <= index < len(stem) and stem[index]["kind"] == "figure":
        png = figure_png(ctx.db, row, stem[index])
    if png is None:
        raise HTTPException(status_code=404, detail="common.not_found")
    return _png(png)


# --------------------------------------------------------------------------- #
# Questions
# --------------------------------------------------------------------------- #
def _question(ctx: PageContext, job: ImportJob, question_id: int) -> ImportQuestion:
    row = ctx.db.get(ImportQuestion, question_id)
    if row is None or row.job_id != job.id:
        raise HTTPException(status_code=404, detail="common.not_found")
    return row


@router.get("/{job_id}/questions/{question_id}")
def question_page(job_id: int, question_id: int, ctx: PageContext = Depends(get_context)):
    job = _job(ctx, job_id)
    row = _question(ctx, job, question_id)
    data, file = row.data, row.file
    ids = [q.id for q in job.questions]
    at = ids.index(row.id)
    pages, blocks = [], []
    if file is not None:
        numbers = range(data["first_page"], min(data["last_page"], data["first_page"] + SHOWN_PAGES - 1) + 1)
        if file.kind == "pdf":
            pages = [n for n in numbers if 1 <= n <= file.page_count]
        else:
            blocks = worker.pages_of_file(file, numbers[0], numbers[-1])
    return templates.page(
        ctx, "creative/imports/question.html", nav="creative", job=job, row=row, q=data, pages=pages, blocks=blocks,
        editable=_edits(ctx, job) and row.status is ImportQuestionStatus.WAITING, decides=_decides(ctx, job),
        olympiads=list(ctx.db.scalars(select(Olympiad).order_by(Olympiad.code))) if job.is_collection else [],
        plain=assemble.to_plain, types=ITEM_TYPES, sections=GROUP_SLUGS, number=at + 1, total=len(ids),
        prev_id=ids[at - 1] if at else None, next_id=ids[at + 1] if at + 1 < len(ids) else None,
        rich=lambda text: markup.render(rich_to_markdown(assemble.to_rich(text))),
        table=lambda rows: markup.render(table_to_markdown(
            [[rich_to_markdown(assemble.to_rich(c)) for c in r] for r in rows])),
        official=lambda item: assemble.answer_value(item),
    )


@router.post("/{job_id}/questions/{question_id}")
def save_question(
    job_id: int, question_id: int, form: FormData = Depends(_form), ctx: PageContext = Depends(get_context)
):
    """Save the corrections, and approve or reject if asked to."""
    job = _job(ctx, job_id, lock=True)
    row = _question(ctx, job, question_id)
    action = str(form.get("action") or "save")
    here = f"/creative/imports/{job.id}/questions/{row.id}"

    if action == "reopen":
        _require(_decides(ctx, job) or (ctx.user.can(Role.REVIEWER) and job.status is ImportStatus.DONE
                                        and (ctx.user.is_admin or job.uploader_id != ctx.user.id)))
        if row.status is ImportQuestionStatus.REJECTED:
            row.status, job.status = ImportQuestionStatus.WAITING, ImportStatus.IN_REVIEW
        return redirect(ctx, here)

    _require(_edits(ctx, job))
    if row.status is not ImportQuestionStatus.WAITING:
        raise HTTPException(status_code=409, detail="import.error.moved_on")
    added = {}
    for name in ("stem__new__file", *(f"stem__{n}__file" for n in range(len(row.data["stem"])))):
        try:
            picture = _added_picture(ctx, job, form.get(name))
        except ValueError:
            return redirect(ctx, here + "?bad_picture=1")
        if picture:
            added[name] = {"kind": "figure", "added": picture}
    data = _from_form(row.data, form, may_confirm=_decides(ctx, job), added=added,
                      pages=row.file.page_count if row.file and row.file.kind == "pdf" else 0)
    if job.is_collection:
        data["source"] = _source_from_form(ctx, form, row.data.get("source"))
        data["in_archive"] = find_in_archive(ctx.db, job, data)
    row.data = data
    _refresh_checks(job)
    if action not in ("approve", "reject"):
        return redirect(ctx, here + "?saved=1")

    _require(_decides(ctx, job))
    if action == "approve":
        if not _approve(ctx, job, row):
            return redirect(ctx, here + "?blocked=1")
    else:
        _reject(ctx, job, row)

    waiting = [q for q in job.questions if q.status is ImportQuestionStatus.WAITING]
    if not waiting:
        job.status = ImportStatus.DONE
        return redirect(ctx, f"/creative/imports/{job.id}")
    following = next((q for q in waiting if q.position > row.position), waiting[0])
    return redirect(ctx, f"/creative/imports/{job.id}/questions/{following.id}")


def _approve(ctx: PageContext, job: ImportJob, row: ImportQuestion) -> bool:
    """Put the question into the archive. False if something stands in the way."""
    # Asked again now: another question may have brought the same source meanwhile.
    same = find_in_archive(ctx.db, job, row.data)
    if same != row.data.get("in_archive"):
        row.data = {**row.data, "in_archive": same}
        row.warnings = assemble.check(row.data)
    if _blocked(row):
        return False
    row.archive_question_id = publish(ctx.db, row).id
    row.status = ImportQuestionStatus.APPROVED
    row.reviewer_id = ctx.user.id
    _audit(ctx, "import_question_approved", job.id, question=row.id, label=row.data["label"])
    return True


def _reject(ctx: PageContext, job: ImportJob, row: ImportQuestion) -> None:
    row.status = ImportQuestionStatus.REJECTED
    row.reviewer_id = ctx.user.id
    _audit(ctx, "import_question_rejected", job.id, question=row.id, label=row.data["label"])


@router.post("/{job_id}/decide")
def decide_ticked(
    job_id: int, request: Request, form: FormData = Depends(_form), ctx: PageContext = Depends(get_context)
):
    """Approve the ticked questions as they are, or reject them.

    A question with a serious problem is not approved, only counted. An answer suggested by the AI stays a suggestion: confirming one means looking
    at it. The page sends the ticks a few at a time (import-select.js) and wants
    JSON; without scripts they come all at once.
    """
    job = _job(ctx, job_id, lock=True)
    _require(_decides(ctx, job))
    ticked = {int(q) for q in form.getlist("question") if str(q).isdigit()}
    rows = [q for q in job.questions if q.id in ticked and q.status is ImportQuestionStatus.WAITING]
    reject = form.get("action") == "reject"
    for row in rows if reject else ():
        _reject(ctx, job, row)
    done = len(rows) if reject else sum(_approve(ctx, job, row) for row in rows)
    if job.questions and not any(q.status is ImportQuestionStatus.WAITING for q in job.questions):
        job.status = ImportStatus.DONE
    skipped, word = len(rows) - done, "rejected" if reject else "approved"
    if "application/json" in request.headers.get("accept", ""):
        ctx.db.commit()
        return JSONResponse({"done": done, "skipped": skipped})
    return redirect(ctx, f"/creative/imports/{job.id}?{word}={done}&skipped={skipped}")


def _refresh_checks(job: ImportJob) -> None:
    """A changed number can settle, or cause, a warning on another question."""
    copies = [dict(q.data) for q in job.questions]
    assemble.relabel(copies)
    for question, data in zip(job.questions, copies):
        if question.status is ImportQuestionStatus.WAITING:
            if data != question.data:
                question.data = data
            question.warnings = assemble.check(data)


def _added_picture(ctx: PageContext, job: ImportJob, upload_) -> int | None:
    """Store a picture chosen in the review form. Raises ValueError if it is not one."""
    if not getattr(upload_, "filename", None):
        return None
    data = upload_.file.read(MAX_PICTURE_MB * 1024 * 1024 + 1)
    if len(data) > MAX_PICTURE_MB * 1024 * 1024:
        raise ValueError("too large")
    try:
        png = as_png(data)
    except Exception as exc:  # pymupdf raises several unrelated types
        raise ValueError("not a picture") from exc
    row = ImportPicture(job_id=job.id, number=0, data=png)
    ctx.db.add(row)
    ctx.db.flush()
    return row.id


def _source_from_form(ctx: PageContext, form, old: dict | None) -> dict | None:
    """The question's own source. No olympiad means that it has none."""
    chosen = str(form.get("source_olympiad") or "")
    if chosen == "unclear":
        return old
    olympiad = ctx.db.get(Olympiad, int(chosen)) if chosen.isdigit() else None
    if olympiad is None:
        return None
    year = str(form.get("source_year") or "").strip()
    paper = " ".join(str(form.get("source_paper") or "").split())[:40] or "Main"
    number = str(form.get("source_number") or "").strip()
    printed = (old or {}).get("printed") or ""
    valid = year.isdigit() and 1950 <= int(year) <= 2100
    return {"printed": printed, "olympiad_id": olympiad.id if valid else None, "year": int(year) if valid else None,
            "paper": canonical_paper(paper) if olympiad.code == IBO else paper,
            "number": number.lstrip("0") if number.isdigit() and len(number) < 6 else ""}


def _drawn_figure(form, name: str, pages: int) -> dict | None:
    """A frame drawn on a page: "page,left,top,right,bottom" (see import-crop.js)."""
    parts = str(form.get(name) or "").split(",")
    if len(parts) != 5 or not all(p.isdigit() and len(p) < 5 for p in parts):
        return None
    page, *box = map(int, parts)
    if not 1 <= page <= pages or max(box) > 1000 or box[0] >= box[2] or box[1] >= box[3]:
        return None
    return {"kind": "figure", "page": page, "box": box}


def _from_form(old: dict, form, may_confirm: bool, pages: int, added: dict[str, dict]) -> dict:
    def text(name: str) -> str:
        return assemble.tidy(str(form.get(name) or ""))

    stem = []
    for n, block in enumerate(old["stem"]):
        if form.get(f"stem__{n}__remove"):
            continue
        if block["kind"] == "text":
            block = {"kind": "text", "text": text(f"stem__{n}")}
            if not block["text"]:
                continue
        elif block["kind"] == "table":
            lines = str(form.get(f"stem__{n}") or "").splitlines()
            block = {"kind": "table", "rows": [[assemble.tidy(c) for c in line.split("|")] for line in lines if line.strip()]}
            if not block["rows"]:
                continue
        else:
            block = added.get(f"stem__{n}__file") or _drawn_figure(form, f"stem__{n}__box", pages) or block
        stem.append(block)
    if text("stem__new"):
        stem.append({"kind": "text", "text": text("stem__new")})

    figure = added.get("stem__new__file") or _drawn_figure(form, "stem__new__box", pages)
    if figure:
        stem.append(figure)

    items = []
    for n, before in enumerate(old["items"]):
        kind = str(form.get(f"item__{n}__type") or "")
        options = []
        for m in range(len(before["options"]) + 1):  # one more: an empty row for adding
            label = assemble.option_label(str(form.get(f"item__{n}__opt__{m}__label") or ""))
            option = text(f"item__{n}__opt__{m}__text")
            if option:
                options.append({"label": label or chr(65 + len(options) % 26), "text": option})
        item = {
            **before, "label": text(f"item__{n}__label")[:10], "type": kind if kind in ITEM_TYPES else before["type"],
            "text": text(f"item__{n}__text"), "options": options, "explanation": text(f"item__{n}__explanation"),
        }
        answer = text(f"item__{n}__answer")
        if answer != before["answer"]:
            item.update(answer=answer, source="person" if answer else "", reason="")
            item.pop("file_answer", None)
        elif may_confirm and before["source"] == "suggested" and form.get(f"item__{n}__confirm"):
            item["source"] = "person"
        items.append(item)

    language = text("language").lower()
    points = text("points").replace(",", ".")
    section = str(form.get("section") or "")
    return {
        **old, "language": language if language.isalpha() and len(language) == 2 else old.get("language"),
        "part": text("part")[:40], "number": text("number")[:20], "stem": stem, "items": items,
        "section": section if section in GROUP_SLUGS else "", "explanation": text("explanation"),
        "points": float(points) if points.replace(".", "", 1).isdigit() else None,
    }
