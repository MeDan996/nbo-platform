"""the order in which the exam page saved an answer; issue 65 is done

Revision ID: e8a9b0c1d2f3
Revises: d7f8a9b0c1e2
Create Date: 2026-12-26 14:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'e8a9b0c1d2f3'
down_revision: Union[str, Sequence[str], None] = 'd7f8a9b0c1e2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

DONE = [(65, "one small, fast request for saving during the exam")]


def upgrade() -> None:
    with op.batch_alter_table('attempt_answers', schema=None) as batch_op:
        batch_op.add_column(sa.Column('save_page', sa.String(length=16), nullable=True))
        batch_op.add_column(sa.Column('save_seq', sa.Integer(), nullable=True))
    bind = op.get_bind()
    for number, start in DONE:
        bind.execute(
            sa.text("UPDATE issues SET status = 'done' WHERE id = :n AND lower(description) LIKE :p"),
            {"n": number, "p": start + "%"},
        )


def downgrade() -> None:
    with op.batch_alter_table('attempt_answers', schema=None) as batch_op:
        batch_op.drop_column('save_seq')
        batch_op.drop_column('save_page')
