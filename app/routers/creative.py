"""Creative mode: authoring questions, reviewing them, and assembling exams."""
from __future__ import annotations

import base64
import re
import secrets
from pathlib import Path
from urllib.parse import parse_qsl, urlencode

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel
from sqlalchemy import func, or_, select

from app.config import UPLOAD_DIR, settings
from app.db import utcnow
from app.models.content import (
    Figure,
    FigureTranslation,
    FigureVersion,
    Question,
    QuestionReview,
    QuestionTranslation,
    Statement,
    StatementTranslation,
    Topic,
)
from app.models.enums import (
    Difficulty,
    ExamMode,
    ExamStatus,
    ImportStatus,
    QuestionStatus,
    QuestionType,
    ReviewDecision,
    Role,
)
from app.models.archive import IboQuestion
from app.models.imports import ImportJob
from app.models.exam import Exam, ExamQuestion, ExamSection
from app.models.media import MediaFile
from app.models.security import AuditLog
from app.models.user import User
from app.responses import redirect
from app.services import (
    control, figure_edit, llm, paper, practice_pool, readiness, reserved, translation,
)
from app.services.auth import require_author, require_reviewer
from app.services.scoring import default_curve, expected_guessing_score, resolve_curve
from app.services.slugs import unique_exam_slug
from app.templating import PageContext, get_context, templates

def _paper_may_change(request: Request):
    """Whatever an author saves may be on a paper that is kept in memory."""
    yield
    if request.method != "GET":
        paper.forget()


router = APIRouter(
    prefix="/creative", tags=["creative"], dependencies=[Depends(_paper_may_change, scope="request")]
)

LABELS = "ABCDEFGH"
ALLOWED_IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg"}
MAX_FIGURE_BYTES = 8 * 1024 * 1024
# First bytes of each format we accept, so a renamed .exe cannot be stored.
MAGIC = {
    b"\x89PNG\r\n\x1a\n": "image/png",
    b"\xff\xd8\xff": "image/jpeg",
    b"GIF87a": "image/gif",
    b"GIF89a": "image/gif",
    b"RIFF": "image/webp",
}


def _staff(ctx: PageContext):
    if ctx.user is None:
        raise HTTPException(status_code=401, detail="authentication_required")
    if not ctx.user.is_staff:
        raise HTTPException(status_code=403, detail="common.forbidden")
    return ctx.user


def _owned_question(ctx: PageContext, question_id: int) -> Question:
    question = ctx.db.get(Question, question_id)
    if question is None:
        raise HTTPException(status_code=404, detail="common.not_found")
    user = _staff(ctx)
    if question.author_id != user.id and not user.can(Role.REVIEWER):
        raise HTTPException(status_code=403, detail="common.forbidden")
    reserved.open_question(ctx.db, user, question, ctx.ip)
    return question


def _any_question(ctx: PageContext, question_id: int) -> Question:
    """A question that every author may see, unless it is reserved for an exam."""
    question = ctx.db.get(Question, question_id)
    if question is None:
        raise HTTPException(status_code=404, detail="common.not_found")
    reserved.open_question(ctx.db, _staff(ctx), question, ctx.ip)
    return question


# --------------------------------------------------------------------------- #
# Dashboard and bank
# --------------------------------------------------------------------------- #
@router.get("")
def creative_home(ctx: PageContext = Depends(get_context)):
    user = _staff(ctx)
    db = ctx.db
    mine = list(
        db.scalars(
            select(Question)
            .where(Question.author_id == user.id)
            .order_by(Question.updated_at.desc())
            .limit(8)
        )
    )
    counts = {
        status.value: int(
            db.scalar(
                select(func.count(Question.id)).where(
                    Question.author_id == user.id, Question.status == status
                )
            )
            or 0
        )
        for status in QuestionStatus
    }
    pending_review = 0
    if user.can(Role.REVIEWER):
        pending_review = int(
            db.scalar(
                select(func.count(Question.id)).where(
                    Question.status == QuestionStatus.IN_REVIEW, reserved.visible_to(user)
                )
            )
            or 0
        )
    my_exams = list(
        db.scalars(
            select(Exam)
            .where(reserved.named_on(user), Exam.mode != ExamMode.PRACTICE)
            .order_by(Exam.updated_at.desc())
            .limit(6)
        )
    )
    return templates.page(
        ctx,
        "creative/home.html",
        nav="creative",
        recent=mine,
        counts=counts,
        pending_review=pending_review,
        my_exams=my_exams,
        pending_imports=int(db.scalar(select(func.count(ImportJob.id)).where(
            ImportJob.status == ImportStatus.IN_REVIEW)) or 0) if user.can(Role.REVIEWER) else 0,
        archive_count=int(db.scalar(select(func.count(IboQuestion.id))) or 0),
        template_count=int(
            db.scalar(
                select(func.count(Question.id)).where(
                    Question.is_official_ibo.is_(True), reserved.visible_to(user)
                )
            )
            or 0
        ),
    )


@router.get("/questions")
def question_bank(
    ctx: PageContext = Depends(get_context),
    q: str = "",
    topic: str = "",
    status: str = "",
    mine: str = "",
    templates_only: str = "",
    practice: str = "",
):
    user = _staff(ctx)
    db = ctx.db
    stmt = select(Question).where(reserved.visible_to(user))

    if mine:
        stmt = stmt.where(Question.author_id == user.id)
    elif not user.can(Role.REVIEWER):
        # Authors see their own drafts plus everything already approved.
        stmt = stmt.where(
            or_(Question.author_id == user.id, Question.status == QuestionStatus.APPROVED)
        )
    if topic:
        topic_row = db.scalars(select(Topic).where(Topic.slug == topic)).first()
        if topic_row is not None:
            stmt = stmt.where(Question.topic_id == topic_row.id)
    if status:
        stmt = stmt.where(Question.status == status)
    if practice in ("open", "closed"):
        stmt = stmt.where(Question.open_for_practice.is_(practice == "open"))
    if templates_only:
        stmt = stmt.where(Question.is_official_ibo.is_(True))
    if q:
        like = f"%{q}%"
        stmt = stmt.where(
            Question.id.in_(
                select(QuestionTranslation.question_id).where(
                    or_(
                        QuestionTranslation.stem.ilike(like),
                        QuestionTranslation.title.ilike(like),
                    )
                )
            )
            | Question.source_ref.ilike(like)
        )

    questions = list(db.scalars(stmt.order_by(Question.updated_at.desc()).limit(200)))
    topics = list(db.scalars(select(Topic).order_by(Topic.order, Topic.id)))
    return templates.page(
        ctx,
        "creative/bank.html",
        nav="creative",
        questions=questions,
        held=reserved.held(db, [q.id for q in questions]),
        topics=topics,
        filters={"q": q, "topic": topic, "status": status, "mine": mine,
                 "templates_only": templates_only, "practice": practice},
        can_review=user.can(Role.REVIEWER),
        statuses=list(QuestionStatus),
    )


