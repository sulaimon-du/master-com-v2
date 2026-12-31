"""Admin sign-in: password, then a one-time code from the Telegram bot (spec Part 1, R-029).

1. `start` checks email and password (rate limited, one answer for every failure) and creates a
   challenge for an active admin with a linked Telegram; it queues `admin_code {challenge_id}`.
2. The worker (`handle_admin_code`, bot service: only it holds the Telegram token, R-021) makes
   the 6-digit code, stores only its HMAC on the challenge and sends the code to the admin.
3. `verify` compares the code in constant time (at most 5 tries, 5 minutes, once) and opens an
   admin session (`auth_sessions.kind = 'admin'`), ending the admin's earlier admin sessions.

The code exists only in the worker's memory, the Telegram message and the admin's head: never in
a job payload, a log line, a page or the database in plain text. The site process never makes
one; `emergency_code` (owner's CLI) is the only other place.
"""

import hashlib
import hmac
import logging
import secrets
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.i18n import normalize_lang, translate
from app.core.security import hash_password, verify_password
from app.core.time import utcnow
from app.models.admin import MAX_CODE_ATTEMPTS, AdminAction, AdminLoginChallenge
from app.models.auth import AuthSession
from app.models.user import User
from app.services import ip_bans, jobs, rate_limit, telegram_send
from app.services.auth import is_active, open_session, revoke_all_sessions

log = logging.getLogger(__name__)

CHALLENGE_TTL = timedelta(minutes=5)
SIGNIN_LIMIT = 5
SIGNIN_WINDOW = timedelta(minutes=15)
# Code tries per address: each challenge allows 5 anyway; this caps guessing across challenges.
CODE_IP_LIMIT = 20
CODE_DIGITS = 6
# How long a browser that opened the secret sign-in address may see the sign-in (R-033).
ENTRY_TTL = timedelta(days=30)


class AdminRateLimited(Exception):
    """Too many sign-in or code attempts from this address or for this email."""


class AdminSigninBanned(Exception):
    """Password sign-in is closed for this address until `until` (R-033)."""

    def __init__(self, until: datetime) -> None:
        super().__init__("banned")
        self.until = until


class AdminCodeSecretMissing(Exception):
    """ADMIN_CODE_SECRET is not set: admin sign-in and the code job refuse (fail closed)."""


class AdminAuthError(Exception):
    """An owner command (grant, revoke, emergency code) cannot be done; `code` says why."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _site_key() -> bytes:
    return get_settings().secret_key.get_secret_value().encode()


def _code_key() -> bytes:
    """ADMIN_CODE_SECRET: shared by the site (checks codes) and the worker (makes them) only."""
    secret = get_settings().admin_code_secret
    if secret is None:
        raise AdminCodeSecretMissing
    return secret.get_secret_value().encode()


def code_secret_ready() -> bool:
    return get_settings().admin_code_secret is not None


def code_hmac(challenge_id: int, code: str) -> str:
    """HMAC-SHA256 of the code, bound to its challenge: a code never fits another challenge."""
    message = f"admin_code:{challenge_id}:{code}".encode()
    return hmac.new(_code_key(), message, hashlib.sha256).hexdigest()


def code_key_fingerprint() -> str:
    """Not secret: tells which key made a code's HMAC (first 8 hex of HMAC(key, "fp"))."""
    return hmac.new(_code_key(), b"fp", hashlib.sha256).hexdigest()[:8]


def challenge_tag(challenge_id: int) -> str:
    """Signs the challenge id the browser keeps in a cookie between the two screens (site key:
    only the site makes and reads this cookie)."""
    message = f"admin_challenge:{challenge_id}".encode()
    return hmac.new(_site_key(), message, hashlib.sha256).hexdigest()


def _ascii_code(value: str) -> bool:
    """Exactly six ASCII digits (str.isdigit alone also takes other scripts' digits)."""
    return len(value) == CODE_DIGITS and value.isascii() and value.isdigit()


def sign_challenge(challenge_id: int) -> str:
    return f"{challenge_id}.{challenge_tag(challenge_id)}"


