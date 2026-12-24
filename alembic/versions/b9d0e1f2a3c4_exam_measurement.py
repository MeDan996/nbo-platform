"""exam events: order, time and question; record the finished issues

Revision ID: b9d0e1f2a3c4
Revises: a8c9d0e1f2b3
Create Date: 2026-12-24 23:30:00

"""
from datetime import datetime, timezone
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'b9d0e1f2a3c4'
down_revision: Union[str, Sequence[str], None] = 'a8c9d0e1f2b3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ISSUES = [
    ("bug", "In exams and practice, an answer given within a moment of the previous one could be lost while the page said that everything was saved. The Next and Previous buttons worked only on the first question. Choice questions were shown as answered before anything was chosen. All three are fixed, and the last answers now travel with the submission itself."),
    ("change", "How an exam is taken is now measured correctly: the total time on each question over all visits, each departure from the page counted once and with its length, and answer changes only when an answer changed. In exams, but not in practice, the order of questions and answers and the periods of activity are recorded too, with the time and the question. Full screen now works when an exam requires it, and students are told what is recorded, in all three languages. Times and departures recorded before this change are not reliable."),
]


def upgrade() -> None:
    with op.batch_alter_table('attempt_events', schema=None) as batch_op:
        batch_op.add_column(sa.Column('page_id', sa.String(length=16), nullable=True))
        batch_op.add_column(sa.Column('seq', sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column('client_ms', sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column('exam_question_id', sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column('statement_id', sa.Integer(), nullable=True))
        batch_op.create_foreign_key('fk_attempt_events_exam_question_id', 'exam_questions',
                                    ['exam_question_id'], ['id'], ondelete='SET NULL')
        batch_op.create_unique_constraint('uq_attempt_event_seq', ['attempt_id', 'page_id', 'seq'])

    bind = op.get_bind()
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
    op.bulk_insert(issues, [
        {"description": text, "issue_type": kind, "status": "done",
         "reporter_id": reporter, "created_at": now, "updated_at": now}
        for kind, text in ISSUES
    ])


def downgrade() -> None:
    with op.batch_alter_table('attempt_events', schema=None) as batch_op:
        batch_op.drop_constraint('uq_attempt_event_seq', type_='unique')
        batch_op.drop_constraint('fk_attempt_events_exam_question_id', type_='foreignkey')
        for name in ('statement_id', 'exam_question_id', 'client_ms', 'seq', 'page_id'):
            batch_op.drop_column(name)
