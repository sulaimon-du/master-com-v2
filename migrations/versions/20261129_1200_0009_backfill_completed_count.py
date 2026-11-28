"""backfill completed_requests_count from completed requests

Weeks 8-9 completed requests without counting them for the master; from week 10
`complete_request` counts each one. This sets the count of every profile once.

Revision ID: 0009
Revises: 0008
Create Date: 2026-11-29 12:00:00.000000
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        UPDATE master_profiles AS m
        SET completed_requests_count = (
            SELECT count(*) FROM requests AS r
            WHERE r.chosen_master_id = m.id AND r.status = 'completed'
        )
        """
    )


def downgrade() -> None:
    # Data only, no schema change: the 0008 schema holds the backfilled numbers as well, and the
    # old (zero) values cannot and need not be restored.
    pass
