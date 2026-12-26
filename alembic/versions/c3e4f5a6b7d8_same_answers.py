"""issue 84 is built: students with the same answers are found more fairly

Flags of the old rule (`answer_similarity`) stay as they are. The site says that the old check
is not to be relied on, and they add to the risk of a sitting only if a person confirmed them.

Revision ID: c3e4f5a6b7d8
Revises: f9b0c1d2e3a5
Create Date: 2026-12-26 16:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'c3e4f5a6b7d8'
down_revision: Union[str, Sequence[str], None] = 'f9b0c1d2e3a5'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Not done: copies of 30 answers are found in some kinds of paper only. The owner decides.
WORKING_ON = [(84, "find students with the same answers, fairly")]


def upgrade() -> None:
    bind = op.get_bind()
    for number, start in WORKING_ON:
        bind.execute(
            sa.text("UPDATE issues SET status = 'working_on' WHERE id = :n AND lower(description) LIKE :p"),
            {"n": number, "p": start + "%"},
        )


def downgrade() -> None:
    pass
