"""Creative mode: import question banks and review what was found.

Who may do what:
- any staff member uploads, corrects the plan, and corrects their own questions
  until they send the job for review;
- a reviewer who is not the uploader approves or rejects; an admin always may.
"""
from __future__ import annotations

import hashlib

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, Response, UploadFile
from sqlalchemy import func, select
from starlette.datastructures import FormData

from app.archive.sections import GROUP_SLUGS
from app.db import utcnow
from app.models.archive import IboQuestion, Olympiad
from app.models.enums import FileRole, ImportQuestionStatus, ImportStatus, Role, TaskKind, TaskStatus
from app.models.imports import ImportFile, ImportJob, ImportQuestion, ImportTask
from app.models.security import AuditLog
from app.responses import redirect
from app.routers.creative import _staff
from app.routers.issues import _clean_filename
from app.services import llm, markup
from app.services.archive_templates import rich_to_markdown, table_to_markdown
from app.services.imports import assemble, readers, worker
from app.services.imports.extract import ITEM_TYPES
from app.services.imports.publish import paper_of, publish
from app.templating import PageContext, get_context, templates

router = APIRouter(prefix="/creative/imports", tags=["imports"])

MAX_FILES = 10
MAX_FILE_MB = 25
WORKING = (ImportStatus.PLANNING, ImportStatus.EXTRACTING, ImportStatus.SUGGESTING)
SHOWN_PAGES = 4


async def _form(request: Request) -> FormData:
    """The posted form, read here so that the handlers can be plain functions:
    they cut out figures, which would hold up every other request."""
    return await request.form()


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
    rows = []
    for upload_ in chosen:
        name = _clean_filename(upload_.filename)
        data = upload_.file.read(MAX_FILE_MB * 1024 * 1024 + 1)
        if len(data) > MAX_FILE_MB * 1024 * 1024:
            return fail("too_large", name)
        try:
            kind = readers.kind_of(name)
            pages = readers.count_pages(kind, data)
        except readers.UnreadableFile as exc:
            return fail(exc.reason, name)
        rows.append(ImportFile(filename=name, kind=kind, sha256=hashlib.sha256(data).hexdigest(),
                               size=len(data), data=data, page_count=pages))
    job = ImportJob(uploader_id=user.id, title=", ".join(r.filename for r in rows)[:200],
                    notes=notes.strip()[:2000] or None, files=rows, tasks=[ImportTask(kind=TaskKind.PLAN)])
    ctx.db.add(job)
    ctx.db.flush()
    response = redirect(ctx, f"/creative/imports/{job.id}")
    worker.wake()
    return response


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
        excerpt=_excerpt, **extra,
    )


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
    job.notes = str(form.get("notes") or "").strip()[:2000] or None
    for file in job.files:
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
    else:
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


@router.get("/{job_id}/questions/{question_id}/figures/{index}.png")
def figure_picture(job_id: int, question_id: int, index: int, ctx: PageContext = Depends(get_context)):
    row = _question(ctx, _job(ctx, job_id), question_id)
    stem = row.data["stem"]
    if not 0 <= index < len(stem) or stem[index]["kind"] != "figure" or row.file is None:
        raise HTTPException(status_code=404, detail="common.not_found")
    return _png(readers.crop_figure(row.file.data, stem[index]["page"], stem[index]["box"])[0])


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
            blocks = readers.read_pages(file.kind, file.data, numbers[0], numbers[-1])
    return templates.page(
        ctx, "creative/imports/question.html", nav="creative", job=job, row=row, q=data, pages=pages, blocks=blocks,
        editable=_edits(ctx, job) and row.status is ImportQuestionStatus.WAITING, decides=_decides(ctx, job),
        types=ITEM_TYPES, sections=GROUP_SLUGS, number=at + 1, total=len(ids),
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
    row.data = _from_form(row.data, form, may_confirm=_decides(ctx, job),
                          pages=row.file.page_count if row.file and row.file.kind == "pdf" else 0)
    _refresh_checks(job)
    if action not in ("approve", "reject"):
        return redirect(ctx, here + "?saved=1")

    _require(_decides(ctx, job))
    if action == "approve":
        if any(w["code"] in ("no_text", "no_items", "few_options", "same_labels", "bad_answer") for w in row.warnings):
            return redirect(ctx, here + "?blocked=1")
        archived = publish(ctx.db, row)
        row.archive_question_id = archived.id
        row.status = ImportQuestionStatus.APPROVED
    else:
        row.status = ImportQuestionStatus.REJECTED
    row.reviewer_id = ctx.user.id
    _audit(ctx, f"import_question_{row.status.value}", job.id, question=row.id, label=row.data["label"])

    waiting = [q for q in job.questions if q.status is ImportQuestionStatus.WAITING]
    if not waiting:
        job.status = ImportStatus.DONE
        return redirect(ctx, f"/creative/imports/{job.id}")
    following = next((q for q in waiting if q.position > row.position), waiting[0])
    return redirect(ctx, f"/creative/imports/{job.id}/questions/{following.id}")


def _refresh_checks(job: ImportJob) -> None:
    """A changed number can settle, or cause, a warning on another question."""
    copies = [dict(q.data) for q in job.questions]
    assemble.relabel(copies)
    for question, data in zip(job.questions, copies):
        if question.status is ImportQuestionStatus.WAITING:
            if data != question.data:
                question.data = data
            question.warnings = assemble.check(data)


def _drawn_figure(form, name: str, pages: int) -> dict | None:
    """A frame drawn on a page: "page,left,top,right,bottom" (see import-crop.js)."""
    parts = str(form.get(name) or "").split(",")
    if len(parts) != 5 or not all(p.isdigit() and len(p) < 5 for p in parts):
        return None
    page, *box = map(int, parts)
    if not 1 <= page <= pages or max(box) > 1000 or box[0] >= box[2] or box[1] >= box[3]:
        return None
    return {"kind": "figure", "page": page, "box": box}


def _from_form(old: dict, form, may_confirm: bool, pages: int) -> dict:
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
            block = _drawn_figure(form, f"stem__{n}__box", pages) or block
        stem.append(block)
    if text("stem__new"):
        stem.append({"kind": "text", "text": text("stem__new")})

    figure = _drawn_figure(form, "stem__new__box", pages)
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

    points = text("points").replace(",", ".")
    section = str(form.get("section") or "")
    return {
        **old, "part": text("part")[:40], "number": text("number")[:20], "stem": stem, "items": items,
        "section": section if section in GROUP_SLUGS else "", "explanation": text("explanation"),
        "points": float(points) if points.replace(".", "", 1).isdigit() else None,
    }