def read_challenge(value: str | None) -> int | None:
    """The challenge id from the cookie, or None when it is missing or not ours."""
    if not value or "." not in value:
        return None
    raw_id, tag = value.split(".", 1)
    if not (raw_id.isascii() and raw_id.isdigit()) or len(raw_id) > 18:
        return None
    challenge_id = int(raw_id)
    if not hmac.compare_digest(challenge_tag(challenge_id).encode(), tag.encode()):
        return None
    return challenge_id


def _entry_key() -> bytes | None:
    key = get_settings().admin_entry_key
    return key.get_secret_value().encode() if key else None


def entry_key_matches(given: str) -> bool:
    """`given` is the secret part of the admin sign-in address. Never when no key is set."""
    key = _entry_key()
    return key is not None and hmac.compare_digest(key, given.encode())


def _entry_tag(key: bytes, issued: int) -> str:
    return hmac.new(key, f"admin_entry:{issued}".encode(), hashlib.sha256).hexdigest()


def sign_entry(*, now: datetime | None = None) -> str:
    """The cookie of a browser that opened the secret address: when, signed with the key."""
    key = _entry_key()
    if key is None:
        return ""
    issued = int((now or utcnow()).timestamp())
    return f"{issued}.{_entry_tag(key, issued)}"


def entry_open(value: str | None, *, now: datetime | None = None) -> bool:
    """May this browser see the admin sign-in? Always when no key is set (staging)."""
    key = _entry_key()
    if key is None:
        return True
    raw, _, tag = (value or "").partition(".")
    if not (raw.isascii() and raw.isdigit()) or len(raw) > 18:
        return False
    if not hmac.compare_digest(_entry_tag(key, int(raw)).encode(), tag.encode()):
        return False
    age = (now or utcnow()).timestamp() - int(raw)
    return 0 <= age <= ENTRY_TTL.total_seconds()


def passes_ban(cookie: str | None) -> bool:
    """A browser that opened the secret address is not stopped by a ban of its address: the
    owner may share it with a scanner behind the same mobile operator."""
    return _entry_key() is not None and entry_open(cookie)


def _refuse_banned(db: Session, ip: str) -> None:
    until = ip_bans.banned_until(db, ip_bans.ADMIN, ip)
    if until is not None:
        raise AdminSigninBanned(until)


def _new_code() -> str:
    return f"{secrets.randbelow(10**CODE_DIGITS):0{CODE_DIGITS}d}"


def may_be_admin(user: User | None) -> bool:
    """Admin rights count only for an active account with Telegram linked (the code goes there)."""
    return user is not None and user.is_admin and is_active(user) and user.telegram_id is not None


def _live(challenge: AdminLoginChallenge) -> bool:
    return (
        challenge.used_at is None
        and challenge.expires_at > utcnow()
        and challenge.attempts < MAX_CODE_ATTEMPTS
    )


def _close_open_challenges(db: Session, admin_id: int) -> None:
    """Only the newest challenge of an admin is usable: older ones are spent."""
    db.execute(
        update(AdminLoginChallenge)
        .where(AdminLoginChallenge.admin_id == admin_id, AdminLoginChallenge.used_at.is_(None))
        .values(used_at=utcnow())
    )


def _log(db: Session, user: User, action: str) -> None:
    db.add(AdminAction(admin_id=user.id, action=action, target_type="user", target_id=user.id))


# --- site: the two sign-in screens ------------------------------------------------------------


