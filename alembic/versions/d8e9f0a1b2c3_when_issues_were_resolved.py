"""record when each issue was resolved, and mark dev's issues 32 and 33 done

Revision ID: d8e9f0a1b2c3
Revises: c7d8e9f0a1b2
Create Date: 2026-12-13 23:00:00

"""
from datetime import datetime, timezone
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'd8e9f0a1b2c3'
down_revision: Union[str, Sequence[str], None] = 'c7d8e9f0a1b2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=timezone.utc)


# Fixes that migrations marked Done before dates were kept, with the time each
# reached the site (from the merge into master; issue 31 from dev's deployment).
# Matched by number and the start of the wording, like the marking itself.
SHIPPED = [
    (_utc(2026, 11, 15, 8, 59), [(23, "I want to be able to change the issue after submission")]),
    (_utc(2026, 11, 15, 23, 26), [
        (21, "In creative mode, figures are coming after statements"),
        (22, "In creative mode, when editing figures of a question"),
        (24, "in creative mode, the preview is without figures"),
    ]),
    (_utc(2026, 11, 17, 0, 40), [(25, "in creative mode, there are a lot of duplicates")]),
    (_utc(2026, 11, 18, 0, 30), [
        (28, "Question text and statement text have separate language options"),
        (31, "When you in creative mode with ibo archive, to apply filters"),
        (33, "I want to be able to paste screenshots when creating an issue"),
    ]),
    (_utc(2026, 12, 13, 5, 40), [
        (36, "text boxes are not always in the same format"),
        (37, "Allow text box and searching for a school"),
        (38, "let's use scrolling option instead of clicking arrows"),
        (39, "when I submit a question for review, I only submit it"),
    ]),
    (_utc(2026, 12, 13, 12, 4), [
        (42, "in creative mode, when writing a question I want to have a button"),
        (43, "make this subtle formatting instructions to the right"),
    ]),
    (_utc(2026, 12, 13, 14, 33), [
        (31, "I already generated an image, but if I choose again the original"),
    ]),
    (_utc(2026, 12, 13, 14, 41), [
        (44, "In creative mode, I want to add a feature to edit image with LLM"),
    ]),
]

# Fixed with this migration. They are dated when the site starts after it.
DONE = [
    (32, "if I submit some versions, I can't resubmit them"),
    (33, 'Add "what\'s new" section'),
]

_MATCH = "WHERE id = :n AND lower(description) LIKE :p"


def upgrade() -> None:
    op.add_column('issues', sa.Column('resolved_at', sa.DateTime(timezone=True), nullable=True))
    bind = op.get_bind()

    dated = sa.text(f"UPDATE issues SET resolved_at = :at {_MATCH} AND status = 'done'").bindparams(
        sa.bindparam("at", type_=sa.DateTime(timezone=True))
    )
    for when, issues in SHIPPED:
        for number, start in issues:
            bind.execute(dated, {"at": when, "n": number, "p": start.lower() + "%"})
    # The rest were added already Done, or set Done on the Issues page: their
    # last change is when that happened.
    bind.execute(sa.text(
        "UPDATE issues SET resolved_at = updated_at WHERE status = 'done' AND resolved_at IS NULL"
    ))

    for number, start in DONE:
        bind.execute(
            sa.text(f"UPDATE issues SET status = 'done' {_MATCH}"),
            {"n": number, "p": start.lower() + "%"},
        )


def downgrade() -> None:
    with op.batch_alter_table('issues') as batch_op:
        batch_op.drop_column('resolved_at')
