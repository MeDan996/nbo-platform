"""the languages an exam has to be complete in; issue 76, the checking half

Revision ID: d2a76b3c4e5f
Revises: d0a80b1c2e3f
Create Date: 2026-12-29 15:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'd2a76b3c4e5f'
down_revision: Union[str, Sequence[str], None] = 'd0a80b1c2e3f'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# The plan of topics for each paper waits for a decision (issue 56).
HALF_DONE = [(76, "plan a paper and check that it is ready")]


def upgrade() -> None:
    with op.batch_alter_table('exams', schema=None) as batch_op:
        batch_op.add_column(sa.Column('languages', sa.JSON(), nullable=True))
    bind = op.get_bind()
    for number, start in HALF_DONE:
        bind.execute(
            sa.text("UPDATE issues SET status = 'working_on' WHERE id = :n AND lower(description) LIKE :p"),
            {"n": number, "p": start + "%"},
        )


def downgrade() -> None:
    with op.batch_alter_table('exams', schema=None) as batch_op:
        batch_op.drop_column('languages')
