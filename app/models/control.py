"""What organisers do and see on the day of an exam. See services/control.py and presence.py."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base, UtcDateTime
from app.models.user import School, User


class ExamExtraTime(Base):
    """More minutes for one student, one school, or (if both are empty) everybody.

    A student gets the sum of all that apply to them, whether they have started or not."""

    __tablename__ = "exam_extra_times"

    exam_id: Mapped[int] = mapped_column(ForeignKey("exams.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    school_id: Mapped[int | None] = mapped_column(ForeignKey("schools.id", ondelete="CASCADE"))
    minutes: Mapped[int] = mapped_column(Integer)
    reason: Mapped[str | None] = mapped_column(String(300))
    given_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))

    user: Mapped[User | None] = relationship(foreign_keys=[user_id])
    school: Mapped[School | None] = relationship()
    given_by: Mapped[User | None] = relationship(foreign_keys=[given_by_id])


class ExamNotice(Base):
    """An announcement on the exam page of everybody who is writing."""

    __tablename__ = "exam_notices"

    exam_id: Mapped[int] = mapped_column(ForeignKey("exams.id", ondelete="CASCADE"), index=True)
    texts: Mapped[dict] = mapped_column(JSON, default=dict)  # {"ru": "...", "ky": "..."}
    withdrawn_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    written_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))

    written_by: Mapped[User | None] = relationship()


class AttemptPresence(Base):
    """When the exam page of a sitting was last heard of. Written in large batches by
    services/presence.py. No foreign keys: a deleted sitting must not stop a batch."""

    __tablename__ = "attempt_presence"
    __table_args__ = (UniqueConstraint("attempt_id", name="uq_attempt_presence"),)

    attempt_id: Mapped[int] = mapped_column(Integer)
    exam_id: Mapped[int] = mapped_column(Integer, index=True)
    seen_at: Mapped[datetime] = mapped_column(UtcDateTime, index=True)


class SiteMinute(Base):
    """How the requests of one minute went in one process of the site."""

    __tablename__ = "site_minutes"
    __table_args__ = (UniqueConstraint("minute", "worker", "kind", name="uq_site_minute"),)

    minute: Mapped[datetime] = mapped_column(UtcDateTime, index=True)
    worker: Mapped[str] = mapped_column(String(12))
    kind: Mapped[str] = mapped_column(String(10))  # "save", "page", or "worker": a sign of life
    requests: Mapped[int] = mapped_column(Integer, default=0)
    errors: Mapped[int] = mapped_column(Integer, default=0)
    refused: Mapped[int] = mapped_column(Integer, default=0)  # the site was full
    slow: Mapped[int] = mapped_column(Integer, default=0)  # took longer than a second
    seconds: Mapped[float] = mapped_column(Float, default=0.0)


class ExamAlert(Base):
    """Something an organiser should look at. The unique key makes several processes, and a
    problem that goes on, raise it once in a while and not all the time."""

    __tablename__ = "exam_alerts"
    __table_args__ = (UniqueConstraint("exam_id", "kind", "period", name="uq_exam_alert"),)

    exam_id: Mapped[int] = mapped_column(ForeignKey("exams.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(40))  # slow, errors, silent, worker, school:<id>
    period: Mapped[int] = mapped_column(Integer)
    details: Mapped[dict] = mapped_column(JSON, default=dict)
    # Empty if it could not be sent to a phone, or nobody has set that up.
    sent_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    error: Mapped[str | None] = mapped_column(Text)