@router.post("/practice-pool")
def change_practice(
    ctx: PageContext = Depends(get_context),
    user=Depends(require_reviewer),
    question: list[int] = Form([]),
    action: str = Form(...),
    back: str = Form(""),
):
    """Open or close the ticked questions for practice, then return to the same list."""
    if action not in ("open", "close"):
        raise HTTPException(status_code=400, detail="bad_request")
    rows = list(ctx.db.scalars(
        select(Question).where(Question.id.in_(question[:500]), reserved.visible_to(user))
    ))
    done = practice_pool.set_open(ctx.db, rows, action == "open", user, ctx.ip)
    keep = [(k, v) for k, v in parse_qsl(back) if k in
            ("q", "topic", "status", "mine", "templates_only", "practice")]
    result = [("opened" if action == "open" else "closed", done), ("skipped", len(rows) - done)]
    return redirect(ctx, f"/creative/questions?{urlencode(keep + result)}")


@router.post("/questions/{question_id}/practice")
def change_practice_of_one(
    question_id: int,
    ctx: PageContext = Depends(get_context),
    user=Depends(require_reviewer),
    action: str = Form(...),
):
    question = _any_question(ctx, question_id)
    if action not in ("open", "close"):
        raise HTTPException(status_code=400, detail="bad_request")
    done = practice_pool.set_open(ctx.db, [question], action == "open", user, ctx.ip)
    return redirect(
        ctx, f"/creative/questions/{question.id}?practice={action if done else 'refused'}"
    )


# --------------------------------------------------------------------------- #
# Creating and editing
# --------------------------------------------------------------------------- #
@router.post("/questions/new")
def new_question(
    ctx: PageContext = Depends(get_context),
    question_type: str = Form(QuestionType.TF_BLOCK.value),
    topic_id: str = Form(""),
):
    user = _staff(ctx)
    question = Question(
        question_type=QuestionType(question_type),
        status=QuestionStatus.DRAFT,
        author_id=user.id,
        topic_id=int(topic_id) if topic_id.isdigit() else None,
        max_points=1.0,
    )
    ctx.db.add(question)
    ctx.db.flush()

    for locale in settings.locales:
        ctx.db.add(QuestionTranslation(question_id=question.id, locale=locale, stem=""))
    if QuestionType(question_type) is QuestionType.TF_BLOCK:
        # The IBO block is four statements; the author can add or remove them.
        for index in range(4):
            statement = Statement(
                question_id=question.id, order=index, label=LABELS[index], is_true=False
            )
            ctx.db.add(statement)
            ctx.db.flush()
            for locale in settings.locales:
                ctx.db.add(
                    StatementTranslation(statement_id=statement.id, locale=locale, text="")
                )
    ctx.db.flush()
    return redirect(ctx, f"/creative/questions/{question.id}")


@router.post("/questions/{question_id}/clone")
def clone_question(question_id: int, ctx: PageContext = Depends(get_context)):
    """Copy an existing question - typically a real IBO paper - as a starting point.

    The clone records `template_of_id` and drops the `is_official_ibo` marker, so
    a derived question is never mistaken for the original and the provenance
    chain stays intact.
    """
    user = _staff(ctx)
    source = _any_question(ctx, question_id)
    if reserved.held(ctx.db, [source.id]):
        # The copy would not be reserved, and everybody could read it.
        raise HTTPException(status_code=409, detail="reserved.no_copy")

    clone = Question(
        question_type=source.question_type,
        status=QuestionStatus.DRAFT,
        difficulty=source.difficulty,
        topic_id=source.topic_id,
        author_id=user.id,
        source_ref=source.source_ref,
        source_year=source.source_year,
        is_official_ibo=False,
        template_of_id=source.id,
        max_points=source.max_points,
        scoring_curve=source.scoring_curve,
        answer_spec=source.answer_spec,
        estimated_seconds=source.estimated_seconds,
        tags=list(source.tags or []),
    )
    ctx.db.add(clone)
    ctx.db.flush()

    for tr in source.translations:
        ctx.db.add(
            QuestionTranslation(
                question_id=clone.id,
                locale=tr.locale,
                title=tr.title,
                stem=tr.stem,
                instructions=tr.instructions,
                general_explanation=tr.general_explanation,
            )
        )
    for st in source.statements:
        copy = Statement(
            question_id=clone.id, order=st.order, label=st.label,
            is_true=st.is_true, needs_answer=st.needs_answer, pin_position=st.pin_position,
        )
        ctx.db.add(copy)
        ctx.db.flush()
        for tr in st.translations:
            ctx.db.add(
                StatementTranslation(
                    statement_id=copy.id, locale=tr.locale,
                    text=tr.text, explanation=tr.explanation,
                )
            )
    for fig in source.figures:
        copy_fig = Figure(
            question_id=clone.id, order=fig.order, path=fig.path,
            mime_type=fig.mime_type, width=fig.width, height=fig.height,
            in_appendix=fig.in_appendix,
        )
        ctx.db.add(copy_fig)
        ctx.db.flush()
        for version in fig.versions:
            ctx.db.add(FigureVersion(
                figure_id=copy_fig.id, locale=version.locale, path=version.path,
            ))
        for tr in fig.translations:
            ctx.db.add(
                FigureTranslation(
                    figure_id=copy_fig.id, locale=tr.locale, path=tr.path,
                    caption=tr.caption, alt_text=tr.alt_text,
                )
            )
    ctx.db.flush()
    return redirect(ctx, f"/creative/questions/{clone.id}")


