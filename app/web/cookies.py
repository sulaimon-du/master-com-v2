"""Cookie names and flags in one place.

Staging and production use the `__Host-` prefix with Secure (R-011). Development and tests run
on plain http://localhost, so they use the same names without the prefix or Secure flag.
"""

from typing import Literal

from fastapi import Response

from app.core.config import Settings

SESSION = "mc_session"
CSRF = "mc_csrf"
OAUTH = "mc_oauth"
LANG = "mc_lang"
# "light" or "dark"; without it the page follows the device (R-012, R-035).
THEME = "mc_theme"
# The admin panel (week 10): its own session cookie and the challenge between the two screens.
ADMIN = "admin"
ADMIN_CHALLENGE = "admin_challenge"
# This browser has opened the secret address of the admin sign-in (R-033).
ADMIN_ENTRY = "admin_entry"
# This browser signed in before or pressed "Continue": services/known_browser.py (R-033).
KNOWN = "mc_known"

# The page a sign-in through Telegram or Google returns to (R-034).
NEXT = "mc_next"

# The key of a guest's request draft: services/request_drafts.py (R-041).
DRAFT = "mc_draft"

THEMES = ("light", "dark")

CSRF_MAX_AGE = 60 * 60 * 24 * 90
OAUTH_MAX_AGE = 60 * 10
NEXT_MAX_AGE = 60 * 15


def cookie_name(base: str, settings: Settings) -> str:
    return f"__Host-{base}" if settings.secure_cookies else base


def set_cookie(
    response: Response,
    base: str,
    value: str,
    settings: Settings,
    *,
    max_age: int,
    samesite: Literal["lax", "strict"] = "lax",
) -> None:
    response.set_cookie(
        cookie_name(base, settings),
        value,
        max_age=max_age,
        path="/",
        secure=settings.secure_cookies,
        httponly=True,
        samesite=samesite,
    )


def delete_cookie(
    response: Response,
    base: str,
    settings: Settings,
    *,
    samesite: Literal["lax", "strict"] = "lax",
) -> None:
    response.delete_cookie(
        cookie_name(base, settings),
        path="/",
        secure=settings.secure_cookies,
        httponly=True,
        samesite=samesite,
    )
