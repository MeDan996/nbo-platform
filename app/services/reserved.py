"""Questions that are kept for an exam.

A question on the paper of an exam (not of a practice set) is reserved from the moment it is put
there, also while the exam is a draft, until the exam is over **and** an admin releases its
questions. Until then only these people see it:

* admins;
* the creator of an exam that holds it, and the people named for that exam (`ExamHelper`);
* the author of the question.

This only takes away. What a role may do with a question is decided where it always was.

**Every query that shows questions to staff must contain `visible_to(user)`, and every page about
one question must call `open_question`.** `tests/test_reserved.py` walks over all addresses.
Students are not concerned: they meet a question in a sitting, or in practice through
`practice_pool.OFFERED`.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field

from fastapi import HTTPException
from sqlalchemy import and_, delete, exists, func, or_, select, true
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.orm import Session, joinedload

from app.db import utcnow
from app.models.attempt import Attempt, AttemptAnswer
from app.models.content import Question
from app.models.enums import AttemptStatus, ExamMode, ExamStatus, Role
from app.models.exam import Exam, ExamHelper, ExamQuestion
from app.models.security import AuditLog
from app.models.user import User

MOST_SHOWN = 500

_HOLDS = and_(Exam.mode != ExamMode.PRACTICE, Exam.questions_released_at.is_(None))


def _on_paper(*conditions):
    return (
        select(ExamQuestion.id)
        .join(Exam, Exam.id == ExamQuestion.exam_id)
        .where(ExamQuestion.question_id == Question.id, _HOLDS, *conditions)
        .correlate(Question)
        .exists()
    )


# The condition for queries on `Question`.
RESERVED = _on_paper()


# --------------------------------------------------------------------------- #
# Who
# --------------------------------------------------------------------------- #
def named_on(user: User):
    """Condition for queries on `Exam`: the user created it, or is named for it."""
    helps = select(ExamHelper.id).where(
        ExamHelper.exam_id == Exam.id, ExamHelper.user_id == user.id
    ).correlate(Exam).exists()
    return or_(Exam.owner_id == user.id, helps)


def works_on(db: Session, user: User | None, exam: Exam) -> bool:
    if user is None or not user.is_staff:
        return False
    return user.is_admin or exam.owner_id == user.id or db.scalar(
        select(ExamHelper.id).where(ExamHelper.exam_id == exam.id, ExamHelper.user_id == user.id)
    ) is not None


def visible_to(user: User):
    """Condition for queries on `Question`: not reserved, or not from this person."""
    if user.is_admin:
        return true()
    return or_(~RESERVED, Question.author_id == user.id, _on_paper(named_on(user)))


def held(db: Session, question_ids: list[int]) -> set[int]:
    """Those of the questions that are reserved."""
    if not question_ids:
        return set()
    return set(db.scalars(select(Question.id).where(Question.id.in_(question_ids), RESERVED)))


def open_question(db: Session, user: User, question: Question, ip: str) -> None:
    """Refuse a reserved question to everybody else, and note who opened it."""
    row = db.execute(
        select(RESERVED, visible_to(user)).select_from(Question).where(Question.id == question.id)
    ).one()
    if not row[1]:
        # As if it did not exist: the answer must not say what is on a paper.
        raise HTTPException(status_code=404, detail="common.not_found")
    if row[0]:
        note(db, user, "question", question.id, ip)


# --------------------------------------------------------------------------- #
# Who has opened them
# --------------------------------------------------------------------------- #
def note(db: Session, user: User, kind: str, entity_id: int, ip: str) -> None:
    """Record that a person opened a reserved question, or a paper of them (kind "exam").
    Once for each person, thing and day."""
    dialect = postgresql if db.get_bind().dialect.name == "postgresql" else sqlite
    db.execute(
        dialect.insert(AuditLog)
        .values(
            actor_id=user.id, action="reserved_opened", entity_type=kind, entity_id=entity_id,
            payload={}, ip_address=ip,
            once_key=f"opened:{user.id}:{kind}:{entity_id}:{utcnow():%Y-%m-%d}",
        )
        .on_conflict_do_nothing(index_elements=["once_key"])
    )


def openings(db: Session, exam: Exam) -> list[AuditLog]:
    """Who opened the paper of the exam or a question now on it, the latest first."""
    questions = select(ExamQuestion.question_id).where(ExamQuestion.exam_id == exam.id)
    return list(db.scalars(
        select(AuditLog)
        .where(
            AuditLog.action == "reserved_opened",
            or_(
                and_(AuditLog.entity_type == "question", AuditLog.entity_id.in_(questions)),
                and_(AuditLog.entity_type == "exam", AuditLog.entity_id == exam.id),
            ),
        )
        .options(joinedload(AuditLog.actor))
        .order_by(AuditLog.id.desc())
        .limit(MOST_SHOWN)
    ))


# --------------------------------------------------------------------------- #
# The exam
# --------------------------------------------------------------------------- #
def holds(exam: Exam) -> bool:
    """Whether the exam reserves its questions."""
    return exam.mode is not ExamMode.PRACTICE and exam.questions_released_at is None


def has_ended(exam: Exam) -> bool:
    """By its status and dates. A draft was never held, so it is not over."""
    if exam.status in (ExamStatus.CLOSED, ExamStatus.ARCHIVED):
        return True
    return exam.status is not ExamStatus.DRAFT and bool(exam.closes_at and exam.closes_at <= utcnow())


def is_over(db: Session, exam: Exam) -> bool:
    """Ended, and nobody is still writing (an exam can be closed by hand before its time)."""
    return has_ended(exam) and not db.scalar(select(exists().where(
        Attempt.exam_id == exam.id, Attempt.status == AttemptStatus.IN_PROGRESS,
        Attempt.expires_at > utcnow(),
    )))


def _open_to_all(exam: Exam) -> bool:
    """Open without an end and showing the answers at once, like the IBO papers put up as mock
    exams. The migration released those that existed; saving one must not reserve it again."""
    return (exam.status is ExamStatus.OPEN and exam.closes_at is None
            and exam.show_feedback_immediately and exam.mode is ExamMode.MOCK)


def release(db: Session, exam: Exam, actor: User, ip: str) -> None:
    """Give the questions back to the bank. They stay closed for practice."""
    _close_for_practice(db, exam, actor, ip)
    exam.questions_released_at = utcnow()
    db.add(AuditLog(
        actor_id=actor.id, action="exam_questions_released", entity_type="exam", entity_id=exam.id,
        payload={"questions": len(exam.questions)}, ip_address=ip,
    ))


def paper_changed(db: Session, exam: Exam, actor: User, ip: str) -> int:
    """To be called whenever an exam or its paper was changed: an exam that is not over any more
    reserves its questions again, and what it reserves is closed for practice. Returns how many
    questions were open until now."""
    if exam.questions_released_at and not is_over(db, exam) and not _open_to_all(exam):
        exam.questions_released_at = None
    return _close_for_practice(db, exam, actor, ip) if holds(exam) else 0


def _close_for_practice(db: Session, exam: Exam, actor: User, ip: str) -> int:
    from app.services import practice_pool

    opened = [eq.question for eq in exam.questions if eq.question.open_for_practice]
    return practice_pool.set_open(db, opened, False, actor, ip)


def may_give_back(db: Session, user: User, exam: Exam) -> bool:
    """Whether the user may take a question off the paper. Once somebody has sat the exam, its
    questions come free only when an admin releases them."""
    return user.is_admin or not holds(exam) or not db.scalar(
        select(exists().where(Attempt.exam_id == exam.id))
    )


def may_become_practice(db: Session, user: User, exam: Exam) -> bool:
    """Whether the exam may be turned into a practice set, which reserves nothing."""
    if exam.mode is ExamMode.PRACTICE:
        return True
    elsewhere = db.scalar(select(exists().where(
        ExamQuestion.exam_id != exam.id, Exam.id == ExamQuestion.exam_id, _HOLDS,
        ExamQuestion.question_id.in_(
            select(ExamQuestion.question_id).where(ExamQuestion.exam_id == exam.id).correlate(None)
        ),
    )))
    return not elsewhere and may_give_back(db, user, exam)


# --------------------------------------------------------------------------- #
# People named for an exam
# --------------------------------------------------------------------------- #
def may_be_named(db: Session, exam: Exam) -> list[User]:
    """Authors and reviewers who do not work on the exam yet. Admins always do."""
    already = select(ExamHelper.user_id).where(ExamHelper.exam_id == exam.id)
    return list(db.scalars(
        select(User)
        .where(
            User.role.in_([Role.AUTHOR, Role.REVIEWER]), User.is_active.is_(True),
            User.is_banned.is_(False), User.id != (exam.owner_id or 0), User.id.not_in(already),
        )
        .order_by(User.full_name, User.id)
    ))


def name(db: Session, exam: Exam, person: User, on: bool) -> bool:
    """Name a person for the exam, or take the name back. True if that changed something."""
    if on:
        dialect = postgresql if db.get_bind().dialect.name == "postgresql" else sqlite
        change = dialect.insert(ExamHelper).values(
            exam_id=exam.id, user_id=person.id
        ).on_conflict_do_nothing().returning(ExamHelper.id)
    else:
        change = delete(ExamHelper).where(
            ExamHelper.exam_id == exam.id, ExamHelper.user_id == person.id
        ).returning(ExamHelper.id).execution_options(synchronize_session=False)
    changed = db.scalar(change) is not None
    db.expire(exam, ["helpers"])
    return changed


# --------------------------------------------------------------------------- #
# What students may know already
# --------------------------------------------------------------------------- #
@dataclass
class Known:
    practised: int = 0  # students who had it in a practice set
    exams: list[str] = field(default_factory=list)  # other exams that somebody sat with it
    archive: bool = False  # it comes from a past paper
    copies: list[int] = field(default_factory=list)  # the same text, not reserved


def known_before(db: Session, exam: Exam) -> dict[int, Known]:
    """The questions of a paper that students may have met, for a warning to its maker."""
    known: dict[int, Known] = defaultdict(Known)
    ids = [eq.question_id for eq in exam.questions]
    if not ids:
        return {}
    for question_id, students in db.execute(
        select(AttemptAnswer.question_id, func.count(Attempt.user_id.distinct()))
        .join(Attempt, Attempt.id == AttemptAnswer.attempt_id)
        .join(Exam, Exam.id == Attempt.exam_id)
        .where(AttemptAnswer.question_id.in_(ids), Exam.mode == ExamMode.PRACTICE)
        .group_by(AttemptAnswer.question_id)
    ):
        known[question_id].practised = students
    for question_id, title in db.execute(
        select(ExamQuestion.question_id, Exam.title)
        .join(Exam, Exam.id == ExamQuestion.exam_id)
        .where(
            ExamQuestion.question_id.in_(ids), Exam.id != exam.id, Exam.mode != ExamMode.PRACTICE,
            exists().where(Attempt.exam_id == Exam.id),
        )
        .order_by(Exam.id)
    ):
        known[question_id].exams.append(title)
    for eq in exam.questions:
        if eq.question.is_official_ibo or eq.question.archive_question_id:
            known[eq.question_id].archive = True
    originals = {eq.question_id: eq.question.template_of_id for eq in exam.questions}
    for copy_id, original, past_paper in db.execute(
        select(Question.id, Question.template_of_id, Question.is_official_ibo)
        .where(
            or_(Question.template_of_id.in_(ids),
                Question.id.in_({o for o in originals.values() if o is not None})),
            ~RESERVED,
        )
        .order_by(Question.id)
    ):
        for question_id in ids:
            if question_id == original or originals[question_id] == copy_id:
                known[question_id].copies.append(copy_id)
                known[question_id].archive |= past_paper and originals[question_id] == copy_id
    return dict(known)
