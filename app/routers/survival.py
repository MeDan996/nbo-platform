"""Survival mode: sitting exams, autosaving, submitting, results and standings."""
from __future__ import annotations

import gzip
import json
from collections import defaultdict

from fastapi import APIRouter, Body, Depends, Form, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session, lazyload

from app.config import settings
from app.db import get_db, utcnow
from app.gate import arrived
from app.models.attempt import Attempt
from app.models.enums import AttemptStatus, EventKind, ExamMode, ExamStatus
from app.models.exam import Exam
from app.models.security import CheatFlag
from app.responses import redirect
from app.services import anticheat, control, exam_engine, marking, paper, reserved, saving, stats, telemetry
from app.services.auth import client_ip, read_session, require_user
from app.services.exam_engine import ExamEngineError
from app.templating import PageContext, get_context, templates

router = APIRouter(prefix="/survival", tags=["survival"])


def _get_exam(ctx: PageContext, slug: str) -> Exam:
    exam = ctx.db.scalars(select(Exam).where(Exam.slug == slug)).first()
    is_staff = bool(ctx.user and ctx.user.is_staff)
    if exam is None or (exam.status is ExamStatus.DRAFT and not is_staff):
        raise HTTPException(status_code=404, detail="common.not_found")
    return exam


def _get_attempt(ctx: PageContext, attempt_id: int, light: bool = False) -> Attempt:
    """`light`: without reading the answers, for requests that everybody makes at once."""
    options = [lazyload(Attempt.answers)] if light else []
    attempt = ctx.db.get(Attempt, attempt_id, options=options)
    if attempt is None:
        raise HTTPException(status_code=404, detail="common.not_found")
    if ctx.user is None or (
        attempt.user_id != ctx.user.id and not ctx.user.is_admin
    ):
        raise HTTPException(status_code=403, detail="common.forbidden")
    return attempt


def _own_attempt(ctx: PageContext, attempt: Attempt) -> None:
    """An admin may open someone's sitting, but must not add to its record."""
    if ctx.user is None or ctx.user.id != attempt.user_id:
        raise HTTPException(status_code=403, detail="common.forbidden")


def _note_reading(ctx: PageContext, attempt: Attempt) -> None:
    """An admin reads the questions in somebody else's sitting."""
    if attempt.user_id != ctx.user.id and reserved.holds(attempt.exam):
        reserved.note(ctx.db, ctx.user, "exam", attempt.exam_id, ctx.ip)


# --------------------------------------------------------------------------- #
# Browsing
# --------------------------------------------------------------------------- #
@router.get("")
def exam_list(ctx: PageContext = Depends(get_context)):
    exams = list(
        ctx.db.scalars(
            select(Exam)
            .where(
                Exam.status.in_([ExamStatus.OPEN, ExamStatus.SCHEDULED, ExamStatus.CLOSED]),
                Exam.mode != ExamMode.PRACTICE,
            )
            .order_by(Exam.opens_at.desc().nullslast(), Exam.id.desc())
        )
    )
    my_attempts: dict[int, Attempt] = {}
    if ctx.user is not None:
        for attempt in ctx.db.scalars(
            select(Attempt)
            .where(Attempt.user_id == ctx.user.id)
            .order_by(Attempt.id.desc())
        ):
            my_attempts.setdefault(attempt.exam_id, attempt)

    now = utcnow()
    return templates.page(
        ctx,
        "survival/list.html",
        nav="survival",
        open_exams=[e for e in exams if e.is_open_at(now)],
        upcoming=[e for e in exams if e.opens_at and e.opens_at > now],
        past=[e for e in exams if e.closes_at and e.closes_at < now],
        my_attempts=my_attempts,
    )


