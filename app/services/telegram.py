"""Telegram sign-in, linking and phone verification (spec 2026-11-22).

Sync; never imports aiogram.
"""

import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.i18n import LANGS, normalize_lang
from app.core.security import hash_token, new_token
from app.core.time import utcnow
from app.models.auth import AuthToken, TelegramLinkConfirm, TelegramSignin
from app.models.common import PHONE_RE
from app.models.user import User
from app.services import auth, rate_limit

SIGNIN_TTL = timedelta(minutes=10)
LINK_TTL = timedelta(minutes=30)
# The code the bot sends after "Yes" (A7): 8 digits, 10 minutes, never beyond its link token.
# A wrong guess has odds of 1 in 10^8, and `LINK_CODE_MAX_WRONG` wrong codes burn the link token,
# so one "Yes" gives an attacker at most 5 in 10^8.
LINK_CONFIRM_TTL = timedelta(minutes=10)
LINK_CODE_DIGITS = 8
LINK_CODE_MAX_WRONG = 5
LINK_CODE_IP_LIMIT = 30  # code attempts per IP key per 15 minutes


def normalize_phone(raw: str) -> str | None:
    """Return `+<digits>` in E.164 shape, or None for anything else.

    Spaces, dashes, dots and parentheses are ignored; any other character
    (letters, a second `+`) makes the input invalid.
    """
    cleaned = raw.strip()
    if re.search(r"[^\d\s\-.()+]", cleaned) or cleaned.count("+") > (
        1 if cleaned.startswith("+") else 0
    ):
        return None
    phone = "+" + re.sub(r"\D", "", cleaned)
    return phone if re.fullmatch(PHONE_RE, phone) else None


def mask_account(user: User) -> str:
    """Mask name and email to an initial plus `**`; `—` when the account has neither."""
    parts: list[str] = []
    name = (user.name or "").strip()
    if name:
        parts.append(f"{name[0]}**")
    if user.email and "@" in user.email:
        local, _, domain = user.email.partition("@")
        if local:
            parts.append(f"{local[0]}**@{domain}")
    return " · ".join(parts) or "—"


def bot_lang(user: User | None, language_code: str | None) -> str:
    """Account locale if there is one, else Telegram's `language_code`, else ru."""
    if user is not None and user.locale in LANGS:
        return user.locale
    return normalize_lang(language_code)


# --- Sign-in with a one-time link from the bot --------------------------------------------


@dataclass(frozen=True)
class SigninPreview:
    first_name: str


def issue_signin(
    db: Session, *, telegram_id: int, first_name: str, language_code: str | None
) -> str | None:
    """Store a one-time sign-in and return the raw token for the bot to put in the link.

    None when this Telegram user asked too often, or the account behind the ID is blocked or
    deleted (nothing is stored then).
    """
    if not rate_limit.allow(
        db, "tg_signin_issue", str(telegram_id), limit=5, window=auth.LOGIN_WINDOW
    ):
        return None
    owner = db.scalar(select(User).where(User.telegram_id == telegram_id))
    if owner is not None and not auth.is_active(owner):
        return None
    raw = new_token()
    now = utcnow()
    db.add(
        TelegramSignin(
            token_hash=hash_token(raw),
            telegram_id=telegram_id,
            first_name=first_name.strip()[:80],
            language_code=(language_code or "")[:8] or None,
            created_at=now,
            expires_at=now + SIGNIN_TTL,
        )
    )
    db.flush()
    return raw


def signin_preview(db: Session, raw: str) -> SigninPreview | None:
    """Who the link is for, without using it. None when unknown, used or expired."""
    first_name = db.scalar(
        select(TelegramSignin.first_name).where(
            TelegramSignin.token_hash == hash_token(raw),
            TelegramSignin.used_at.is_(None),
            TelegramSignin.expires_at > utcnow(),
        )
    )
    return None if first_name is None else SigninPreview(first_name=first_name)


