"""Every sitting of an exam, flagged or not, and how one of them went."""
from __future__ import annotations

import random

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, or_, select
from sqlalchemy.orm import joinedload, lazyload

from app.models.analytics import AttemptMetrics
from app.models.attempt import Attempt
from app.models.exam import Exam
from app.models.user import User
from app.responses import redirect
from app.services import exam_engine, exam_metrics
from app.services.auth import require_admin
from app.templating import PageContext, get_context, templates

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin)])

PAGE = 50
ORDERS = {
    "newest": Attempt.id.desc(),
    "score": Attempt.raw_score.desc(),
    "name": User.full_name.asc(),
    "risk": Attempt.risk_score.desc(),
}
BARS = 120  # at most this many bars in the strip of activity


def _exam(ctx: PageContext, exam_id: int) -> Exam:
    exam = ctx.db.get(Exam, exam_id)
    if exam is None:
        raise HTTPException(status_code=404, detail="common.not_found")
    return exam


@router.get("/exams/{exam_id}/sittings")
def sittings(
    exam_id: int,
    ctx: PageContext = Depends(get_context),
    q: str = "",
    order: str = "newest",
    page: int = Query(default=1, ge=1, le=100_000),
):
    exam = _exam(ctx, exam_id)
    order = order if order in ORDERS else "newest"
    where = [Attempt.exam_id == exam.id]
    if q.strip():
        like = f"%{q.strip()}%"
        where.append(or_(User.full_name.ilike(like), User.username.ilike(like)))
    base = select(Attempt).join(User, User.id == Attempt.user_id).where(*where)
    total = int(ctx.db.scalar(select(func.count()).select_from(base.subquery())) or 0)
    attempts = list(
        ctx.db.scalars(
            base.options(lazyload(Attempt.answers), joinedload(Attempt.user))
            .order_by(ORDERS[order], Attempt.id.desc()).offset((page - 1) * PAGE).limit(PAGE)
        )
    )
    measured = {
        row.attempt_id: row.summary
        for row in ctx.db.scalars(
            select(AttemptMetrics).where(AttemptMetrics.attempt_id.in_([a.id for a in attempts]))
        )
    }
    return templates.page(
        ctx, "admin/sittings.html", nav="admin", exam=exam, attempts=attempts, measured=measured,
        total=total, page=page, pages=max(1, -(-total // PAGE)), q=q, order=order, orders=list(ORDERS),
    )


@router.get("/exams/{exam_id}/sittings/random")
def random_sitting(
    exam_id: int, ctx: PageContext = Depends(get_context), but: int | None = Query(default=None)
):
    """Any student's sitting, every one with the same chance."""
    exam = _exam(ctx, exam_id)
    where = [Attempt.exam_id == exam.id]
    count = int(ctx.db.scalar(select(func.count(Attempt.id)).where(*where)) or 0)
    if count > 1 and but is not None:  # not the one being looked at
        where.append(Attempt.id != but)
        count = int(ctx.db.scalar(select(func.count(Attempt.id)).where(*where)) or 0)
    if not count:
        return redirect(ctx, f"/admin/exams/{exam.id}/sittings")
    chosen = ctx.db.scalar(
        select(Attempt.id).where(*where).order_by(Attempt.id).offset(random.randrange(count)).limit(1)
    )
    return redirect(ctx, f"/admin/attempt/{chosen}/timeline")


def _ticks(end: int) -> list[int]:
    """Whole minutes for the time axis, five to nine of them."""
    minutes = end / 60_000
    step = next((s for s in (1, 2, 5, 10, 15, 30, 60, 120) if minutes / s <= 8), 240)
    return [m * 60_000 for m in range(0, int(minutes) + 1, step)]


def _strip(summary: dict) -> list[dict]:
    """The activity, joined into at most BARS bars, with heights from 0 to 100."""
    amounts, slot = summary["activity"], summary["slot"]
    join = max(1, -(-len(amounts) // BARS))
    bars = [sum(amounts[i:i + join]) for i in range(0, len(amounts), join)]
    # One wild scroll must not flatten the rest: the scale ends at the 95th percentile.
    busy = sorted(b for b in bars if b)
    top = busy[int(len(busy) * 0.95)] if busy else 1
    return [
        {"at": i * join * slot, "to": min(summary["duration"], (i + 1) * join * slot),
         "amount": amount, "height": max(12, round(min(1, amount / top) * 100))}
        for i, amount in enumerate(bars) if amount
    ]


@router.get("/attempt/{attempt_id}/timeline")
def timeline(attempt_id: int, ctx: PageContext = Depends(get_context)):
    attempt = ctx.db.get(Attempt, attempt_id)
    if attempt is None:
        raise HTTPException(status_code=404, detail="common.not_found")
    exam_engine.mark_attempt(ctx.db, attempt)
    summary, questions = exam_metrics.for_view(ctx.db, attempt)
    recorded = bool(summary.get("recorded"))
    return templates.page(
        ctx, "admin/timeline.html", nav="admin", attempt=attempt, exam=attempt.exam,
        m=summary, questions=questions, recorded=recorded,
        usual=exam_metrics.usual(ctx.db, attempt.exam_id, attempt.id) if recorded else {},
        ticks=_ticks(summary["duration"]) if recorded else [],
        strip=_strip(summary) if recorded else [],
    )
