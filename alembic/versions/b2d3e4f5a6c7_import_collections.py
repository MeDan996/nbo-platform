"""imports: collections, Word and Canvas files, photos

Revision ID: b2d3e4f5a6c7
Revises: a1c2d3e4f5b6
Create Date: 2026-12-23 23:55:00

"""
from datetime import datetime, timezone
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'b2d3e4f5a6c7'
down_revision: Union[str, Sequence[str], None] = 'a1c2d3e4f5b6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

DESCRIPTION = (
    "Importing question banks also accepts Word documents, photos and scans, and Canvas exports. A collection of "
    "questions from different olympiads can be imported at once: each question keeps its own source and language, "
    "and questions that are already in the archive are pointed out. Answers listed at the end of the same file are "
    "matched with their questions."
)


def upgrade() -> None:
    op.create_table('import_pictures',
    sa.Column('job_id', sa.Integer(), nullable=False),
    sa.Column('file_id', sa.Integer(), nullable=True),
    sa.Column('number', sa.Integer(), nullable=False),
    sa.Column('data', sa.LargeBinary(), nullable=False),
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['file_id'], ['import_files.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['job_id'], ['import_jobs.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_import_pictures_file_id'), 'import_pictures', ['file_id'], unique=False)
    op.create_index(op.f('ix_import_pictures_job_id'), 'import_pictures', ['job_id'], unique=False)
    op.add_column('import_files', sa.Column('blocks', sa.JSON(), nullable=True))
    op.add_column('import_files', sa.Column('outline', sa.Text(), nullable=True))
    op.add_column('import_files', sa.Column('answers_from', sa.Integer(), nullable=True))
    op.add_column('import_jobs', sa.Column('is_collection', sa.Boolean(), server_default=sa.false(), nullable=False))
    op.add_column('import_jobs', sa.Column('sources', sa.JSON(), nullable=True))

    bind = op.get_bind()
    bind.execute(sa.text(
        "UPDATE issues SET status = 'done' WHERE id = 46 "
        "AND lower(description) LIKE 'in creative mode, i want to have an option to import question banks%'"
    ))
    bind.execute(sa.text(
        "UPDATE issues SET status = 'done' WHERE id = 48 "
        "AND lower(description) LIKE 'in creative mode, i would like to have a reviewing and canonicalization%'"
    ))
    reporter = bind.execute(
        sa.text("SELECT id FROM users WHERE role = 'admin' ORDER BY id LIMIT 1")
    ).scalar()
    now = datetime.now(timezone.utc)
    issues = sa.table(
        "issues",
        sa.column("description", sa.Text),
        sa.column("issue_type", sa.String),
        sa.column("status", sa.String),
        sa.column("reporter_id", sa.Integer),
        sa.column("created_at", sa.DateTime(timezone=True)),
        sa.column("updated_at", sa.DateTime(timezone=True)),
    )
    op.bulk_insert(issues, [{
        "description": DESCRIPTION, "issue_type": "feature", "status": "done",
        "reporter_id": reporter, "created_at": now, "updated_at": now,
    }])


def downgrade() -> None:
    with op.batch_alter_table('import_jobs') as batch_op:
        batch_op.drop_column('sources')
        batch_op.drop_column('is_collection')
    with op.batch_alter_table('import_files') as batch_op:
        batch_op.drop_column('answers_from')
        batch_op.drop_column('outline')
        batch_op.drop_column('blocks')
    op.drop_table('import_pictures')
