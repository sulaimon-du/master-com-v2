"""Admin panel: the second sign-in factor and the audit log (week 10, R-029)."""

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    SmallInteger,
    String,
    Text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.models.common import CreatedAt, IdPk, not_blank, one_of

MAX_CODE_ATTEMPTS = 5
# What an admin action can be about; `target_id` is that row's id.
ADMIN_TARGET_TYPES = (
    "user",
    "master_profile",
    "request",
    "review",
    "chat_message",
    "complaint",
    "removal_request",
    "import_batch",
    "profile_claim",
    "support_thread",
)


class AdminLoginChallenge(IdPk, CreatedAt, Base):
    """One admin sign-in waiting for the code from the Telegram bot.

    The worker makes the code and stores only its HMAC here; the code itself never passes
    through the site or a job payload. Valid until `expires_at`, at most five tries, used once.
    """

    __tablename__ = "admin_login_challenges"

    admin_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id", ondelete="CASCADE"))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(SmallInteger, server_default="0")
    # Null until the worker has sent the code.
    code_hmac: Mapped[str | None] = mapped_column(String(64))
    # Not secret: the first 8 hex of HMAC(key, "fp") of the key that made `code_hmac`, so a site
    # whose ADMIN_CODE_SECRET differs from the worker's logs "key mismatch" instead of "wrong".
    code_key_fp: Mapped[str | None] = mapped_column(String(8))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint(f"attempts BETWEEN 0 AND {MAX_CODE_ATTEMPTS}", name="attempts_range"),
        CheckConstraint("code_hmac IS NULL OR code_hmac ~ '^[0-9a-f]{64}$'", name="code_hmac_hex"),
        CheckConstraint(
            "code_key_fp IS NULL OR code_key_fp ~ '^[0-9a-f]{8}$'", name="code_key_fp_hex"
        ),
        Index("ix_admin_login_challenges_admin_id_created_at", "admin_id", "created_at"),
    )


class AdminAction(IdPk, CreatedAt, Base):
    """The audit log: one row per admin write, inserted in the same transaction."""

    __tablename__ = "admin_actions"

    # No cascade: the log outlives nothing it records (accounts are only soft-deleted).
    # NULL: a system action, e.g. the automatic hide after a wrong-number complaint.
    admin_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("users.id"))
    action: Mapped[str] = mapped_column(String(40))
    target_type: Mapped[str] = mapped_column(String(20))
    target_id: Mapped[int] = mapped_column(BigInteger)
    note: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        CheckConstraint(not_blank("action"), name="action_not_blank"),
        CheckConstraint(one_of("target_type", ADMIN_TARGET_TYPES), name="target_type"),
        Index("ix_admin_actions_created_at", "created_at"),
    )
