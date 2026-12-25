"""questions of an exam are reserved until an admin releases them; issue 75 is done

Exams that are over already count as released, so that nobody loses sight of old questions. So do
mock exams that are open without an end and show the answers at once: nothing in them is secret.
Questions of all other exams are closed for practice.

Revision ID: c75f0e1d2b3a
Revises: e8a9b0c1d2f3
Create Date: 2026-12-26 18:00:00

"""
from datetime import datetime, timezone
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'c75f0e1d2b3a'
down_revision: Union[str, Sequence[str], None] = 'e8a9b0c1d2f3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

DONE = [(75, "questions of a coming exam appear in practice")]


def upgrade() -> None:
    when = sa.DateTime(timezone=True)
    op.create_table(
        'exam_helpers',
        sa.Column('exam_id', sa.Integer(), nullable=False),
        sa.Column('user_id', sa.Integer(), nullable=False),
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('created_at', when, nullable=False),
        sa.Column('updated_at', when, nullable=False),
        sa.ForeignKeyConstraint(['exam_id'], ['exams.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('exam_id', 'user_id', name='uq_exam_helper'),
    )
    with op.batch_alter_table('exam_helpers', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_exam_helpers_exam_id'), ['exam_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_exam_helpers_user_id'), ['user_id'], unique=False)
    with op.batch_alter_table('exams', schema=None) as batch_op:
        batch_op.add_column(sa.Column('questions_released_at', when, nullable=True))
    with op.batch_alter_table('audit_logs', schema=None) as batch_op:
        batch_op.add_column(sa.Column('once_key', sa.String(length=80), nullable=True))
        batch_op.create_unique_constraint('uq_audit_logs_once_key', ['once_key'])

    bind = op.get_bind()
    now = sa.bindparam('now', datetime.now(timezone.utc), type_=when)
    bind.execute(sa.text(
        "UPDATE exams SET questions_released_at = :now WHERE mode <> 'practice' AND ("
        "status IN ('closed', 'archived') OR (status <> 'draft' AND closes_at <= :now) "
        "OR (mode = 'mock' AND status = 'open' AND closes_at IS NULL AND show_feedback_immediately))"
    ).bindparams(now))
    held = (
        "open_for_practice AND id IN (SELECT eq.question_id FROM exam_questions eq "
        "JOIN exams e ON e.id = eq.exam_id "
        "WHERE e.mode <> 'practice' AND e.questions_released_at IS NULL)"
    )
    bind.execute(sa.text(
        "INSERT INTO audit_logs (action, entity_type, entity_id, payload, created_at, updated_at) "
        "SELECT 'practice_closed', 'question', id, '{\"why\": \"reserved for an exam\"}', "
        f":now, :now FROM questions WHERE {held}"
    ).bindparams(now))
    bind.execute(sa.text(f"UPDATE questions SET open_for_practice = false WHERE {held}"))
    for number, start in DONE:
        bind.execute(
            sa.text("UPDATE issues SET status = 'done' WHERE id = :n AND lower(description) LIKE :p"),
            {"n": number, "p": start + "%"},
        )


def downgrade() -> None:
    with op.batch_alter_table('audit_logs', schema=None) as batch_op:
        batch_op.drop_constraint('uq_audit_logs_once_key', type_='unique')
        batch_op.drop_column('once_key')
    with op.batch_alter_table('exams', schema=None) as batch_op:
        batch_op.drop_column('questions_released_at')
    op.drop_table('exam_helpers')
