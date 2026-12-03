"""Reviews and the master's rating (spec Part 2, PRODUCT_RULES C6, R-018 formula).

The author is the client of a `completed` request: one review per request, rating 1-5 and
text 10-2000, editable for 14 days. The master replies once (≤ 1000), editable for 24 hours.
Nobody deletes a review; only an admin hides it (moderation).

The rating counts one review per (author, master): the author's newest visible one (R-031,
`counted_reviews`); older ones stay on the profile but no longer weigh.

Every change recomputes the master's numbers in the same transaction (`recompute`), so the
profile, the search row and the rating sort agree at commit. Callers commit.

Lock order: request row, then review row, then master profile row (moderation locks the review,
then recompute locks the profile: the same order).
"""

import math
import re
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal

from sqlalchemy import Select, func, select, update
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.time import utcnow
from app.models import JobRequest, MasterProfile, MasterSearch, Review, User
from app.schemas.reviews import ReviewPage, ReviewView
from app.services import cache
from app.services.auth import is_active
from app.services.masters import master_for_user

ReviewCode = Literal["not_found", "state", "exists", "rating", "text", "too_late", "inactive"]

TEXT_RANGE = (10, 2000)
MAX_REPLY = 1000
EDIT_WINDOW = timedelta(days=14)
REPLY_EDIT_WINDOW = timedelta(hours=24)
PAGE_SIZE = 10
UNIQUE_REQUEST = "uq_reviews_request_id"  # one review per request
# R-018: every master starts as if they had PRIOR_WEIGHT reviews of PRIOR_MEAN stars, so one
# lucky 5 does not outrank forty 4.8s.
PRIOR_WEIGHT = 5
PRIOR_MEAN = Decimal("4.0")


class ReviewError(Exception):
    """A rule was broken; `code` says which, so the page can show the matching message."""

    def __init__(self, code: ReviewCode) -> None:
        super().__init__(code)
        self.code = code


# --- checks -----------------------------------------------------------------------------------


def _require_active(user: User) -> None:
    if not is_active(user):
        raise ReviewError("inactive")


