"""Imported profiles: claiming, "Remove my data" and the re-import blocklist (R-015, R-016)."""

from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.models.common import CreatedAt, IdPk, one_of, phone_ok

CLAIM_STATUSES = ("pending", "approved", "rejected")
REMOVAL_STATUSES = ("pending", "done", "rejected")
BLOCKLIST_KINDS = ("phone", "source_url")
IMPORT_BATCH_STATUSES = ("preview", "confirmed", "discarded")
IMPORT_ROW_STATUSES = ("ok", "error", "blocked", "duplicate")


class ProfileClaim(IdPk, CreatedAt, Base):
    """A "This is me" claim on an imported profile.

    A Telegram-verified phone that matches `source_phone` is approved at once; anything else
    stays pending for manual review in the admin panel (`app.services.claims`).
    """

    __tablename__ = "profile_claims"

    master_id: Mapped[int] = mapped_column(
        ForeignKey("master_profiles.id", ondelete="CASCADE"), index=True
    )
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    phone: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(10), server_default="pending")
    # NULL on a decided claim: the system approved it (the phones matched) or rejected it
    # (another claim on the same profile was approved).
    resolved_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resolution_note: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        CheckConstraint(one_of("status", CLAIM_STATUSES), name="status"),
        CheckConstraint(phone_ok("phone"), name="phone_format"),
        CheckConstraint("(status = 'pending') = (resolved_at IS NULL)", name="resolved_at"),
        # A user has at most one pending claim per profile.
        Index(
            "uq_profile_claims_pending",
            "master_id",
            "user_id",
            unique=True,
            postgresql_where=text("status = 'pending'"),
        ),
    )


class DataRemovalRequest(IdPk, CreatedAt, Base):
    """A "Remove my data" request for an unclaimed profile, which is deleted once it is done."""

    __tablename__ = "data_removal_requests"

    master_id: Mapped[int | None] = mapped_column(
        ForeignKey("master_profiles.id", ondelete="SET NULL"), index=True
    )
    # How to reach the person, if they left a contact.
    contact: Mapped[str | None] = mapped_column(String(254))
    message: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(10), server_default="pending")
    resolved_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resolution_note: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        CheckConstraint(one_of("status", REMOVAL_STATUSES), name="status"),
        CheckConstraint("(status = 'pending') = (resolved_at IS NULL)", name="resolved_at"),
    )


class ImportBlocklist(IdPk, CreatedAt, Base):
    """People who asked to be removed are never re-imported (R-015).

    Stores HMAC-SHA256(server secret, normalized phone or source URL). A plain SHA-256 of a
    9-digit phone number can be reversed by trying every number; a keyed hash cannot.
    """

    __tablename__ = "import_blocklist"

    kind: Mapped[str] = mapped_column(String(10))
    value_sha256: Mapped[str] = mapped_column(String(64))

    __table_args__ = (
        CheckConstraint(one_of("kind", BLOCKLIST_KINDS), name="kind"),
        CheckConstraint("value_sha256 ~ '^[0-9a-f]{64}$'", name="value_sha256_hex"),
        UniqueConstraint("kind", "value_sha256"),
    )


class ImportBatch(IdPk, CreatedAt, Base):
    """One uploaded CSV of masters (spec Part 4): previewed first, then confirmed or discarded."""

    __tablename__ = "import_batches"

    admin_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id"), index=True)
    status: Mapped[str] = mapped_column(String(10), server_default="preview")
    # The uploaded file's name, for the admin's eyes only; never used as a path.
    filename: Mapped[str] = mapped_column(String(255))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint(one_of("status", IMPORT_BATCH_STATUSES), name="status"),
        CheckConstraint("(status = 'preview') = (resolved_at IS NULL)", name="resolved_at"),
    )


class ImportRow(IdPk, Base):
    """One CSV line of a batch and what the preview (then the confirm) made of it.

    `data` holds the cleaned row only while the batch waits; confirm and discard clear it, so
    the batch keeps no copy of people's data. A blocked row never stores any (R-015).
    """

    __tablename__ = "import_rows"

    # Indexed by the unique (batch_id, line_no).
    batch_id: Mapped[int] = mapped_column(ForeignKey("import_batches.id", ondelete="CASCADE"))
    line_no: Mapped[int] = mapped_column(Integer)
    # none_as_null: Python None is SQL NULL (not JSON null), so the CHECK and the purge hold.
    data: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    status: Mapped[str] = mapped_column(String(10))
    error_code: Mapped[str | None] = mapped_column(String(20))
    # The profile this row created at confirm; NULL again once that profile is removed.
    master_id: Mapped[int | None] = mapped_column(
        ForeignKey("master_profiles.id", ondelete="SET NULL"), index=True
    )

    __table_args__ = (
        CheckConstraint(one_of("status", IMPORT_ROW_STATUSES), name="status"),
        CheckConstraint("line_no >= 2", name="line_no"),
        CheckConstraint("(status = 'ok') = (error_code IS NULL)", name="error_code"),
        CheckConstraint("status <> 'blocked' OR data IS NULL", name="blocked_has_no_data"),
        CheckConstraint("master_id IS NULL OR status = 'ok'", name="master_only_when_ok"),
        UniqueConstraint("batch_id", "line_no"),
    )
