"""Chat output models; templates never get ORM rows (spec Part 3).

Names follow C8: `None` with `..._deleted=True` means a deleted account, which the page shows
as "Удалённый пользователь". A hidden message carries no content at all, only `hidden=True`.
Photos are referred to by position; the page asks the access-checked photo route for each.
"""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel

# Why a thread cannot take new messages; None when it can.
ReadOnlyReason = Literal[
    "closed",  # the request was closed or cancelled
    "other_chosen",  # the client chose another master
    "withdrawn",  # the master withdrew the response
    "unavailable",  # the other side is blocked or deleted, the request or profile is hidden
]


class ThreadView(BaseModel):
    id: int
    request_id: int
    master_id: int
    is_client: bool  # the viewer is the request's client (else the thread's master)
    other_name: str | None
    other_deleted: bool
    writable: bool
    read_only_reason: ReadOnlyReason | None
    can_send_address: bool  # client only, in the chosen master's thread, if the request has one


class MessageView(BaseModel):
    id: int
    kind: str
    mine: bool
    sender_name: str | None
    sender_deleted: bool
    created_at: datetime
    hidden: bool
    text: str | None  # the text, or the address for an `address` message
    photo_count: int


class ChatListItem(BaseModel):
    """One conversation in the user's list of chats, with its last message."""

    request_id: int
    master_id: int
    other_name: str | None
    other_deleted: bool
    avatar_url: str | None  # the master's; a client has no picture
    specialties: list[str]
    last_message_at: datetime
    kind: str
    mine: bool
    hidden: bool
    text: str | None  # the start of a text message; None for photos and hidden messages
    unread: bool


class ThreadCard(BaseModel):
    """One thread on the client's request page."""

    thread_id: int
    master_id: int
    master_name: str | None
    master_deleted: bool
    last_message_at: datetime | None
    unread: bool
    writable: bool
