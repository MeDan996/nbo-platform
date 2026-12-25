"""a random mark for each browser; issue 61 is done

Revision ID: d1f2a3b4c5e6
Revises: c0e1f2a3b4d5
Create Date: 2026-12-24 23:55:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'd1f2a3b4c5e6'
down_revision: Union[str, Sequence[str], None] = 'c0e1f2a3b4d5'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

DONE = [(61, "honest students would be refused at the start")]


def upgrade() -> None:
    with op.batch_alter_table('attempts', schema=None) as batch_op:
        batch_op.add_column(sa.Column('browser_mark', sa.String(length=64), nullable=True))
        batch_op.create_index(batch_op.f('ix_attempts_browser_mark'), ['browser_mark'], unique=False)

    bind = op.get_bind()
    for number, start in DONE:
        bind.execute(
            sa.text("UPDATE issues SET status = 'done' WHERE id = :n AND lower(description) LIKE :p"),
            {"n": number, "p": start + "%"},
        )


def downgrade() -> None:
    with op.batch_alter_table('attempts', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_attempts_browser_mark'))
        batch_op.drop_column('browser_mark')
