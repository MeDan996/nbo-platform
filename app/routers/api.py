"""JSON API for scripts and assistants, signed in with an API token.

Described in docs/API.md. Tokens are managed at /admin/api-tokens.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_db
from app.models.api_token import ApiToken
from app.models.enums import IssueStatus, IssueType
from app.models.issue import Issue, IssueAttachment
from app.routers.issues import MAX_DESCRIPTION, attachment_response
from app.services.api_tokens import require_scope
from app.services.issues import change_status

router = APIRouter(prefix="/api/v1", tags=["api"])

can_read = require_scope("issues:read")
can_write = require_scope("issues:write")


class NewIssue(BaseModel):
    description: str = Field(max_length=MAX_DESCRIPTION)
    type: IssueType = IssueType.BUG


class StatusChange(BaseModel):
    status: IssueStatus


def _issue_json(issue: Issue) -> dict:
    reporter = issue.reporter
    return {
        "number": issue.id,
        "type": issue.issue_type.value,
        "status": issue.status.value,
        "description": issue.description,
        # The username only: scripts have no need for names and emails.
        "reporter": reporter.username if reporter else None,
        "created_at": issue.created_at.isoformat(),
        "updated_at": issue.updated_at.isoformat(),
        "resolved_at": issue.resolved_at.isoformat() if issue.resolved_at else None,
        "attachments": [
            {
                "id": a.id,
                "filename": a.filename,
                "mime_type": a.mime_type,
                "size": a.size,
                "url": f"/api/v1/issues/files/{a.id}",
            }
            for a in issue.attachments
        ],
    }


def _find(db: Session, model, row_id: int):
    row = db.get(model, row_id)
    if row is None:
        raise HTTPException(status_code=404, detail="not_found")
    return row


@router.get("/issues")
def list_issues(
    status: str = "",
    db: Session = Depends(get_db),
    token: ApiToken = Depends(can_read),
):
    """Newest first. `status` is one status, or `open` for everything not done."""
    query = select(Issue).order_by(Issue.id.desc())
    if status == "open":
        query = query.where(Issue.status != IssueStatus.DONE)
    elif status in {s.value for s in IssueStatus}:
        query = query.where(Issue.status == IssueStatus(status))
    elif status:
        raise HTTPException(status_code=400, detail="unknown_status")
    return {"issues": [_issue_json(i) for i in db.scalars(query)]}


@router.get("/issues/{number}")
def get_issue(
    number: int, db: Session = Depends(get_db), token: ApiToken = Depends(can_read)
):
    return _issue_json(_find(db, Issue, number))


@router.get("/issues/files/{attachment_id}")
def get_file(
    attachment_id: int, db: Session = Depends(get_db), token: ApiToken = Depends(can_read)
) -> Response:
    return attachment_response(_find(db, IssueAttachment, attachment_id))


@router.post("/issues", status_code=201)
def create_issue(
    body: NewIssue, db: Session = Depends(get_db), token: ApiToken = Depends(can_write)
):
    """Report an issue in the name of the token's owner."""
    description = body.description.strip()
    if not description:
        raise HTTPException(status_code=400, detail="description_required")
    issue = Issue(description=description, issue_type=body.type, reporter_id=token.owner_id)
    db.add(issue)
    db.commit()
    db.refresh(issue)
    return _issue_json(issue)


@router.post("/issues/{number}/status")
def set_status(
    number: int,
    body: StatusChange,
    db: Session = Depends(get_db),
    token: ApiToken = Depends(can_write),
):
    issue = _find(db, Issue, number)
    change_status(issue, body.status)
    db.commit()
    return _issue_json(issue)
