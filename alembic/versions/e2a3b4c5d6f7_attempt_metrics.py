"""measures of each sitting; issue 82 is done, 83 is begun

Revision ID: e2a3b4c5d6f7
Revises: d1f2a3b4c5e6
Create Date: 2026-12-25 00:10:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'e2a3b4c5d6f7'
down_revision: Union[str, Sequence[str], None] = 'd1f2a3b4c5e6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ISSUES = [
    (82, "compute measures from the record of an exam", "done"),
    (83, "show one sitting as a timeline", "working_on"),
]


def upgrade() -> None:
    op.create_table(
        'attempt_metrics',
        sa.Column('attempt_id', sa.Integer(), nullable=False),
        sa.Column('version', sa.Integer(), nullable=False),
        sa.Column('computed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('summary', sa.JSON(), nullable=False),
        sa.Column('questions', sa.JSON(), nullable=False),
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(['attempt_id'], ['attempts.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
    )
    with op.batch_alter_table('attempt_metrics', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_attempt_metrics_attempt_id'), ['attempt_id'], unique=True)

    bind = op.get_bind()
    for number, start, status in ISSUES:
        bind.execute(
            sa.text("UPDATE issues SET status = :s WHERE id = :n AND lower(description) LIKE :p"),
            {"s": status, "n": number, "p": start + "%"},
        )


def downgrade() -> None:
    op.drop_table('attempt_metrics')