@router.get("/questions/{question_id}")
def edit_question(question_id: int, ctx: PageContext = Depends(get_context)):
    question = _owned_question(ctx, question_id)
    topics = list(ctx.db.scalars(select(Topic).order_by(Topic.order, Topic.id)))

    statement_count = len(question.statements)
    curve = resolve_curve(statement_count, question.scoring_curve)
    guess_rate = expected_guessing_score(statement_count, curve) if statement_count else 0.0

    # Figures whose image bytes are gone (uploaded before images moved into the
    # database, then wiped by a redeploy) are flagged so the author can re-upload.
    paths = [f.path for f in question.figures]
    stored = set(ctx.db.scalars(select(MediaFile.path).where(MediaFile.path.in_(paths)))) if paths else set()
    missing_figures = {
        f.id for f in question.figures
        if f.path not in stored and not (UPLOAD_DIR / f.path).is_file()
    }

    return templates.page(
        ctx,
        "creative/edit.html",
        nav="creative",
        question=question,
        held=bool(reserved.held(ctx.db, [question.id])),
        missing_figures=missing_figures,
        image_models=[m.name for m in llm.image_models()],
        topics=topics,
        question_types=list(QuestionType),
        difficulties=list(Difficulty),
        curve=curve,
        default=default_curve(statement_count),
        guess_rate=guess_rate,
        can_review=ctx.user.can(Role.REVIEWER),
        editor_locales=list(settings.locales),
        start_locale=_start_locale(question),
        can_translate=llm.is_configured(),
    )


def _start_locale(question: Question) -> str:
    """Open the editor on the default language, unless the question only has
    content in another one (an English IBO archive draft, say)."""
    filled = [tr.locale for tr in question.translations if (tr.stem or "").strip() or tr.title]
    if not filled or settings.default_locale in filled:
        return settings.default_locale
    return next((loc for loc in settings.locales if loc in filled), settings.default_locale)


@router.post("/questions/{question_id}")
async def save_question(
    question_id: int, request: Request, ctx: PageContext = Depends(get_context)
):
    """Save the whole editor form: metadata, every translation, every statement."""
    question = _owned_question(ctx, question_id)
    form = await request.form()

    question.topic_id = int(form.get("topic_id")) if str(form.get("topic_id", "")).isdigit() else None
    question.difficulty = Difficulty(form.get("difficulty") or Difficulty.MEDIUM)
    question.question_type = QuestionType(form.get("question_type") or question.question_type)
    try:
        question.max_points = max(0.1, min(50.0, float(form.get("max_points") or 1.0)))
        question.estimated_seconds = max(10, min(7200, int(form.get("estimated_seconds") or 180)))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="bad_request")
    question.source_ref = (form.get("source_ref") or "").strip()[:200] or None
    question.source_year = (
        int(form["source_year"]) if str(form.get("source_year", "")).isdigit() else None
    )
    question.tags = [t.strip() for t in (form.get("tags") or "").split(",") if t.strip()]

    # A blank custom curve means "use the default", which keeps the stored value
    # null rather than freezing today's default into the row.
    raw_curve = (form.get("scoring_curve") or "").strip()
    if raw_curve:
        try:
            values = [float(v) for v in re.split(r"[,\s]+", raw_curve) if v]
            question.scoring_curve = {str(len(values) - 1): values}
        except ValueError:
            raise HTTPException(status_code=400, detail="bad_curve")
    else:
        question.scoring_curve = None

    by_locale = {tr.locale: tr for tr in question.translations}
    for locale in settings.locales:
        tr = by_locale.get(locale)
        if tr is None:
            tr = QuestionTranslation(question_id=question.id, locale=locale)
            ctx.db.add(tr)
        tr.title = (form.get(f"title__{locale}") or "").strip()[:300] or None
        tr.stem = form.get(f"stem__{locale}") or ""
        tr.instructions = (form.get(f"instructions__{locale}") or "").strip() or None
        tr.general_explanation = (form.get(f"explanation__{locale}") or "").strip() or None

    for statement in question.statements:
        truth = form.get(f"st__{statement.id}__true")
        statement.is_true = truth == "on"
        # Without an answer the editor offers True and False, neither chosen.
        if truth in ("on", "off"):
            statement.needs_answer = False
        statement.pin_position = form.get(f"st__{statement.id}__pin") == "on"
        st_by_locale = {tr.locale: tr for tr in statement.translations}
        for locale in settings.locales:
            tr = st_by_locale.get(locale)
            if tr is None:
                tr = StatementTranslation(statement_id=statement.id, locale=locale)
                ctx.db.add(tr)
            tr.text = form.get(f"st__{statement.id}__text__{locale}") or ""
            tr.explanation = (
                form.get(f"st__{statement.id}__expl__{locale}") or ""
            ).strip() or None

    for figure in question.figures:
        fig_by_locale = {tr.locale: tr for tr in figure.translations}
        for locale in settings.locales:
            tr = fig_by_locale.get(locale)
            if tr is None:
                tr = FigureTranslation(figure_id=figure.id, locale=locale)
                ctx.db.add(tr)
            tr.caption = (form.get(f"fig__{figure.id}__caption__{locale}") or "").strip() or None
            tr.alt_text = (form.get(f"fig__{figure.id}__alt__{locale}") or "").strip() or None

    if question.status is QuestionStatus.CHANGES_REQUESTED:
        question.status = QuestionStatus.DRAFT

    ctx.db.flush()
    if form.get("then") == "submit":
        return redirect(ctx, f"/creative/questions/{question.id}/submit")
    return redirect(ctx, f"/creative/questions/{question.id}?saved=1")


# The names of the editor's text boxes, without the language at the end.
_TEXT_BOX = re.compile(r"title|stem|instructions|explanation|(st|fig)__\d+__(text|expl|caption|alt)")


class TranslateRequest(BaseModel):
    source: str
    target: str
    fields: dict[str, str]


@router.post("/questions/{question_id}/translate")
def translate_question(
    question_id: int, payload: TranslateRequest, ctx: PageContext = Depends(get_context)
):
    """Translate what is in the editor's boxes now, saved or not. Nothing is
    stored: the author reads the result and then presses Save."""
    _owned_question(ctx, question_id)

    def fail(reason: str, status_code: int):
        message = ctx.t(f"creative.translate.error_{reason}")
        return JSONResponse({"error": message}, status_code=status_code)

    languages = {payload.source, payload.target}
    if len(languages) != 2 or not languages <= set(settings.locales):
        return fail("same", 400)
    fields = {k: v for k, v in payload.fields.items() if v.strip()}
    if not fields:
        return fail("nothing", 400)
    if not all(_TEXT_BOX.fullmatch(key) for key in fields):
        return fail("failed", 400)
    if (len(fields) > translation.MAX_FIELDS
            or sum(map(len, fields.values())) > translation.MAX_CHARS):
        return fail("too_long", 400)
    if not llm.is_configured():
        return fail("not_configured", 503)

    ctx.db.commit()  # do not hold a database transaction open while the model works
    try:
        return {"fields": translation.translate(fields, payload.source, payload.target)}
    except llm.LLMError as exc:
        return fail(exc.reason, 502)


