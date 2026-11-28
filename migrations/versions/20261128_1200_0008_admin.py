"""admin: admin sessions, sign-in codes, audit log and removal-request resolution

Revision ID: 0008
Revises: 0007
Create Date: 2026-11-28 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_EVENTS = (
    "'new_request', 'new_response', 'chosen', 'request_cancelled', "
    "'review_prompt', 'expiry_reminder', 'done_check'"
)
NEW_EVENTS = f"{OLD_EVENTS}, 'admin_alert'"
TARGET_TYPES = (
    "'user', 'master_profile', 'request', 'review', 'chat_message', "
    "'complaint', 'removal_request', 'import_batch'"
)


def upgrade() -> None:
    # Every existing session is a site session.
    op.add_column(
        "auth_sessions",
        sa.Column("kind", sa.String(length=5), server_default="site", nullable=False),
    )
    op.create_check_constraint(
        op.f("ck_auth_sessions_kind"), "auth_sessions", "kind IN ('site', 'admin')"
    )

    op.add_column(
        "data_removal_requests", sa.Column("resolved_by_id", sa.BigInteger(), nullable=True)
    )
    op.add_column("data_removal_requests", sa.Column("resolution_note", sa.Text(), nullable=True))
    op.create_foreign_key(
        op.f("fk_data_removal_requests_resolved_by_id_users"),
        "data_removal_requests",
        "users",
        ["resolved_by_id"],
        ["id"],
    )

    op.drop_constraint(op.f("ck_notification_prefs_event"), "notification_prefs", type_="check")
    op.create_check_constraint(
        op.f("ck_notification_prefs_event"), "notification_prefs", f"event IN ({NEW_EVENTS})"
    )

    op.create_table(
        "admin_login_challenges",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("admin_id", sa.BigInteger(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("attempts", sa.SmallInteger(), server_default="0", nullable=False),
        sa.Column("code_hmac", sa.String(length=64), nullable=True),
        sa.Column("code_key_fp", sa.String(length=8), nullable=True),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "attempts BETWEEN 0 AND 5", name=op.f("ck_admin_login_challenges_attempts_range")
        ),
        sa.CheckConstraint(
            "code_hmac IS NULL OR code_hmac ~ '^[0-9a-f]{64}$'",
            name=op.f("ck_admin_login_challenges_code_hmac_hex"),
        ),
        sa.CheckConstraint(
            "code_key_fp IS NULL OR code_key_fp ~ '^[0-9a-f]{8}$'",
            name=op.f("ck_admin_login_challenges_code_key_fp_hex"),
        ),
        sa.ForeignKeyConstraint(
            ["admin_id"],
            ["users.id"],
            name=op.f("fk_admin_login_challenges_admin_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_admin_login_challenges")),
    )
    op.create_index(
        "ix_admin_login_challenges_admin_id_created_at",
        "admin_login_challenges",
        ["admin_id", "created_at"],
    )

    op.create_table(
        "admin_actions",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("admin_id", sa.BigInteger(), nullable=False),
        sa.Column("action", sa.String(length=40), nullable=False),
        sa.Column("target_type", sa.String(length=20), nullable=False),
        sa.Column("target_id", sa.BigInteger(), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("btrim(action) <> ''", name=op.f("ck_admin_actions_action_not_blank")),
        sa.CheckConstraint(
            f"target_type IN ({TARGET_TYPES})", name=op.f("ck_admin_actions_target_type")
        ),
        sa.ForeignKeyConstraint(
            ["admin_id"], ["users.id"], name=op.f("fk_admin_actions_admin_id_users")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_admin_actions")),
    )
    op.create_index("ix_admin_actions_created_at", "admin_actions", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_admin_actions_created_at", table_name="admin_actions")
    op.drop_table("admin_actions")
    op.drop_index(
        "ix_admin_login_challenges_admin_id_created_at", table_name="admin_login_challenges"
    )
    op.drop_table("admin_login_challenges")

    # Admin alerts have no switches on the prefs page, but drop any stray row before narrowing.
    op.execute("DELETE FROM notification_prefs WHERE event = 'admin_alert'")
    op.drop_constraint(op.f("ck_notification_prefs_event"), "notification_prefs", type_="check")
    op.create_check_constraint(
        op.f("ck_notification_prefs_event"), "notification_prefs", f"event IN ({OLD_EVENTS})"
    )

    op.drop_constraint(
        op.f("fk_data_removal_requests_resolved_by_id_users"),
        "data_removal_requests",
        type_="foreignkey",
    )
    op.drop_column("data_removal_requests", "resolution_note")
    op.drop_column("data_removal_requests", "resolved_by_id")

    # Admin sessions cannot survive without their kind.
    op.execute("DELETE FROM auth_sessions WHERE kind = 'admin'")
    op.drop_constraint(op.f("ck_auth_sessions_kind"), "auth_sessions", type_="check")
    op.drop_column("auth_sessions", "kind")
