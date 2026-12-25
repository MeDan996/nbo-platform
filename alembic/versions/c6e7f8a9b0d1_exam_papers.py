"""locked exam papers; issue 64 is done

Revision ID: c6e7f8a9b0d1
Revises: b5d6e7f8a9c0
Create Date: 2026-12-25 21:00:00

"""
from datetime import datetime, timezone
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'c6e7f8a9b0d1'
down_revision: Union[str, Sequence[str], None] = 'b5d6e7f8a9c0'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

DONE = [(64, "prepare the exam paper once and serve it from a cache")]

FOUND = "When several people signed in or registered at the same moment from an address or a phone model the site had not seen before, all but the first got an error page: a whole class in a school, for example. Pressing Start twice quickly could also begin an exam twice. Both are repaired."


def upgrade() -> None:
    op.create_table(
        'exam_papers',
        sa.Column('exam_id', sa.Integer(), nullable=False),
        sa.Column('locale', sa.String(length=5), nullable=False),
        sa.Column('name', sa.String(length=40), nullable=False),
        sa.Column('data', sa.LargeBinary(), nullable=False),
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(['exam_id'], ['exams.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
    )
    with op.batch_alter_table('exam_papers', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_exam_papers_exam_id'), ['exam_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_exam_papers_name'), ['name'], unique=True)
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
    op.drop_table('exam_papers')
