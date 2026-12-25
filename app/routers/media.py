"""Serve uploaded files out of the database."""
from __future__ import annotations

import threading
from collections import OrderedDict
from typing import NamedTuple

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import UPLOAD_DIR
from app.db import get_db
from app.models.media import MediaFile

router = APIRouter()

# Thousands of students ask for the figures of an exam in the same minutes. A path is random
# and its picture never changes, so each process keeps the latest ones.
KEEP_BYTES = 64 * 1024 * 1024
_kept: OrderedDict[tuple, Picture] = OrderedDict()
_lock = threading.Lock()


class Picture(NamedTuple):
    data: bytes
    mime_type: str


def _read(db: Session, path: str) -> Picture | None:
    row = db.execute(
        select(MediaFile.data, MediaFile.mime_type).where(MediaFile.path == path)
    ).first()
    if row is None:
        return None
    picture = Picture(bytes(row.data), row.mime_type)
    if len(picture.data) <= KEEP_BYTES // 16:
        with _lock:
            _kept[(str(db.get_bind().url), path)] = picture
            while sum(len(p.data) for p in _kept.values()) > KEEP_BYTES:
                _kept.popitem(last=False)
    return picture


@router.get("/media/{path:path}")
def get_media(path: str, db: Session = Depends(get_db)):
    row = _kept.get((str(db.get_bind().url), path)) or _read(db, path)
    if row is None:
        # Legacy files written to disk before uploads moved into the database.
        legacy = (UPLOAD_DIR / path).resolve()
        if UPLOAD_DIR.resolve() in legacy.parents and legacy.is_file():
            return FileResponse(legacy)
        raise HTTPException(status_code=404, detail="common.not_found")
    headers = {
        "Cache-Control": "public, max-age=86400",
        "X-Content-Type-Options": "nosniff",
    }
    if row.mime_type == "image/svg+xml":
        headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'"
    return Response(content=row.data, media_type=row.mime_type, headers=headers)
