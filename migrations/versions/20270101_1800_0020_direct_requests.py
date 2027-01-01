"""requests: a request to one chosen master (R-044)

`direct_only` keeps a request between the client and that master. It is a column of its own: when
the master's profile is deleted, `direct_master_id` becomes NULL and the request must not turn
into an ordinary one that everybody sees.

Revision ID: 0020
Revises: 0019
Create Date: 2027-01-01 18:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0020"
down_revision: str | None = "0019"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "requests",
        sa.Column("direct_only", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )
    op.add_column("requests", sa.Column("direct_master_id", sa.BigInteger(), nullable=True))
    op.create_index(op.f("ix_requests_direct_master_id"), "requests", ["direct_master_id"])
    op.create_foreign_key(
        op.f("fk_requests_direct_master_id_master_profiles"),
        "requests",
        "master_profiles",
        ["direct_master_id"],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    # The older site knows only requests for everybody: a private one is hidden, never published.
    # Only an open request is shown to masters who have nothing to do with it.
    op.execute(
        "UPDATE requests SET hidden_at = now() "
        "WHERE direct_only AND status = 'open' AND hidden_at IS NULL"
    )
    op.drop_constraint(
        op.f("fk_requests_direct_master_id_master_profiles"), "requests", type_="foreignkey"
    )
    op.drop_index(op.f("ix_requests_direct_master_id"), table_name="requests")
    op.drop_column("requests", "direct_master_id")
    op.drop_column("requests", "direct_only")
