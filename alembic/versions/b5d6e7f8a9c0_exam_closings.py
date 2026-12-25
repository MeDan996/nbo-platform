"""closing exams in the background; issue 63 is done

Revision ID: b5d6e7f8a9c0
Revises: a4c5d6e7f8b9
Create Date: 2026-12-25 18:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'b5d6e7f8a9c0'
down_revision: Union[str, Sequence[str], None] = 'a4c5d6e7f8b9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

DONE = [(63, "results, ranks and ratings for 20,000 students")]


def upgrade() -> None:
    op.create_table(
        'exam_closings',
        sa.Column('exam_id', sa.Integer(), nullable=False),
        sa.Column('requested_by_id', sa.Integer(), nullable=True),
        sa.Column('requested_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('apply_ratings', sa.Boolean(), nullable=False),
        sa.Column('lease_until', sa.DateTime(timezone=True), nullable=True),
        sa.Column('tries', sa.Integer(), nullable=False),
        sa.Column('step', sa.String(length=20), nullable=True),
        sa.Column('finished_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('error', sa.String(length=40), nullable=True),
        sa.Column('report', sa.JSON(), nullable=False),
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(['exam_id'], ['exams.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['requested_by_id'], ['users.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
    )
    with op.batch_alter_table('exam_closings', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_exam_closings_exam_id'), ['exam_id'], unique=False)
    bind = op.get_bind()
    for number, start in DONE:
        bind.execute(
            sa.text("UPDATE issues SET status = 'done' WHERE id = :n AND lower(description) LIKE :p"),
            {"n": number, "p": start + "%"},
        )


def downgrade() -> None:
    op.drop_table('exam_closings')
