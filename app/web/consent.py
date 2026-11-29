"""Accepting the terms (`/terms/accept`) and the gate's redirect to it (spec builder answer 6).

A signed-in user without the current `TERMS_VERSION` reaches nothing else on the site (see
`app.web.deps.require_terms`). Accepting is not a sign-in: the session is not rotated, so the
re-auth window for account deletion is unchanged.
"""

from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse, Response

from app.core.db import DbSession
from app.models.user import User
from app.services import consent
from app.web.auth import safe_next
from app.web.csrf import CSRFProtected
from app.web.deps import TermsNotAccepted, current_user
from app.web.render import render

router = APIRouter(include_in_schema=False)

ACCEPT_PATH = "/terms/accept"


def _after(next_url: str | None) -> str:
    """Where to go once accepted: a same-site path, never back to the acceptance page."""
    target = safe_next(next_url, default="/")
    return "/" if target.startswith(ACCEPT_PATH) else target


def terms_required(request: Request, exc: TermsNotAccepted) -> Response:
    """The gate's answer: a page load comes back to where it was going after accepting; a form
    POST or an HTMX request starts over from the home page (its body is not replayed)."""
    url = ACCEPT_PATH
    if request.method in {"GET", "HEAD"} and "hx-request" not in request.headers:
        here = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        if _after(here) == here:
            url = f"{ACCEPT_PATH}?next={quote(here, safe='')}"
    if "hx-request" in request.headers:
        response: Response = Response(status_code=204, headers={"HX-Redirect": url})
    else:
        response = RedirectResponse(url, status_code=303)
    response.headers["Cache-Control"] = "no-store"
    return response


def _page(request: Request, user: User, next_url: str, *, error: bool = False) -> Response:
    return render(
        request,
        "pages/terms_accept.html",
        user=user,
        status=422 if error else 200,
        next_url=next_url,
        error="terms.accept.err" if error else None,
    )


@router.get(ACCEPT_PATH, name="terms_accept_page")
def terms_accept_page(
    request: Request,
    user: Annotated[User | None, Depends(current_user)],
    next: str | None = None,
) -> Response:
    if user is None:
        return RedirectResponse(f"/signin?next={ACCEPT_PATH}", status_code=303)
    if not consent.needs_acceptance(user):
        return RedirectResponse(_after(next), status_code=303)
    return _page(request, user, _after(next))


@router.post(ACCEPT_PATH, name="terms_accept_submit", dependencies=[CSRFProtected])
def terms_accept_submit(
    request: Request,
    db: DbSession,
    user: Annotated[User | None, Depends(current_user)],
    agree: Annotated[str, Form()] = "",
    next: Annotated[str, Form()] = "/",
) -> Response:
    if user is None:
        return RedirectResponse(f"/signin?next={ACCEPT_PATH}", status_code=303)
    target = _after(next)
    if agree != "1":
        return _page(request, user, target, error=True)
    consent.accept(db, user)
    response = RedirectResponse(target, status_code=303)
    response.headers["Cache-Control"] = "no-store"
    return response
