"""Creative mode: browse the question archive and start a draft from any question."""
from __future__ import annotations

from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Response
from sqlalchemy import func, or_, select
from sqlalchemy.orm import selectinload

from app.archive.sections import GROUP_SLUGS, canonical_paper
from app.archive.olympiads import IBO
from app.models.archive import IboAsset, IboExam, IboItem, IboQuestion, IboQuestionElement, Olympiad
from app.models.content import Question
from app.models.enums import Role
from app.models.security import AuditLog
from app.responses import redirect
from app.routers.creative import _staff
from app.services import markup, reserved
from app.services.auth import require_reviewer
from app.services.archive_templates import build_draft, rich_to_markdown, source_label, table_to_markdown
from app.templating import PageContext, get_context, templates

router = APIRouter(prefix="/creative/archive", tags=["archive"])

PAGE_SIZE = 40


@router.get("")
def archive_list(
    ctx: PageContext = Depends(get_context),
    olympiad: str = "",
    year: str = "",
    paper: str = "",
    q: str = "",
    fmt: str = "",
    section: str = "",
    review: str = "",
    page: int = 1,
):
    user = _staff(ctx)
    db = ctx.db
    stmt = select(IboQuestion).join(IboExam)
    exams = list(db.scalars(
        select(IboExam).join(Olympiad).order_by(Olympiad.code, IboExam.year, IboExam.paper_code)))
    olympiads = list({e.olympiad.code: e.olympiad for e in exams}.values())
    if olympiad in {o.code for o in olympiads}:
        stmt = stmt.join(Olympiad).where(Olympiad.code == olympiad)
        exams = [e for e in exams if e.olympiad.code == olympiad]
    else:
        olympiad = ""
    years, papers = {str(e.year) for e in exams}, {e.paper_code for e in exams}
    # A year or paper chosen before switching olympiad may not exist in the new one.
    if olympiad and year not in years:
        year = ""
    if paper not in papers:
        paper = canonical_paper(paper)  # old links with ?paper=1 or ?paper=2 keep working
    if olympiad and paper not in papers:
        paper = ""
    if year.isdigit():
        stmt = stmt.where(IboExam.year == int(year))
    if paper:
        stmt = stmt.where(IboExam.paper_code == paper)
    if fmt:
        stmt = stmt.where(IboQuestion.format == fmt)
    if section in GROUP_SLUGS:
        stmt = stmt.where(IboQuestion.section_group == section)
    else:
        section = ""
    if review == "hide":
        stmt = stmt.where(IboQuestion.needs_review.is_(False))
    elif review == "only":
        stmt = stmt.where(IboQuestion.needs_review.is_(True))
    if q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where(or_(
            IboQuestion.title.ilike(like),
            IboQuestion.id.in_(select(IboQuestionElement.question_id).where(IboQuestionElement.text_plain.ilike(like))),
            IboQuestion.id.in_(select(IboItem.question_id).where(IboItem.text_plain.ilike(like))),
        ))
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    page = max(1, page)
    rows = list(db.scalars(
        stmt.options(selectinload(IboQuestion.exam), selectinload(IboQuestion.elements),
                     selectinload(IboQuestion.items))
        .order_by(IboExam.olympiad_id, IboExam.year, IboExam.paper_code, IboQuestion.number)
        .offset((page - 1) * PAGE_SIZE).limit(PAGE_SIZE)
    ))
    used = dict(db.execute(
        select(Question.archive_question_id, func.count(Question.id))
        .where(Question.archive_question_id.in_([r.id for r in rows]), reserved.visible_to(user))
        .group_by(Question.archive_question_id)
    ).all()) if rows else {}

    present = set(db.scalars(select(IboQuestion.section_group).where(IboQuestion.section_group.is_not(None)).distinct()))
    sections = [slug for slug in GROUP_SLUGS if slug in present]
    formats = list(db.scalars(select(IboQuestion.format).distinct().order_by(IboQuestion.format)))

    def excerpt(question: IboQuestion) -> str:
        for e in question.elements:
            if e.explanation_id is None and e.role in ("paragraph", "statement_lead") and e.text_plain:
                return e.text_plain
        return question.items[0].text_plain if question.items else ""

    return templates.page(
        ctx, "creative/archive_list.html", nav="creative",
        questions=rows, excerpt=excerpt, used=used, total=total, page=page,
        pages=max(1, -(-total // PAGE_SIZE)), papers=sorted(papers), olympiads=olympiads, label=source_label, sections=sections, formats=formats,
        years=sorted(years),
        filters=(filters := {"olympiad": olympiad, "year": year, "paper": paper, "q": q, "fmt": fmt, "section": section,
                             "review": review}),
        base_qs=urlencode({k: v for k, v in filters.items() if v}),
    )


def _archive_question(ctx: PageContext, qid: int) -> IboQuestion:
    question = ctx.db.get(IboQuestion, qid)
    if question is None:
        raise HTTPException(status_code=404, detail="common.not_found")
    return question


@router.get("/assets/{asset_id}")
def archive_asset(asset_id: int, ctx: PageContext = Depends(get_context)):
    _staff(ctx)
    row = ctx.db.execute(select(IboAsset.data, IboAsset.mime).where(IboAsset.id == asset_id)).first()
    if row is None:
        raise HTTPException(status_code=404, detail="common.not_found")
    return Response(content=bytes(row.data), media_type=row.mime,
                    headers={"Cache-Control": "private, max-age=86400", "X-Content-Type-Options": "nosniff"})


# --------------------------------------------------------------------------- #
# Olympiads (declared before "/{qid}", which would otherwise take the address)
# --------------------------------------------------------------------------- #
def _olympiads_page(ctx: PageContext, status_code: int = 200, **extra):
    return templates.page(
        ctx, "creative/olympiads.html", status_code=status_code, nav="creative",
        olympiads=list(ctx.db.scalars(select(Olympiad).order_by(Olympiad.code))),
        papers=dict(ctx.db.execute(
            select(IboExam.olympiad_id, func.count(IboExam.id)).group_by(IboExam.olympiad_id)).all()),
        **extra,
    )


@router.get("/olympiads")
def olympiad_list(ctx: PageContext = Depends(get_context), user=Depends(require_reviewer)):
    return _olympiads_page(ctx)


@router.post("/olympiads")
@router.post("/olympiads/{olympiad_id}")
def save_olympiad(
    olympiad_id: int | None = None,
    code: str = Form(""),
    name: str = Form(""),
    country: str = Form(""),
    usage_notes: str = Form(""),
    ctx: PageContext = Depends(get_context),
    user=Depends(require_reviewer),
):
    """Add an olympiad, or change one."""
    db = ctx.db
    row = None
    if olympiad_id is not None:
        row = db.get(Olympiad, olympiad_id)
        if row is None:
            raise HTTPException(status_code=404, detail="common.not_found")
    code, name = " ".join(code.split())[:20], " ".join(name.split())[:200]
    if row is not None and row.code == IBO:
        code = IBO  # section rules look for this code
    if not code or not name:
        return _olympiads_page(ctx, 400, error="olympiads.error.required")
    clash = db.scalar(select(Olympiad.id).where(
        func.lower(Olympiad.code) == code.lower(), Olympiad.id != (olympiad_id or 0)))
    if clash:
        return _olympiads_page(ctx, 400, error="olympiads.error.taken")
    if row is None:
        row = Olympiad()
        db.add(row)
    row.code, row.name = code, name
    row.country = country.strip()[:80] or None
    row.usage_notes = usage_notes.strip()[:2000] or None
    db.flush()
    db.add(AuditLog(actor_id=user.id, action="olympiad_saved", entity_type="olympiad",
                    entity_id=row.id, payload={"code": code, "name": name}, ip_address=ctx.ip))
    return redirect(ctx, "/creative/archive/olympiads")


@router.get("/{qid}")
def archive_detail(qid: int, ctx: PageContext = Depends(get_context)):
    user = _staff(ctx)
    question = _archive_question(ctx, qid)
    stem = [e for e in question.elements if e.explanation_id is None]
    legends = {}
    for e in stem:
        if e.parent_id is not None:
            legends.setdefault(e.parent_id, []).append(e)
    expl_by_item: dict[int | None, list] = {}
    for x in question.explanations:
        expl_by_item.setdefault(x.item_id, []).append(x)
    expl_elements = {}
    for e in question.elements:
        if e.explanation_id is not None:
            expl_elements.setdefault(e.explanation_id, []).append(e)

    drafts_stmt = select(Question).where(
        Question.archive_question_id == question.id, reserved.visible_to(user))
    if not user.can(Role.REVIEWER):
        drafts_stmt = drafts_stmt.where(Question.author_id == user.id)
    drafts = list(ctx.db.scalars(drafts_stmt.order_by(Question.created_at.desc())))

    siblings = list(ctx.db.scalars(
        select(IboQuestion.id).where(IboQuestion.exam_id == question.exam_id).order_by(IboQuestion.number)))
    idx = siblings.index(question.id)
    return templates.page(
        ctx, "creative/archive_detail.html", nav="creative",
        q=question, stem=stem, legends=legends, expl_by_item=expl_by_item, expl_elements=expl_elements,
        drafts=drafts, label=source_label(question),
        rich=lambda text: markup.render(rich_to_markdown(text)),
        table_md=lambda rows: markup.render(table_to_markdown(rows or [])),
        prev_id=siblings[idx - 1] if idx > 0 else None,
        next_id=siblings[idx + 1] if idx + 1 < len(siblings) else None,
    )


@router.post("/{qid}/use")
def use_as_template(qid: int, ctx: PageContext = Depends(get_context)):
    """Copy an archive question into a new draft and open it in the editor."""
    user = _staff(ctx)
    question = _archive_question(ctx, qid)
    draft = build_draft(ctx.db, question, user.id)
    ctx.db.add(AuditLog(actor_id=user.id, action="question.from_archive", entity_type="question",
                        entity_id=draft.id, payload={"archive_question_id": question.id}))
    ctx.db.flush()
    return redirect(ctx, f"/creative/questions/{draft.id}?from_archive=1")
