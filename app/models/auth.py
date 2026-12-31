from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.models.common import CreatedAt, IdPk, one_of

TOKEN_PURPOSES = ("confirm_email", "reset_password", "tg_link")
GOOGLE_CLAIM_STATUSES = ("pending", "approved", "rejected")
# A site session, or the separate admin-panel session (own cookie and lifetimes, week 10).
SESSION_KINDS = ("site", "admin")
# What a banned address may not use (R-033): the whole site, the password sign-in of the site,
# or the sign-in of the admin panel.
BAN_SCOPES = ("site", "signin", "admin")


class AuthSession(IdPk, Base):
    """A signed-in browser. The cookie carries a random ID; only its SHA-256 is stored (R-011)."""

    __tablename__ = "auth_sessions"

    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # Idle timeout (30 days) is measured from here; updated at most once an hour.
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # Absolute lifetime (90 days from sign-in).
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    kind: Mapped[str] = mapped_column(String(5), server_default="site")

    __table_args__ = (CheckConstraint(one_of("kind", SESSION_KINDS), name="kind"),)


class AuthToken(IdPk, Base):
    """One-time link: email confirmation, password reset or linking Telegram. Single use, hashed."""

    __tablename__ = "auth_tokens"

    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    purpose: Mapped[str] = mapped_column(String(16))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (CheckConstraint(one_of("purpose", TOKEN_PURPOSES), name="purpose"),)


class RateLimit(Base):
    """Fixed-window counter in Postgres (BRIEF §6.3). The key is a hash of scope and identity."""

    __tablename__ = "rate_limits"

    key_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    window_start: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    hits: Mapped[int] = mapped_column(Integer)


class IpBan(Base):
    """An address that may not use the site, or a password sign-in, for a while (R-033).

    The key is a hash of scope and address, like the rate limits. The row outlives the ban, so
    a repeated offender gets a longer one; it is deleted 30 days after its last change.
    """

    __tablename__ = "ip_bans"

    key_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    scope: Mapped[str] = mapped_column(String(6))
    strikes: Mapped[int] = mapped_column(Integer)
    banned_until: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    __table_args__ = (CheckConstraint(one_of("scope", BAN_SCOPES), name="scope"),)


class OAuthFlow(IdPk, Base):
    """State of one Google sign-in or link, between the redirect and the callback.

    Used once: the callback deletes the row. The browser holds the same `state` in a cookie.
    """

    __tablename__ = "oauth_flows"

    state_hash: Mapped[str] = mapped_column(String(64), unique=True)
    nonce: Mapped[str] = mapped_column(String(64))
    code_verifier: Mapped[str] = mapped_column(String(128))
    # Set for "link Google to my account"; null for sign-in.
    user_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="CASCADE")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class GoogleClaim(IdPk, CreatedAt, Base):
    """A Google user asking for an unconfirmed account with the same email (R-019).

    Nobody proved that account, so it may be a stranger's squat; still, the owner (admin)
    approves the handover. Approval only sets the status: the handover itself happens at the
    claimant's next Google sign-in, after checking again that the account is still unproven.
    """

    __tablename__ = "google_claims"

    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    # The account's email when the claim was made; the handover requires it to be unchanged.
    email: Mapped[str] = mapped_column(String(254))
    google_sub: Mapped[str] = mapped_column(String(255))
    google_name: Mapped[str | None] = mapped_column(String(80))
    status: Mapped[str] = mapped_column(String(10), server_default="pending")
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint(one_of("status", GOOGLE_CLAIM_STATUSES), name="status"),
        CheckConstraint("(status = 'pending') = (resolved_at IS NULL)", name="resolved_at"),
        # One open claim per account and Google user; asking again does not add rows.
        Index(
            "uq_google_claims_pending",
            "user_id",
            "google_sub",
            unique=True,
            postgresql_where=text("status = 'pending'"),
        ),
    )


class TelegramSignin(IdPk, CreatedAt, Base):
    """A Telegram user the bot has seen, waiting to finish signing in on the site.

    The bot stores who wrote to it; the site trades the one-time token (hashed here) for a
    session. Single use and short-lived.
    """

    __tablename__ = "telegram_signins"

    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    telegram_id: Mapped[int] = mapped_column(BigInteger, index=True)
    first_name: Mapped[str] = mapped_column(String(80))
    language_code: Mapped[str | None] = mapped_column(String(8))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TelegramLinkConfirm(IdPk, CreatedAt, Base):
    """A Telegram user tapped "Yes" in the bot for a link token; the site finishes the link.

    The bot never links (week 12, A7): it stores who tapped and sends a short code to that
    Telegram chat (only its hash is stored here, bound to the link token and the Telegram ID).
    The owner types the code on the site page where the link started; the site's CSRF POST
    links only for the signed-in owner of the link token. Short-lived, single use, and deleted
    with its link token.
    """

    __tablename__ = "telegram_link_confirms"

    # SHA-256 over link token ID, Telegram ID and the code. Not unique: a code is short, so two
    # link tokens may draw the same one; the lookup is always by `link_token_id`.
    code_hash: Mapped[str] = mapped_column(String(64))
    link_token_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("auth_tokens.id", ondelete="CASCADE"), index=True
    )
    # Indexed for the Telegram sign-in guard (no new account while a link is in progress).
    telegram_id: Mapped[int] = mapped_column(BigInteger, index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
