"""chat: threads and messages per request and master, complaints about messages

Revision ID: 0010
Revises: 0009
Create Date: 2026-11-29 13:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_EVENTS = (
    "'new_request', 'new_response', 'chosen', 'request_cancelled', "
    "'review_prompt', 'expiry_reminder', 'done_check', 'admin_alert'"
)
NEW_EVENTS = (
    "'new_request', 'new_response', 'chosen', 'request_cancelled', "
    "'review_prompt', 'expiry_reminder', 'done_check', 'chat_message', 'admin_alert'"
)
OLD_TARGETS = "master_profile_id, request_id, review_id"
NEW_TARGETS = f"{OLD_TARGETS}, chat_message_id"
CONTENT = (
    "(kind <> 'photo' AND text IS NOT NULL AND btrim(text) <> '' "
    "AND photo_keys IS NULL) "
    "OR (kind = 'photo' AND text IS NULL AND CASE WHEN jsonb_typeof(photo_keys) = 'array' "
    "THEN jsonb_array_length(photo_keys) BETWEEN 1 AND 4 ELSE false END)"
)


def _created_at() -> sa.Column:
    return sa.Column(
        "created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
    )


def upgrade() -> None:
    op.create_table(
        "chat_threads",
        sa.Column("request_id", sa.BigInteger(), nullable=False),
        sa.Column("master_id", sa.BigInteger(), nullable=False),
        sa.Column("last_message_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("client_read_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("master_read_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        _created_at(),
        sa.ForeignKeyConstraint(
            ["master_id"],
            ["master_profiles.id"],
            name=op.f("fk_chat_threads_master_id_master_profiles"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["request_id"],
            ["requests.id"],
            name=op.f("fk_chat_threads_request_id_requests"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_chat_threads")),
        sa.UniqueConstraint(
            "request_id", "master_id", name=op.f("uq_chat_threads_request_id_master_id")
        ),
    )
    op.create_index(op.f("ix_chat_threads_master_id"), "chat_threads", ["master_id"])

    op.create_table(
        "chat_messages",
        sa.Column("thread_id", sa.BigInteger(), nullable=False),
        sa.Column("sender_id", sa.BigInteger(), nullable=False),
        sa.Column("kind", sa.String(length=10), nullable=False),
        sa.Column("text", sa.Text(), nullable=True),
        sa.Column("photo_keys", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("hidden_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        _created_at(),
        sa.CheckConstraint(CONTENT, name=op.f("ck_chat_messages_content")),
        sa.CheckConstraint(
            "kind IN ('text', 'photo', 'address')", name=op.f("ck_chat_messages_kind")
        ),
        sa.CheckConstraint("char_length(text) <= 2000", name=op.f("ck_chat_messages_text_length")),
        sa.ForeignKeyConstraint(
            ["sender_id"], ["users.id"], name=op.f("fk_chat_messages_sender_id_users")
        ),
        sa.ForeignKeyConstraint(
            ["thread_id"],
            ["chat_threads.id"],
            name=op.f("fk_chat_messages_thread_id_chat_threads"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_chat_messages")),
    )
    op.create_index(op.f("ix_chat_messages_sender_id"), "chat_messages", ["sender_id"])
    op.create_index("ix_chat_messages_thread_id_id", "chat_messages", ["thread_id", "id"])

    op.add_column("complaints", sa.Column("chat_message_id", sa.BigInteger(), nullable=True))
    op.create_index(op.f("ix_complaints_chat_message_id"), "complaints", ["chat_message_id"])
    op.create_foreign_key(
        op.f("fk_complaints_chat_message_id_chat_messages"),
        "complaints",
        "chat_messages",
        ["chat_message_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.drop_constraint(op.f("ck_complaints_one_target"), "complaints", type_="check")
    op.create_check_constraint(
        op.f("ck_complaints_one_target"), "complaints", f"num_nonnulls({NEW_TARGETS}) = 1"
    )

    op.drop_constraint(op.f("ck_notification_prefs_event"), "notification_prefs", type_="check")
    op.create_check_constraint(
        op.f("ck_notification_prefs_event"), "notification_prefs", f"event IN ({NEW_EVENTS})"
    )


def downgrade() -> None:
    # Nothing about chat may outlive its tables: switches, queued jobs, complaints.
    op.execute("DELETE FROM notification_prefs WHERE event = 'chat_message'")
    op.drop_constraint(op.f("ck_notification_prefs_event"), "notification_prefs", type_="check")
    op.create_check_constraint(
        op.f("ck_notification_prefs_event"), "notification_prefs", f"event IN ({OLD_EVENTS})"
    )
    op.execute("DELETE FROM jobs WHERE kind = 'chat_message'")
    op.execute("DELETE FROM jobs WHERE kind = 'notify' AND payload->>'event' = 'chat_message'")

    op.execute("DELETE FROM complaints WHERE chat_message_id IS NOT NULL")
    op.drop_constraint(op.f("ck_complaints_one_target"), "complaints", type_="check")
    op.create_check_constraint(
        op.f("ck_complaints_one_target"), "complaints", f"num_nonnulls({OLD_TARGETS}) = 1"
    )
    op.drop_constraint(
        op.f("fk_complaints_chat_message_id_chat_messages"), "complaints", type_="foreignkey"
    )
    op.drop_index(op.f("ix_complaints_chat_message_id"), table_name="complaints")
    op.drop_column("complaints", "chat_message_id")

    op.drop_index("ix_chat_messages_thread_id_id", table_name="chat_messages")
    op.drop_index(op.f("ix_chat_messages_sender_id"), table_name="chat_messages")
    op.drop_table("chat_messages")
    op.drop_index(op.f("ix_chat_threads_master_id"), table_name="chat_threads")
    op.drop_table("chat_threads")