def _rating(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 5:
        raise ReviewError("rating")
    return value


# NUL (Postgres text cannot hold it) and the other C0 controls except tab and newline.
# Shared with other free-text fields (the "Remove my data" message): one rule for user text.
CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
ZERO_WIDTH_RE = re.compile("[\u200b-\u200d\u2060\ufeff]")
# Bidi embeddings, overrides and isolates: they can flip how the text reads around them.
BIDI_RE = re.compile("[\u202a-\u202e\u2066-\u2069]")
_CONTROL, _ZERO_WIDTH = CONTROL_RE, ZERO_WIDTH_RE


def _text(value: str, low: int, high: int) -> str:
    """Line ends become LF before stripping and counting, so a browser's CRLF does not eat the
    limit; control characters and text that is only zero-width characters are refused."""
    text = (value or "").replace("\r\n", "\n").replace("\r", "\n")
    if _CONTROL.search(text):  # before strip(): it would quietly drop \x0b, \x0c, \x1c-\x1f
        raise ReviewError("text")
    text = text.strip()
    if not low <= len(text) <= high:
        raise ReviewError("text")
    if not _ZERO_WIDTH.sub("", text).strip():
        raise ReviewError("text")
    return text


def _review_text(value: str) -> str:
    return _text(value, *TEXT_RANGE)


def _reply_text(value: str) -> str:
    return _text(value, 1, MAX_REPLY)


def _locked_review(db: Session, review_id: int) -> Review | None:
    return db.scalar(
        select(Review)
        .where(Review.id == review_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def _own_review(db: Session, user: User, review_id: int) -> Review:
    review = _locked_review(db, review_id)
    if review is None or review.author_id != user.id:
        raise ReviewError("not_found")
    return review


def _reviewed_master_review(db: Session, user: User, review_id: int) -> Review:
    """The review, if it is about the master profile of `user`; else "not found"."""
    profile = master_for_user(db, user)
    review = _locked_review(db, review_id) if profile is not None else None
    if review is None or profile is None or review.master_id != profile.id:
        raise ReviewError("not_found")
    return review


def _editable(review: Review) -> bool:
    return review.hidden_at is None and utcnow() <= review.created_at + EDIT_WINDOW


# --- writes -----------------------------------------------------------------------------------


def create_review(db: Session, user: User, request_id: int, rating: int, text: str) -> Review:
    """The client reviews the chosen master of their completed request, once."""
    _require_active(user)
    # Two tabs submitting at once serialise on the request row; the second then sees the first.
    request = db.scalar(
        select(JobRequest)
        .where(JobRequest.id == request_id, JobRequest.client_id == user.id)
        .with_for_update(of=JobRequest)
        .execution_options(populate_existing=True)
    )
    if request is None:
        raise ReviewError("not_found")
    if request.status != "completed" or request.chosen_master_id is None:
        raise ReviewError("state")
    rating = _rating(rating)
    text = _review_text(text)
    if db.scalar(select(Review.id).where(Review.request_id == request.id)) is not None:
        raise ReviewError("exists")
    review = Review(
        request_id=request.id,
        master_id=request.chosen_master_id,
        author_id=user.id,
        rating=rating,
        text=text,
    )
    try:
        with db.begin_nested():  # the unique key is the last word if the lock was skipped
            db.add(review)
            db.flush()
    except IntegrityError as exc:
        diag = getattr(exc.orig, "diag", None)
        if diag is not None and diag.constraint_name == UNIQUE_REQUEST:
            raise ReviewError("exists") from None
        raise  # any other broken constraint is a bug, not a second review
    recompute(db, review.master_id)
    return review


def edit_review(db: Session, user: User, review_id: int, rating: int, text: str) -> Review:
    """The author changes rating and text within 14 days of writing; a hidden review is frozen."""
    _require_active(user)
    review = _own_review(db, user, review_id)
    if review.hidden_at is not None:
        raise ReviewError("state")
    if not _editable(review):
        raise ReviewError("too_late")
    review.rating = _rating(rating)
    review.text = _review_text(text)
    db.flush()
    recompute(db, review.master_id)
    return review


def reply(db: Session, master_user: User, review_id: int, text: str) -> Review:
    """The reviewed master answers publicly, once."""
    _require_active(master_user)
    review = _reviewed_master_review(db, master_user, review_id)
    if review.hidden_at is not None:
        raise ReviewError("state")
    if review.master_reply is not None:
        raise ReviewError("exists")
    review.master_reply = _reply_text(text)
    review.master_replied_at = utcnow()
    db.flush()
    cache.clear_after_commit(db)
    return review


def edit_reply(db: Session, master_user: User, review_id: int, text: str) -> Review:
    """Fix the reply within 24 hours of first posting it (typos, not rewriting history)."""
    _require_active(master_user)
    review = _reviewed_master_review(db, master_user, review_id)
    if review.hidden_at is not None or review.master_replied_at is None:
        raise ReviewError("state")
    if utcnow() > review.master_replied_at + REPLY_EDIT_WINDOW:
        raise ReviewError("too_late")
    review.master_reply = _reply_text(text)
    db.flush()
    cache.clear_after_commit(db)
    return review


# --- the rating -------------------------------------------------------------------------------


def _round(value: Decimal, places: str) -> Decimal:
    return value.quantize(Decimal(places), rounding=ROUND_HALF_UP)


def counted_reviews(master_id: int) -> Select[tuple[int, int]]:
    """The reviews that count for the rating (R-031): the newest visible review of each author.

    One client's many completed requests with the same master (a second account farming stars,
    or a competitor posting fake jobs to leave ones) weigh as one opinion: the latest. Older
    reviews stay on the profile; they just no longer count. Newest = latest `created_at`, then
    the highest id (one transaction gives equal timestamps)."""
    return (
        select(Review.id, Review.rating)
        .where(Review.master_id == master_id, Review.hidden_at.is_(None))
        .ext(distinct_on(Review.author_id))
        .order_by(Review.author_id, Review.created_at.desc(), Review.id.desc())
    )


def recompute(db: Session, master_id: int) -> None:
    """Count, average and Bayesian score of the master's counted reviews (`counted_reviews`),
    on the profile and in its search row. No counted review: count 0, average and score NULL.

    The profile row is locked first, so two reviews of one master landing at once cannot both
    compute from a state that misses the other.
    """
    profile = db.scalar(
        select(MasterProfile)
        .where(MasterProfile.id == master_id)
        .with_for_update(of=MasterProfile)
        .execution_options(populate_existing=True)
    )
    if profile is None:
        return
    counted = counted_reviews(master_id).subquery()
    count, total = db.execute(
        select(func.count(counted.c.id), func.coalesce(func.sum(counted.c.rating), 0))
    ).one()
    profile.reviews_count = count
    if count:
        profile.rating_avg = _round(Decimal(total) / count, "0.01")
        profile.rating_score = _round(
            (PRIOR_WEIGHT * PRIOR_MEAN + total) / (PRIOR_WEIGHT + count), "0.001"
        )
    else:
        profile.rating_avg = profile.rating_score = None
    db.flush()
    # Only the score is in the search row; an absent row is built later from the profile.
    db.execute(
        update(MasterSearch)
        .where(MasterSearch.master_id == master_id)
        .values(rating_score=profile.rating_score, updated_at=func.now())
        .execution_options(synchronize_session="fetch")
    )
    cache.clear_after_commit(db)


# --- views ------------------------------------------------------------------------------------


def _first_name(user: User) -> str | None:
    if user.deleted_at is not None or not user.name:
        return None
    return user.name.split()[0]


def _view(review: Review, author: User, *, can_edit: bool = False) -> ReviewView:
    return ReviewView(
        id=review.id,
        rating=review.rating,
        text=review.text,
        author_name=_first_name(author),
        created_at=review.created_at,
        master_reply=review.master_reply,
        master_replied_at=review.master_replied_at,
        is_hidden=review.hidden_at is not None,
        can_edit=can_edit,
    )


def reviews_for_profile(db: Session, master_id: int, page: int) -> ReviewPage:
    """One page of the master's visible reviews, newest first (a page out of range is clamped)."""
    visible = (Review.master_id == master_id, Review.hidden_at.is_(None))
    total = db.scalar(select(func.count(Review.id)).where(*visible)) or 0
    pages = math.ceil(total / PAGE_SIZE)
    page = max(min(page, pages), 1)
    rows = db.execute(
        select(Review, User)
        .join(User, User.id == Review.author_id)
        .where(*visible)
        .order_by(Review.created_at.desc(), Review.id.desc())
        .limit(PAGE_SIZE)
        .offset((page - 1) * PAGE_SIZE)
    ).all()
    profile = db.get(MasterProfile, master_id)
    return ReviewPage(
        items=[_view(review, author) for review, author in rows],
        total=total,
        page=page,
        pages=pages,
        rating_avg=profile.rating_avg if profile is not None else None,
        reviews_count=profile.reviews_count if profile is not None else 0,
    )


def review_for_request(db: Session, user: User, request_id: int) -> ReviewView | None:
    """The client's own review of their request (hidden ones included, flagged), or None."""
    row = db.execute(
        select(Review)
        .join(JobRequest, JobRequest.id == Review.request_id)
        .where(Review.request_id == request_id, JobRequest.client_id == user.id)
    ).scalar_one_or_none()
    if row is None:
        return None
    return _view(row, user, can_edit=is_active(user) and _editable(row))


def own_review_ids(db: Session, user: User, review_ids: list[int]) -> set[int]:
    """Which of these reviews `user` wrote (the page hides "Report" on them)."""
    if not review_ids:
        return set()
    return set(
        db.scalars(select(Review.id).where(Review.id.in_(review_ids), Review.author_id == user.id))
    )