@router.post("/questions/{question_id}/statements/add")
def add_statement(question_id: int, ctx: PageContext = Depends(get_context)):
    question = _owned_question(ctx, question_id)
    order = len(question.statements)
    if order >= len(LABELS):
        raise HTTPException(status_code=400, detail="too_many_statements")
    statement = Statement(
        question_id=question.id, order=order, label=LABELS[order], is_true=False
    )
    ctx.db.add(statement)
    ctx.db.flush()
    for locale in settings.locales:
        ctx.db.add(StatementTranslation(statement_id=statement.id, locale=locale, text=""))
    ctx.db.flush()
    return redirect(ctx, f"/creative/questions/{question.id}#statements")


@router.post("/questions/{question_id}/statements/{statement_id}/delete")
def delete_statement(
    question_id: int, statement_id: int, ctx: PageContext = Depends(get_context)
):
    question = _owned_question(ctx, question_id)
    statement = ctx.db.get(Statement, statement_id)
    if statement is None or statement.question_id != question.id:
        raise HTTPException(status_code=404, detail="common.not_found")
    ctx.db.delete(statement)
    ctx.db.flush()
    # Re-label what is left so the block stays A, B, C, ...
    for index, remaining in enumerate(
        sorted(question.statements, key=lambda s: s.order)
    ):
        remaining.order = index
        remaining.label = LABELS[index]
    ctx.db.flush()
    return redirect(ctx, f"/creative/questions/{question.id}#statements")


# --------------------------------------------------------------------------- #
# Figures
# --------------------------------------------------------------------------- #
def _validate_image(data: bytes, filename: str) -> str:
    """Return a mime type, or raise. Extension and magic bytes must agree."""
    ext = Path(filename).suffix.lower()
    if ext not in ALLOWED_IMAGE_EXT:
        raise HTTPException(status_code=400, detail="unsupported_image_type")
    if len(data) > MAX_FIGURE_BYTES:
        raise HTTPException(status_code=400, detail="image_too_large")
    if ext == ".svg":
        # SVG is XML and can carry script, so it is stored only if it has no
        # script or event handlers at all.
        text = data[:200_000].decode("utf-8", errors="ignore").lower()
        if "<script" in text or "javascript:" in text or re.search(r"\son\w+\s*=", text):
            raise HTTPException(status_code=400, detail="unsafe_svg")
        return "image/svg+xml"
    for magic, mime in MAGIC.items():
        if data.startswith(magic):
            return mime
    raise HTTPException(status_code=400, detail="not_an_image")


@router.post("/questions/{question_id}/figures")
async def upload_figure(
    question_id: int,
    ctx: PageContext = Depends(get_context),
    file: UploadFile = File(...),
    in_appendix: str = Form(""),
):
    question = _owned_question(ctx, question_id)
    data = await file.read()
    mime = _validate_image(data, file.filename or "upload.png")

    ext = Path(file.filename or "x.png").suffix.lower()
    name = f"{secrets.token_hex(8)}{ext}"
    ctx.db.add(
        MediaFile(
            path=f"figures/{question.id}/{name}", mime_type=mime, size=len(data), data=data
        )
    )

    figure = Figure(
        question_id=question.id,
        order=len(question.figures),
        path=f"figures/{question.id}/{name}",
        mime_type=mime,
        in_appendix=bool(in_appendix),
    )
    ctx.db.add(figure)
    ctx.db.flush()
    for locale in settings.locales:
        ctx.db.add(FigureTranslation(figure_id=figure.id, locale=locale))
    ctx.db.flush()
    return redirect(ctx, f"/creative/questions/{question.id}#figures")


@router.post("/questions/{question_id}/figures/{figure_id}/delete")
def delete_figure(question_id: int, figure_id: int, ctx: PageContext = Depends(get_context)):
    question = _owned_question(ctx, question_id)
    figure = ctx.db.get(Figure, figure_id)
    if figure is None or figure.question_id != question.id:
        raise HTTPException(status_code=404, detail="common.not_found")
    # The stored file is kept: another question may have been cloned from
    # this one and still reference the same path.
    ctx.db.delete(figure)
    ctx.db.flush()
    return redirect(ctx, f"/creative/questions/{question.id}#figures")


# A figure can have a picture per language (issue 44). The editor's window asks
# for one to be made, shows it next to the old one, and only "keep" stores it.
class ImageRequest(BaseModel):
    mode: str
    from_locale: str
    to_locale: str
    prompt: str = ""
    sketch_kind: str = ""  # "over" the picture or on a "blank" sheet; see figure_edit
    sketch: str = ""  # a PNG as a data URL
    model: str = ""  # a name from llm.image_models(); empty for the first


def _owned_figure(ctx: PageContext, question_id: int, figure_id: int) -> tuple[Question, Figure]:
    question = _owned_question(ctx, question_id)
    figure = ctx.db.get(Figure, figure_id)
    if figure is None or figure.question_id != question.id:
        raise HTTPException(status_code=404, detail="common.not_found")
    return question, figure


def _figure_translation(ctx: PageContext, figure: Figure, locale: str) -> FigureTranslation:
    if locale not in settings.locales:
        raise HTTPException(status_code=400, detail="common.not_found")
    row = next((t for t in figure.translations if t.locale == locale), None)
    if row is None:
        row = FigureTranslation(locale=locale)
        figure.translations.append(row)
    return row


def _image_bytes(ctx: PageContext, path: str) -> tuple[bytes, str] | None:
    row = ctx.db.execute(
        select(MediaFile.data, MediaFile.mime_type).where(MediaFile.path == path)
    ).first()
    if row is not None:
        return bytes(row.data), row.mime_type
    # Legacy files written to disk before uploads moved into the database.
    legacy = (UPLOAD_DIR / path).resolve()
    if UPLOAD_DIR.resolve() in legacy.parents and legacy.is_file():
        data = legacy.read_bytes()
        return data, _validate_image(data, legacy.name)
    return None


