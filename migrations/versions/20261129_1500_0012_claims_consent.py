"""claims and consent: claim decisions, the claim_result event, terms acceptance columns

Revision ID: 0012
Revises: 0011
Create Date: 2026-11-29 15:00:00.000000

- `profile_claims.resolution_note`: the admin's note on an approve or reject (week 11, Task 1).
- `users.terms_accepted_at`, `users.terms_version`: the accepted terms (used by Task 3).
- The `claim_result` notification event and the `profile_claim` audit target.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_EVENTS = (
    "'new_request', 'new_response', 'chosen', 'request_cancelled', "
    "'review_prompt', 'expiry_reminder', 'done_check', 'chat_message', 'admin_alert'"
)
NEW_EVENTS = (
    "'new_request', 'new_response', 'chosen', 'request_cancelled', "
    "'review_prompt', 'expiry_reminder', 'done_check', 'chat_message', 'claim_result', "
    "'admin_alert'"
)
OLD_TARGETS = (
    "'user', 'master_profile', 'request', 'review', 'chat_message', "
    "'complaint', 'removal_request', 'import_batch'"
)
NEW_TARGETS = f"{OLD_TARGETS}, 'profile_claim'"


def _event_check(events: str) -> None:
    op.drop_constraint(op.f("ck_notification_prefs_event"), "notification_prefs", type_="check")
    op.create_check_constraint(
        op.f("ck_notification_prefs_event"), "notification_prefs", f"event IN ({events})"
    )


def _target_check(targets: str) -> None:
    op.drop_constraint(op.f("ck_admin_actions_target_type"), "admin_actions", type_="check")
    op.create_check_constraint(
        op.f("ck_admin_actions_target_type"), "admin_actions", f"target_type IN ({targets})"
    )


def upgrade() -> None:
    op.add_column("profile_claims", sa.Column("resolution_note", sa.Text(), nullable=True))
    op.add_column(
        "users", sa.Column("terms_accepted_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column("users", sa.Column("terms_version", sa.String(length=20), nullable=True))
    _event_check(NEW_EVENTS)
    _target_check(NEW_TARGETS)


def downgrade() -> None:
    # Nothing about claim decisions may outlive the event and the target type.
    op.execute("DELETE FROM notification_prefs WHERE event = 'claim_result'")
    op.execute("DELETE FROM jobs WHERE kind = 'claim_result'")
    op.execute("DELETE FROM jobs WHERE kind = 'notify' AND payload->>'event' = 'claim_result'")
    _event_check(OLD_EVENTS)
    op.execute("DELETE FROM admin_actions WHERE target_type = 'profile_claim'")
    _target_check(OLD_TARGETS)
    op.drop_column("users", "terms_version")
    op.drop_column("users", "terms_accepted_at")
    op.drop_column("profile_claims", "resolution_note")
