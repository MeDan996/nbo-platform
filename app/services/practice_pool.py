"""Which questions students may meet in practice.

Approval says that a question is correct. Whether students may practise on it is a separate
decision of a reviewer, and the answer is no until somebody says yes: an approved question
may be waiting for an exam. One that is reserved for an exam (services/reserved.py) is never
offered, whatever a reviewer decided before.
"""
from __future__ import annotations

from sqlalchemy import and_
from sqlalchemy.orm import Session

from app.models.content import Question
from app.models.enums import QuestionStatus
from app.models.security import AuditLog
from app.models.user import User
from app.services import reserved

# The condition for every query that offers questions to students for practice.
OFFERED = and_(
    Question.status == QuestionStatus.APPROVED,
    Question.open_for_practice.is_(True),
    ~reserved.RESERVED,
)


def set_open(db: Session, questions: list[Question], open_: bool, actor: User, ip: str) -> int:
    """Open or close questions for practice. Returns how many are now as asked.

    A question that is not approved, or is reserved for an exam, is not opened.
    """
    held = reserved.held(db, [q.id for q in questions]) if open_ else set()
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
