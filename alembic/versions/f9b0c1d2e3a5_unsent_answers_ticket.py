"""answers are kept on the device until the server has them; issue 69 is done

Revision ID: f9b0c1d2e3a5
Revises: e8a9b0c1d2f3
Create Date: 2026-12-26 18:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'f9b0c1d2e3a5'
down_revision: Union[str, Sequence[str], None] = 'e8a9b0c1d2f3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

DONE = [(69, "keep answers safe on a poor connection")]


def upgrade() -> None:
    bind = op.get_bind()
    for number, start in DONE:
        bind.execute(
            sa.text("UPDATE issues SET status = 'done' WHERE id = :n AND lower(description) LIKE :p"),
            {"n": number, "p": start + "%"},
        )


def downgrade() -> None:
    pass