@router.get("/{slug}")
def exam_detail(slug: str, ctx: PageContext = Depends(get_context)):
    exam = _get_exam(ctx, slug)
    my_attempts = []
    decision = None
    if ctx.user is not None:
        my_attempts = list(
            ctx.db.scalars(
                select(Attempt)
                .where(Attempt.exam_id == exam.id, Attempt.user_id == ctx.user.id)
                .order_by(Attempt.id.desc())
            )
        )
        decision = anticheat.check_exam_access(
            ctx.db, ctx.user, exam, ctx.ip, ctx.fingerprint, ctx.browser, ahead=True
        )
    # A student who may take part and is early: the page waits and starts the exam by itself.
    waiting = bool(decision and not decision.denied and exam_engine.opens_in(exam) > 0)
    return templates.page(
        ctx,
        "survival/detail.html",
        nav="survival",
        exam=exam,
        my_attempts=my_attempts,
        decision=decision,
        waiting=waiting,
        opens_in_ms=exam_engine.opens_in(exam),
        own_delay=exam_engine.own_delay(exam, ctx.user) if waiting else 0,
        results_released=exam.results_released(),
    )


# --------------------------------------------------------------------------- #
# Starting
# --------------------------------------------------------------------------- #
@router.get("/{slug}/clock")
def clock(request: Request, slug: str, db: Session = Depends(get_db)):
    """For the waiting pages: how long until the exam opens. All of them ask every few minutes,
    so that it is kept in memory and nothing about the student is read."""
    opens = exam_engine.opening(db, slug)
    if opens is None:
        raise HTTPException(status_code=404, detail="common.not_found")
    token = request.cookies.get(settings.session_cookie)
    return JSONResponse(
        {"opens_in_ms": exam_engine.ms_until(opens), "signed_in": bool(token and read_session(token))},
        headers={"Cache-Control": "no-store"},
    )


@router.post("/{slug}/start")
def start(
    request: Request,
    slug: str,
    ctx: PageContext = Depends(get_context),
    confirm: str = Form(""),
):
    by_itself = "application/json" in request.headers.get("accept", "")  # the waiting page
    if by_itself and ctx.user is None:
        return JSONResponse({"error": "signed_out"}, status_code=401)
    user = require_user(ctx.user)
    exam = _get_exam(ctx, slug)
    if by_itself and exam_engine.opens_in(exam) > 0:  # its clock was wrong, or it was postponed
        return JSONResponse({"opens_in_ms": exam_engine.opens_in(exam)})

    decision = anticheat.check_exam_access(
        ctx.db, user, exam, ctx.ip, ctx.fingerprint, ctx.browser
    )
    if decision.denied:
        anticheat.record_denial(ctx.db, user, exam, decision)
        if by_itself:
            return JSONResponse({"redirect": f"/survival/{exam.slug}"})
        return templates.page(
            ctx,
            "survival/denied.html",
            status_code=403,
            nav="survival",
            exam=exam,
            decision=decision,
        )

    if decision.context.get("browser_used_by_other") and not confirm:
        # The page asks the student to confirm that they are signed in as themselves.
        if by_itself:
            return JSONResponse({"redirect": f"/survival/{exam.slug}"})
        return redirect(ctx, f"/survival/{exam.slug}")

    attempt = exam_engine.start_attempt(
        ctx.db,
        user,
        exam,
        ip=ctx.ip,
        fingerprint=ctx.fingerprint,
        user_agent=request.headers.get("user-agent"),
        screen=request.headers.get("x-nbo-screen"),
        browser=ctx.browser,
    )
    response = redirect(ctx, f"/survival/attempt/{attempt.id}")  # commits
    return JSONResponse({"redirect": response.headers["location"]}) if by_itself else response


