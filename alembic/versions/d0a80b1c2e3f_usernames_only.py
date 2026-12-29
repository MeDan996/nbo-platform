"""public pages show only the username; issue 80 is done

Revision ID: d0a80b1c2e3f
Revises: b8c2d3e4f5a7
Create Date: 2026-12-29 20:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'd0a80b1c2e3f'
down_revision: Union[str, Sequence[str], None] = 'b8c2d3e4f5a7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

DONE = [(80, "public profiles show a student's results to anyone")]


def upgrade() -> None:
    bind = op.get_bind()
    for number, start in DONE:
        bind.execute(
            sa.text("UPDATE issues SET status = 'done' WHERE id = :n AND lower(description) LIKE :p"),
            {"n": number, "p": start + "%"},
        )


def downgrade() -> None:
    pass
