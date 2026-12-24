"""Which questions students may meet in practice.

Approval says that a question is correct. Whether students may practise on it is a separate
decision of a reviewer, and the answer is no until somebody says yes: an approved question
may be waiting for an exam.
"""
from __future__ import annotations

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from app.db import utcnow
from app.models.content import Question
from app.models.enums import ExamMode, ExamStatus, QuestionStatus
from app.models.exam import Exam, ExamQuestion
from app.models.security import AuditLog
from app.models.user import User

# The condition for every query that offers questions to students for practice.
OFFERED = and_(Question.status == QuestionStatus.APPROVED, Question.open_for_practice.is_(True))


def on_coming_exams(db: Session, question_ids: list[int]) -> set[int]:
    """Those of the questions that are on the paper of an exam that is not over."""
    if not question_ids:
        return set()
    return set(
        db.scalars(
            select(ExamQuestion.question_id)
            .join(Exam, Exam.id == ExamQuestion.exam_id)
            .where(
                ExamQuestion.question_id.in_(question_ids),
                Exam.mode != ExamMode.PRACTICE,
                Exam.status.not_in([ExamStatus.CLOSED, ExamStatus.ARCHIVED]),
                or_(Exam.closes_at.is_(None), Exam.closes_at > utcnow()),
            )
        )
    )


def set_open(db: Session, questions: list[Question], open_: bool, actor: User, ip: str) -> int:
    """Open or close questions for practice. Returns how many are now as asked.

    A question that is not approved, or is on the paper of a coming exam, is not opened.
    """
    held = on_coming_exams(db, [q.id for q in questions]) if open_ else set()
    done = 0
    for question in questions:
        if open_ and (question.status is not QuestionStatus.APPROVED or question.id in held):
            continue
        done += 1
        if question.open_for_practice is open_:
            continue
        question.open_for_practice = open_
        db.add(
            AuditLog(
                actor_id=actor.id,
                action="practice_opened" if open_ else "practice_closed",
                entity_type="question",
                entity_id=question.id,
                payload={},
                ip_address=ip,
            )
        )
    return done
