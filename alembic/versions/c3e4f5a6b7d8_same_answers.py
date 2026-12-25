"""issue 84 is done: students with the same answers are found fairly

Flags of the old rule (`answer_similarity`) stay as they are. The site says that the old check
is not to be relied on, and they add to the risk of a sitting only if a person confirmed them.

Revision ID: c3e4f5a6b7d8
Revises: e8a9b0c1d2f3
Create Date: 2026-12-26 16:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'c3e4f5a6b7d8'
down_revision: Union[str, Sequence[str], None] = 'e8a9b0c1d2f3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

DONE = [(84, "find students with the same answers, fairly")]


def upgrade() -> None:
    bind = op.get_bind()
    for number, start in DONE:
        bind.execute(
            sa.text("UPDATE issues SET status = 'done' WHERE id = :n AND lower(description) LIKE :p"),
            {"n": number, "p": start + "%"},
        )


def downgrade() -> None:
    pass
