"""Put an approved question into the archive."""
from __future__ import annotations

import hashlib

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.archive import (
    IboAnswer,
    IboAsset,
    IboExam,
    IboExplanation,
    IboItem,
    IboItemOption,
    IboQuestion,
    IboQuestionElement,
    IboSourceDocument,
    Olympiad,
)
from app.models.enums import FileRole
from app.models.imports import ImportFile, ImportJob, ImportQuestion
from app.services.archive_templates import rich_to_markdown
from app.services.imports.pictures import figure_png, size_of
from app.services.imports.assemble import answer_value, to_plain, to_rich


def paper_of(db: Session, job: ImportJob) -> IboExam | None:
    """The archive paper this job adds to, if it is there already."""
    return db.scalars(select(IboExam).where(
        IboExam.olympiad_id == job.olympiad_id, IboExam.year == job.year, IboExam.paper_code == job.paper_code
    )).first()


def origin(job: ImportJob, q: dict) -> tuple[int, int, str]:
    """(olympiad, year, paper) of a question: its own in a collection, else the job's."""
    source = q.get("source")
    if source and source["olympiad_id"]:
        return source["olympiad_id"], source["year"], source["paper"]
    return job.olympiad_id, job.year, job.paper_code


def _exam(db: Session, job: ImportJob, q: dict) -> IboExam | None:
    olympiad_id, year, paper = origin(job, q)
    return db.scalars(select(IboExam).where(
        IboExam.olympiad_id == olympiad_id, IboExam.year == year, IboExam.paper_code == paper)).first()


def find_in_archive(db: Session, job: ImportJob, q: dict) -> int | None:
    """The archive question that has this question's own source, if any."""
    source = q.get("source")
    if not source or not source["olympiad_id"] or not source["number"]:
        return None
    exam = _exam(db, job, q)
    return exam and db.scalar(select(IboQuestion.id).where(
        IboQuestion.exam_id == exam.id, IboQuestion.number == int(source["number"])))


def _document(db: Session, job: ImportJob, file: ImportFile, exam: IboExam) -> IboSourceDocument:
    path = f"import/{job.id}/{file.id}/{file.filename}"[:500]
    doc = db.scalars(select(IboSourceDocument).where(IboSourceDocument.path == path)).first()
    if doc is None:
        doc = IboSourceDocument(
            year=job.year, exam_id=exam.id, path=path, sha256=file.sha256, language=job.language,
            role="answer_key" if file.role is FileRole.ANSWER_KEY else "questions",
            page_count=file.page_count, text_layer="native", extra={},
        )
        db.add(doc)
        db.flush()
    return doc


def _picture(db: Session, png: bytes, width: int, height: int, doc_id: int | None, page: int | None, box: list | None) -> IboAsset:
    sha = hashlib.sha256(png).hexdigest()
    asset = db.scalars(select(IboAsset).where(IboAsset.sha256 == sha)).first()
    if asset is None:
        asset = IboAsset(sha256=sha, mime="image/png", width=width, height=height, data=png,
                         origin="page_crop" if box else "embedded", source_document_id=doc_id, page_no=page, bbox=box)
        db.add(asset)
        db.flush()
    return asset


