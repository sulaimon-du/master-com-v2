"""Helpers shared by the request pages (`app.web.requests`) and the feed pages (`app.web.feed`)."""

from decimal import Decimal, InvalidOperation
from typing import Annotated
from urllib.parse import quote

from fastapi import Path, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app.models.user import User
from app.web.render import render
from app.web.templating import REQUEST_DONE_CODES

# 32-bit ids: a bigger number can never be a row, and the database would refuse it.
RequestId = Annotated[int, Path(ge=1, le=2_147_483_647)]

# Banners after a redirect; anything else in the query is ignored.
DONE = set(REQUEST_DONE_CODES)

MAX_AMOUNT_CHARS = 32  # the fields allow 16; a forged longer value is simply "not a sum"


def parse_amount(raw: str) -> Decimal | None:
    """ "1 000", "1 000" (NBSP) and "1,5" are what people type. None for an empty field;
    `ValueError` for anything that is not a number."""
    for space in (" ", "\u00a0", "\u202f"):
        raw = raw.replace(space, "")
    raw = raw.replace(",", ".").strip()
    if not raw:
        return None
    if len(raw) > MAX_AMOUNT_CHARS:
        raise ValueError("too long")
    try:
        amount = Decimal(raw)
    except InvalidOperation as exc:
        raise ValueError("not a number") from exc
    if not amount.is_finite():  # "NaN" and "Infinity" are numbers for Decimal
        raise ValueError("not a sum")
    return amount


def request_url(request_id: int, query: str = "") -> str:
    return f"/requests/{request_id}{query}"


def signin_redirect(path: str) -> RedirectResponse:
    # The path may carry a query (the prefill); encode it so it stays inside `next`.
    return RedirectResponse(f"/signin?next={quote(path, safe='/')}", status_code=303)


def see_other(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


def not_found_page(request: Request, user: User | None) -> HTMLResponse:
    """The site's 404, with ways on: the search, the home page and all masters (R-034)."""
    return render(request, "pages/not_found.html", user=user, status=404)
