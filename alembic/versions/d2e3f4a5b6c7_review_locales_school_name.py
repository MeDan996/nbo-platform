"""review languages and typed school names; mark issues 36-39 done

Revision ID: d2e3f4a5b6c7
Revises: c1d2e3f4a5b6
Create Date: 2026-11-30 14:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'd2e3f4a5b6c7'
down_revision: Union[str, Sequence[str], None] = 'c1d2e3f4a5b6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# (issue number, start of its wording). Both must match, so another database's
# issue with the same number is never changed.
DONE = [
    (36, "text boxes are not always in the same format"),
    (37, "Allow text box and searching for a school"),
    (38, "let's use scrolling option instead of clicking arrows"),
    (39, "when I submit a question for review, I only submit it"),
]


def upgrade() -> None:
    op.add_column("questions", sa.Column("review_locales", sa.JSON(), nullable=True))
    op.add_column("users", sa.Column("school_name", sa.String(length=200), nullable=True))
    bind = op.get_bind()
    for number, start in DONE:
        bind.execute(
            sa.text("UPDATE issues SET status = 'done' WHERE id = :n AND lower(description) LIKE :p"),
            {"n": number, "p": start.lower() + "%"},
        )


def downgrade() -> None:
    op.drop_column("users", "school_name")
    op.drop_column("questions", "review_locales")
