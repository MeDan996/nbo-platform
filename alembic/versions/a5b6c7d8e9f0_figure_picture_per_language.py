"""a figure may have its own picture in each language (issue 44)

Revision ID: a5b6c7d8e9f0
Revises: f4a5b6c7d8e9
Create Date: 2026-12-13 19:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'a5b6c7d8e9f0'
down_revision: Union[str, Sequence[str], None] = 'f4a5b6c7d8e9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('figure_translations', sa.Column('path', sa.String(length=300), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('figure_translations') as batch_op:
        batch_op.drop_column('path')
