"""Public master profile page (`/m/<slug>`).

Published profiles are public; a draft is visible only to its owner. Contacts are rendered only
for signed-in users (the service leaves them out of the view for guests).
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.db import DbSession
from app.core.time import utcnow
from app.models.user import User
from app.services import masters, portfolio, requests, reviews, seo
from app.services.portfolio import PortfolioError
from app.services.reviews import MAX_REPLY, REPLY_EDIT_WINDOW, TEXT_RANGE
from app.web.auth import notice_page
from app.web.deps import current_lang, current_user
from app.web.render import render

router = APIRouter(include_in_schema=False)

CurrentUser = Annotated[User | None, Depends(current_user)]

NOTICES = {"published", "incomplete"}
# The wizard step that fixes each missing item; hidden/inactive need a moderator or support.
FIX_LINKS = {
    "phone": "/master/onboarding/phone",
    "specialty": "/master/onboarding/specialties",
    "area": "/master/onboarding/area",
}


class MissingItem(BaseModel):
    text_key: str
    href: str | None


def _missing_items(codes: list[str]) -> list[MissingItem]:
    return [MissingItem(text_key=f"master.missing_{c}", href=FIX_LINKS.get(c)) for c in codes]


MAX_PAGE_DIGITS = 6


def _page_number(raw: str) -> int:
    """`?page=` as typed; junk is page 1 (the service clamps a number out of range)."""
    return int(raw) if raw.isascii() and raw.isdigit() and len(raw) <= MAX_PAGE_DIGITS else 1


def profile_response(
    request: Request,
    db: Session,
    user: User | None,
    slug: str,
    *,
    page: int = 1,
    status: int = 200,
    reply_error: str | None = None,
    reply_for: int | None = None,
    reply_text: str = "",
    revealed_phone: str | None = None,
    call_limited: bool = False,
) -> HTMLResponse:
    """The profile page; also what a refused reply shows again (`reply_*`: which review, why)
    and, after "Позвонить" without JS, the imported profile's number (`revealed_phone`) or the
    notice that the day's reveals are used up (`call_limited`)."""
    master = masters.public_master(db, slug, user)
    if master is None:
        return notice_page(
            request, user, status=404, title="error.not_found", text="error.not_found"
        )
    view = masters.profile_view(db, master, lang=current_lang(request), viewer=user)
    is_owner = user is not None and master.user_id == user.id
    missing = _missing_items(list(masters.missing_for_publish(db, master))) if is_owner else []
    notice = request.query_params.get("notice")
    # Only after the visibility check above: `reviews_for_profile` does not make one.
    review_page = reviews.reviews_for_profile(db, master.id, page)
    ids = [r.id for r in review_page.items]
    own = reviews.own_review_ids(db, user, ids) if user is not None else set()
    now = utcnow()
    reply_editable = {
        r.id
        for r in review_page.items
        if r.master_replied_at is not None and now <= r.master_replied_at + REPLY_EDIT_WINDOW
    }
    return render(
        request,
        "pages/master/profile.html",
        user=user,
        status=status,
        profile=view,
        meta=seo.profile_meta(view, lang=current_lang(request)),
        is_owner=is_owner,
        unclaimed=masters.is_unclaimed_import(master),
        takes_requests=requests.direct_target(db, master.slug, user) is not None,
        request_href=f"/requests/new?m={view.slug}",
        revealed_phone=revealed_phone,
        call_limited=call_limited,
        profile_id=master.id,
        missing=missing if view.is_draft or notice == "incomplete" else [],
        notice=notice if is_owner and notice in NOTICES else None,
        signin_next=f"/signin?next=/m/{view.slug}",
        review_page=review_page,
        own_reviews=own,
        reply_editable=reply_editable,
        reply_error=reply_error,
        reply_for=reply_for,
        reply_text=reply_text,
        reply_max=MAX_REPLY,
        review_text_range=TEXT_RANGE,
    )


@router.get("/m/{slug}", name="master_profile")
def master_profile(
    slug: str,
    request: Request,
    db: DbSession,
    user: CurrentUser,
    page: Annotated[str, Query()] = "1",
) -> HTMLResponse:
    return profile_response(request, db, user, slug, page=_page_number(page))


@router.get("/m/{slug}/c/{collection_id}", name="public_collection")
def public_collection(
    slug: str, collection_id: int, request: Request, db: DbSession, user: CurrentUser
) -> HTMLResponse:
    master = masters.public_master(db, slug, user)
    is_owner = master is not None and user is not None and master.user_id == user.id
    try:
        if master is None:
            raise PortfolioError("not_found")
        collection, photos = portfolio.collection_page(db, master, collection_id, owner=is_owner)
    except PortfolioError:
        return notice_page(
            request, user, status=404, title="error.not_found", text="error.not_found"
        )
    view = masters.profile_view(db, master, lang=current_lang(request), viewer=user)
    return render(
        request,
        "pages/master/collection.html",
        user=user,
        profile=view,
        meta=seo.collection_meta(view, collection, photos, lang=current_lang(request)),
        collection=collection,
        photos=photos,
        is_owner=is_owner,
        takes_requests=requests.direct_target(db, master.slug, user) is not None,
        request_href=f"/requests/new?m={view.slug}&w={collection.id}",
    )
