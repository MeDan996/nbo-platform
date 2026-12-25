"""find sittings that wait to be marked; issue 62 is done

Revision ID: a4c5d6e7f8b9
Revises: f3b4c5d6e7a8
Create Date: 2026-12-25 15:00:00

"""
from datetime import datetime, timezone
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'a4c5d6e7f8b9'
down_revision: Union[str, Sequence[str], None] = 'f3b4c5d6e7a8'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

DONE = [(62, "submitting gets slower with every student who has finished")]
FOUND = "Administration, an exam, Students: the page failed if a sitting was from before 24 December, or had not been measured yet. It now shows a dash for what is not known."
WAITING = sa.text("graded_at IS NULL AND submitted_at IS NOT NULL")


def upgrade() -> None:
    op.create_index('ix_attempts_to_mark', 'attempts', ['submitted_at'], unique=False,
                    postgresql_where=WAITING, sqlite_where=WAITING)
    bind = op.get_bind()
    for number, start in DONE:
        bind.execute(
            sa.text("UPDATE issues SET status = 'done' WHERE id = :n AND lower(description) LIKE :p"),
            {"n": number, "p": start + "%"},
        )
    reporter = bind.execute(
        sa.text("SELECT id FROM users WHERE role = 'admin' ORDER BY id LIMIT 1")
    ).scalar()
    now = datetime.now(timezone.utc)
    issues = sa.table(
        "issues",
        sa.column("description", sa.Text),
        sa.column("issue_type", sa.String),
        sa.column("status", sa.String),
        sa.column("reporter_id", sa.Integer),
        sa.column("created_at", sa.DateTime(timezone=True)),
        sa.column("updated_at", sa.DateTime(timezone=True)),
    )
    op.bulk_insert(issues, [{
        "description": FOUND, "issue_type": "bug", "status": "done",
        "reporter_id": reporter, "created_at": now, "updated_at": now,
    }])


def downgrade() -> None:
    op.drop_index('ix_attempts_to_mark', table_name='attempts')
