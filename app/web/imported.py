"""The public side of imported (unclaimed) profiles (spec Part 4, R-015, R-016, R-029 #7).

- `POST /m/{slug}/call` — "Позвонить", signed-in only: counts the tap (one per user per profile
  per day) and reveals the source phone as a `tel:` link (an HTMX fragment, or the whole profile
  page without JS). The number is never in the page a GET renders.
- `GET/POST /m/{slug}/remove-my-data` — "Удалить мои данные", open to guests too (the person
  may have no account); limited per IP. The profile is hidden at once until an admin decides.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy.orm import Session

from app.core.db import DbSession
from app.models.user import User
from app.services import imports, masters
from app.services.imports import RemovalCode, RemovalError
from app.web._common import not_found_page, see_other, signin_redirect
from app.web.auth import notice_page
from app.web.csrf import CSRFProtected
from app.web.deps import client_ip, current_user
from app.web.profile import profile_response
from app.web.render import render

router = APIRouter(include_in_schema=False)

CurrentUser = Annotated[User | None, Depends(current_user)]

# Neither the form nor its "sent" page belongs in search (the slug names a person).
NOINDEX = "noindex, nofollow"
STATUS: dict[RemovalCode, int] = {
    "not_found": 404,
    "contact": 422,
    "message": 422,
    "rate_limited": 429,
}
ERROR_KEYS: dict[RemovalCode, str] = {
    "not_found": "error.not_found",
    "contact": "removal.err.contact",
    "message": "removal.err.message",
    "rate_limited": "removal.err.rate_limited",
}


def _is_htmx(request: Request) -> bool:
    return request.headers.get("hx-request") == "true"


@router.post("/m/{slug}/call", name="imported_call", dependencies=[CSRFProtected])
def call(slug: str, request: Request, db: DbSession, user: CurrentUser) -> Response:
    if user is None:
        return signin_redirect(f"/m/{slug}")
    master = masters.public_master(db, slug, user)
    if master is None or not masters.is_unclaimed_import(master) or not master.source_phone:
        return not_found_page(request, user)
    phone = imports.reveal_phone(db, user, master)
    db.commit()
    if phone is None:  # the day's reveals are used up (audit week 12 A10)
        if _is_htmx(request):  # HTMX swaps only a 2xx answer: the notice replaces the button
            return render(request, "partials/call_reveal.html", phone=None, limited=True)
        return profile_response(request, db, user, slug, status=429, call_limited=True)
    if _is_htmx(request):
        return render(request, "partials/call_reveal.html", phone=phone)
    return profile_response(request, db, user, slug, revealed_phone=phone)


def _form(
    request: Request,
    db: Session,
    user: User | None,
    slug: str,
    *,
    status: int = 200,
    error: str | None = None,
    contact: str = "",
    message: str = "",
) -> HTMLResponse:
    master = imports.removable_profile(db, slug)
    if master is None:
        return not_found_page(request, user)
    # The name only while the profile is public: a hidden one is not shown by its name here.
    public = masters.public_master(db, slug, user) is not None
    response = render(
        request,
        "pages/remove_my_data.html",
        user=user,
        status=status,
        slug=master.slug,
        name=master.display_name if public else None,
        error=error,
        contact=contact,
        message=message,
        contact_max=imports.REMOVAL_CONTACT_MAX,
        message_max=imports.REMOVAL_MESSAGE_MAX,
    )
    response.headers["X-Robots-Tag"] = NOINDEX
    return response


@router.get("/m/{slug}/remove-my-data", name="remove_my_data")
def remove_form(slug: str, request: Request, db: DbSession, user: CurrentUser) -> HTMLResponse:
    return _form(request, db, user, slug)


@router.post("/m/{slug}/remove-my-data", name="remove_my_data_submit", dependencies=[CSRFProtected])
def remove_submit(
    slug: str,
    request: Request,
    db: DbSession,
    user: CurrentUser,
    contact: Annotated[str, Form()] = "",
    message: Annotated[str, Form()] = "",
) -> Response:
    try:
        row = imports.request_removal(
            db, slug, ip=client_ip(request), contact=contact, message=message
        )
        hidden = imports.removal_profile_hidden(db, row)
        db.commit()
    except RemovalError as exc:
        db.rollback()
        if exc.code == "not_found":
            return not_found_page(request, user)
        return _form(
            request,
            db,
            user,
            slug,
            status=STATUS[exc.code],
            error=ERROR_KEYS[exc.code],
            contact=contact.replace("\x00", "")[: imports.REMOVAL_CONTACT_MAX],
            message=message.replace("\x00", "")[: imports.REMOVAL_MESSAGE_MAX],
        )
    # Past the daily cap of automatic hides the profile stays up until an admin decides.
    return see_other(f"/m/{slug}/remove-my-data/sent" + ("" if hidden else "?queued=1"))


@router.get("/m/{slug}/remove-my-data/sent", name="remove_my_data_sent")
def remove_sent(
    slug: str, request: Request, user: CurrentUser, queued: Annotated[str, Query()] = ""
) -> HTMLResponse:
    response = notice_page(
        request,
        user,
        title="removal.sent_title",
        text="removal.sent_text_queued" if queued == "1" else "removal.sent_text",
        link="/",
        link_text="report.to_site",
    )
    response.headers["X-Robots-Tag"] = NOINDEX
    return response
