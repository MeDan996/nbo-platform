"""starts are spread over some seconds; issue 68

Revision ID: b8c2d3e4f5a7
Revises: a7b1c2d3e4f6
Create Date: 2026-12-29 12:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'b8c2d3e4f5a7'
down_revision: Union[str, Sequence[str], None] = 'a7b1c2d3e4f6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

DONE = [(68, "survive the rush at the start and at the end")]


def upgrade() -> None:
    with op.batch_alter_table('exams', schema=None) as batch_op:
        batch_op.add_column(sa.Column('start_spread', sa.Integer(), server_default='60', nullable=False))
    bind = op.get_bind()
    for number, start in DONE:
        bind.execute(
            sa.text("UPDATE issues SET status = 'done' WHERE id = :n AND lower(description) LIKE :p"),
            {"n": number, "p": start + "%"},
        )


def downgrade() -> None:
    with op.batch_alter_table('exams', schema=None) as batch_op:
        batch_op.drop_column('start_spread')