def start(db: Session, *, ip: str, email: str, password: str) -> AdminLoginChallenge | None:
    """Check the password; for an admin, create a challenge and queue the code.

    Wrong email, wrong password, a blocked account, a non-admin and an admin without Telegram
    all get None (the same page). The password is always checked, so timing does not tell them
    apart either. Raises `AdminRateLimited` past 5 tries per 15 minutes per address or email,
    and `AdminSigninBanned` for an address with too many failures (R-033).
    """
    _refuse_banned(db, ip)
    if not rate_limit.allow(db, "admin_signin_ip", ip, limit=SIGNIN_LIMIT, window=SIGNIN_WINDOW):
        raise AdminRateLimited
    # The limiter stores only a hash of the key, so the email is not kept in plain text.
    if not rate_limit.allow(
        db, "admin_signin_email", email, limit=SIGNIN_LIMIT, window=SIGNIN_WINDOW
    ):
        raise AdminRateLimited
    user = db.scalar(select(User).where(User.email == email)) if email else None
    password_ok = verify_password(user.password_hash if user else None, password)
    if user is None or not password_ok or not may_be_admin(user):
        # Never the email: it may be a stranger's address, or a password typed into that field.
        log.warning("admin sign-in refused")
        ip_bans.count_admin_failure(db, ip)
        return None
    if not code_secret_ready():
        log.error("admin sign-in refused: %s", AdminCodeSecretMissing.__name__)
        return None
    # Locked, so two sign-ins at once cannot both leave a live challenge behind. Reloaded under
    # the lock: a block or revoke committed meanwhile is seen.
    user = db.scalar(
        select(User)
        .where(User.id == user.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if not may_be_admin(user):
        log.warning("admin sign-in refused")
        return None
    assert user is not None  # noqa: S101  (may_be_admin)
    _close_open_challenges(db, user.id)
    now = utcnow()
    challenge = AdminLoginChallenge(
        admin_id=user.id, created_at=now, expires_at=now + CHALLENGE_TTL
    )
    db.add(challenge)
    db.flush()
    jobs.enqueue(
        db,
        "admin_code",
        {"challenge_id": challenge.id},
        dedupe_key=f"admin_code:{challenge.id}",
    )
    return challenge


def verify(db: Session, *, ip: str, challenge_id: int, code: str) -> str | None:
    """Check the code; on success return a new admin session's cookie value.

    Every try on a live challenge counts, right or wrong (the caller commits either way). A
    used, expired or exhausted challenge, a code that is not sent yet, a code of another
    challenge and an account that lost admin rights all get None. Raises `AdminRateLimited`
    and `AdminSigninBanned`; only a wrong code counts towards a ban.
    """
    _refuse_banned(db, ip)
    if not rate_limit.allow(db, "admin_code_ip", ip, limit=CODE_IP_LIMIT, window=SIGNIN_WINDOW):
        raise AdminRateLimited
    # Locked: two tries at once cannot both pass the attempt count.
    challenge = db.scalar(
        select(AdminLoginChallenge)
        .where(AdminLoginChallenge.id == challenge_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if challenge is None or not _live(challenge):
        log.warning("admin code refused: no live challenge")
        return None
    if not code_secret_ready():
        log.error("admin code refused: %s", AdminCodeSecretMissing.__name__)
        return None
    challenge.attempts += 1
    given = code.strip()
    stored = challenge.code_hmac
    # The HMAC is computed whatever the input, so a malformed code takes the same time.
    expected = code_hmac(challenge.id, given)
    matches = stored is not None and hmac.compare_digest(expected.encode(), stored.encode())
    if not matches or not _ascii_code(given):
        if stored is not None and challenge.code_key_fp not in (None, code_key_fingerprint()):
            # The worker's ADMIN_CODE_SECRET differs from the site's: no code can ever match.
            log.error("admin code refused: key mismatch between the site and the worker")
        else:
            log.warning("admin code refused: wrong code (try %d)", challenge.attempts)
            ip_bans.count_admin_failure(db, ip)
        db.flush()
        return None
    user = db.scalar(
        select(User)
        .where(User.id == challenge.admin_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if not may_be_admin(user):
        log.warning("admin code refused: account is no longer an admin")
        db.flush()
        return None
    assert user is not None  # noqa: S101  (may_be_admin)
    challenge.used_at = utcnow()
    # Rotated at sign-in: an admin cookie from before (perhaps stolen) stops working now.
    db.execute(
        delete(AuthSession).where(AuthSession.user_id == user.id, AuthSession.kind == "admin")
    )
    return open_session(db, user, kind="admin")


# --- worker: make and send the code -----------------------------------------------------------


def handle_admin_code(db: Session, payload: dict[str, Any]) -> None:
    """Job `admin_code {challenge_id}`: make the code, store its HMAC, send it by Telegram.

    Skipped when the challenge is gone, used, expired, exhausted or already has a code (an
    emergency code from the CLI, or a send that did go out). A failed send raises: the job's
    transaction rolls back, so no HMAC is kept for a code nobody received, and the job retries.
    Without ADMIN_CODE_SECRET it raises `AdminCodeSecretMissing` (the runner logs the type only).
    """
    if not code_secret_ready():
        raise AdminCodeSecretMissing
    challenge_id = payload.get("challenge_id")
    if not isinstance(challenge_id, int):
        log.warning("admin_code job without a challenge id skipped")
        return
    challenge = db.scalar(
        select(AdminLoginChallenge)
        .where(AdminLoginChallenge.id == challenge_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if challenge is None or not _live(challenge) or challenge.code_hmac is not None:
        return
    user = db.get(User, challenge.admin_id)
    if not may_be_admin(user):
        return
    assert user is not None and user.telegram_id is not None  # noqa: S101  (may_be_admin)
    code = _new_code()
    challenge.code_hmac = code_hmac(challenge.id, code)
    challenge.code_key_fp = code_key_fingerprint()
    db.flush()
    text = translate(normalize_lang(user.locale), "admin.code_message", code=code)
    outcome = telegram_send.send_message(user.telegram_id, text)
    if outcome is not telegram_send.Delivery.SENT:
        # Not delivered (the bot is blocked, or the chat refused): the owner can use the CLI.
        log.warning("admin code for challenge %d not delivered: %s", challenge.id, outcome.value)


# --- owner's CLI ------------------------------------------------------------------------------


def _user_by_email(db: Session, email: str) -> User:
    user = db.scalar(select(User).where(User.email == email.strip().lower()).with_for_update())
    if user is None:
        raise AdminAuthError("not_found")
    return user


def grant(db: Session, email: str, password: str) -> User:
    """Make the account an admin with this password (Argon2id).

    Refused for a blocked or deleted account and without a linked Telegram (the code goes
    there). The new password is a privilege change: every session of the account ends.
    """
    user = _user_by_email(db, email)
    if not is_active(user):
        raise AdminAuthError("inactive")
    if user.telegram_id is None:
        raise AdminAuthError("no_telegram")
    user.is_admin = True
    user.password_hash = hash_password(password)
    _close_open_challenges(db, user.id)
    revoke_all_sessions(db, user.id)
    _log(db, user, "grant")
    db.flush()
    return user


def revoke(db: Session, email: str) -> User:
    """Take admin rights away and end every session of the account (site and admin)."""
    user = _user_by_email(db, email)
    if not user.is_admin:
        raise AdminAuthError("not_admin")
    user.is_admin = False
    _close_open_challenges(db, user.id)
    revoke_all_sessions(db, user.id)
    _log(db, user, "revoke")
    db.flush()
    return user


def emergency_code(db: Session, email: str) -> str:
    """A code for the admin's current challenge, for when the bot cannot deliver one.

    The owner signs in with the password at /admin/signin first, then runs this; the code
    replaces any code the bot sent and works on that same code screen. Logged in the audit
    log; the code is returned to be shown once and is stored only as its HMAC.
    """
    user = _user_by_email(db, email)
    if not may_be_admin(user):
        raise AdminAuthError("not_admin")
    challenge = db.scalar(
        select(AdminLoginChallenge)
        .where(AdminLoginChallenge.admin_id == user.id)
        .order_by(AdminLoginChallenge.created_at.desc(), AdminLoginChallenge.id.desc())
        .limit(1)
        .with_for_update()
    )
    if challenge is None or not _live(challenge):
        raise AdminAuthError("no_challenge")
    if not code_secret_ready():
        raise AdminAuthError("no_secret")
    code = _new_code()
    challenge.code_hmac = code_hmac(challenge.id, code)
    challenge.code_key_fp = code_key_fingerprint()
    _log(db, user, "emergency_code")
    db.flush()
    return code


def unlock(db: Session, email: str, ip: str | None = None) -> User:
    """Clear the per-email sign-in limiter of an admin (a stranger can keep it full with five
    wrong passwords every 15 minutes). With `ip`, also lift the bans and clear the per-address
    sign-in and code limiters of that address, keyed as the limiters key it (an IPv6 address by
    its /64): the owner's own address, or the proxy's when every visitor shares one (audit-1
    I1). Logged in the audit log."""
    user = _user_by_email(db, email)
    if not user.is_admin:
        raise AdminAuthError("not_admin")
    assert user.email is not None  # noqa: S101  (found by email)
    rate_limit.forget(db, "admin_signin_email", user.email)
    if ip:
        key = rate_limit.ip_key(ip)
        rate_limit.forget(db, "admin_signin_ip", key)
        rate_limit.forget(db, "admin_code_ip", key)
        ip_bans.lift(db, key)
    _log(db, user, "unlock")
    db.flush()
    return user
