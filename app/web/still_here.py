""" "Continue" on the page of a banned address (R-033, app/core/guard.py): marks the browser, so
the ban of its address no longer stops it. A browser that is banned itself never gets here."""

from typing import Annotated

from fastapi import APIRouter, Form, Request
from fastapi.responses import RedirectResponse

from app.core.config import get_settings
from app.services import known_browser
from app.web.auth import safe_next
from app.web.cookies import KNOWN, set_cookie
from app.web.csrf import CSRFProtected
from app.web.deps import KNOWN_MAX_AGE, known

router = APIRouter(include_in_schema=False)


@router.post("/continue", name="still_here", dependencies=[CSRFProtected])
def still_here(request: Request, next: Annotated[str, Form()] = "/") -> RedirectResponse:
    response = RedirectResponse(safe_next(next, default="/"), status_code=303)
    response.headers["Cache-Control"] = "no-store"
    # The same mark stays, or probes made between two presses would never add up to a ban.
    if known(request) is None:
        value = known_browser.sign()
        set_cookie(response, KNOWN, value, get_settings(), max_age=KNOWN_MAX_AGE)
    return response
