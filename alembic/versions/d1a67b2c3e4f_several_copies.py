"""work on issue 67: several copies of the site

Done only after the test on the host, so the issue is not marked as done here.

Revision ID: d1a67b2c3e4f
Revises: b8c2d3e4f5a7
Create Date: 2026-12-29 18:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'd1a67b2c3e4f'
down_revision: Union[str, Sequence[str], None] = 'b8c2d3e4f5a7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

WORKING_ON = [(67, "run several copies of the site at the same time")]


def upgrade() -> None:
    bind = op.get_bind()
    for number, start in WORKING_ON:
        bind.execute(
            sa.text("UPDATE issues SET status = 'working_on' WHERE id = :n AND lower(description) LIKE :p"),
            {"n": number, "p": start + "%"},
        )


def downgrade() -> None:
    pass
