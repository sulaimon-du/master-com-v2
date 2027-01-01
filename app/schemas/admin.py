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
    close_reason: str | None
    description: str
    created_at: datetime
    hidden: bool
    direct: bool  # only one chosen master sees it (R-044)
    direct_master_id: int | None  # whom it was sent to, also after it was shown to all
    direct_master_name: str | None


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


# --- CSV import and "Remove my data" (Task 10) ------------------------------------------------


class BatchRow(BaseModel):
    """One uploaded file in the list on /admin/imports."""

    id: int
    created_at: datetime
    filename: str
    status: str
    rows: int


class ImportRowView(BaseModel):
    line_no: int
    status: str
    error_code: str | None
    # As previewed (cleaned, or as typed for an error); None once the batch is decided and for
    # a blocked row, which never stores data.
    data: dict[str, str | None] | None
    master_id: int | None


class BatchView(BaseModel):
    id: int
    created_at: datetime
    filename: str
    status: str
    rows: list[ImportRowView]
    counts: dict[str, int]  # by status
    created: int  # profiles made at confirm


class RemovalRow(BaseModel):
    id: int
    created_at: datetime
    master_id: int | None
    master_name: str | None
    master_slug: str | None
    contact: str | None
    message: str | None


class RemovalPage(BaseModel):
    items: list[RemovalRow]
    page: int
    has_next: bool
    total: int


class ClaimRow(BaseModel):
    """A pending "Это я" claim: both phones side by side, the source and the account's age
    (builder answer 8), and the claimant's own profile if they already have one."""

    id: int
    created_at: datetime
    master_id: int
    master_name: str
    master_slug: str
    source_url: str | None
    source_phone: str | None
    call_count: int
    user_id: int
    user_name: str
    user_phone: str | None  # the Telegram-verified phone, None if not verified any more
    phones_match: bool
    account_created_at: datetime
    account_age_days: int
    own_profile_id: int | None
    own_profile_slug: str | None


class ClaimPage(BaseModel):
    items: list[ClaimRow]
    page: int
    has_next: bool
    total: int
