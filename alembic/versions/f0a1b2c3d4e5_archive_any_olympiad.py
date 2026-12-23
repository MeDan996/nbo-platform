"""the archive can hold papers of any olympiad; statements can lack an answer

Revision ID: f0a1b2c3d4e5
Revises: e9f0a1b2c3d4
Create Date: 2026-12-23 23:00:00

"""
from datetime import datetime, timezone
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'f0a1b2c3d4e5'
down_revision: Union[str, Sequence[str], None] = 'e9f0a1b2c3d4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

STARTING_LIST = [
    ("IBO", "International Biology Olympiad", None),
    ("USABO", "USA Biolympiad", "United States"),
    ("BBO", "British Biology Olympiad", "United Kingdom"),
    ("UofT NBC", "University of Toronto National Biology Competition", "Canada"),
]
DESCRIPTION = (
    "The question archive can now hold papers of any olympiad, not only the IBO: there is an Olympiad filter, "
    "labels name the real source, and reviewers can add olympiads. In drafts made from the archive, a statement "
    "with no official answer is marked as missing one instead of being set to False, and every part of a question "
    "with several multiple-choice parts is kept."
)


def upgrade() -> None:
    now = datetime.now(timezone.utc)
    olympiads = op.create_table('ibo_olympiads',
    sa.Column('code', sa.String(length=20), nullable=False),
    sa.Column('name', sa.String(length=200), nullable=False),
    sa.Column('country', sa.String(length=80), nullable=True),
    sa.Column('usage_notes', sa.Text(), nullable=True),
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('code', name='uq_ibo_olympiad_code')
    )
    op.bulk_insert(olympiads, [
        {"code": c, "name": n, "country": k, "created_at": now, "updated_at": now}
        for c, n, k in STARTING_LIST
    ])

    # Every paper so far is an IBO paper.
    op.add_column('ibo_exams', sa.Column('olympiad_id', sa.Integer(), nullable=True))
    op.execute("UPDATE ibo_exams SET olympiad_id = (SELECT id FROM ibo_olympiads WHERE code = 'IBO')")
    with op.batch_alter_table('ibo_exams') as batch_op:
        batch_op.alter_column('olympiad_id', existing_type=sa.Integer(), nullable=False)
        # Other olympiads name their rounds: "Semifinal", "Open Exam".
        batch_op.alter_column('paper_code', existing_type=sa.String(length=10),
                              type_=sa.String(length=40), existing_nullable=False)
        batch_op.create_foreign_key('fk_ibo_exams_olympiad_id', 'ibo_olympiads', ['olympiad_id'], ['id'])
        batch_op.drop_constraint('uq_ibo_exam', type_='unique')
        batch_op.create_unique_constraint('uq_ibo_exam', ['olympiad_id', 'year', 'paper_code'])
    op.create_index(op.f('ix_ibo_exams_olympiad_id'), 'ibo_exams', ['olympiad_id'], unique=False)

    op.add_column('statements', sa.Column('needs_answer', sa.Boolean(), server_default=sa.false(), nullable=False))

    bind = op.get_bind()
    bind.execute(sa.text(
        "UPDATE issues SET status = 'working_on' WHERE id = 48 AND status = 'submitted' "
        "AND lower(description) LIKE 'in creative mode, i would like to have a reviewing and canonicalization%'"
    ))
    reporter = bind.execute(
        sa.text("SELECT id FROM users WHERE role = 'admin' ORDER BY id LIMIT 1")
    ).scalar()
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
    # Fails, changing nothing on Postgres, if other olympiads' papers clash with IBO ones.
    with op.batch_alter_table('statements') as batch_op:
        batch_op.drop_column('needs_answer')
    op.drop_index(op.f('ix_ibo_exams_olympiad_id'), table_name='ibo_exams')
    with op.batch_alter_table('ibo_exams') as batch_op:
        batch_op.drop_constraint('uq_ibo_exam', type_='unique')
        batch_op.create_unique_constraint('uq_ibo_exam', ['year', 'paper_code'])
        batch_op.drop_constraint('fk_ibo_exams_olympiad_id', type_='foreignkey')
        batch_op.drop_column('olympiad_id')
    op.drop_table('ibo_olympiads')
