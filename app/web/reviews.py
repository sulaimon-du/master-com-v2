"""Review forms: the client writes and edits a review on their completed request; the reviewed
master replies on the profile (spec Part 2, PRODUCT_RULES C6).

The rules live in `app.services.reviews`. A request id or review id that is not the signed-in
person's is "not found" (404); a refused rule is answered in words on the page again, never with
a bare error.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Form, Path, Request
from fastapi.responses import Response
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.db import DbSession
from app.models.user import User
from app.services import masters, reviews
from app.services.requests import RequestError
from app.services.reviews import ReviewCode, ReviewError
from app.web._common import RequestId, not_found_page, request_url, see_other, signin_redirect
from app.web.csrf import CSRFProtected
from app.web.deps import current_user
from app.web.profile import profile_response
from app.web.requests import detail_page

router = APIRouter(include_in_schema=False)

CurrentUser = Annotated[User | None, Depends(current_user)]
ReviewId = Annotated[int, Path(ge=1, le=2_147_483_647)]

# Spelled out so the translation-key checks can see them.
ERROR_KEYS: dict[ReviewCode, str] = {
    "not_found": "error.not_found",
    "state": "reviews.err.state",
    "exists": "reviews.err.exists",
    "rating": "reviews.err.rating",
    "text": "reviews.err.text",
    "too_late": "reviews.err.too_late",
    "inactive": "error.not_found",
}
STATUS: dict[ReviewCode, int] = {
    "not_found": 404,
    "state": 409,
    "exists": 409,
    "rating": 422,
    "text": 422,
    "too_late": 409,
    "inactive": 404,
}
REPLY_ERROR_KEYS: dict[ReviewCode, str] = {
    **ERROR_KEYS,
    "exists": "reviews.err.reply_exists",
    "text": "reviews.err.reply_text",
    "too_late": "reviews.err.reply_too_late",
}
SAVE_ERROR = "reviews.err.save"
MAX_PAGE_DIGITS = 6


def _text(raw: str) -> str:
    """Free text from a textarea: browsers send CRLF; store and count LF. NULs are dropped."""
    return raw.replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n")


def _rating(raw: str) -> int:
    """The chosen star; anything but one digit is 0, which the service refuses as a bad rating."""
    raw = raw.strip()
    return int(raw) if len(raw) == 1 and raw.isascii() and raw.isdigit() else 0


# --- the client's review ----------------------------------------------------------------------


def _again(
    request: Request,
    db: Session,
    user: User,
    request_id: int,
    status: int,
    error: str,
    values: tuple[str, str],
) -> Response:
    try:
        return detail_page(
            request, db, user, request_id, status=status, review_error=error, review_values=values
        )
    except RequestError:
        return not_found_page(request, user)


def _write(
    request: Request,
    db: Session,
    user: User | None,
    request_id: int,
    rating: str,
    text: str,
    *,
    edit: bool,
) -> Response:
    if user is None:
        return signin_redirect(request_url(request_id))
    text = _text(text)
    try:
        if edit:
            own = reviews.review_for_request(db, user, request_id)
            if own is None:
                raise ReviewError("not_found")
            reviews.edit_review(db, user, own.id, _rating(rating), text)
        else:
            reviews.create_review(db, user, request_id, _rating(rating), text)
        db.commit()
    except ReviewError as exc:
        db.rollback()
        if STATUS[exc.code] == 404:
            return not_found_page(request, user)
        return _again(
            request, db, user, request_id, STATUS[exc.code], ERROR_KEYS[exc.code], (rating, text)
        )
    except SQLAlchemyError:
        db.rollback()
        return _again(request, db, user, request_id, 422, SAVE_ERROR, (rating, text))
    return see_other(request_url(request_id, "?done=review_saved" if edit else "?done=reviewed"))


@router.post("/requests/{request_id}/review", name="review_create", dependencies=[CSRFProtected])
def review_create(
    request: Request,
    db: DbSession,
    user: CurrentUser,
    request_id: RequestId,
    rating: Annotated[str, Form()] = "",
    text: Annotated[str, Form()] = "",
) -> Response:
    return _write(request, db, user, request_id, rating, text, edit=False)


@router.post("/requests/{request_id}/review/edit", name="review_edit", dependencies=[CSRFProtected])
def review_edit(
    request: Request,
    db: DbSession,
    user: CurrentUser,
    request_id: RequestId,
    rating: Annotated[str, Form()] = "",
    text: Annotated[str, Form()] = "",
) -> Response:
    return _write(request, db, user, request_id, rating, text, edit=True)


# --- the master's reply -----------------------------------------------------------------------


def _reply(
    request: Request,
    db: Session,
    user: User | None,
    review_id: int,
    text: str,
    page: str,
    *,
    edit: bool,
) -> Response:
    if user is None:
        return signin_redirect("/account")
    profile = masters.master_for_user(db, user)
    if profile is None:
        return not_found_page(request, user)
    slug = profile.slug
    number = int(page) if page.isascii() and page.isdigit() and len(page) <= MAX_PAGE_DIGITS else 1
    text = _text(text)

    def again(status: int, error: str) -> Response:
        return profile_response(
            request, db, user, slug, page=number, status=status,
            reply_error=error, reply_for=review_id, reply_text=text,
        )  # fmt: skip

    try:
        (reviews.edit_reply if edit else reviews.reply)(db, user, review_id, text)
        db.commit()
    except ReviewError as exc:
        db.rollback()
        if STATUS[exc.code] == 404:
            return not_found_page(request, user)
        return again(STATUS[exc.code], REPLY_ERROR_KEYS[exc.code])
    except SQLAlchemyError:
        db.rollback()
        return again(422, SAVE_ERROR)
    return see_other(f"/m/{slug}?page={number}#review-{review_id}")


@router.post("/reviews/{review_id}/reply", name="review_reply", dependencies=[CSRFProtected])
def review_reply(
    request: Request,
    db: DbSession,
    user: CurrentUser,
    review_id: ReviewId,
    text: Annotated[str, Form()] = "",
    page: Annotated[str, Form()] = "1",
) -> Response:
    return _reply(request, db, user, review_id, text, page, edit=False)


@router.post(
    "/reviews/{review_id}/reply/edit", name="review_reply_edit", dependencies=[CSRFProtected]
)
def review_reply_edit(
    request: Request,
    db: DbSession,
    user: CurrentUser,
    review_id: ReviewId,
    text: Annotated[str, Form()] = "",
    page: Annotated[str, Form()] = "1",
) -> Response:
    return _reply(request, db, user, review_id, text, page, edit=True)
