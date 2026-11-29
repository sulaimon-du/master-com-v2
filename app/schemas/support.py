"""Support output models (spec Part 2); templates never get ORM rows.

The user's side never names the admin who answered: a reply is "UstoiMan support". The guest's
email appears only in the admin models.
"""

from datetime import datetime

from pydantic import BaseModel


class SupportMessageView(BaseModel):
    id: int
    from_support: bool  # an admin's reply (else the asker's own message)
    created_at: datetime
    text: str


class SupportThreadCard(BaseModel):
    """One of the signed-in user's threads in their list."""

    id: int
    is_open: bool
    created_at: datetime
    last_message_at: datetime
    preview: str  # the start of the first question
    answered: bool  # the last message is support's


class SupportThreadView(BaseModel):
    id: int
    is_open: bool
    created_at: datetime


class AdminSupportRow(BaseModel):
    id: int
    created_at: datetime
    last_message_at: datetime
    user_id: int | None
    user_name: str | None
    guest_email: str | None
    preview: str  # the start of the latest message
    waiting: bool  # the last message is the asker's: an answer is due


class AdminSupportPage(BaseModel):
    items: list[AdminSupportRow]
    total: int
    page: int
    has_next: bool


class AdminSupportThread(BaseModel):
    id: int
    is_open: bool
    created_at: datetime
    last_message_at: datetime
    closed_at: datetime | None
    user_id: int | None
    user_name: str | None
    guest_email: str | None
    messages: list[SupportMessageView]