@router.post("/questions/{question_id}/figures/{figure_id}/generate")
def generate_figure(
    question_id: int,
    figure_id: int,
    payload: ImageRequest,
    ctx: PageContext = Depends(get_context),
):
    """Make a new picture from the one a language shows. Nothing is stored."""
    _, figure = _owned_figure(ctx, question_id, figure_id)

    def fail(reason: str, status_code: int):
        message = ctx.t(f"creative.image.error_{reason}")
        return JSONResponse({"error": message}, status_code=status_code)

    locales = {payload.from_locale, payload.to_locale}
    if payload.mode not in ("translate", "change") or not locales <= set(settings.locales):
        return fail("failed", 400)
    if payload.mode == "translate" and len(locales) != 2:
        return fail("same", 400)
    prompt = payload.prompt.strip()
    sketch = None
    if payload.mode == "change" and payload.sketch_kind:
        sketch = figure_edit.read_sketch(payload.sketch)
        if sketch is None or payload.sketch_kind not in ("over", "blank"):
            return fail("sketch", 400)
    if payload.mode == "change" and not prompt and sketch is None:
        return fail("no_prompt", 400)
    if len(prompt) > figure_edit.MAX_PROMPT:
        return fail("long_prompt", 400)
    models = llm.image_models()
    if not models:
        return fail("not_configured", 503)
    model = next((m for m in models if m.name == payload.model), None) if payload.model else models[0]
    if model is None:
        return fail("no_model", 400)
    source = _image_bytes(ctx, figure.path_for(payload.from_locale))
    if source is None:
        return fail("missing", 400)
    data, mime = source
    if mime not in figure_edit.EDITABLE_TYPES:
        return fail("type", 400)

    ctx.db.commit()  # do not hold a database transaction open while the model works
    try:
        labels = []
        if payload.mode == "translate" and llm.is_configured():
            labels = figure_edit.read_labels(
                data, mime, payload.from_locale, payload.to_locale, prompt
            )
        if sketch:
            request = figure_edit.build_sketch_prompt(payload.sketch_kind, prompt)
        else:
            request = figure_edit.build_prompt(
                payload.mode, payload.from_locale, payload.to_locale, prompt, labels
            )
        made = llm.edit_image(request, data, mime, model, sketch)
    except llm.LLMError as exc:
        return fail(exc.reason, 502)
    return {"image": "data:image/png;base64," + base64.b64encode(made).decode(), "model": model.name}


@router.post("/questions/{question_id}/figures/{figure_id}/keep")
async def keep_figure(
    question_id: int,
    figure_id: int,
    ctx: PageContext = Depends(get_context),
    file: UploadFile = File(...),
    locale: str = Form(...),
):
    """Store the picture the author chose and show it in this language. The ones
    kept before stay, so the author can go back to them."""
    question, figure = _owned_figure(ctx, question_id, figure_id)
    row = _figure_translation(ctx, figure, locale)
    data = await file.read()
    mime = _validate_image(data, "edit.png")
    row.path = f"figures/{question.id}/{secrets.token_hex(8)}.png"
    ctx.db.add(MediaFile(path=row.path, mime_type=mime, size=len(data), data=data))
    version = FigureVersion(locale=locale, path=row.path)
    figure.versions.append(version)
    ctx.db.flush()
    return {"url": f"/media/{row.path}", "version": version.id}


@router.post("/questions/{question_id}/figures/{figure_id}/use")
def use_figure_picture(
    question_id: int,
    figure_id: int,
    ctx: PageContext = Depends(get_context),
    locale: str = Form(...),
    version: int = Form(0),
):
    """Show a kept picture in one language, or with no version the original."""
    _, figure = _owned_figure(ctx, question_id, figure_id)
    row = _figure_translation(ctx, figure, locale)
    path = None
    if version:
        path = next((v.path for v in figure.versions_for(locale) if v.id == version), None)
        if path is None:
            raise HTTPException(status_code=404, detail="common.not_found")
    row.path = path
    ctx.db.flush()
    return {"url": f"/media/{path or figure.path}"}


# --------------------------------------------------------------------------- #
# Review workflow
# --------------------------------------------------------------------------- #
def _submit_page(
    ctx: PageContext,
    question: Question,
    selected: list[str] | None = None,
    errors: list[str] | None = None,
    status_code: int = 200,
):
    """Ask the author which language versions to send for review."""
    missing = {loc: language_problems(question, loc) for loc in settings.locales}
    ready = [loc for loc in settings.locales if not missing[loc]]
    if selected is None:
        # Keep the earlier choice when a question comes back for changes.
        selected = [loc for loc in ready if loc in (question.review_locales or [])] or ready
    blocking = question_problems(question)
    return templates.page(
        ctx,
        "creative/submit.html",
        status_code=status_code,
        nav="creative",
        question=question,
        editor_locales=list(settings.locales),
        missing=missing,
        selected=selected,
        blocking=blocking,
        errors=errors or [],
        warnings=question_warnings(question),
        can_send=bool(ready) and not blocking,
    )


@router.get("/questions/{question_id}/submit")
def choose_review_languages(question_id: int, ctx: PageContext = Depends(get_context)):
    return _submit_page(ctx, _owned_question(ctx, question_id))


@router.post("/questions/{question_id}/submit")
def submit_for_review(
    question_id: int,
    ctx: PageContext = Depends(get_context),
    languages: list[str] = Form([]),
):
    question = _owned_question(ctx, question_id)
    chosen = [loc for loc in settings.locales if loc in languages]
    errors = [p for loc in chosen for p in language_problems(question, loc)]
    if not chosen:
        errors.append(ctx.t("creative.submit.pick_language"))
    if errors or question_problems(question):
        return _submit_page(ctx, question, selected=chosen, errors=errors, status_code=400)
    question.review_locales = chosen
    question.status = QuestionStatus.IN_REVIEW
    ctx.db.flush()
    return redirect(ctx, f"/creative/questions/{question.id}")


def _review_locales(question: Question) -> list[str]:
    return question.review_locales or [settings.default_locale]


def validate_question(question: Question) -> list[str]:
    """Everything that must hold before a question can go in front of students,
    in each language that was sent for review."""
    problems = [p for loc in _review_locales(question) for p in language_problems(question, loc)]
    return problems + question_problems(question)


def language_problems(question: Question, locale: str) -> list[str]:
    """What is still missing from one language version."""
    stem, labels = readiness.missing_texts(question, locale)
    problems = [f"Question text is empty in {locale}."] if stem else []
    return problems + [f"Statement {label} has no text in {locale}." for label in labels]


def question_warnings(question: Question) -> list[str]:
    """Things worth a second look that do not stop submission or approval."""
    if readiness.same_answers(question):
        return ["Every statement has the same answer, which makes the block guessable."]
    return []


