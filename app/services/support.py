"""«Задать вопрос»: support threads (spec Part 2, builder answers 1 and 9; BRIEF §4.12a, R-013 E4).

Rules (all here; the routers only parse and render):
- A signed-in user has at most one open thread: a new question appends to it; a closed thread
  is final and stays readable; a question after the close opens a new thread.
- A guest gives an email (NFKC-normalised, trimmed, lowercased, format checked) and a
  question; while a thread with that email is open the question is appended to it. Guests
  never read threads on the site: the answers go by email. The page says the same thing
  whether a thread existed or not.
- Text: 1..2000 characters after trimming, no attachments.
- Limits (Postgres rate limiter): the guest form 10 a day per IP (carriers put many people
  behind one address, R-030) and 3 a day per email (both are counted on every valid attempt,
  so no address can be written to more than 3 times a day), and at most
  10 reply notifications a day per thread. Over that limit the reply is stored and shown to a
  signed-in user, but nobody is emailed or messaged; the admin is told (`ReplyOutcome.notified`).
  Mail only ever goes out on an admin's reply, and only to that thread's own asker.
- A thread closes after 7 days without any message (`close_silent`, run by the worker).
- The owner sees only their own threads: any other id is "not found", whatever it is.

Notifications: a question or message from a user or guest queues `admin_alert` (at most one per
thread in 10 minutes, so a talkative thread does not flood the admins' Telegram); an admin's
reply queues `support_reply`, which tells a user through their prefs or emails a guest (see
`notifications`). Payloads hold ids only; the text never goes into a job, a log or an error.

At most one open thread per user and per guest email is also a partial unique index, so two
questions at once still share a thread. Lock order, as every other writer: the user row first
(FOR SHARE, so an account deletion either waits for the question and then deletes it, or has
committed and the question is refused), then the thread row (FOR UPDATE); the closing job
skips locked rows, so a message and the close never interleave: whichever comes second sees the
other's result. Callers commit.
"""

import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from sqlalchemy import ColumnElement, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.core.i18n import normalize_lang
from app.core.time import utcnow
from app.models import SupportMessage, SupportThread, User
from app.models.jobs import Job
from app.models.support import MAX_TEXT
from app.schemas.auth import EMAIL_RE
from app.schemas.support import (
    AdminSupportPage,
    AdminSupportRow,
    AdminSupportThread,
    SupportMessageView,
    SupportThreadCard,
    SupportThreadView,
)
from app.services import email, jobs, moderation, rate_limit
from app.services.auth import is_active

SupportCode = Literal[
    "not_found",  # no such thread for this user (foreign, unknown, or the user is inactive)
    "text",  # empty or longer than 2000 characters
    "email",  # not an email address
    "rate_limited",  # the guest form's daily limits
    "closed",  # the thread is closed: ask a new question
]

CLOSE_AFTER = timedelta(days=7)
GUEST_IP_DAILY_LIMIT = 10  # per IP: CGNAT puts many guests behind one address (R-030)
GUEST_EMAIL_DAILY_LIMIT = 3  # per email
REPLY_NOTICES_DAILY_LIMIT = 10  # per thread
WINDOW = timedelta(days=1)
ALERT_THROTTLE = timedelta(minutes=10)
PAGE_SIZE = 20
PREVIEW = 120
EMAIL_MAX = 254


class SupportError(Exception):
    def __init__(self, code: SupportCode) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class ReplyOutcome:
    message_id: int
    notified: bool  # False: over the daily limit, nobody was told
    mail_unavailable: bool = False  # a guest's thread, but no email provider: no mail goes out


# --- input ------------------------------------------------------------------------------------


def clean_text(raw: str | None) -> str:
    value = (raw or "").replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not value or len(value) > MAX_TEXT:
        raise SupportError("text")
    return value


def clean_email(raw: str | None) -> str:
    # NFKC first: full-width and other compatibility forms of a letter are the same address,
    # so they share one thread and one counter.
    value = unicodedata.normalize("NFKC", (raw or "").replace("\x00", "")).strip().lower()
    if not value or len(value) > EMAIL_MAX or not EMAIL_RE.match(value):
        raise SupportError("email")
    return value


