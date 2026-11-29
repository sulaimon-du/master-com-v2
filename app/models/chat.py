"""Chat between a request's client and a master who responded (week 10, spec Part 3).

One thread per (request, master). Who may read and write is decided in `app.services.chat`;
the database only keeps every message well-formed.
"""

from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.models.common import CreatedAt, IdPk, not_blank, one_of

MESSAGE_KINDS = ("text", "photo", "address")
MAX_TEXT = 2000
MAX_PHOTOS = 4


class ChatThread(IdPk, CreatedAt, Base):
    __tablename__ = "chat_threads"

    # A thread belongs to its request and its master: removing either (demo data) removes it.
    request_id: Mapped[int] = mapped_column(ForeignKey("requests.id", ondelete="CASCADE"))
    master_id: Mapped[int] = mapped_column(
        ForeignKey("master_profiles.id", ondelete="CASCADE"), index=True
    )
    last_message_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # When each side last opened the thread: unread marks and the notification throttle.
    client_read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    master_read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (UniqueConstraint("request_id", "master_id"),)


class ChatMessage(IdPk, CreatedAt, Base):
    """A text, up to four photos, or the request's address sent by the client.

    `photo_keys` holds the full-size storage keys; each thumbnail key is derived from its key.
    Accounts are only soft-deleted, so `sender_id` always points at a row ("Deleted user", C8).
    """

    __tablename__ = "chat_messages"

    thread_id: Mapped[int] = mapped_column(ForeignKey("chat_threads.id", ondelete="CASCADE"))
    sender_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    kind: Mapped[str] = mapped_column(String(10))
    text: Mapped[str | None] = mapped_column(Text)
    # none_as_null: Python None is SQL NULL, not the JSON value null.
    photo_keys: Mapped[list[Any] | None] = mapped_column(JSONB(none_as_null=True))
    # Hidden by a moderator: both sides see "Сообщение скрыто модератором" instead.
    hidden_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint(one_of("kind", MESSAGE_KINDS), name="kind"),
        CheckConstraint(f"char_length(text) <= {MAX_TEXT}", name="text_length"),
        CheckConstraint(
            f"(kind <> 'photo' AND text IS NOT NULL AND {not_blank('text')}"
            " AND photo_keys IS NULL)"
            # CASE, not AND: Postgres may evaluate jsonb_array_length on a non-array first.
            " OR (kind = 'photo' AND text IS NULL AND CASE WHEN jsonb_typeof(photo_keys) ="
            f" 'array' THEN jsonb_array_length(photo_keys) BETWEEN 1 AND {MAX_PHOTOS}"
            " ELSE false END)",
            name="content",
        ),
        # Polling reads "messages of this thread after id N".
        Index("ix_chat_messages_thread_id_id", "thread_id", "id"),
    )
