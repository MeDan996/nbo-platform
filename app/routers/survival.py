"""Survival mode: sitting exams, autosaving, submitting, results and standings."""
from __future__ import annotations

import json
from collections import defaultdict
from datetime import timedelta

from fastapi import APIRouter, Body, Depends, Form, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_db, utcnow
from app.models.attempt import Attempt
from app.models.enums import AttemptStatus, EventKind, ExamMode, ExamStatus
from app.models.exam import Exam
from app.models.security import CheatFlag
from app.responses import redirect
from app.services import anticheat, exam_engine, marking, paper, stats, telemetry
from app.services.auth import require_user
from app.services.exam_engine import ExamEngineError
from app.templating import PageContext, get_context, templates

router = APIRouter(prefix="/survival", tags=["survival"])


def _get_exam(ctx: PageContext, slug: str) -> Exam:
    exam = ctx.db.scalars(select(Exam).where(Exam.slug == slug)).first()
    is_staff = bool(ctx.user and ctx.user.is_staff)
    if exam is None or (exam.status is ExamStatus.DRAFT and not is_staff):
        raise HTTPException(status_code=404, detail="common.not_found")
    return exam


def _get_attempt(ctx: PageContext, attempt_id: int) -> Attempt:
    attempt = ctx.db.get(Attempt, attempt_id)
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
            ctx.db, ctx.user, exam, ctx.ip, ctx.fingerprint, ctx.browser
        )
    return templates.page(
        ctx,
        "survival/detail.html",
        nav="survival",
        exam=exam,
        my_attempts=my_attempts,
        decision=decision,
        results_released=exam.results_released(),
        ahead=_paper_ahead(ctx, exam, my_attempts),
    )


def _paper_ahead(ctx: PageContext, exam: Exam, my_attempts: list[Attempt]) -> str:
    """The address of the locked paper, for a student who is waiting for the start, so that
    20,000 of them do not fetch it in the same minute."""
    if ctx.user is None or my_attempts or exam.mode is ExamMode.PRACTICE:
        return ""
    now = utcnow()
    soon = exam.opens_at is None or exam.opens_at - now <= timedelta(hours=24)
    over = exam.closes_at is not None and exam.closes_at < now
    if exam.status not in (ExamStatus.OPEN, ExamStatus.SCHEDULED) or not soon or over:
        return ""
    return f"/survival/paper/{paper.locked(ctx.db, exam, ctx.locale)}"


@router.get("/paper/{name}")
def paper_file(name: str, db: Session = Depends(get_db)):
    """A locked paper. Anybody may have it: it says nothing without its key. A name always
    means the same file, so browsers and content networks may keep it for ever."""
    data = paper.file(db, name) if len(name) == 40 else None
    if data is None:
        # Not to be remembered: the file may be about to be written.
        raise HTTPException(status_code=404, detail="common.not_found", headers={"Cache-Control": "no-store"})
    return Response(
        data,
        media_type="application/octet-stream",
        headers={"Cache-Control": "public, max-age=31536000, immutable"},
    )


# --------------------------------------------------------------------------- #
# Starting
# --------------------------------------------------------------------------- #
@router.post("/{slug}/start")
def start(
    request: Request,
    slug: str,
    ctx: PageContext = Depends(get_context),
    confirm: str = Form(""),
):
    user = require_user(ctx.user)
    exam = _get_exam(ctx, slug)

    decision = anticheat.check_exam_access(
        ctx.db, user, exam, ctx.ip, ctx.fingerprint, ctx.browser
    )
    if decision.denied:
        anticheat.record_denial(ctx.db, user, exam, decision)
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
    return redirect(ctx, f"/survival/attempt/{attempt.id}")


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
    # A practice set has one student, so there is no point in making a file of it.
    name = "" if exam.mode is ExamMode.PRACTICE else paper.locked(ctx.db, exam, ctx.locale)
    given = {a.exam_question_id: a for a in attempt.answers}
    data = {
        "file": f"/survival/paper/{name}" if name else "",
        "key": paper.key_of(name).hex() if name else "",
        "plain": f"/survival/attempt/{attempt.id}/paper?lang={ctx.locale}",
        "order": [
            {
                "eq": entry["eq"],
                "statements": entry.get("statements", []),
                "response": given[entry["eq"]].response or {},
                "flagged": given[entry["eq"]].flagged_for_review,
                "seconds": given[entry["eq"]].seconds_spent,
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
def plain_paper(attempt_id: int, ctx: PageContext = Depends(get_context)):
    """The questions, not locked, for one student who has started. The exam page asks for them
    if it cannot get or open the file, and for practice."""
    attempt = _get_attempt(ctx, attempt_id)
    if attempt.status is not AttemptStatus.IN_PROGRESS:
        raise HTTPException(status_code=409, detail="attempt_not_live")
    return JSONResponse(
        paper.shown(ctx.db, attempt.exam, ctx.locale), headers={"Cache-Control": "no-store"}
    )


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
    attempt_id: int, ctx: PageContext = Depends(get_context), payload: str = Form(default="")
):
    """Finish the sitting. The form also carries whatever the player had not sent yet."""
    attempt = _get_attempt(ctx, attempt_id)
    _own_attempt(ctx, attempt)
    if payload:
        _save_unsent(ctx, attempt, payload)
    exam_engine.submit_attempt(ctx.db, attempt, auto=False, ip=ctx.ip)
    response = redirect(ctx, f"/survival/attempt/{attempt.id}/result")  # commits
    marking.wake()
    return response


def _save_unsent(ctx: PageContext, attempt: Attempt, payload: str) -> None:
    try:
        unsent = json.loads(payload)
    except ValueError:
        return
    if not isinstance(unsent, dict):
        return
    answers = unsent.get("answers")
    for item in (answers if isinstance(answers, list) else [])[: len(attempt.answers)]:
        if not isinstance(item, dict) or not isinstance(item.get("response"), dict):
            continue
        try:
            exam_engine.save_answer(
                ctx.db,
                attempt,
                exam_question_id=int(item.get("exam_question_id")),
                response=item["response"],
                seconds_spent=item.get("seconds_spent"),
                flagged=item.get("flagged"),
                ip=ctx.ip,
            )
        except (ExamEngineError, TypeError, ValueError, OverflowError):
            continue  # too late, or not a question on this paper
    telemetry.record_batch(ctx.db, attempt, unsent.get("events"), ctx.ip)


# --------------------------------------------------------------------------- #
# Results
# --------------------------------------------------------------------------- #
@router.get("/attempt/{attempt_id}/result")
def result(attempt_id: int, ctx: PageContext = Depends(get_context)):
    attempt = _get_attempt(ctx, attempt_id)
    exam = attempt.exam

    if attempt.status is AttemptStatus.IN_PROGRESS:
        return redirect(ctx, f"/survival/attempt/{attempt.id}")

    released = exam.results_released() or (ctx.user and ctx.user.is_staff)
    if not released:
        return templates.page(
            ctx, "survival/result_pending.html", nav="survival", attempt=attempt, exam=exam
        )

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
