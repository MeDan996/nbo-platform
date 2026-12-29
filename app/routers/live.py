"""The control panel for the day of an exam. What it does is in services/control.py."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.orm import joinedload

from app.config import settings
from app.db import utcnow
from app.models.attempt import Attempt
from app.models.control import ExamExtraTime, ExamNotice
from app.models.enums import ExamMode
from app.models.exam import Exam
from app.models.user import School, User
from app.responses import redirect
from app.routers.admin import _audit
from app.services import control, presence
from app.services.auth import require_admin
from app.services.i18n import translate
from app.templating import PageContext, get_context, templates

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin)])

ERRORS = {
    "over", "minutes", "not_finished", "released", "other_running", "empty", "who",
}
DONE = {"time", "taken", "reopened", "announced", "withdrawn", "tested"}


def _exam(ctx: PageContext, exam_id: int) -> Exam:
    exam = ctx.db.get(Exam, exam_id)
    if exam is None or exam.mode is ExamMode.PRACTICE:
        raise HTTPException(status_code=404, detail="common.not_found")
    return exam


def _back(ctx: PageContext, exam_id: int, **query):
    text = "&".join(f"{k}={v}" for k, v in query.items())
    return redirect(ctx, f"/admin/exams/{exam_id}/live?{text}")


def _refused(ctx: PageContext, exam_id: int, error: control.ControlError):
    ctx.db.rollback()
    return _back(ctx, exam_id, error=str(error).removeprefix("live.error_"))


@router.get("/exams/{exam_id}/live")
def panel(request: Request, exam_id: int, ctx: PageContext = Depends(get_context), q: str = ""):
    exam = _exam(ctx, exam_id)
    db, query = ctx.db, request.query_params
    return templates.page(
        ctx, "admin/live.html", nav="admin", exam=exam,
        numbers=control.numbers(db, exam), q=q, people=control.find(db, exam, q),
        extra=list(db.scalars(
            select(ExamExtraTime).where(ExamExtraTime.exam_id == exam.id)
            .options(joinedload(ExamExtraTime.user), joinedload(ExamExtraTime.school),
                     joinedload(ExamExtraTime.given_by))
            .order_by(ExamExtraTime.id.desc())
        )),
        notices=list(db.scalars(
            select(ExamNotice).where(ExamNotice.exam_id == exam.id)
            .options(joinedload(ExamNotice.written_by)).order_by(ExamNotice.id.desc())
        )),
        schools=list(db.execute(select(School.id, School.name, School.city).order_by(School.name))),
        error=query.get("error") if query.get("error") in ERRORS else None,
        done=query.get("done") if query.get("done") in DONE else None,
        count=query.get("n", "") if query.get("n", "").isdigit() else "0",
        writing=control.still_writing(db, exam.id) if query.get("writing") else 0,
        phones=len(presence.phones()), most=control.MOST_MINUTES,
        alert_texts={k: translate(f"live.alert.{k}", ctx.locale, count="{count}", of="{of}", school="{school}")
                     for k in ("errors", "slow", "silent", "school", "worker")},
    )


@router.get("/exams/{exam_id}/live.json")
def live_numbers(exam_id: int, ctx: PageContext = Depends(get_context)):
    return JSONResponse(control.numbers(ctx.db, _exam(ctx, exam_id)), headers={"Cache-Control": "no-store"})


@router.post("/exams/{exam_id}/time")
def give_time(
    exam_id: int, ctx: PageContext = Depends(get_context), admin: User = Depends(require_admin),
    minutes: int = Form(...), who: str = Form(...), school_id: str = Form(""), user_id: str = Form(""),
    reason: str = Form(""),
):
    exam = _exam(ctx, exam_id)
    user = school = None
    if who == "user" and user_id.isdigit():
        user = ctx.db.get(User, int(user_id))
    elif who == "school" and school_id.isdigit():
        school = ctx.db.get(School, int(school_id))
    if who != "all" and user is None and school is None:
        return _back(ctx, exam_id, error="who")
    _audit(ctx, admin, "exam_time_given", "exam", exam.id, minutes=minutes, who=who,
           user_id=user.id if user else None, school_id=school.id if school else None, reason=reason[:300])
    try:
        _, changed = control.give_time(ctx.db, exam, minutes, admin, user, school, reason)
    except control.ControlError as error:
        return _refused(ctx, exam_id, error)
    return _back(ctx, exam_id, done="time", n=changed)


@router.post("/exams/{exam_id}/time/{entry_id}/remove")
def take_time_back(
    exam_id: int, entry_id: int, ctx: PageContext = Depends(get_context),
    admin: User = Depends(require_admin),
):
    exam = _exam(ctx, exam_id)
    entry = ctx.db.get(ExamExtraTime, entry_id)
    if entry is None or entry.exam_id != exam.id:
        raise HTTPException(status_code=404, detail="common.not_found")
    _audit(ctx, admin, "exam_time_taken_back", "exam", exam.id, minutes=entry.minutes,
           user_id=entry.user_id, school_id=entry.school_id)
    changed = control.take_time_back(ctx.db, exam, entry)
    return _back(ctx, exam_id, done="taken", n=changed)


@router.post("/attempts/{attempt_id}/reopen")
def reopen(
    attempt_id: int, ctx: PageContext = Depends(get_context), admin: User = Depends(require_admin),
    minutes: int = Form(...),
):
    attempt = ctx.db.get(Attempt, attempt_id)
    if attempt is None:
        raise HTTPException(status_code=404, detail="common.not_found")
    before = {"status": attempt.status, "score": attempt.raw_score}
    try:
        control.reopen(ctx.db, attempt, minutes)
    except control.ControlError as error:
        return _refused(ctx, attempt.exam_id, error)
    _audit(ctx, admin, "attempt_reopened", "attempt", attempt.id, minutes=minutes, **before)
    return _back(ctx, attempt.exam_id, done="reopened")


@router.post("/exams/{exam_id}/notices")
async def announce(
    request: Request, exam_id: int, ctx: PageContext = Depends(get_context),
    admin: User = Depends(require_admin),
):
    exam = _exam(ctx, exam_id)
    form = await request.form()
    try:
        notice = control.announce(
            ctx.db, exam, {l: str(form.get(f"text__{l}") or "") for l in settings.locales}, admin)
    except control.ControlError as error:
        return _refused(ctx, exam_id, error)
    _audit(ctx, admin, "exam_notice", "exam", exam.id, notice_id=notice.id, texts=notice.texts)
    response = _back(ctx, exam_id, done="announced")  # commits
    control.forget_notices(exam.id)
    return response


@router.post("/exams/{exam_id}/notices/{notice_id}/withdraw")
def withdraw(
    exam_id: int, notice_id: int, ctx: PageContext = Depends(get_context),
    admin: User = Depends(require_admin),
):
    notice = ctx.db.get(ExamNotice, notice_id)
    if notice is None or notice.exam_id != exam_id:
        raise HTTPException(status_code=404, detail="common.not_found")
    notice.withdrawn_at = notice.withdrawn_at or utcnow()
    _audit(ctx, admin, "exam_notice_withdrawn", "exam", exam_id, notice_id=notice.id)
    response = _back(ctx, exam_id, done="withdrawn")
    control.forget_notices(exam_id)
    return response


@router.post("/exams/{exam_id}/alerts/test")
def test_alert(exam_id: int, ctx: PageContext = Depends(get_context)):
    exam = _exam(ctx, exam_id)
    if not presence.phones():
        raise HTTPException(status_code=409, detail="live.phones_off")
    problem = presence.send(translate("live.test_message", ctx.locale, exam=exam.title))
    if problem:
        raise HTTPException(status_code=502, detail=problem)
    return _back(ctx, exam_id, done="tested")
