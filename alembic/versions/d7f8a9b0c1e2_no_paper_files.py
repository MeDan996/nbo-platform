"""no files of exam papers: students must not be able to download one

Revision ID: d7f8a9b0c1e2
Revises: c6e7f8a9b0d1
Create Date: 2026-12-26 09:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'd7f8a9b0c1e2'
down_revision: Union[str, Sequence[str], None] = 'c6e7f8a9b0d1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.drop_table('exam_papers')


def downgrade() -> None:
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
