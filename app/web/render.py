from functools import partial

from fastapi import Request
from fastapi.responses import HTMLResponse
from sqlalchemy import exists, select
from sqlalchemy.orm import object_session

from app.core.config import Settings, get_settings
from app.core.i18n import translate
from app.core.security import new_token
from app.models.master import MasterProfile
from app.models.user import User
from app.schemas.account import AccountView
from app.services import chat
from app.web.cookies import CSRF, CSRF_MAX_AGE, THEME, THEMES, cookie_name, set_cookie
from app.web.deps import current_lang
from app.web.templating import templates


def _bot_url(settings: Settings, start: str) -> str | None:
    if not settings.telegram_enabled:
        return None
    return f"https://t.me/{settings.telegram_bot_username}?start={start}"


def _nav(user: User | None) -> dict[str, bool]:
    """What the menus depend on: a master has the feed and their responses; "Chats" has a mark
    while something is unread."""
    db = object_session(user) if user is not None else None
    if user is None or db is None:
        return {"nav_master": False, "nav_unread": False}
    is_master, unread = db.execute(
        select(
            exists().where(MasterProfile.user_id == user.id),
            chat.any_unread(user),
        )
    ).one()
    return {"nav_master": is_master, "nav_unread": unread}


def render(
    request: Request,
    template: str,
    *,
    user: User | None = None,
    status: int = 200,
    **context: object,
) -> HTMLResponse:
    """Render a page with translations and a CSRF token. Every page goes through here."""
    settings = get_settings()
    lang = current_lang(request)
    existing = request.cookies.get(cookie_name(CSRF, settings))
    token = existing or new_token()
    theme = request.cookies.get(cookie_name(THEME, settings))
    page = {
        "app_name": settings.app_name,
        "lang": lang,
        "t": partial(translate, lang),
        "csrf_token": token,
        # Templates get a view without sensitive fields, never the ORM object.
        "user": AccountView.from_user(user) if user else None,
        "theme": theme if theme in THEMES else None,
        **_nav(user),
        "google_enabled": settings.google_enabled,
        "telegram_enabled": settings.telegram_enabled,
        "telegram_signin_url": _bot_url(settings, "login"),
        "telegram_phone_url": _bot_url(settings, "phone"),
        **context,
    }
    response = templates.TemplateResponse(request, template, page, status_code=status)
    # Pages carry the CSRF token and, when signed in, the user's email: never cache them.
    response.headers["Cache-Control"] = "no-store"
    if existing is None:
        set_cookie(response, CSRF, token, settings, max_age=CSRF_MAX_AGE)
    return response