# --------------------------------------------------------------------------- #
# The player
# --------------------------------------------------------------------------- #
@router.get("/attempt/{attempt_id}")
def player(attempt_id: int, ctx: PageContext = Depends(get_context)):
    attempt = _get_attempt(ctx, attempt_id)
    exam_engine.enforce_deadline(ctx.db, attempt)

    if attempt.status is not AttemptStatus.IN_PROGRESS:
        return redirect(ctx, f"/survival/attempt/{attempt.id}/result")

    exam = attempt.exam
    given = {a.exam_question_id: a for a in attempt.answers}
    data = {
        "paper": f"/survival/attempt/{attempt.id}/paper?lang={ctx.locale}",
        "extra": attempt.extra_minutes,
        "notices": control.notices(ctx.db, exam.id),
        "order": [
            {
                "eq": entry["eq"],
                "statements": entry.get("statements", []),
                "response": given[entry["eq"]].response or {},
                "flagged": given[entry["eq"]].flagged_for_review,
                "seconds": given[entry["eq"]].seconds_spent,
                # Which change of the answer this is, see static/js/exam-store.js.
                "page": given[entry["eq"]].save_page,
                "seq": given[entry["eq"]].save_seq,
            }
            for entry in attempt.question_order or []
            if entry["eq"] in given
        ],
    }
    response = templates.page(
        ctx,
        "survival/player.html",
        nav="",
        body_class="exam-mode",
        attempt=attempt,
        exam=exam,
        data=data,
        progress=exam_engine.attempt_progress(attempt),
        seconds_remaining=attempt.seconds_remaining(utcnow()),
        elapsed_ms=telemetry.elapsed_ms(attempt),
        keeps_detail=telemetry.keeps_detail(attempt),
    )
    # An old copy from the browser's cache would show, and could save, old answers.
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/attempt/{attempt_id}/paper")
def questions(request: Request, attempt_id: int, ctx: PageContext = Depends(get_context)):
    """The questions, for one student who has started. There is no other way to get them, and
    nothing on the way may keep a copy."""
    attempt = _get_attempt(ctx, attempt_id, light=True)
    if attempt.status is not AttemptStatus.IN_PROGRESS:
        raise HTTPException(status_code=409, detail="attempt_not_live")
    _note_reading(ctx, attempt)
    body = paper.questions(
        ctx.db, attempt.exam, ctx.locale, [entry["eq"] for entry in attempt.question_order or []])
    headers = {"Cache-Control": "no-store", "Vary": "Accept-Encoding"}
    if "gzip" in request.headers.get("accept-encoding", ""):
        headers["Content-Encoding"] = "gzip"
    else:
        body = gzip.decompress(body)
    return Response(body, media_type="application/json", headers=headers)


@router.post("/attempt/{attempt_id}/sync")
def sync(
    request: Request, attempt_id: int, payload: dict = Body(...), db: Session = Depends(get_db)
):
    """Everything the exam page has to say, in one request; the answer brings the clock.

    It does without the usual page context, because that alone takes as long as the saving.
    """
    token = request.cookies.get(settings.session_cookie)
    try:
        saved = saving.save(
            db, attempt_id, read_session(token) if token else None,
            payload.get("answers"), payload.get("events"), client_ip(request), arrived=arrived(request),
        )
    except saving.NotYours as refusal:
        # Not an HTTPException: that would send a signed-out page the login form, with status 200.
        db.rollback()
        return JSONResponse({"error": "refused"}, status_code=refusal.status)
    if not saved.live:
        marking.wake()
        return JSONResponse({"redirect": f"/survival/attempt/{attempt_id}/result"}, status_code=409)
    return JSONResponse({
        "saved": saved.answers, "refused": saved.refused, "stored": saved.events,
        "seconds_remaining": saved.seconds_remaining, "elapsed_ms": saved.elapsed_ms,
        "extra": saved.extra_minutes, "notices": saved.notices,
    })


# Pages that were opened before `sync` existed still use the next four addresses.
@router.post("/attempt/{attempt_id}/answer")
def autosave(
    attempt_id: int,
    ctx: PageContext = Depends(get_context),
    payload: dict = Body(...),
):
    """Autosave one answer. Returns the refreshed progress counters."""
    attempt = _get_attempt(ctx, attempt_id)
    _own_attempt(ctx, attempt)
    try:
        exam_engine.save_answer(
            ctx.db,
            attempt,
            exam_question_id=int(payload.get("exam_question_id")),
            response=payload.get("response") or {},
            seconds_spent=payload.get("seconds_spent"),
            flagged=payload.get("flagged"),
            ip=ctx.ip,
        )
    except ExamEngineError as exc:
        return JSONResponse(
            {"error": str(exc), "redirect": f"/survival/attempt/{attempt.id}/result"},
            status_code=409,
        )
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="bad_request")

    return {
        "ok": True,
        "progress": exam_engine.attempt_progress(attempt),
        "seconds_remaining": attempt.seconds_remaining(utcnow()),
    }