def sign_in_with_telegram(
    db: Session, *, ip: str, raw: str, lang: str
) -> tuple[auth.Outcome, User | None]:
    """Trade the one-time token for the account, creating it on first use.

    The caller opens the session. A blocked or deleted account looks like a bad link.
    `LINK_PENDING`: no account has this Telegram yet, but a link of it to an account is in
    progress, so no new account is created.
    """
    if not rate_limit.allow(db, "login_ip", ip, limit=30, window=auth.LOGIN_WINDOW):
        return auth.Outcome.RATE_LIMITED, None
    token_hash = hash_token(raw)
    # Lock the user before the token row, as `auth._consume_token` does, so the two cannot
    # deadlock. The first read is unlocked: it only finds out whose link this is.
    telegram_id = db.scalar(
        select(TelegramSignin.telegram_id).where(TelegramSignin.token_hash == token_hash)
    )
    if telegram_id is None:
        return auth.Outcome.BAD_LINK, None
    user = _lock_user(db, telegram_id)
    if user is None and link_in_progress(db, telegram_id):
        # This Telegram is being linked to an existing account right now: a new account
        # would take its ID and trap the link (review I1). The sign-in link stays unused, so
        # it signs in to that account once the link is finished.
        return auth.Outcome.LINK_PENDING, None
    # Atomic: the link works exactly once, even for two simultaneous requests.
    row = db.execute(
        update(TelegramSignin)
        .where(
            TelegramSignin.token_hash == token_hash,
            TelegramSignin.used_at.is_(None),
            TelegramSignin.expires_at > utcnow(),
        )
        .values(used_at=utcnow())
        .returning(TelegramSignin.first_name, TelegramSignin.language_code)
    ).first()
    if row is None or (user is not None and not auth.is_active(user)):
        return auth.Outcome.BAD_LINK, None
    if user is None:
        first_name, language_code = row
        try:
            with db.begin_nested():
                user = User(
                    telegram_id=telegram_id,
                    email=None,
                    name=first_name.strip()[:80] or None,
                    locale="tg" if language_code == "tg" else normalize_lang(lang),
                )
                db.add(user)
                db.flush()
        except IntegrityError:
            # Another request created this account first: use it.
            user = _lock_user(db, telegram_id)
        if user is None or not auth.is_active(user):
            return auth.Outcome.BAD_LINK, None
    return auth.Outcome.OK, user


def user_by_telegram_id(db: Session, telegram_id: int) -> User | None:
    """The account bound to this Telegram user, or None. Read only, no lock."""
    return db.scalar(select(User).where(User.telegram_id == telegram_id))


def clear_bot_blocked(db: Session, telegram_id: int) -> None:
    """The Telegram user wrote to the bot: they no longer block it (spec D10.6)."""
    db.execute(
        update(User)
        .where(User.telegram_id == telegram_id, User.telegram_blocked_at.is_not(None))
        .values(telegram_blocked_at=None)
    )


