"""The legal texts at /terms and /privacy.

Placeholders until week 11 Task 6 writes the Russian drafts: each page shows only its title and
the draft banner, so the acceptance page and sign-up can already link to them.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse

from app.models.user import User
from app.web.deps import current_user
from app.web.render import render

router = APIRouter(include_in_schema=False)


@router.get("/terms", name="terms_page")
def terms_page(
    request: Request, user: Annotated[User | None, Depends(current_user)]
) -> HTMLResponse:
    return render(request, "pages/legal.html", user=user, title_key="legal.terms.title")


@router.get("/privacy", name="privacy_page")
def privacy_page(
    request: Request, user: Annotated[User | None, Depends(current_user)]
) -> HTMLResponse:
    return render(request, "pages/legal.html", user=user, title_key="legal.privacy.title")
