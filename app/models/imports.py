"""Importing a question bank: the uploaded files, the work, and what was found.

One job is one paper (an olympiad, a year, a paper name), in one or more files.
Nothing here is part of the archive. A question joins it when a reviewer approves
it (app.services.imports.publish).

    ImportJob        what is being imported, and how far it has come
      ImportFile     one uploaded file
      ImportTask     one request to the model; the worker runs these
      ImportQuestion one question found, waiting for a decision
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, ForeignKey, Integer, LargeBinary, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base, EnumType, UtcDateTime
from app.models.archive import Olympiad
from app.models.enums import FileRole, ImportQuestionStatus, ImportStatus, TaskKind, TaskStatus
from app.models.user import User


class ImportJob(Base):
    __tablename__ = "import_jobs"

    status: Mapped[ImportStatus] = mapped_column(
        EnumType(ImportStatus), default=ImportStatus.PLANNING, index=True
    )
    uploader_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), index=True)
    title: Mapped[str] = mapped_column(String(200))
    notes: Mapped[str | None] = mapped_column(Text)  # what the uploader told the model
    # What the model made of the files (see extract.PLAN_SCHEMA). A person confirms
    # or corrects it; the confirmed values are the columns below.
    plan: Mapped[dict | None] = mapped_column(JSON)
    olympiad_id: Mapped[int | None] = mapped_column(ForeignKey("ibo_olympiads.id", ondelete="SET NULL"))
    year: Mapped[int | None] = mapped_column(Integer)
    paper_code: Mapped[str | None] = mapped_column(String(40))
    language: Mapped[str | None] = mapped_column(String(5))
    expected_questions: Mapped[int | None] = mapped_column(Integer)

    uploader: Mapped[User | None] = relationship()
    olympiad: Mapped[Olympiad | None] = relationship()
    files: Mapped[list["ImportFile"]] = relationship(
        back_populates="job", cascade="all, delete-orphan", order_by="ImportFile.id"
    )
    tasks: Mapped[list["ImportTask"]] = relationship(
        back_populates="job", cascade="all, delete-orphan", order_by="ImportTask.id"
    )
    questions: Mapped[list["ImportQuestion"]] = relationship(
        back_populates="job", cascade="all, delete-orphan", order_by="ImportQuestion.position"
    )


class ImportFile(Base):
    __tablename__ = "import_files"

    job_id: Mapped[int] = mapped_column(ForeignKey("import_jobs.id", ondelete="CASCADE"), index=True)
    filename: Mapped[str] = mapped_column(String(255))
    kind: Mapped[str] = mapped_column(String(10))  # pdf, csv, xlsx, json
    sha256: Mapped[str] = mapped_column(String(64))
    size: Mapped[int] = mapped_column(Integer)
    data: Mapped[bytes] = mapped_column(LargeBinary, deferred=True)
    page_count: Mapped[int] = mapped_column(Integer)  # for tables, blocks of rows
    role: Mapped[FileRole] = mapped_column(EnumType(FileRole), default=FileRole.QUESTIONS)

    job: Mapped[ImportJob] = relationship(back_populates="files")


class ImportTask(Base):
    """One request to the model. `lease_until` marks it as taken: a task whose
    lease ran out was cut short, by a deployment for example, and is run again."""

    __tablename__ = "import_tasks"

    job_id: Mapped[int] = mapped_column(ForeignKey("import_jobs.id", ondelete="CASCADE"), index=True)
    kind: Mapped[TaskKind] = mapped_column(EnumType(TaskKind))
    status: Mapped[TaskStatus] = mapped_column(EnumType(TaskStatus), default=TaskStatus.WAITING, index=True)
    # What to work on: {"file": 3, "first": 1, "last": 4} or {"questions": [7, 9]}
    spec: Mapped[dict] = mapped_column(JSON, default=dict)
    result: Mapped[dict | None] = mapped_column(JSON)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    lease_until: Mapped[datetime | None] = mapped_column(UtcDateTime)
    error: Mapped[str | None] = mapped_column(String(40))  # an LLMError reason

    job: Mapped[ImportJob] = relationship(back_populates="tasks")


class ImportQuestion(Base):
    __tablename__ = "import_questions"

    job_id: Mapped[int] = mapped_column(ForeignKey("import_jobs.id", ondelete="CASCADE"), index=True)
    file_id: Mapped[int | None] = mapped_column(ForeignKey("import_files.id", ondelete="SET NULL"))
    position: Mapped[int] = mapped_column(Integer)
    status: Mapped[ImportQuestionStatus] = mapped_column(
        EnumType(ImportQuestionStatus), default=ImportQuestionStatus.WAITING, index=True
    )
    # The question itself, in the shape described in app.services.imports.assemble.
    data: Mapped[dict] = mapped_column(JSON)
    # What the automatic checks noticed: [{"code": "no_answer", "item": "A"}, ...]
    warnings: Mapped[list] = mapped_column(JSON, default=list)
    reviewer_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    archive_question_id: Mapped[int | None] = mapped_column(
        ForeignKey("ibo_questions.id", ondelete="SET NULL")
    )

    job: Mapped[ImportJob] = relationship(back_populates="questions")
    file: Mapped[ImportFile | None] = relationship()
    reviewer: Mapped[User | None] = relationship()