def publish(db: Session, row: ImportQuestion) -> IboQuestion:
    """Copy the question into the archive. The caller has checked who may do this,
    and holds a lock on the job."""
    job, q = row.job, row.data
    lang = q.get("language") or job.language
    exam = _exam(db, job, q)
    if exam is None:
        olympiad_id, year, paper = origin(job, q)
        exam = IboExam(
            olympiad_id=olympiad_id, year=year, paper_code=paper, language=lang,
            title=f"{db.get(Olympiad, olympiad_id).name} {year} {paper}"[:200], extra={"import_job": job.id},
        )
        db.add(exam)
        db.flush()
    doc = _document(db, job, row.file, exam) if row.file else None

    # The archive orders a paper by a number that is unique in it. A part that
    # starts again at 1 follows the others; the label keeps what was printed.
    taken = set(db.scalars(select(IboQuestion.number).where(IboQuestion.exam_id == exam.id)))
    own = bool(q.get("source") and q["source"]["olympiad_id"])
    label = (q["source"]["number"] if own else "") or q["label"]
    number = int(q["source"]["number"] or 0) if own else _printed(row)
    if number < 1 or number in taken or not (own or _same_run(job, row, number)):
        highest = db.scalar(select(func.max(IboQuestion.number)).where(IboQuestion.exam_id == exam.id)) or 0
        number = max(highest, 0 if own else max(_printed(o) for o in job.questions)) + 1

    types = {i["type"] for i in q["items"]}
    unofficial = any(i["source"] == "suggested" or answer_value(i) is None for i in q["items"])
    question = IboQuestion(
        exam_id=exam.id, number=number, label=f"Q. {label}"[:40],
        section=None, section_group=q["section"] or None,
        format=(types.pop() if len(types) == 1 else "mixed") if types else "other",
        status="active", language=lang, max_points=q["points"],
        source_document_id=doc.id if doc else None, page_start=q["first_page"], page_end=q["last_page"],
        needs_review=unofficial, parse_notes=["no official answer"] if unofficial else [],
        tags=[], extra={"import_job": job.id, "part": q["part"], **({"source": q["source"]["printed"]} if own else {})},
    )
    if question.format in ("numeric", "text"):
        question.format = "other"
    db.add(question)
    db.flush()

    for position, block in enumerate(q["stem"]):
        element = IboQuestionElement(question_id=question.id, position=position, role="paragraph", lang=lang, attrs={})
        if block["kind"] == "text":
            element.text, element.text_plain = to_rich(block["text"]), to_plain(block["text"])
        elif block["kind"] == "table":
            element.role = "table"
            element.attrs = {"rows": [[rich_to_markdown(to_rich(c)) for c in r] for r in block["rows"]]}
            element.text_plain = "\n".join(" ".join(to_plain(c) for c in r) for r in block["rows"])
        else:
            element.role, element.page_no, element.bbox = "figure", block.get("page"), block.get("box")
            png = figure_png(db, row, block)
            if png is not None:
                element.asset_id = _picture(db, png, *size_of(png), doc.id if doc else None,
                                            block.get("page"), block.get("box")).id
        db.add(element)

    order = 0
    for position, item in enumerate(q["items"]):
        stored = IboItem(
            question_id=question.id, position=position, label=item["label"] or str(position + 1),
            item_type=item["type"], text=to_rich(item["text"]), text_plain=to_plain(item["text"]), lang=lang, attrs={},
        )
        db.add(stored)
        db.flush()
        for index, option in enumerate(item["options"]):
            db.add(IboItemOption(item_id=stored.id, position=index, label=option["label"],
                                 text=to_rich(option["text"]), lang=lang))
        value = answer_value(item)
        if value is not None:
            suggested = item["source"] == "suggested"
            db.add(IboAnswer(
                item_id=stored.id, value=value, value_text=answer_text(value)[:200],
                status="suggested" if suggested else "official",
                source_document_id=doc.id if doc and item["source"] == "file" else None,
                note={"suggested": "suggested by AI, not confirmed", "person": "entered or confirmed by a person",
                      "key": "read from the answer key"}.get(item["source"], "read from the paper"),
            ))
        if item["explanation"]:
            _explain(db, question, stored.id, order, item["explanation"], doc, lang)
            order += 1
    if q["explanation"]:
        _explain(db, question, None, order, q["explanation"], doc, lang)
    db.flush()
    return question


def _printed(row: ImportQuestion) -> int:
    """The question's number in the job's own paper; 0 if it belongs to another."""
    if row.data.get("source") and row.data["source"]["olympiad_id"]:
        return 0
    number = row.data["number"]
    return int(number) if number.isdigit() and len(number) < 6 else 0


def _same_run(job: ImportJob, row: ImportQuestion, number: int) -> bool:
    """False if an earlier question of the job was printed with the same number:
    that one keeps it, whichever is approved first."""
    return not any(_printed(o) == number for o in job.questions if o.position < row.position)


def _explain(db, question, item_id, position, text, doc, lang) -> None:
    db.add(IboExplanation(question_id=question.id, item_id=item_id, position=position, kind="explanation",
                          text=to_rich(text), text_plain=to_plain(text), lang=lang,
                          source_document_id=doc.id if doc else None))


def answer_text(value: dict) -> str:
    if "bool" in value:
        return "True" if value["bool"] else "False"
    if "options" in value:
        return ", ".join(value["options"])
    if "number" in value:
        return f"{value['number']:g} {value.get('unit', '')}".strip()
    return value.get("option") or value.get("text") or ""