# In words for the author. `readiness.key_problems` decides what is wrong with a key.
KEY_PROBLEMS = {
    "few_statements": "At least two statements are required.",
    "no_answer": "Statement {labels} has no answer. Choose True or False.",
    "one_right": "A single-answer question needs exactly one correct option (found {count}).",
    "no_right": "A multiple-answer question needs at least one correct option.",
    "no_value": "A numeric question needs an expected value.",
    "bad_tolerance": "The tolerance of a numeric question must be a number, zero or more.",
    "no_accept": "A short-answer question needs at least one accepted answer.",
}


def question_problems(question: Question) -> list[str]:
    """Blocking problems that do not depend on the language."""
    problems = [
        KEY_PROBLEMS[kind].format(**{**values, "labels": label})
        for kind, values in readiness.key_problems(question)
        for label in values.get("labels", "").split(", ")
    ]

    if question.topic_id is None:
        problems.append("Pick a topic, or the question cannot appear in practice sets.")

    if question.statements:
        curve = resolve_curve(len(question.statements), question.scoring_curve)
        rate = expected_guessing_score(len(question.statements), curve)
        if rate > 0.4:
            problems.append(
                f"With this scoring curve, random guessing scores {rate * 100:.0f}% on average."
            )
    return problems


@router.get("/review")
def review_queue(ctx: PageContext = Depends(get_context), user=Depends(require_reviewer)):
    questions = list(
        ctx.db.scalars(
            select(Question)
            .where(Question.status == QuestionStatus.IN_REVIEW, reserved.visible_to(user))
            .order_by(Question.updated_at)
        )
    )
    held = reserved.held(ctx.db, [q.id for q in questions])
    for question_id in held:  # this page shows them in full
        reserved.note(ctx.db, user, "question", question_id, ctx.ip)
    return templates.page(
        ctx,
        "creative/review.html",
        nav="creative",
        questions=questions,
        sent_locales={q.id: _review_locales(q) for q in questions},
        on_exam=held,
        warnings={q.id: question_warnings(q) for q in questions},
    )


@router.post("/questions/{question_id}/review")
def submit_review(
    question_id: int,
    ctx: PageContext = Depends(get_context),
    user=Depends(require_reviewer),
    decision: str = Form(...),
    comment: str = Form(""),
    open_for_practice: bool = Form(False),
):
    question = _any_question(ctx, question_id)

    choice = ReviewDecision(decision)
    ctx.db.add(
        QuestionReview(
            question_id=question.id,
            reviewer_id=user.id,
            decision=choice,
            comment=comment.strip() or None,
        )
    )
    if choice is ReviewDecision.APPROVE:
        problems = validate_question(question)
        if problems:
            return templates.page(
                ctx,
                "creative/validation.html",
                status_code=400,
                nav="creative",
                question=question,
                problems=problems,
            )
        question.status = QuestionStatus.APPROVED
        # Approving does not open a question for practice unless the reviewer says so.
        if not practice_pool.set_open(ctx.db, [question], open_for_practice, user, ctx.ip):
            practice_pool.set_open(ctx.db, [question], False, user, ctx.ip)
    elif choice is ReviewDecision.REQUEST_CHANGES:
        question.status = QuestionStatus.CHANGES_REQUESTED

    ctx.db.add(
        AuditLog(
            actor_id=user.id,
            action=f"question_review_{choice.value}",
            entity_type="question",
            entity_id=question.id,
            payload={"comment": comment[:500]},
            ip_address=ctx.ip,
        )
    )
    ctx.db.flush()
    return redirect(ctx, "/creative/review")


# --------------------------------------------------------------------------- #
# Exam builder
# --------------------------------------------------------------------------- #
def _exam_to_change(ctx: PageContext, exam_id: int) -> Exam:
    """An exam that the person works on: see services/reserved.py."""
    user = _staff(ctx)
    exam = ctx.db.get(Exam, exam_id)
    if exam is None:
        raise HTTPException(status_code=404, detail="common.not_found")
    if not reserved.works_on(ctx.db, user, exam):
        raise HTTPException(status_code=403, detail="common.forbidden")
    return exam


@router.get("/exams")
def exam_list(ctx: PageContext = Depends(get_context)):
    user = _staff(ctx)
    exams = list(
        ctx.db.scalars(
            select(Exam)
            .where(Exam.mode != ExamMode.PRACTICE)
            .order_by(Exam.updated_at.desc())
        )
    )
    mine = set(ctx.db.scalars(select(Exam.id).where(reserved.named_on(user))))
    return templates.page(
        ctx,
        "creative/exams.html",
        nav="creative",
        exams=exams,
        may_open={e.id for e in exams if user.is_admin or e.id in mine or not reserved.holds(e)},
        holding={e.id for e in exams if reserved.holds(e)},
        ended={e.id for e in exams if reserved.has_ended(e)},
    )


@router.post("/exams/new")
def new_exam(ctx: PageContext = Depends(get_context), title: str = Form("Untitled exam")):
    user = _staff(ctx)
    exam = Exam(
        slug=unique_exam_slug(ctx.db, title or "exam"),
        title=title.strip()[:300] or "Untitled exam",
        owner_id=user.id,
        mode=ExamMode.MOCK,
        status=ExamStatus.DRAFT,
    )
    ctx.db.add(exam)
    ctx.db.flush()
    return redirect(ctx, f"/creative/exams/{exam.id}")


@router.get("/exams/{exam_id}")
def edit_exam(exam_id: int, ctx: PageContext = Depends(get_context)):
    user = _staff(ctx)
    db = ctx.db
    exam = db.get(Exam, exam_id)
    if exam is None:
        raise HTTPException(status_code=404, detail="common.not_found")
    can_change = reserved.works_on(db, user, exam)
    if reserved.holds(exam):
        if not can_change:
            raise HTTPException(status_code=403, detail="common.forbidden")
        if exam.questions:
            reserved.note(db, user, "exam", exam.id, ctx.ip)
    on_paper = {eq.question_id for eq in exam.questions}
    visible = set(db.scalars(
        select(Question.id).where(Question.id.in_(on_paper), reserved.visible_to(user))
    ))
    available = list(
        db.scalars(
            select(Question)
            .where(
                # Their own questions too, so that one can be reserved before it is reviewed.
                or_(Question.status == QuestionStatus.APPROVED, Question.author_id == user.id),
                Question.status != QuestionStatus.RETIRED,
                Question.id.not_in(on_paper),
                reserved.visible_to(user),
            )
            .order_by(Question.topic_id, Question.id)
            .limit(500)
        )
    ) if can_change else []
    names_people = user.is_admin or exam.owner_id == user.id
    return templates.page(
        ctx,
        "creative/exam_edit.html",
        nav="creative",
        exam=exam,
        available=available,
        visible=visible,
        can_change=can_change,
        holds=reserved.holds(exam),
        known=reserved.known_before(db, exam) if can_change and reserved.holds(exam) else {},
        names_people=names_people,
        staff=reserved.may_be_named(db, exam) if names_people else [],
        topics=list(db.scalars(select(Topic).order_by(Topic.order, Topic.id))),
        modes=list(ExamMode),
        statuses=list(ExamStatus),
        languages=readiness.languages(exam),
        **_state_of_paper(ctx, exam, visible, can_change),
    )


