"""mark issue 47 (drawing to guide the image model) done

Revision ID: f7b8c9d0e1a2
Revises: e6a7b8c9d0f1
Create Date: 2026-12-24 21:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'f7b8c9d0e1a2'
down_revision: Union[str, Sequence[str], None] = 'e6a7b8c9d0f1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

DONE = [(47, "in creative mode when editing images with llm to change content, to give more proper")]


def upgrade() -> None:
    bind = op.get_bind()
    for number, start in DONE:
        bind.execute(
            sa.text("UPDATE issues SET status = 'done' WHERE id = :n AND lower(description) LIKE :p"),
            {"n": number, "p": start + "%"},
        )


def downgrade() -> None:
    pass
