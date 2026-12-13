"""When each issue was resolved, for the "What's new" page (issue 33 on dev)."""
from __future__ import annotations

from sqlalchemy import update
from sqlalchemy.orm import Session

from app.db import utcnow
from app.models.enums import IssueStatus
from app.models.issue import Issue


def stamp_resolved(db: Session) -> int:
    """Date, as of now, every Done issue that has no date yet.

    Fixes are marked Done by data migrations while a release starts, and this
    runs right after them, so the date is when the fix was deployed here.
    """
    return db.execute(
        update(Issue)
        .where(Issue.status == IssueStatus.DONE, Issue.resolved_at.is_(None))
        .values(resolved_at=utcnow())
    ).rowcount
