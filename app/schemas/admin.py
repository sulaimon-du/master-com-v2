"""Admin panel output models. Templates never get ORM rows (CLAUDE.md, code rules)."""

from datetime import datetime

from pydantic import BaseModel


class ActionRow(BaseModel):
    created_at: datetime
    admin_name: str | None  # None: a system action
    action: str
    target_type: str
    target_id: int
    target_url: str | None
    note: str | None


class Dashboard(BaseModel):
    open_complaints: int
    pending_removals: int
    actions: list[ActionRow]


class ComplaintRow(BaseModel):
    id: int
    created_at: datetime
    reason: str
    text: str | None
    reporter_name: str
    target_type: str
    target_label: str
    target_url: str | None  # the target's admin page (every kind of target has one)
    target_hidden: bool
    # The target's owner may be blocked from here (an unclaimed profile has none).
    can_block: bool


class ComplaintPage(BaseModel):
    items: list[ComplaintRow]
    page: int
    has_next: bool
    total: int


class UserRow(BaseModel):
    id: int
    name: str | None
    email: str | None
    phone: str | None
    created_at: datetime
    blocked: bool
    deleted: bool
    is_admin: bool


class UserPage(BaseModel):
    items: list[UserRow]
    q: str
    page: int
    has_next: bool


class UserDetail(UserRow):
    profile_id: int | None
    requests_count: int
    reviews_count: int
    complaints_filed: int


class ProfileDetail(BaseModel):
    id: int
    slug: str
    display_name: str
    headline: str | None
    origin: str
    owner_id: int | None
    owner_name: str | None
    published: bool
    hidden: bool
    reviews_count: int


class RequestDetail(BaseModel):
    """No address and no client phone: moderation does not need them."""

    id: int
    client_id: int
    client_name: str | None
    status: str
    description: str
    created_at: datetime
    hidden: bool


class ReviewDetail(BaseModel):
    id: int
    request_id: int
    master_id: int
    master_name: str
    author_id: int
    author_name: str | None
    rating: int
    text: str
    master_reply: str | None
    created_at: datetime
    hidden: bool


class MessageDetail(BaseModel):
    """A chat message for the moderator: its words for a text, the number of photos (shown
    through the admin photo route), never the address itself; the two sides by first name."""

    id: int
    kind: str
    text: str | None  # a text message's words only
    photo_count: int
    request_id: int
    master_id: int
    client_id: int
    client_first_name: str | None  # None: a deleted account
    master_user_id: int | None
    master_first_name: str | None
    from_client: bool
    created_at: datetime
    hidden: bool


class CategoryCount(BaseModel):
    name: str
    is_active: bool
    specialties: int


class ReferenceCounts(BaseModel):
    categories: int
    specialties: int
    specialty_synonyms: int
    cities: int
    districts: int
    place_synonyms: int
    by_category: list[CategoryCount]