def _state_of_paper(ctx: PageContext, exam: Exam, visible: set[int], can_change: bool) -> dict:
    """Whether the paper is ready, for those who can do something about it."""
    refused = ctx.request.query_params.get("notice") == "not_ready"
    if not can_change or (reserved.has_ended(exam) and not refused):
        return {"report": None}
    return {
        "report": readiness.check(ctx.db, exam),
        "refused": refused,
        "live": exam.status in readiness.LIVE,
        # The others may know which question it is, but cannot open it.
        "may_edit": {
            eq.question_id for eq in exam.questions
            if eq.question_id in visible
            and (ctx.user.can(Role.REVIEWER) or eq.question.author_id == ctx.user.id)
        },
    }


@router.post("/exams/{exam_id}")
async def save_exam(exam_id: int, request: Request, ctx: PageContext = Depends(get_context)):
    exam = _exam_to_change(ctx, exam_id)
    form = await request.form()
    old_status, old_mode = exam.status, exam.mode

    exam.title = (form.get("title") or exam.title).strip()[:300]
    exam.subtitle = (form.get("subtitle") or "").strip()[:300] or None
    exam.description = (form.get("description") or "").strip() or None
    exam.title_i18n = {
        locale: (form.get(f"title__{locale}") or "").strip()
        for locale in settings.locales
        if (form.get(f"title__{locale}") or "").strip()
    }
    mode = ExamMode(form.get("mode") or exam.mode)
    if mode is ExamMode.PRACTICE and not reserved.may_become_practice(ctx.db, ctx.user, exam):
        raise HTTPException(status_code=409, detail="reserved.not_practice")
    exam.mode = mode
    exam.status = ExamStatus(form.get("status") or exam.status)
    if form.get("languages_shown"):
        chosen = [loc for loc in settings.locales if loc in form.getlist("languages")]
        # None at all would check nothing; all of them is the rule, also for a new language.
        exam.languages = chosen if 0 < len(chosen) < len(settings.locales) else None
    try:
        exam.duration_minutes = max(1, min(1440, int(form.get("duration_minutes") or 195)))
        exam.max_attempts = max(1, min(20, int(form.get("max_attempts") or 1)))
        if form.get("start_spread") not in (None, ""):
            exam.start_spread = max(0, min(600, int(form["start_spread"])))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="bad_request")

    exam.is_rated = form.get("is_rated") == "on"
    exam.shuffle_questions = form.get("shuffle_questions") == "on"
    exam.shuffle_statements = form.get("shuffle_statements") == "on"
    exam.show_feedback_immediately = form.get("show_feedback_immediately") == "on"
    exam.registration_required = form.get("registration_required") == "on"

    for field in ("opens_at", "closes_at", "results_visible_at"):
        raw = (form.get(field) or "").strip()
        if raw:
            from datetime import datetime, timezone

            try:
                setattr(
                    exam, field,
                    datetime.fromisoformat(raw).replace(tzinfo=timezone.utc),
                )
            except ValueError:
                raise HTTPException(status_code=400, detail="bad_datetime")
        else:
            setattr(exam, field, None)

    policy = dict(exam.anticheat_policy or {})
    for key in (
        "require_fullscreen", "track_focus_loss", "block_copy_paste", "detect_collusion",
    ):
        policy[key] = form.get(f"policy__{key}") == "on"
    if str(form.get("policy__max_focus_losses", "")).isdigit():
        policy["max_focus_losses"] = max(0, min(100, int(form["policy__max_focus_losses"])))
    exam.anticheat_policy = policy

    # Everything else is saved, but an exam that is not ready does not go to students. One that is
    # with them already is never held up by this: its page shows what is wrong.
    notice = ""
    if exam.status in readiness.LIVE:
        wanted, exam.status = exam.status, old_status
        if old_status in readiness.LIVE:
            if old_mode is ExamMode.PRACTICE and mode is not old_mode and readiness.check(ctx.db, exam).blocking:
                raise HTTPException(status_code=409, detail="ready.practice_is_open")
            exam.status = wanted
        elif readiness.check(ctx.db, exam).blocking:
            notice = "&notice=not_ready"
        else:
            exam.status = wanted

    reserved.paper_changed(ctx.db, exam, ctx.user, ctx.ip)
    control.set_latest_end(ctx.db, exam)
    return redirect(ctx, f"/creative/exams/{exam.id}?saved=1{notice}")


@router.post("/exams/{exam_id}/questions/add")
def add_to_exam(
    exam_id: int,
    ctx: PageContext = Depends(get_context),
    question_id: int = Form(...),
    points: float = Form(1.0),
):
    exam = _exam_to_change(ctx, exam_id)
    question = _any_question(ctx, question_id)
    if exam.mode is ExamMode.PRACTICE and reserved.held(ctx.db, [question.id]):
        raise HTTPException(status_code=409, detail="reserved.not_practice")
    if any(eq.question_id == question.id for eq in exam.questions):
        return redirect(ctx, f"/creative/exams/{exam.id}")

    section = None
    if question.topic_id is not None:
        section = next(
            (s for s in exam.sections if s.topic_id == question.topic_id), None
        )
        if section is None:
            topic = ctx.db.get(Topic, question.topic_id)
            section = ExamSection(
                exam_id=exam.id,
                topic_id=question.topic_id,
                title=topic.name(settings.default_locale) if topic else "",
                title_i18n={loc: topic.name(loc) for loc in settings.locales} if topic else {},
                order=len(exam.sections),
            )
            ctx.db.add(section)
            ctx.db.flush()

    ctx.db.add(
        ExamQuestion(
            exam_id=exam.id,
            section_id=section.id if section else None,
            question_id=question.id,
            order=len(exam.questions),
            points=max(0.1, min(50.0, float(points))),
        )
    )
    ctx.db.flush()
    ctx.db.expire(exam, ["questions"])
    taken = reserved.paper_changed(ctx.db, exam, ctx.user, ctx.ip)
    return redirect(
        ctx, f"/creative/exams/{exam.id}?added={question.id}{'&taken=1' if taken else ''}#questions"
    )


