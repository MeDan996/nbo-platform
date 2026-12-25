"""count the people of an address and a device again

Since d7f8a9b0c1e2 every repeated sign-in was counted as another person on Postgres.

Revision ID: d4f5a6b7c8e9
Revises: e8a9b0c1d2f3
Create Date: 2026-12-26 18:00:00

"""
from datetime import datetime, timezone
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'd4f5a6b7c8e9'
down_revision: Union[str, Sequence[str], None] = 'e8a9b0c1d2f3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

FOUND = "Administration, Networks showed too many accounts for an address or a phone model: every repeated sign-in was counted as another person since 26 December. Nobody was refused or flagged because of it. The counting is repaired and the numbers are counted again."


def upgrade() -> None:
    bind = op.get_bind()
    bind.execute(sa.text(
        "UPDATE ip_records SET distinct_user_count = (SELECT count(*) FROM user_ip_links l"
        " WHERE l.ip_address = ip_records.ip_address)"
    ))
    bind.execute(sa.text(
        "UPDATE device_records SET distinct_user_count = (SELECT count(*) FROM user_device_links l"
        " WHERE l.fingerprint = device_records.fingerprint)"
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
        "description": FOUND, "issue_type": "bug", "status": "done",
        "reporter_id": reporter, "created_at": now, "updated_at": now,
    }])


def downgrade() -> None:
    pass
