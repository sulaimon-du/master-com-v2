"""support: one open thread each, guest locale, support_reply event, support_thread target

Revision ID: 0014
Revises: 0013
Create Date: 2026-11-30 12:00:00.000000

Week 11, Task 4 (spec Part 2, builder answer 9):
- partial unique indexes: at most one open support thread per user and per guest email, so a
  new question appends to it even when two arrive at once;
- `support_threads.guest_locale`: the language a guest's reply email is written in;
- the `support_reply` notification event and the `support_thread` audit target.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0014"
down_revision: str | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_EVENTS = (
    "'new_request', 'new_response', 'chosen', 'request_cancelled', "
    "'review_prompt', 'expiry_reminder', 'done_check', 'chat_message', 'claim_result', "
    "'admin_alert'"
)
NEW_EVENTS = (
    "'new_request', 'new_response', 'chosen', 'request_cancelled', "
    "'review_prompt', 'expiry_reminder', 'done_check', 'chat_message', 'claim_result', "
    "'support_reply', 'admin_alert'"
)
OLD_TARGETS = (
    "'user', 'master_profile', 'request', 'review', 'chat_message', "
    "'complaint', 'removal_request', 'import_batch', 'profile_claim'"
)
NEW_TARGETS = f"{OLD_TARGETS}, 'support_thread'"
OPEN = sa.text("status = 'open'")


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
    op.add_column("support_threads", sa.Column("guest_locale", sa.String(length=5), nullable=True))
    op.create_index(
        "uq_support_threads_open_user",
        "support_threads",
        ["user_id"],
        unique=True,
        postgresql_where=OPEN,
    )
    op.create_index(
        "uq_support_threads_open_guest",
        "support_threads",
        ["guest_email"],
        unique=True,
        postgresql_where=OPEN,
    )
    _event_check(NEW_EVENTS)
    _target_check(NEW_TARGETS)


def downgrade() -> None:
    # Nothing about support replies may outlive the event and the target type.
    op.execute("DELETE FROM notification_prefs WHERE event = 'support_reply'")
    op.execute("DELETE FROM jobs WHERE kind = 'support_reply'")
    op.execute("DELETE FROM jobs WHERE kind = 'notify' AND payload->>'event' = 'support_reply'")
    _event_check(OLD_EVENTS)
    op.execute("DELETE FROM admin_actions WHERE target_type = 'support_thread'")
    _target_check(OLD_TARGETS)
    op.drop_index("uq_support_threads_open_guest", table_name="support_threads")
    op.drop_index("uq_support_threads_open_user", table_name="support_threads")
    op.drop_column("support_threads", "guest_locale")