@router.post("/exams/{exam_id}/questions/{exam_question_id}/remove")
def remove_from_exam(
    exam_id: int, exam_question_id: int, ctx: PageContext = Depends(get_context)
):
    exam = _exam_to_change(ctx, exam_id)
    exam_question = ctx.db.get(ExamQuestion, exam_question_id)
    if exam_question is None or exam_question.exam_id != exam_id:
        raise HTTPException(status_code=404, detail="common.not_found")
    if not reserved.may_give_back(ctx.db, ctx.user, exam):
        raise HTTPException(status_code=409, detail="reserved.already_sat")
    ctx.db.delete(exam_question)
    ctx.db.flush()
    return redirect(ctx, f"/creative/exams/{exam_id}#questions")


@router.post("/exams/{exam_id}/people")
def name_person(
    exam_id: int, ctx: PageContext = Depends(get_context), user_id: int = Form(...),
    action: str = Form("add"),
):
    """Let somebody work on an exam, or stop it. Only its creator and admins decide this."""
    exam = _exam_to_change(ctx, exam_id)
    if not (ctx.user.is_admin or exam.owner_id == ctx.user.id):
        raise HTTPException(status_code=403, detail="common.forbidden")
    if action not in ("add", "remove"):
        raise HTTPException(status_code=400, detail="bad_request")
    person = ctx.db.get(User, user_id)
    if person is None or (action == "add" and not person.is_staff):
        raise HTTPException(status_code=404, detail="common.not_found")
    if reserved.name(ctx.db, exam, person, action == "add"):
        ctx.db.add(
            AuditLog(
                actor_id=ctx.user.id,
                action=f"exam_person_{'added' if action == 'add' else 'removed'}",
                entity_type="exam",
                entity_id=exam.id,
                payload={"user_id": person.id, "username": person.username},
                ip_address=ctx.ip,
            )
        )
    return redirect(ctx, f"/creative/exams/{exam.id}#people")


@router.post("/exams/{exam_id}/publish")
def publish_exam(exam_id: int, ctx: PageContext = Depends(get_context)):
    exam = _exam_to_change(ctx, exam_id)
    user = ctx.user
    if exam.status not in readiness.LIVE and readiness.check(ctx.db, exam).blocking:
        return redirect(ctx, f"/creative/exams/{exam.id}?notice=not_ready")
    exam.status = ExamStatus.SCHEDULED if exam.opens_at else ExamStatus.OPEN
    ctx.db.add(
        AuditLog(
            actor_id=user.id,
            action="exam_published",
            entity_type="exam",
            entity_id=exam.id,
            payload={"questions": len(exam.questions), "mode": exam.mode,
                     "languages": readiness.languages(exam)},
            ip_address=ctx.ip,
        )
    )
    reserved.paper_changed(ctx.db, exam, user, ctx.ip)
    ctx.db.flush()
    paper.forget()
    for locale in settings.locales:  # so that the first students do not wait for it
        paper.questions(ctx.db, exam, locale)
    return redirect(ctx, f"/creative/exams/{exam.id}")


# --------------------------------------------------------------------------- #
# The paper as a student sees it
# --------------------------------------------------------------------------- #
def _exam_to_preview(ctx: PageContext, exam_id: int) -> Exam:
    """Only for people who work on the exam. That somebody read the paper is recorded."""
    exam = _exam_to_change(ctx, exam_id)
    db, user = ctx.db, ctx.user
    on_paper = [entry.question_id for entry in paper.outline(db, exam)]
    # An exam that reserves nothing any more can hold questions that another one reserves.
    seen = set(db.scalars(
        select(Question.id).where(Question.id.in_(on_paper), reserved.visible_to(user))))
    if seen != set(on_paper):
        raise HTTPException(status_code=403, detail="ready.preview_hidden")
    if not reserved.holds(exam):
        for question_id in reserved.held(db, on_paper):
            reserved.note(db, user, "question", question_id, ctx.ip)
    elif on_paper:
        reserved.note(db, user, "exam", exam.id, ctx.ip)
    return exam


@router.get("/exams/{exam_id}/preview")
def preview_exam(exam_id: int, ctx: PageContext = Depends(get_context), paper_lang: str = ""):
    """The frame around the preview: language, and the width of a phone or a computer."""
    exam = _exam_to_preview(ctx, exam_id)
    shown = paper_lang if paper_lang in settings.locales else ctx.locale
    response = templates.page(ctx, "creative/exam_preview.html", nav="creative", exam=exam, shown=shown)
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/exams/{exam_id}/preview/page")
def preview_page(exam_id: int, ctx: PageContext = Depends(get_context)):
    """The exam page of students with the paper on it. There is no sitting behind it, and
    static/js/preview.js answers in place of the server, so nothing is sent or kept."""
    exam = _exam_to_preview(ctx, exam_id)
    order = [
        # The order of the author, so that the numbers are those of the list of problems.
        {"eq": e.eq, "statements": [s for s, _ in e.statements], "response": {}, "flagged": False,
         "seconds": 0, "page": None, "seq": 0}
        for e in paper.outline(ctx.db, exam)
    ]
    response = templates.page(
        ctx, "survival/player.html", nav="", body_class="exam-mode", exam=exam, preview=True,
        attempt={"id": "preview"}, elapsed_ms=0, keeps_detail=False,
        progress={"answered": 0, "total": len(order)},
        seconds_remaining=max(60, int(exam.full_time.total_seconds())),
        data={"paper": f"/creative/exams/{exam.id}/preview/paper?lang={ctx.locale}",
              "extra": 0, "notices": [], "order": order},
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/exams/{exam_id}/preview/paper")
def preview_questions(exam_id: int, ctx: PageContext = Depends(get_context)):
    """What students get during the exam, so without the right answers. Made anew each time: a
    correction has to be seen at once."""
    exam = _exam_to_preview(ctx, exam_id)
    return JSONResponse(paper.shown(ctx.db, exam, ctx.locale), headers={"Cache-Control": "no-store"})
