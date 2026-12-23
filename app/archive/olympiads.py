"""The olympiads whose papers the archive can hold.

Rows live in `ibo_olympiads` and are edited at /creative/archive/olympiads, so a
new olympiad needs no code. The ones below are only the starting list.
"""
from __future__ import annotations

import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.archive import Olympiad

IBO = "IBO"  # its papers have rules of their own (see app.archive.sections)

# (code, name, country)
STARTING_LIST = [
    (IBO, "International Biology Olympiad", None),
    ("USABO", "USA Biolympiad", "United States"),
    ("BBO", "British Biology Olympiad", "United Kingdom"),
    ("UofT NBC", "University of Toronto National Biology Competition", "Canada"),
]


def ensure_olympiads(db: Session) -> None:
    """Create the starting list in a database that has no olympiads yet."""
    if db.scalar(select(Olympiad.id).limit(1)) is None:
        db.add_all(Olympiad(code=c, name=n, country=k) for c, n, k in STARTING_LIST)
        db.flush()


def get_ibo(db: Session) -> Olympiad:
    ensure_olympiads(db)
    return db.scalars(select(Olympiad).where(Olympiad.code == IBO)).one()


def slug(code: str) -> str:
    """The code as used in tags: "UofT NBC" -> "uoft-nbc"."""
    return re.sub(r"\W+", "-", code.lower()).strip("-")
