"""keep every picture made for a figure, so an author can switch back (issue 31 on dev)

Revision ID: c7d8e9f0a1b2
Revises: b6c7d8e9f0a1
Create Date: 2026-12-13 21:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'c7d8e9f0a1b2'
down_revision: Union[str, Sequence[str], None] = 'b6c7d8e9f0a1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# (issue number, start of its wording). Both must match, so another database's
# issue with the same number is never changed.
DONE = [
    (31, "I already generated an image, but if I choose again the original"),
]


def upgrade() -> None:
    op.create_table(
        'figure_versions',
        sa.Column('figure_id', sa.Integer(), nullable=False),
        sa.Column('locale', sa.String(length=5), nullable=False),
        sa.Column('path', sa.String(length=300), nullable=False),
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(['figure_id'], ['figures.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_figure_versions_figure_id', 'figure_versions', ['figure_id'])

    # Pictures already chosen for a language become its first saved version.
    op.execute(
        "INSERT INTO figure_versions (figure_id, locale, path, created_at, updated_at) "
        "SELECT figure_id, locale, path, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP "
        "FROM figure_translations WHERE path IS NOT NULL ORDER BY id"
    )

    bind = op.get_bind()
    for number, start in DONE:
        bind.execute(
            sa.text("UPDATE issues SET status = 'done' WHERE id = :n AND lower(description) LIKE :p"),
            {"n": number, "p": start.lower() + "%"},
        )


def downgrade() -> None:
    op.drop_index('ix_figure_versions_figure_id', table_name='figure_versions')
    op.drop_table('figure_versions')
