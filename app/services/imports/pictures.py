"""Where the picture of a figure block comes from.

    {"kind": "figure", "page": 5, "box": [...]}   cut out of a PDF page
    {"kind": "figure", "picture": 3}              picture 3 of a Word or Canvas file
    {"kind": "figure", "added": 41}               ImportPicture 41, added by a person
    {"kind": "figure", "missing": true}           there is one, but it cannot be read
"""
from __future__ import annotations

import pymupdf
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.imports import ImportPicture, ImportQuestion
from app.services.imports import readers


def figure_png(db: Session, row: ImportQuestion, block: dict) -> bytes | None:
    if block.get("added"):
        picture = db.get(ImportPicture, block["added"])
        return bytes(picture.data) if picture and picture.job_id == row.job_id else None
    if block.get("picture"):
        data = db.scalar(select(ImportPicture.data).where(
            ImportPicture.file_id == row.file_id, ImportPicture.number == block["picture"]))
        return bytes(data) if data else None
    if block.get("box") and row.file is not None and row.file.kind == "pdf":
        return readers.crop_figure(row.file.data, block["page"], block["box"])[0]
    return None


def size_of(png: bytes) -> tuple[int, int]:
    pix = pymupdf.Pixmap(png)
    return pix.width, pix.height