def _lock_user(db: Session, telegram_id: int) -> User | None:
    """Reload under the lock: a block committed while we waited must not be missed."""
    return db.scalar(
        select(User)
        .where(User.telegram_id == telegram_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


# --- Linking Telegram to a site account ---------------------------------------------------


@dataclass(frozen=True)
class LinkPreview:
    token_id: int
    account: str  # masked name and email


def allow_link_start(db: Session, *, user_id: int, ip: str) -> bool:
    """Site "Link Telegram" / "Verify phone": 10 per user per hour, 30 per IP per 15 minutes."""
    user_ok = rate_limit.allow(db, "tg_link_user", str(user_id), limit=10, window=auth.HOUR)
    ip_ok = rate_limit.allow(db, "tg_link_ip", ip, limit=30, window=auth.LOGIN_WINDOW)
    return user_ok and ip_ok


def issue_link(db: Session, user: User) -> str:
    """One-time token for `t.me/<bot>?start=link_<token>`. The bot's "Yes" answers with a code;
    only `user`, signed in on the site page that holds this token, can finish the link (A7)."""
    return auth._issue_token(db, user, "tg_link", LINK_TTL)


def link_preview(db: Session, raw: str) -> LinkPreview | None:
    """Which account the link is for, without using it. None when unknown, used or expired."""
    row = db.execute(
        select(AuthToken.id, User)
        .join(User, User.id == AuthToken.user_id)
        .where(
            AuthToken.token_hash == hash_token(raw),
            AuthToken.purpose == "tg_link",
            AuthToken.used_at.is_(None),
            AuthToken.expires_at > utcnow(),
        )
    ).first()
    if row is None or not auth.is_active(row[1]):
        return None
    return LinkPreview(token_id=row[0], account=mask_account(row[1]))


def _callback_mac(token_id: int, telegram_id: int) -> str:
    key = get_settings().secret_key.get_secret_value().encode()
    msg = f"{token_id}:{telegram_id}".encode()
    return hmac.new(key, msg, hashlib.sha256).hexdigest()[:16]


def link_callback_data(token_id: int, telegram_id: int) -> str:
    """Callback data of the "Yes" button. Bound to the Telegram user it was shown to."""
    return f"l:{token_id}:{_callback_mac(token_id, telegram_id)}"


def token_id_from_callback(data: str, telegram_id: int) -> int | None:
    """The token ID in valid callback data for this Telegram user, else None. Never raises."""
    if len(data) > 64:  # Telegram's callback_data cap; also keeps int() cheap
        return None
    parts = data.split(":")
    if len(parts) != 3 or parts[0] != "l":
        return None
    _, raw_id, mac = parts
    if not (raw_id.isascii() and raw_id.isdigit()) or len(mac) != 16 or len(raw_id) > 18:
        return None
    token_id = int(raw_id)
    if not hmac.compare_digest(mac.encode(), _callback_mac(token_id, telegram_id).encode()):
        return None
    return token_id


def _telegram_taken(db: Session, telegram_id: int) -> bool:
    return db.scalar(select(User.id).where(User.telegram_id == telegram_id)) is not None


def _lock_account(db: Session, user_id: int) -> User | None:
    """Lock the account row before any token row, as `auth._consume_token` does, so two
    flows cannot deadlock. Reloaded under the lock: a block committed meanwhile is seen."""
    return db.scalar(
        select(User)
        .where(User.id == user_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def _spend_link_token(db: Session, token_id: int) -> None:
    db.execute(
        update(AuthToken)
        .where(AuthToken.id == token_id, AuthToken.used_at.is_(None))
        .values(used_at=utcnow())
    )


def _code_hash(link_token_id: int, telegram_id: int, code: str) -> str:
    """The stored form of a link code: bound to its link token and its Telegram user."""
    return hash_token(f"tg_link_code:{link_token_id}:{telegram_id}:{code}")


def new_link_code() -> str:
    """`LINK_CODE_DIGITS` random digits (leading zeros kept)."""
    return f"{secrets.randbelow(10**LINK_CODE_DIGITS):0{LINK_CODE_DIGITS}d}"


def normalize_link_code(raw: str) -> str | None:
    """The code as typed, without spaces and dashes; None unless it is exactly 8 digits."""
    code = re.sub(r"[\s\-]", "", raw)
    return code if len(code) == LINK_CODE_DIGITS and code.isascii() and code.isdigit() else None


def issue_link_confirm(
    db: Session, *, token_id: int, telegram_id: int
) -> tuple[auth.Outcome, str | None]:
    """The bot's "Yes": store who tapped and return a short code for the bot to show.

    Links nothing (week 12, A7). The code reaches only the chat of the Telegram user who tapped;
    the link finishes when the signed-in owner of the link token types it on the site page
    where the link started. So a forwarded `link_` URL links nothing: whoever taps "Yes" gets
    the code in their own chat. Refusals known already here (this Telegram or this account
    linked elsewhere) spend the link token, as before (R-021). `ALREADY`: this very Telegram is
    linked to this account already.
    """
    if not rate_limit.allow(db, "tg_action", str(telegram_id), limit=20, window=auth.HOUR):
        return auth.Outcome.RATE_LIMITED, None
    token = db.scalar(
        select(AuthToken).where(
            AuthToken.id == token_id,
            AuthToken.purpose == "tg_link",
            AuthToken.used_at.is_(None),
            AuthToken.expires_at > utcnow(),
        )
    )
    if token is None:
        return auth.Outcome.BAD_LINK, None
    user = db.get(User, token.user_id)
    if user is None or not auth.is_active(user):
        return auth.Outcome.BAD_LINK, None
    if user.telegram_id == telegram_id:
        return auth.Outcome.ALREADY, None
    refused = None
    if user.telegram_id is not None:
        refused = auth.Outcome.TELEGRAM_OTHER_LINKED
    elif _telegram_taken(db, telegram_id):
        refused = auth.Outcome.TELEGRAM_TAKEN
    if refused is not None:
        _spend_link_token(db, token.id)
        return refused, None
    now = utcnow()
    _burn_confirms(db, token.id, now)  # only the newest "Yes" (and its code) works
    code = new_link_code()
    db.add(
        TelegramLinkConfirm(
            code_hash=_code_hash(token.id, telegram_id, code),
            link_token_id=token.id,
            telegram_id=telegram_id,
            created_at=now,
            expires_at=min(now + LINK_CONFIRM_TTL, token.expires_at),
        )
    )
    db.flush()
    return auth.Outcome.OK, code


def _burn_confirms(db: Session, link_token_id: int, now: datetime) -> None:
    db.execute(
        update(TelegramLinkConfirm)
        .where(
            TelegramLinkConfirm.link_token_id == link_token_id,
            TelegramLinkConfirm.used_at.is_(None),
        )
        .values(used_at=now)
    )


def link_in_progress(db: Session, telegram_id: int) -> bool:
    """This Telegram user tapped "Yes" for a link that is still open (its link token is live
    and its newest code unused). Telegram sign-in then creates no new account (I1)."""
    now = utcnow()
    return (
        db.scalar(
            select(TelegramLinkConfirm.id)
            .join(AuthToken, AuthToken.id == TelegramLinkConfirm.link_token_id)
            .where(
                TelegramLinkConfirm.telegram_id == telegram_id,
                TelegramLinkConfirm.used_at.is_(None),
                AuthToken.purpose == "tg_link",
                AuthToken.used_at.is_(None),
                AuthToken.expires_at > now,
            )
            .limit(1)
        )
        is not None
    )


def finish_link(db: Session, *, user: User, link_raw: str, code: str, ip: str) -> auth.Outcome:
    """Bind the Telegram that tapped "Yes" to `user`, the signed-in account, by the code the
    bot sent to that Telegram chat (week 12, A7 / review I1).

    Links only when `user` owns the link token and the code matches its live confirmation.
    `LINK_CODE_MAX_WRONG` wrong codes burn the link token; every attempt also counts against
    the IP (`ip` is already an `ip_key`). The caller rotates the session and commits refusals
    too, so the counters persist.
    """
    if not rate_limit.allow(
        db, "tg_link_code_ip", ip, limit=LINK_CODE_IP_LIMIT, window=auth.LOGIN_WINDOW
    ):
        return auth.Outcome.RATE_LIMITED
    account = _lock_account(db, user.id)
    if account is None or not auth.is_active(account):
        return auth.Outcome.BAD_LINK
    now = utcnow()
    # Locked: wrong codes for one link token are counted one at a time.
    token = db.scalar(
        select(AuthToken)
        .where(
            AuthToken.token_hash == hash_token(link_raw),
            AuthToken.purpose == "tg_link",
            AuthToken.used_at.is_(None),
            AuthToken.expires_at > now,
        )
        .with_for_update()
    )
    if token is None:
        return auth.Outcome.BAD_LINK
    if token.user_id != account.id:
        return auth.Outcome.WRONG_ACCOUNT
    typed = normalize_link_code(code)
    if typed is None:
        return auth.Outcome.WRONG_CODE  # not a code at all: no guess, nothing counted
    confirm = db.scalar(
        select(TelegramLinkConfirm).where(
            TelegramLinkConfirm.link_token_id == token.id,
            TelegramLinkConfirm.used_at.is_(None),
            TelegramLinkConfirm.expires_at > now,
        )
    )
    if confirm is None or not hmac.compare_digest(
        confirm.code_hash, _code_hash(token.id, confirm.telegram_id, typed)
    ):
        if rate_limit.allow(
            db,
            "tg_link_code",
            str(token.id),
            limit=LINK_CODE_MAX_WRONG - 1,
            window=LINK_TTL,
        ):
            return auth.Outcome.WRONG_CODE
        _spend_link_token(db, token.id)
        _burn_confirms(db, token.id, now)
        return auth.Outcome.CODE_LOCKED
    confirm.used_at = now
    _spend_link_token(db, token.id)
    telegram_id = confirm.telegram_id
    if account.telegram_id == telegram_id:
        return auth.Outcome.OK
    if account.telegram_id is not None:
        return auth.Outcome.TELEGRAM_OTHER_LINKED
    if _telegram_taken(db, telegram_id):
        return auth.Outcome.TELEGRAM_TAKEN
    try:
        with db.begin_nested():
            account.telegram_id = telegram_id
            db.flush()
    except IntegrityError:
        db.refresh(account)
        return auth.Outcome.TELEGRAM_TAKEN
    return auth.Outcome.OK


# --- Phone verification through the bot's contact button ----------------------------------


def _phone_verified_elsewhere(db: Session, phone: str, user_id: int) -> bool:
    return (
        db.scalar(
            select(User.id).where(
                User.phone == phone, User.phone_verified_at.is_not(None), User.id != user_id
            )
        )
        is not None
    )


def verify_phone(
    db: Session, *, telegram_id: int, contact_user_id: int | None, phone_number: str
) -> auth.Outcome:
    """Save the phone a Telegram user shared with the contact button, as verified.

    Only the user's own contact counts. A verified phone is never replaced here: changing it
    is a support action.
    """
    if not rate_limit.allow(db, "tg_action", str(telegram_id), limit=20, window=auth.HOUR):
        return auth.Outcome.RATE_LIMITED
    if contact_user_id is None or contact_user_id != telegram_id:
        return auth.Outcome.NOT_OWN_CONTACT
    user = _lock_user(db, telegram_id)
    if user is None or not auth.is_active(user):
        return auth.Outcome.NOT_LINKED
    phone = normalize_phone(phone_number)
    if phone is None:
        return auth.Outcome.PHONE_INVALID
    if user.phone_verified_at is not None:
        return (
            auth.Outcome.ALREADY if user.phone == phone else auth.Outcome.PHONE_CHANGE_NEEDS_SUPPORT
        )
    if _phone_verified_elsewhere(db, phone, user.id):
        return auth.Outcome.PHONE_TAKEN
    try:
        with db.begin_nested():
            user.phone = phone
            user.phone_verified_at = utcnow()
            db.flush()
    except IntegrityError:
        db.refresh(user)
        return auth.Outcome.PHONE_TAKEN
    return auth.Outcome.OK