@router.post("/attempt/{attempt_id}/event")
def single_event(
    attempt_id: int,
    ctx: PageContext = Depends(get_context),
    payload: dict = Body(...),
):
    """One signal, without a time or a place in the order.

    Players loaded before the event stream existed still use this address.
    """
    attempt = _get_attempt(ctx, attempt_id)
    _own_attempt(ctx, attempt)
    if attempt.status is not AttemptStatus.IN_PROGRESS:
        return {"ok": False}
    try:
        kind = EventKind(payload.get("kind"))
    except ValueError:
        raise HTTPException(status_code=400, detail="unknown_event")
    if kind not in telemetry.CLIENT_KINDS:
        raise HTTPException(status_code=400, detail="unknown_event")
    details = telemetry.clean_details(payload.get("data"))
    anticheat.handle_event(ctx.db, attempt, kind, details, ctx.ip)
    return {"ok": True}


@router.post("/attempt/{attempt_id}/events")
def event_batch(
    attempt_id: int,
    ctx: PageContext = Depends(get_context),
    payload: dict = Body(...),
):
    """A batch of the player's event stream. Sending one twice is harmless."""
    attempt = _get_attempt(ctx, attempt_id)
    _own_attempt(ctx, attempt)
    stored = telemetry.record_batch(ctx.db, attempt, payload.get("events"), ctx.ip)
    return {"ok": True, "stored": stored, "elapsed_ms": telemetry.elapsed_ms(attempt)}


@router.get("/attempt/{attempt_id}/state")
def state(attempt_id: int, ctx: PageContext = Depends(get_context)):
    """The clock and the saved answers, straight from the server.

    The player polls this so a tampered client clock, a sleeping laptop or a
    dropped connection all reconcile against the authoritative deadline.
    """
    attempt = _get_attempt(ctx, attempt_id)
    exam_engine.enforce_deadline(ctx.db, attempt)
    return {
        "status": attempt.status,
        "seconds_remaining": attempt.seconds_remaining(utcnow()),
        "elapsed_ms": telemetry.elapsed_ms(attempt),
        "progress": exam_engine.attempt_progress(attempt),
        "answers": {
            str(a.exam_question_id): {"response": a.response, "flagged": a.flagged_for_review}
            for a in attempt.answers
        },
    }


@router.post("/attempt/{attempt_id}/submit")
def submit(
    request: Request, attempt_id: int, ctx: PageContext = Depends(get_context),
    payload: str = Form(default=""),
):
    """Finish the sitting, with whatever the page had not sent yet. A repeat changes nothing.

    The exam page asks for JSON, because it repeats this until it hears an answer.
    """
    by_time = _save_unsent(request, ctx, attempt_id, payload) if payload else False
    attempt = _get_attempt(ctx, attempt_id, light=True)
    _own_attempt(ctx, attempt)
    left = attempt.seconds_remaining(utcnow())
    if by_time and attempt.is_live and left > 5:
        # An organiser has given more time, and the page did not know of it yet.
        return JSONResponse({"seconds_remaining": left, "extra": attempt.extra_minutes})
    exam_engine.submit_attempt(ctx.db, attempt, auto=False, ip=ctx.ip)
    response = redirect(ctx, f"/survival/attempt/{attempt.id}/result")  # commits
    marking.wake()
    if "application/json" in request.headers.get("accept", ""):
        return JSONResponse({"redirect": response.headers["location"]})
    return response


def _save_unsent(request: Request, ctx: PageContext, attempt_id: int, payload: str) -> bool:
    """In the same way as during the exam: after the end of the time nothing is accepted.
    Returns whether the page submits by itself because its clock ran out."""
    try:
        unsent = json.loads(payload)
    except ValueError:
        return False
    if not isinstance(unsent, dict):
        return False
    token = request.cookies.get(settings.session_cookie)
    try:
        saving.save(
            ctx.db, attempt_id, read_session(token) if token else None,
            unsent.get("answers"), unsent.get("events"), ctx.ip,
            most=1000,  # a whole paper, if there was no connection all the time
            arrived=arrived(request),
        )
    except saving.NotYours as refusal:
        raise HTTPException(status_code=refusal.status, detail="common.forbidden")
    return unsent.get("by_time") is True


