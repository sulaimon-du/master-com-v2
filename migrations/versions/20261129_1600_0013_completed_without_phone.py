"""a completed request may lose its client phone (account deletion)

Revision ID: 0013
Revises: 0012
Create Date: 2026-11-29 16:00:00.000000

Account deletion (week 11, Task 2; builder answer 3) clears `client_phone` on every request of
the deleted client. A `master_chosen` request is cancelled first, so it still always has a
phone; a `completed` one keeps its history without the phone.
"""

from collections.abc import Sequence

from alembic import op
from sqlalchemy import text

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NAME = "ck_requests_client_phone_when_chosen"
OLD = "status NOT IN ('master_chosen', 'completed') OR client_phone IS NOT NULL"
NEW = "status <> 'master_chosen' OR client_phone IS NOT NULL"


def _check(sql: str) -> None:
    op.drop_constraint(op.f(NAME), "requests", type_="check")
    op.create_check_constraint(op.f(NAME), "requests", sql)


def upgrade() -> None:
    _check(NEW)


def downgrade() -> None:
    bad = op.get_bind().execute(
        text("SELECT count(*) FROM requests WHERE status = 'completed' AND client_phone IS NULL")
    )
    if bad.scalar_one():
        # The phone of a deleted account is gone for good; it cannot be put back.
        raise RuntimeError(
            "cannot downgrade: completed requests of deleted accounts have no client_phone"
        )
    _check(OLD)
