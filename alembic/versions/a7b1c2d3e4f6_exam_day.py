"""control panel for the day of an exam; issue 70 is done

Revision ID: a7b1c2d3e4f6
Revises: c3e4f5a6b7d8
Create Date: 2026-12-26 22:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'a7b1c2d3e4f6'
down_revision: Union[str, Sequence[str], None] = 'c3e4f5a6b7d8'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

DONE = [(70, "control panel for the day of the exam")]
WHEN = sa.DateTime(timezone=True)


def _table(name: str, *columns, indexes: tuple[str, ...] = ()) -> None:
    op.create_table(
        name, *columns,
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('created_at', WHEN, nullable=False),
        sa.Column('updated_at', WHEN, nullable=False),
        sa.PrimaryKeyConstraint('id'),
    )
    for column in indexes:
        op.create_index(op.f(f'ix_{name}_{column}'), name, [column], unique=False)


def upgrade() -> None:
    _table(
        'exam_extra_times',
        sa.Column('exam_id', sa.Integer(), nullable=False),
        sa.Column('user_id', sa.Integer(), nullable=True),
        sa.Column('school_id', sa.Integer(), nullable=True),
        sa.Column('minutes', sa.Integer(), nullable=False),
        sa.Column('reason', sa.String(length=300), nullable=True),
        sa.Column('given_by_id', sa.Integer(), nullable=True),
        sa.ForeignKeyConstraint(['exam_id'], ['exams.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['school_id'], ['schools.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['given_by_id'], ['users.id'], ondelete='SET NULL'),
        indexes=('exam_id',),
    )
    _table(
        'exam_notices',
        sa.Column('exam_id', sa.Integer(), nullable=False),
        sa.Column('texts', sa.JSON(), nullable=False),
        sa.Column('withdrawn_at', WHEN, nullable=True),
        sa.Column('written_by_id', sa.Integer(), nullable=True),
        sa.ForeignKeyConstraint(['exam_id'], ['exams.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['written_by_id'], ['users.id'], ondelete='SET NULL'),
        indexes=('exam_id',),
    )
    _table(
        'attempt_presence',
        sa.Column('attempt_id', sa.Integer(), nullable=False),
        sa.Column('exam_id', sa.Integer(), nullable=False),
        sa.Column('seen_at', WHEN, nullable=False),
        sa.UniqueConstraint('attempt_id', name='uq_attempt_presence'),
        indexes=('exam_id', 'seen_at'),
    )
    _table(
        'site_minutes',
        sa.Column('minute', WHEN, nullable=False),
        sa.Column('worker', sa.String(length=12), nullable=False),
        sa.Column('kind', sa.String(length=10), nullable=False),
        sa.Column('requests', sa.Integer(), nullable=False),
        sa.Column('errors', sa.Integer(), nullable=False),
        sa.Column('refused', sa.Integer(), nullable=False),
        sa.Column('slow', sa.Integer(), nullable=False),
        sa.Column('seconds', sa.Float(), nullable=False),
        sa.UniqueConstraint('minute', 'worker', 'kind', name='uq_site_minute'),
        indexes=('minute',),
    )
    _table(
        'exam_alerts',
        sa.Column('exam_id', sa.Integer(), nullable=False),
        sa.Column('kind', sa.String(length=40), nullable=False),
        sa.Column('period', sa.Integer(), nullable=False),
        sa.Column('details', sa.JSON(), nullable=False),
        sa.Column('sent_at', WHEN, nullable=True),
        sa.Column('error', sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(['exam_id'], ['exams.id'], ondelete='CASCADE'),
        sa.UniqueConstraint('exam_id', 'kind', 'period', name='uq_exam_alert'),
        indexes=('exam_id',),
    )
    with op.batch_alter_table('attempts', schema=None) as batch_op:
        batch_op.add_column(sa.Column('extra_minutes', sa.Integer(), server_default='0', nullable=False))
    with op.batch_alter_table('exams', schema=None) as batch_op:
        batch_op.add_column(sa.Column('latest_end', WHEN, nullable=True))
    bind = op.get_bind()
    for number, start in DONE:
        bind.execute(
            sa.text("UPDATE issues SET status = 'done' WHERE id = :n AND lower(description) LIKE :p"),
            {"n": number, "p": start + "%"},
        )


def downgrade() -> None:
    with op.batch_alter_table('exams', schema=None) as batch_op:
        batch_op.drop_column('latest_end')
    with op.batch_alter_table('attempts', schema=None) as batch_op:
        batch_op.drop_column('extra_minutes')
    for name in ('exam_alerts', 'site_minutes', 'attempt_presence', 'exam_notices', 'exam_extra_times'):
        op.drop_table(name)