# --- writing ----------------------------------------------------------------------------------


def _open_thread(
    db: Session, owner: ColumnElement[bool], values: dict[str, object]
) -> SupportThread:
    """The open thread matching `owner`, made if there is none, locked FOR UPDATE.

    A thread the closing job closes while we wait no longer matches after the lock; the loop then
    opens a new one (closed threads are final)."""
    index = "user_id" if "user_id" in values else "guest_email"
    for _ in range(3):
        db.execute(
            insert(SupportThread)
            .values(**values)
            .on_conflict_do_nothing(
                index_elements=[index], index_where=SupportThread.status == "open"
            )
        )
        thread = db.scalar(
            select(SupportThread)
            .where(owner, SupportThread.status == "open")
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if thread is not None:
            return thread
    raise RuntimeError("support thread kept closing")  # pragma: no cover


def _add(db: Session, thread: SupportThread, body: str, author: User | None, *, admin: bool):
    message = SupportMessage(
        thread_id=thread.id,
        author_id=author.id if author is not None else None,
        is_from_admin=admin,
        body=body,
    )
    db.add(message)
    db.flush()
    now = utcnow()
    db.execute(
        update(SupportThread)
        .where(SupportThread.id == thread.id)
        .values(last_message_at=func.greatest(SupportThread.last_message_at, now))
        .execution_options(synchronize_session=False)
    )
    db.refresh(thread, ["last_message_at"])
    return message


def _alert_admins(db: Session, thread: SupportThread, message: SupportMessage) -> None:
    """`admin_alert` for a new question or message, at most once per thread in 10 minutes."""
    recent = db.scalar(
        select(Job.id)
        .where(
            Job.kind == "admin_alert",
            Job.payload["support_thread_id"].as_integer() == thread.id,
            Job.created_at >= utcnow() - ALERT_THROTTLE,
        )
        .limit(1)
    )
    if recent is not None:
        return
    jobs.enqueue(
        db,
        "admin_alert",
        {"support_message_id": message.id, "support_thread_id": thread.id},
        dedupe_key=f"admin_alert:support:{message.id}",
    )


def _lock_user(db: Session, user: User) -> None:
    """The user row FOR SHARE before any thread (as `masters.create_profile`), refused unless
    the account is active as committed. Only the state columns are read."""
    state = db.execute(
        select(User.blocked_at, User.deleted_at)
        .where(User.id == user.id)
        .with_for_update(read=True)
    ).first()
    if state is None or state.blocked_at is not None or state.deleted_at is not None:
        raise SupportError("not_found")


def ask(db: Session, user: User, text: str) -> SupportMessage:
    """A signed-in user's question: appended to their open thread, or a new one."""
    if not is_active(user):
        raise SupportError("not_found")
    body = clean_text(text)
    _lock_user(db, user)
    thread = _open_thread(db, SupportThread.user_id == user.id, {"user_id": user.id})
    message = _add(db, thread, body, user, admin=False)
    _alert_admins(db, thread, message)
    return message


def send(db: Session, user: User, thread_id: int, text: str) -> SupportMessage:
    """A message in this thread of the user's (its page's form): only while it is open."""
    body = clean_text(text)
    if not is_active(user):
        raise SupportError("not_found")
    _lock_user(db, user)
    thread = _own(db, user, thread_id, lock=True)
    if thread.status != "open":
        raise SupportError("closed")
    message = _add(db, thread, body, user, admin=False)
    _alert_admins(db, thread, message)
    return message


def ask_as_guest(db: Session, *, email: str, text: str, ip: str, lang: str) -> None:
    """A guest's question. Says nothing back about the thread: the answer comes by email.

    Both limits are counted on every valid attempt (a refused one too), so the form cannot be
    used to write to an address more than 3 times a day, from one place or from many."""
    address = clean_email(email)
    body = clean_text(text)
    by_ip = rate_limit.allow(db, "support_guest_ip", ip, limit=GUEST_IP_DAILY_LIMIT, window=WINDOW)
    by_email = rate_limit.allow(
        db, "support_guest_email", address, limit=GUEST_EMAIL_DAILY_LIMIT, window=WINDOW
    )
    if not (by_ip and by_email):
        raise SupportError("rate_limited")
    thread = _open_thread(
        db,
        SupportThread.guest_email == address,
        {"guest_email": address, "guest_locale": normalize_lang(lang)},
    )
    message = _add(db, thread, body, None, admin=False)
    _alert_admins(db, thread, message)


def reply(db: Session, admin: User, thread_id: int, text: str) -> ReplyOutcome:
    """An admin's answer (the caller checked the admin). Logged in `admin_actions` without the
    text. The asker is told (`support_reply`) unless the thread's daily limit is used up."""
    body = clean_text(text)
    thread = db.scalar(
        select(SupportThread)
        .where(SupportThread.id == thread_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if thread is None:
        raise SupportError("not_found")
    if thread.status != "open":
        raise SupportError("closed")
    message = _add(db, thread, body, admin, admin=True)
    moderation.log(db, admin, "support_reply", "support_thread", thread.id, public=False)
    notified = rate_limit.allow(
        db,
        "support_reply_notice",
        str(thread.id),
        limit=REPLY_NOTICES_DAILY_LIMIT,
        window=WINDOW,
    )
    if notified:
        jobs.enqueue(
            db,
            "support_reply",
            {"message_id": message.id},
            dedupe_key=f"support_reply:{message.id}",
        )
    # A guest is only reachable by email; without a provider (PRODUCT_RULES A4) nothing is sent,
    # and the admin must not be told it was.
    no_mail = thread.guest_email is not None and not email.email_configured()
    return ReplyOutcome(message.id, notified, mail_unavailable=no_mail)


# --- the closing job --------------------------------------------------------------------------


def close_silent(db: Session, now: datetime) -> list[int]:
    """Close open threads whose last message is 7 days old or more; returns their ids. Threads
    being written to right now are skipped (SKIP LOCKED); the next window sees them again."""
    silent = (
        select(SupportThread.id)
        .where(SupportThread.status == "open", SupportThread.last_message_at <= now - CLOSE_AFTER)
        .with_for_update(skip_locked=True)
        .scalar_subquery()
    )
    closed = db.scalars(
        update(SupportThread)
        .where(SupportThread.id.in_(silent))
        .values(status="closed", closed_at=now)
        .returning(SupportThread.id)
        .execution_options(synchronize_session=False)
    ).all()
    return sorted(closed)


# --- the user's side --------------------------------------------------------------------------


def _own(db: Session, user: User, thread_id: int, *, lock: bool = False) -> SupportThread:
    """The thread if it is this user's; never says which check failed."""
    if not is_active(user):
        raise SupportError("not_found")
    stmt = select(SupportThread).where(
        SupportThread.id == thread_id, SupportThread.user_id == user.id
    )
    if lock:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    thread = db.scalar(stmt)
    if thread is None:
        raise SupportError("not_found")
    return thread


def _preview(text: str) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= PREVIEW else flat[: PREVIEW - 1] + "…"


def _message_view(message: SupportMessage) -> SupportMessageView:
    return SupportMessageView(
        id=message.id,
        from_support=message.is_from_admin,
        created_at=message.created_at,
        text=message.body,
    )


def my_threads(db: Session, user: User) -> list[SupportThreadCard]:
    """The user's threads, the open one first, then latest activity first."""
    if not is_active(user):
        return []
    threads = db.scalars(
        select(SupportThread)
        .where(SupportThread.user_id == user.id)
        .order_by((SupportThread.status == "open").desc(), SupportThread.last_message_at.desc())
        .order_by(SupportThread.id.desc())
    ).all()
    cards = []
    for thread in threads:
        first = db.scalar(
            select(SupportMessage)
            .where(SupportMessage.thread_id == thread.id)
            .order_by(SupportMessage.id)
            .limit(1)
        )
        last = db.scalar(
            select(SupportMessage.is_from_admin)
            .where(SupportMessage.thread_id == thread.id)
            .order_by(SupportMessage.id.desc())
            .limit(1)
        )
        cards.append(
            SupportThreadCard(
                id=thread.id,
                is_open=thread.status == "open",
                created_at=thread.created_at,
                last_message_at=thread.last_message_at,
                preview=_preview(first.body) if first is not None else "",
                answered=bool(last),
            )
        )
    return cards


def open_thread_id(db: Session, user: User) -> int | None:
    if not is_active(user):
        return None
    return db.scalar(
        select(SupportThread.id).where(
            SupportThread.user_id == user.id, SupportThread.status == "open"
        )
    )


def thread_view(db: Session, user: User, thread_id: int) -> SupportThreadView:
    thread = _own(db, user, thread_id)
    return SupportThreadView(
        id=thread.id, is_open=thread.status == "open", created_at=thread.created_at
    )


def messages_since(
    db: Session, user: User, thread_id: int, after_id: int = 0
) -> list[SupportMessageView]:
    """The thread's messages after `after_id`, oldest first (a thread is short: no paging)."""
    thread = _own(db, user, thread_id)
    rows = db.scalars(
        select(SupportMessage)
        .where(SupportMessage.thread_id == thread.id, SupportMessage.id > after_id)
        .order_by(SupportMessage.id)
    )
    return [_message_view(m) for m in rows]


# --- the admin's side -------------------------------------------------------------------------


def _who(user: User | None) -> str | None:
    if user is None or user.deleted_at is not None:
        return None
    return user.name or user.email or f"#{user.id}"


def open_threads(db: Session, page: int = 1) -> AdminSupportPage:
    """Open threads, newest activity first, `PAGE_SIZE` a page."""
    page = max(page, 1)
    is_open = SupportThread.status == "open"
    total = db.scalar(select(func.count()).select_from(SupportThread).where(is_open)) or 0
    threads = db.scalars(
        select(SupportThread)
        .where(is_open)
        .order_by(SupportThread.last_message_at.desc(), SupportThread.id.desc())
        .offset((page - 1) * PAGE_SIZE)
        .limit(PAGE_SIZE + 1)
    ).all()
    items = []
    for thread in threads[:PAGE_SIZE]:
        last = db.scalar(
            select(SupportMessage)
            .where(SupportMessage.thread_id == thread.id)
            .order_by(SupportMessage.id.desc())
            .limit(1)
        )
        user = db.get(User, thread.user_id) if thread.user_id is not None else None
        items.append(
            AdminSupportRow(
                id=thread.id,
                created_at=thread.created_at,
                last_message_at=thread.last_message_at,
                user_id=thread.user_id,
                user_name=_who(user),
                guest_email=thread.guest_email,
                preview=_preview(last.body) if last is not None else "",
                waiting=last is not None and not last.is_from_admin,
            )
        )
    return AdminSupportPage(items=items, total=total, page=page, has_next=len(threads) > PAGE_SIZE)


def admin_thread(db: Session, thread_id: int) -> AdminSupportThread:
    """Any thread, open or closed, with every message (the caller checked the admin)."""
    thread = db.get(SupportThread, thread_id)
    if thread is None:
        raise SupportError("not_found")
    user = db.get(User, thread.user_id) if thread.user_id is not None else None
    rows = db.scalars(
        select(SupportMessage)
        .where(SupportMessage.thread_id == thread.id)
        .order_by(SupportMessage.id)
    )
    return AdminSupportThread(
        id=thread.id,
        is_open=thread.status == "open",
        created_at=thread.created_at,
        last_message_at=thread.last_message_at,
        closed_at=thread.closed_at,
        user_id=thread.user_id,
        user_name=_who(user),
        guest_email=thread.guest_email,
        messages=[_message_view(m) for m in rows],
    )
