"""The participant-facing statistics section."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import joinedload, lazyload

from app.models.attempt import Attempt
from app.models.content import Question, Topic
from app.models.exam import Exam
from app.services import stats
from app.services.auth import require_user
from app.templating import PageContext, get_context, templates

router = APIRouter(prefix="/stats", tags=["stats"])


@router.get("")
def my_stats(ctx: PageContext = Depends(get_context)):
    user = require_user(ctx.user)
    summary = stats.participant_summary(ctx.db, user)
    insights = stats.topic_insights(ctx.db, user, ctx.locale)
    strongest, weakest = stats.strengths_and_weaknesses(insights.main)

    attempts = list(
        ctx.db.scalars(
            select(Attempt)
            .where(Attempt.user_id == user.id, stats.MARKED)
            .order_by(Attempt.submitted_at.desc())
            .options(lazyload(Attempt.answers), joinedload(Attempt.exam).lazyload(Exam.sections))
            .limit(25)
        )
    )
    review = stats.weakest_statements(ctx.db, user)
    questions = {q.id: q for q in ctx.db.scalars(
        select(Question).where(Question.id.in_([entry["question_id"] for entry in review]))
        .options(joinedload(Question.topic))
    )}
    for entry in review:
        question = questions.get(entry["question_id"])
        entry["question"] = question
        entry["topic"] = (
            question.topic.name(ctx.locale) if question and question.topic else ""
        )

    return templates.page(
        ctx,
        "stats/index.html",
        nav="stats",
        summary=summary,
        insights=insights,
        strongest=strongest,
        weakest=weakest,
        attempts=attempts,
        hidden=stats.hidden_exams(ctx.db, user),
        calendar=stats.activity_calendar(ctx.db, user),
        review=review,
    )


@router.get("/topic/{slug}")
def topic_detail(slug: str, ctx: PageContext = Depends(get_context)):
    user = require_user(ctx.user)
    topic = ctx.db.scalars(select(Topic).where(Topic.slug == slug)).first()
    if topic is None:
        raise HTTPException(status_code=404, detail="common.not_found")

    insights = stats.topic_insights(ctx.db, user, ctx.locale, topic_id=topic.id)
    return templates.page(
        ctx,
        "stats/topic.html",
        nav="stats",
        topic=topic,
        topic_name=topic.name(ctx.locale),
        kinds=[(key, found[0]) for key, found in (
            ("nav.exams", insights.exams), ("nav.practice", insights.practice)) if found],
        rows=stats.topic_answers(ctx.db, user, topic.id)[:40],
    )


@router.get("/rating")
def rating_history(ctx: PageContext = Depends(get_context)):
    user = require_user(ctx.user)
    changes = stats.rating_changes(ctx.db, user)
    exams = {exam.id: exam for exam in ctx.db.scalars(
        select(Exam).where(Exam.id.in_([c.exam_id for c in changes])).options(lazyload(Exam.sections)))}
    return templates.page(
        ctx,
        "stats/rating.html",
        nav="stats",
        changes=list(reversed(changes)),
        series=changes,
        exams=exams,
    )
