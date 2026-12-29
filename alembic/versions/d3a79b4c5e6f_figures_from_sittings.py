"""topic figures of each sitting; issue 79

The rows for sittings that are already marked are computed by the marking thread, one sitting
at a time (services/marking.py, count_next): an empty `questions_answered` asks for it. The old
tables `topic_mastery` and `daily_activity` stay as they are, no longer used, so that the version
before this one still works while the new one is starting.

Revision ID: d3a79b4c5e6f
Revises: b8c2d3e4f5a7
Create Date: 2026-12-29 14:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'd3a79b4c5e6f'
down_revision: Union[str, Sequence[str], None] = 'b8c2d3e4f5a7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

DONE = [(79, "correct the figures that statistics are built on")]
TO_COUNT = sa.text("questions_answered IS NULL AND graded_at IS NOT NULL")


def upgrade() -> None:
    op.create_table(
        'attempt_topics',
        sa.Column('attempt_id', sa.Integer(), nullable=False),
        sa.Column('topic_id', sa.Integer(), nullable=False),
        sa.Column('questions', sa.Integer(), nullable=False),
        sa.Column('statements', sa.Integer(), nullable=False),
        sa.Column('correct', sa.Integer(), nullable=False),
        sa.Column('timed_questions', sa.Integer(), nullable=False),
        sa.Column('seconds', sa.Integer(), nullable=False),
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(['attempt_id'], ['attempts.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['topic_id'], ['topics.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('attempt_id', 'topic_id', name='uq_attempt_topic'),
    )
    with op.batch_alter_table('attempts', schema=None) as batch_op:
        batch_op.add_column(sa.Column('questions_answered', sa.Integer(), nullable=True))
    op.create_index('ix_attempts_to_count', 'attempts', ['id'],
                    postgresql_where=TO_COUNT, sqlite_where=TO_COUNT)
    bind = op.get_bind()
    for number, start in DONE:
        bind.execute(
            sa.text("UPDATE issues SET status = 'done' WHERE id = :n AND lower(description) LIKE :p"),
            {"n": number, "p": start + "%"},
        )


def downgrade() -> None:
    op.drop_index('ix_attempts_to_count', table_name='attempts')
    with op.batch_alter_table('attempts', schema=None) as batch_op:
        batch_op.drop_column('questions_answered')
    op.drop_table('attempt_topics')
