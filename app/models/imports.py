"""Importing a question bank: the uploaded files, the work, and what was found.

One job is one paper (an olympiad, a year, a paper name) in one or more files, or a
collection, where each question can name its own source.
Nothing here is part of the archive. A question joins it when a reviewer approves
it (app.services.imports.publish).

    ImportJob        what is being imported, and how far it has come
      ImportFile     one uploaded file
      ImportPicture  a picture taken from a Word or Canvas file, or added by hand
      ImportTask     one request to the model; the worker runs these
      ImportQuestion one question found, waiting for a decision
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, Boolean, ForeignKey, Integer, LargeBinary, String, Text, false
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
    # In a collection the olympiad, year and paper above are for questions that name
    # no source, and `sources` says what the names used in the files mean:
    # [{"printed": "ВОБ", "olympiad_id": 7, "papers": {"S": "Semifinal"}}]
    is_collection: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    sources: Mapped[list | None] = mapped_column(JSON)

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
    kind: Mapped[str] = mapped_column(String(10))  # pdf, docx, csv, xlsx, json, canvas
    sha256: Mapped[str] = mapped_column(String(64))
    size: Mapped[int] = mapped_column(Integer)
    data: Mapped[bytes] = mapped_column(LargeBinary, deferred=True)
    page_count: Mapped[int] = mapped_column(Integer)  # or blocks, if the file has no pages
    blocks: Mapped[list | None] = mapped_column(JSON, deferred=True)  # see documents.Document
    outline: Mapped[str | None] = mapped_column(Text, deferred=True)
    # The page from which the file lists answers, if they follow the questions.
    answers_from: Mapped[int | None] = mapped_column(Integer)
    role: Mapped[FileRole] = mapped_column(EnumType(FileRole), default=FileRole.QUESTIONS)

    job: Mapped[ImportJob] = relationship(back_populates="files")


class ImportPicture(Base):
    __tablename__ = "import_pictures"

    job_id: Mapped[int] = mapped_column(ForeignKey("import_jobs.id", ondelete="CASCADE"), index=True)
    file_id: Mapped[int | None] = mapped_column(ForeignKey("import_files.id", ondelete="CASCADE"), index=True)
    number: Mapped[int] = mapped_column(Integer)  # as in "[picture 3]"; 0 if added by hand
    data: Mapped[bytes] = mapped_column(LargeBinary, deferred=True)  # PNG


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
