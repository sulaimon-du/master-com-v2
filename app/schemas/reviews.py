"""Review output models; templates never get ORM rows (spec Part 2).

No email, phone or full name of the author ever lands here: the author is a first name only,
or `None` when the account was deleted (the page then shows "Deleted user", C8).
"""

from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel


class ReviewView(BaseModel):
    id: int
    rating: int
    text: str
    author_name: str | None  # first name only; None for a deleted account
    created_at: datetime
    master_reply: str | None
    master_replied_at: datetime | None
    is_hidden: bool = False
    # Rights of the person the view was built for (always False on the public profile).
    can_edit: bool = False


class ReviewPage(BaseModel):
    items: list[ReviewView]
    total: int
    page: int
    pages: int
    rating_avg: Decimal | None
    reviews_count: int