# --------------------------------------------------------------------------- #
# Results
# --------------------------------------------------------------------------- #
@router.get("/attempt/{attempt_id}/result")
def result(attempt_id: int, ctx: PageContext = Depends(get_context)):
    attempt = _get_attempt(ctx, attempt_id)
    exam = attempt.exam

    if attempt.status is AttemptStatus.IN_PROGRESS:
        return redirect(ctx, f"/survival/attempt/{attempt.id}")

    # Before the students see the answers, only the people who work on the exam do.
    released = exam.results_released() or reserved.works_on(ctx.db, ctx.user, exam)
    if not released:
        return templates.page(
            ctx, "survival/result_pending.html", nav="survival", attempt=attempt, exam=exam
        )

    _note_reading(ctx, attempt)
    exam_engine.mark_attempt(ctx.db, attempt)  # if the background has not come to it yet
    questions = paper.reviewed(ctx.db, exam, ctx.locale)
    review = []
    for answer in exam_engine.ordered_answers(ctx.db, attempt):
        question = questions.get(answer.exam_question_id)
        if question is None:
            continue  # put on the paper within the last minute
        by_id = question["statements"]
        order = exam_engine.statement_order(attempt, answer.exam_question_id)
        review.append(
            {
                "index": len(review) + 1,
                "answer": answer,
                "question": question,
                "statements": [by_id[s] for s in order if s in by_id] or list(by_id.values()),
            }
        )

    exam_stats = stats.stored_statistics(ctx.db, exam)
    topic_rows = _topic_rows_for_attempt(attempt, questions, exam_stats)
    return templates.page(
        ctx,
        "survival/result.html",
        nav="survival",
        attempt=attempt,
        exam=exam,
        review=review,
        exam_stats=exam_stats,
        topic_rows=topic_rows,
        my_bucket=min(20, max(0, int(attempt.percent // 5))),
    )


def _topic_rows_for_attempt(attempt: Attempt, questions: dict, exam_stats) -> list[dict]:
    """Per-topic accuracy for this one sitting, next to the cohort's."""
    buckets: dict[int, list[int]] = defaultdict(lambda: [0, 0])
    topics: dict[int, dict] = {}
    for answer in attempt.answers:
        topic = (questions.get(answer.exam_question_id) or {}).get("topic")
        if topic is None:
            continue
        topics[topic["id"]] = topic
        correctness = answer.per_statement_correct or {}
        buckets[topic["id"]][0] += sum(1 for hit in correctness.values() if hit)
        buckets[topic["id"]][1] += len(correctness)

    cohort = (exam_stats.topic_breakdown if exam_stats else {}) or {}
    rows = [
        {
            "topic": topics[topic_id],
            "name": topics[topic_id]["name"],
            "color": topics[topic_id]["color"],
            "accuracy": correct / seen,
            "correct": correct,
            "seen": seen,
            "cohort": (cohort.get(str(topic_id)) or {}).get("accuracy"),
        }
        for topic_id, (correct, seen) in buckets.items()
        if seen
    ]
    rows.sort(key=lambda r: r["accuracy"])
    return rows


@router.get("/{slug}/standings")
def standings(slug: str, ctx: PageContext = Depends(get_context)):
    exam = _get_exam(ctx, slug)
    if not exam.results_released() and not (ctx.user and ctx.user.is_staff):
        return templates.page(
            ctx, "survival/result_pending.html", nav="survival", attempt=None, exam=exam
        )
    rows = stats.exam_leaderboard(ctx.db, exam)
    flags = {}
    if ctx.user and ctx.user.is_admin:
        for flag in ctx.db.scalars(select(CheatFlag).where(CheatFlag.exam_id == exam.id)):
            flags.setdefault(flag.attempt_id, []).append(flag)
    return templates.page(
        ctx,
        "survival/standings.html",
        nav="survival",
        exam=exam,
        rows=rows,
        flags=flags,
        exam_stats=stats.stored_statistics(ctx.db, exam),
    )
