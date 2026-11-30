"""The legal texts: `/terms` and `/privacy` (Russian), `/tg/terms` and `/tg/privacy` (Tajik).

The texts are Russian drafts written for week 11 (spec Part 3, builder answer 5), marked
«Черновик. Текст будет проверен юристом.». They are long-form static text, so each lives in its
own template under `pages/legal/`, not in the locale files. The Tajik pages show the same Russian
text with a note that the translation is coming.

As on the SEO pages (spec D4, R-025), the URL names the language: the page renders in it whatever
the cookie says, and the cookie follows the URL. Every route here is in `TERMS_OPEN_ROUTES`, so a
user who has not accepted the current terms can read what they are asked to accept.
"""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse

from app.core.config import get_settings
from app.models.user import User
from app.web.auth import LANG_MAX_AGE
from app.web.cookies import LANG, cookie_name, set_cookie
from app.web.deps import current_user, use_path_lang
from app.web.render import render

router = APIRouter(include_in_schema=False)

CurrentUser = Annotated[User | None, Depends(current_user)]

Doc = Literal["terms", "privacy"]


def _legal(request: Request, user: User | None, doc: Doc, lang: str) -> HTMLResponse:
    use_path_lang(request, lang)
    response = render(
        request,
        f"pages/legal/{doc}.html",
        user=user,
        doc=doc,
        title_key=f"legal.{doc}.title",
        lang_links={"ru": f"/{doc}", "tg": f"/tg/{doc}"},
    )
    # The visitor chose this language by following its URL: keep it on the next page (R-025).
    settings = get_settings()
    if request.cookies.get(cookie_name(LANG, settings)) != lang:
        set_cookie(response, LANG, lang, settings, max_age=LANG_MAX_AGE)
    return response


@router.get("/terms", name="terms_page")
def terms_page(request: Request, user: CurrentUser) -> HTMLResponse:
    return _legal(request, user, "terms", "ru")


@router.get("/privacy", name="privacy_page")
def privacy_page(request: Request, user: CurrentUser) -> HTMLResponse:
    return _legal(request, user, "privacy", "ru")


@router.get("/tg/terms", name="terms_page_tg")
def terms_page_tg(request: Request, user: CurrentUser) -> HTMLResponse:
    return _legal(request, user, "terms", "tg")


@router.get("/tg/privacy", name="privacy_page_tg")
def privacy_page_tg(request: Request, user: CurrentUser) -> HTMLResponse:
    return _legal(request, user, "privacy", "tg")
