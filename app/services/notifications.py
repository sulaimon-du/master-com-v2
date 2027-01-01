"""Notifications by Telegram and email (spec D8, D10.3, D10.6, D10.8; Review Focus 3).

Two steps, both worker jobs:
1. An event job (`new_request`, `new_response`, ...; payload ids only) decides who is told and
   queues one `notify` job per recipient and channel, each with its own dedupe key.
   `new_request` fans out to matching masters: at most 200 per request, and at most 20 requests
   per master per local (Asia/Dushanbe) day.
2. A `notify` job sends one message, so a failed Telegram send retries alone and never sends
   the email twice.

Every step re-reads the state when it runs and does nothing (the job is done) when the request
is hidden or gone, the recipient or the other side is blocked or deleted, or the event no longer
fits (a withdrawn response, a request closed meanwhile, ...). Handlers never commit: the job
runner commits under the job's row lock.

`chat_message` (a new chat message) tells the other side of the thread, at most once per thread
per recipient in 10 minutes (both channels count as one), and not at all while the recipient has
had the thread open in the last 2 minutes (their read marker) or has already seen the message.
The text names the request and links to the thread; never the sender or the message.

`admin_alert` (a new complaint, "Remove my data" request or pending profile claim) goes to
every active admin on every channel they can be reached on; it is not on the prefs page and its
message names no one and quotes nothing.

`claim_result` tells a user how their claim of an imported profile ended (approved, rejected,
or merged into their own profile); it is on the prefs page. The job is queued by the decision
itself, so it carries the result: the claim row may be gone when it runs (a deleted profile
takes its claims with it). The message names no profile, phone or note.

`support_reply` (an admin answered a support question, week 11): a signed-in asker is told
through their prefs, with a link to the thread and no text; a guest gets one email to the
thread's `guest_email` with the reply text and a short footer, nothing else — never the
question, another message or another thread. The job carries only the message id; the thread
and the address are read when it runs. A new support question or message is an `admin_alert`.

Messages carry the event, the specialties and place of the request and a link to its page;
never an address, a phone or an email of the other side.
"""

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import Any

from sqlalchemy import ColumnElement, and_, exists, func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.i18n import normalize_lang, translate
from app.core.time import LOCAL_TZ, utcnow
from app.models import (
    ChatMessage,
    ChatThread,
    Complaint,
    DataRemovalRequest,
    JobRequest,
    JobResponse,
    MasterProfile,
    ProfileClaim,
    SupportMessage,
    SupportThread,
    User,
)
from app.models.jobs import CHANNELS, EVENTS, NOTIFY, PREF_EVENTS, Job, NotificationPref
from app.services import admin_auth, feed, jobs, telegram_send
from app.services import requests as request_svc
from app.services.auth import is_active
from app.services.email import EmailSender, OutgoingEmail, get_email_sender

log = logging.getLogger(__name__)

FANOUT_CAP = 200
DAILY_NEW_REQUEST_CAP = 20
# Requests to this very master (R-044): a count of their own, so neither kind uses up the other.
DAILY_DIRECT_CAP = 20
# The object an event is about: the key part of the payload.
_OBJECT = {event: "request_id" for event in EVENTS} | {"new_response": "response_id"}
_DAILY_LOCK = text("SELECT pg_advisory_xact_lock(hashtext('notify_daily'), CAST(:k AS integer))")
_CHAT_LOCK = text("SELECT pg_advisory_xact_lock(hashtext('notify_chat'), CAST(:k AS integer))")
# Chat: at most one notification per thread and recipient in this window ...
CHAT_THROTTLE = timedelta(minutes=10)
# ... and none while the recipient had the thread open this recently (their read marker).
CHAT_RECENTLY_READ = timedelta(minutes=2)
# Closed by the client after choosing; an auto-close (C5) tells nobody.
_CLIENT_CLOSED = ("client_closed", "client_cancelled")
# Tests replace this; the worker uses the configured sender (log-only until A4).
email_sender: Callable[[], EmailSender] = get_email_sender


# --- preferences ------------------------------------------------------------------------------


def channel_ready(user: User, channel: str) -> bool:
    """The user can be reached there: Telegram linked and not blocked, or email confirmed."""
    if channel == "telegram":
        return user.telegram_id is not None and user.telegram_blocked_at is None
    return user.email is not None and user.email_verified_at is not None


def prefs(db: Session, user_id: int) -> dict[tuple[str, str], bool]:
    """Every (event, channel) switch of the user; a switch never saved is on."""
    saved = {
        (p.event, p.channel): p.enabled
        for p in db.scalars(select(NotificationPref).where(NotificationPref.user_id == user_id))
    }
    return {(e, c): saved.get((e, c), True) for e in EVENTS for c in CHANNELS}


def save_prefs(db: Session, user_id: int, enabled: set[tuple[str, str]]) -> None:
    """Store every prefs-page switch of the user: on for the pairs in `enabled`, off for the rest.

    Admin alerts are not on the page, so saving it never turns them off.
    """
    rows = [
        {"user_id": user_id, "event": e, "channel": c, "enabled": (e, c) in enabled}
        for e in PREF_EVENTS
        for c in CHANNELS
    ]
    stmt = insert(NotificationPref).values(rows)
    db.execute(
        stmt.on_conflict_do_update(
            index_elements=["user_id", "event", "channel"],
            set_={"enabled": stmt.excluded.enabled},
        )
    )


def _reachable(event: str, channel: str) -> ColumnElement[bool]:
    """SQL twin of `channel_ready` and the user's switch for (event, channel), on `User`."""
    if channel == "telegram":
        ready = and_(User.telegram_id.is_not(None), User.telegram_blocked_at.is_(None))
    else:
        ready = and_(User.email.is_not(None), User.email_verified_at.is_not(None))
    switched_off = exists().where(
        NotificationPref.user_id == User.id,
        NotificationPref.event == event,
        NotificationPref.channel == channel,
        NotificationPref.enabled.is_(False),
    )
    return and_(ready, ~switched_off)


def _wants(db: Session, user: User, event: str) -> list[str]:
    """The channels this user can and wants to get `event` on."""
    switches = prefs(db, user.id)
    return [c for c in CHANNELS if channel_ready(user, c) and switches[(event, c)]]


# --- who is told: re-checked when each job runs -----------------------------------------------


@dataclass(frozen=True)
class Target:
    user: User
    request: JobRequest
    # Part of the dedupe key: what the message is about (one message per object and user).
    object_key: str


def _live_request(
    db: Session, request_id: Any, *, deleted_client_ok: bool = False
) -> JobRequest | None:
    """The request if it is not hidden and its client is active, else None.

    `deleted_client_ok`: a client who deleted their account still counts (their requests were
    cancelled by the deletion and the chosen master is told, builder answer 3)."""
    if not isinstance(request_id, int):
        return None
    request = db.get(JobRequest, request_id)
    if request is None or request.hidden_at is not None:
        return None
    client = db.get(User, request.client_id)
    if client is None:
        return None
    gone = deleted_client_ok and client.deleted_at is not None and client.blocked_at is None
    if not is_active(client) and not gone:
        return None
    return request


def _owner(db: Session, master_id: int | None) -> User | None:
    """The active owner of a master profile, else None."""
    profile = db.get(MasterProfile, master_id) if master_id is not None else None
    owner = db.get(User, profile.user_id) if profile is not None else None
    return owner if owner is not None and is_active(owner) else None


def _new_request_target(db: Session, request_id: Any, user_id: Any) -> Target | None:
    """A master still to be told about a request: it is open, unpaused and in their feed."""
    request = _live_request(db, request_id)
    if request is None or request.status != "open" or request.feed_paused_at is not None:
        return None
    user = db.get(User, user_id) if isinstance(user_id, int) else None
    master = feed.eligible_master(db, user) if user is not None else None
    if master is None or feed.matching_request(db, master, request.id) is None:
        return None
    answered = db.scalar(
        select(JobResponse.id).where(
            JobResponse.request_id == request.id,
            JobResponse.master_id == master.profile.id,
            JobResponse.withdrawn_at.is_(None),
        )
    )
    return None if answered is not None else Target(master.user, request, str(request.id))


def _target(db: Session, event: str, payload: dict[str, Any]) -> Target | None:
    """The one recipient of a single-recipient event, if it still fits; else None."""
    if event == "new_response":
        response_id = payload.get("response_id")
        response = db.get(JobResponse, response_id) if isinstance(response_id, int) else None
        if response is None or response.withdrawn_at is not None:
            return None
        request = _live_request(db, response.request_id)
        if request is None or request.status != "open":
            return None
        # The client's list shows only responses of available masters (D10.5).
        shown = db.scalar(
            request_svc._shown_master(select(JobResponse.id)).where(JobResponse.id == response.id)
        )
        if shown is None:
            return None
        client = db.get(User, request.client_id)
        assert client is not None  # noqa: S101  (checked by _live_request)
        return Target(client, request, str(response.id))
    request = _live_request(
        db, payload.get("request_id"), deleted_client_ok=event == "request_cancelled"
    )
    if request is None:
        return None
    chosen = _owner(db, request.chosen_master_id)
    client = db.get(User, request.client_id)
    assert client is not None  # noqa: S101  (checked by _live_request)
    status, key = request.status, str(request.id)
    if event == "expiry_reminder":
        if status != "open" or request.expiry_reminded_at is None:
            return None
        # Each open period (a reopen restarts it) gets its own reminder.
        return Target(client, request, f"{request.id}-{int(request.opened_at.timestamp())}")
    # The rest involve the chosen master; their account must be active too.
    if chosen is None:
        return None
    if event == "chosen" and status == "master_chosen":
        return Target(chosen, request, key)
    if event == "request_cancelled" and request.close_reason in _CLIENT_CLOSED:
        return Target(chosen, request, key)
    if event == "review_prompt" and status == "completed":
        return Target(client, request, key)
    if event == "done_check" and status == "master_chosen" and request.done_asked_at:
        return Target(client, request, key)
    return None


def _resolve(db: Session, event: str, payload: dict[str, Any]) -> Target | None:
    if event == "new_request":
        return _new_request_target(db, payload.get("request_id"), payload.get("user_id"))
    return _target(db, event, payload)


# --- queue the sends --------------------------------------------------------------------------


def _queue(db: Session, event: str, target: Target, channels: list[str]) -> None:
    obj = _OBJECT[event]
    obj_id = target.request.id if obj == "request_id" else int(target.object_key)
    payload = {"event": event, obj: obj_id, "user_id": target.user.id}
    if event == "new_request" and target.request.direct_only:
        payload["direct"] = True  # for the daily count
    for channel in channels:
        jobs.enqueue(
            db,
            NOTIFY,
            {**payload, "channel": channel},
            dedupe_key=f"notify:{event}:{target.object_key}:{target.user.id}:{channel}",
        )


def handle_event(event: str) -> jobs.Handler:
    """The handler of a single-recipient event job."""

    def handler(db: Session, payload: dict[str, Any]) -> None:
        target = _target(db, event, payload)
        if target is not None:
            _queue(db, event, target, _wants(db, target.user, event))

    return handler


def local_day(now: datetime) -> tuple[datetime, datetime]:
    """Start and end (UTC) of the Asia/Dushanbe calendar day `now` falls in."""
    day = now.astimezone(LOCAL_TZ).date()
    start = datetime.combine(day, time(), tzinfo=LOCAL_TZ).astimezone(UTC)
    return start, start + timedelta(days=1)


def _queued_today(
    db: Session, user_ids: list[int], now: datetime, *, direct: bool
) -> dict[int, int]:
    """How many requests each master was queued new-request notifications for today: those sent
    to them alone (`direct`), or the others."""
    start, end = local_day(now)
    user_id = Job.payload["user_id"].as_integer()
    rows = db.execute(
        select(user_id, func.count(Job.payload["request_id"].as_integer().distinct()))
        .where(
            Job.kind == NOTIFY,
            Job.payload["event"].as_string() == "new_request",
            func.coalesce(Job.payload["direct"].as_boolean(), False).is_(direct),
            user_id.in_(user_ids),
            Job.created_at >= start,
            Job.created_at < end,
        )
        .group_by(user_id)
    ).all()
    return {uid: count for uid, count in rows}


def fan_out_new_request(
    db: Session, payload: dict[str, Any], *, now: datetime | None = None
) -> None:
    """Queue new-request notifications for the matching masters (spec D8)."""
    request = _live_request(db, payload.get("request_id"))
    if request is None or request.status != "open" or request.feed_paused_at is not None:
        return
    # Reachability and opt-outs are filtered before the cap, so 200 unreachable masters never
    # crowd out a reachable one.
    reach = {c: _reachable("new_request", c) for c in CHANNELS}
    rows = db.execute(
        feed.matching_masters_query(db, request)
        .add_columns(*(r.label(c) for c, r in reach.items()))
        .where(or_(*reach.values()))
        .limit(FANOUT_CAP)
    ).all()
    wanted = sorted(
        ((row[0], [c for c in CHANNELS if row._mapping[c]]) for row in rows),
        key=lambda pair: pair[0].id,
    )
    if not wanted:
        return
    # Two fan-outs at once must not both see 19 and make it 21: lock each master's count
    # (ascending ids, so two fan-outs never deadlock); released at commit.
    for master, _ in wanted:
        db.execute(_DAILY_LOCK, {"k": master.id % 2**31})
    direct = request.direct_only
    counts = _queued_today(db, [m.id for m, _ in wanted], now or utcnow(), direct=direct)
    cap = DAILY_DIRECT_CAP if direct else DAILY_NEW_REQUEST_CAP
    for master, channels in wanted:
        if counts.get(master.id, 0) >= cap:
            continue  # they still see it in the feed
        _queue(db, "new_request", Target(master, request, str(request.id)), channels)


# --- admin alerts -----------------------------------------------------------------------------


def _alert_subject(db: Session, payload: dict[str, Any]) -> tuple[str, int | str] | None:
    """("complaint" | "removal" | "claim" | "deletion", id) while what the alert is about still
    waits for an admin: an open complaint, a pending "Remove my data" request, a pending claim,
    or an account deletion refused because BLOCKLIST_SECRET is not set."""
    complaint_id, removal_id = payload.get("complaint_id"), payload.get("removal_id")
    claim_id, deletion_user_id = payload.get("claim_id"), payload.get("deletion_user_id")
    support_message_id = payload.get("support_message_id")
    cap_day = payload.get("auto_hide_cap_day")
    if isinstance(cap_day, str) and DAY_RE.fullmatch(cap_day):
        # The daily cap of automatic hides was reached (audit week 12 A6): told once that day.
        return ("auto_hide_cap", cap_day)
    if complaint_id is not None:
        return ("complaint", complaint_id) if _open_complaint(db, complaint_id) else None
    if isinstance(removal_id, int):
        row = db.get(DataRemovalRequest, removal_id)
        return ("removal", removal_id) if row is not None and row.status == "pending" else None
    if isinstance(claim_id, int):
        claim = db.get(ProfileClaim, claim_id)
        return ("claim", claim_id) if claim is not None and claim.status == "pending" else None
    if isinstance(support_message_id, int):
        # A support question or message, while its thread is still open.
        message = db.get(SupportMessage, support_message_id)
        thread = db.get(SupportThread, message.thread_id) if message is not None else None
        fits = thread is not None and thread.status == "open"
        return ("support", support_message_id) if fits else None
    if isinstance(deletion_user_id, int):
        # An account deletion refused for want of BLOCKLIST_SECRET, while the account is still
        # there. The secret itself is not checked here: this runs in the worker, which never has
        # it in production (R-021), so the check would say "missing" even when the site has it.
        user = db.get(User, deletion_user_id)
        waiting = user is not None and user.deleted_at is None
        return ("deletion", deletion_user_id) if waiting else None
    return None


# Per kind: the payload key, the admin page the alert links to and the texts.
ALERT_KINDS = {
    "complaint": ("complaint_id", "/admin/complaints", "notify.admin_alert"),
    "removal": ("removal_id", "/admin/removals", "notify.admin_alert.removal"),
    "claim": ("claim_id", "/admin/claims", "notify.admin_alert.claim"),
    "deletion": ("deletion_user_id", "/admin", "notify.admin_alert.deletion"),
    "support": ("support_message_id", "/admin/support", "notify.admin_alert.support"),
    "auto_hide_cap": ("auto_hide_cap_day", "/admin", "notify.admin_alert.auto_hide_cap"),
}
DAY_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def fan_out_admin_alert(db: Session, payload: dict[str, Any]) -> None:
    """Queue one `notify` job per active admin and channel for a new complaint or removal
    request.

    Admins are always told on every channel they can be reached on: the event has no switch on
    the prefs page (an explicit row can still turn a channel off).
    """
    subject = _alert_subject(db, payload)
    if subject is None:
        return
    kind, target_id = subject
    key = ALERT_KINDS[kind][0]
    admins = db.scalars(
        select(User)
        .where(User.is_admin.is_(True), User.blocked_at.is_(None), User.deleted_at.is_(None))
        .order_by(User.id)
    )
    # Complaint keys keep their old shape, so jobs queued before this change still dedupe.
    tag = str(target_id) if kind == "complaint" else f"{kind}:{target_id}"
    if kind == "deletion":  # told again every day while the secret is still missing
        tag = f"{tag}:{utcnow().date().isoformat()}"
    for admin in admins:
        for channel in _wants(db, admin, "admin_alert"):
            jobs.enqueue(
                db,
                NOTIFY,
                {"event": "admin_alert", key: target_id, "user_id": admin.id, "channel": channel},
                dedupe_key=f"notify:admin_alert:{tag}:{admin.id}:{channel}",
            )


def _open_complaint(db: Session, complaint_id: Any) -> Complaint | None:
    if not isinstance(complaint_id, int):
        return None
    complaint = db.get(Complaint, complaint_id)
    return complaint if complaint is not None and complaint.status == "open" else None


def _admin_alert_message(db: Session, payload: dict[str, Any]) -> tuple[User, str, str] | None:
    """(admin, subject, text) while the alert still fits: the complaint is open (or the removal
    request pending) and the recipient is still an active admin. Names the kind of event and
    links to the admin queue; never who wrote, about whom, or what was written."""
    user_id = payload.get("user_id")
    user = db.get(User, user_id) if isinstance(user_id, int) else None
    if user is None or not user.is_admin or not is_active(user):
        return None
    subject = _alert_subject(db, payload)
    if subject is None:
        return None
    _, path, text_key = ALERT_KINDS[subject[0]]
    lang = normalize_lang(user.locale)
    site = get_settings().site_url.rstrip("/")
    body = "\n\n".join((translate(lang, text_key), f"{site}{path}"))
    return user, translate(lang, f"{text_key}.subject"), body


# --- claim results ----------------------------------------------------------------------------

CLAIM_RESULTS = {
    # result: (text key, the page the message links to)
    "approved": ("notify.claim_result.approved", "/master/edit"),
    "merged": ("notify.claim_result.merged", "/master/edit"),
    "rejected": ("notify.claim_result.rejected", "/"),
}


def _claim_user(db: Session, payload: dict[str, Any]) -> User | None:
    """The claimant while the notice still fits: an active account and a known result."""
    user_id = payload.get("user_id")
    if payload.get("result") not in CLAIM_RESULTS or not isinstance(user_id, int):
        return None
    user = db.get(User, user_id)
    return user if user is not None and is_active(user) else None


def fan_out_claim_result(db: Session, payload: dict[str, Any]) -> None:
    user = _claim_user(db, payload)
    if user is None or not isinstance(payload.get("claim_id"), int):
        return
    claim_id, result = payload["claim_id"], payload["result"]
    for channel in _wants(db, user, "claim_result"):
        jobs.enqueue(
            db,
            NOTIFY,
            {
                "event": "claim_result",
                "claim_id": claim_id,
                "result": result,
                "user_id": user.id,
                "channel": channel,
            },
            dedupe_key=f"notify:claim_result:{claim_id}:{user.id}:{channel}",
        )


def _claim_result_message(user: User, result: str) -> tuple[str, str]:
    key, path = CLAIM_RESULTS[result]
    lang = normalize_lang(user.locale)
    site = get_settings().site_url.rstrip("/")
    body = "\n\n".join(
        (
            translate(lang, key),
            f"{site}{path}",
            translate(lang, "notify.footer", link=f"{site}/account/notifications"),
        )
    )
    return translate(lang, "notify.claim_result.subject"), body


# --- support replies --------------------------------------------------------------------------


def _support_reply(db: Session, message_id: Any) -> tuple[SupportMessage, SupportThread] | None:
    """An admin's reply and its thread, while both are there."""
    if not isinstance(message_id, int):
        return None
    message = db.get(SupportMessage, message_id)
    if message is None or not message.is_from_admin:
        return None
    thread = db.get(SupportThread, message.thread_id)
    return (message, thread) if thread is not None else None


def _support_asker(db: Session, payload: dict[str, Any]) -> tuple[User, SupportThread] | None:
    """The signed-in asker of the replied thread, while their account is active."""
    found = _support_reply(db, payload.get("message_id"))
    if found is None or found[1].user_id is None:
        return None
    user = db.get(User, found[1].user_id)
    return (user, found[1]) if user is not None and is_active(user) else None


def fan_out_support_reply(db: Session, payload: dict[str, Any]) -> None:
    """A user's notify jobs, or the guest's one email (sent here: there is no account, so no
    channel or switch; the job's own dedupe key makes it once per reply)."""
    found = _support_reply(db, payload.get("message_id"))
    if found is None:
        return
    message, thread = found
    if thread.guest_email is not None:
        subject, body = _support_guest_email(message, normalize_lang(thread.guest_locale))
        email_sender().send(OutgoingEmail(to=thread.guest_email, subject=subject, body=body))
        return
    asker = _support_asker(db, payload)
    if asker is None:
        return
    user = asker[0]
    for channel in _wants(db, user, "support_reply"):
        jobs.enqueue(
            db,
            NOTIFY,
            {
                "event": "support_reply",
                "message_id": message.id,
                "user_id": user.id,
                "channel": channel,
            },
            dedupe_key=f"notify:support_reply:{message.id}:{user.id}:{channel}",
        )


def _support_guest_email(message: SupportMessage, lang: str) -> tuple[str, str]:
    """The reply text and a short footer: nothing else about the thread or anyone."""
    site = get_settings().site_url.rstrip("/")
    body = "\n\n".join(
        (
            message.body,
            "—",
            translate(lang, "notify.support_reply.guest_footer", link=f"{site}/support"),
        )
    )
    return translate(lang, "notify.support_reply.subject"), body


def _support_reply_message(user: User, thread: SupportThread) -> tuple[str, str]:
    lang = normalize_lang(user.locale)
    site = get_settings().site_url.rstrip("/")
    body = "\n\n".join(
        (
            translate(lang, "notify.support_reply"),
            f"{site}/support/{thread.id}",
            translate(lang, "notify.footer", link=f"{site}/account/notifications"),
        )
    )
    return translate(lang, "notify.support_reply.subject"), body


# --- chat messages ----------------------------------------------------------------------------


@dataclass(frozen=True)
class ChatTarget:
    user: User  # the recipient: the other side of the thread
    request: JobRequest
    thread: ChatThread
    message: ChatMessage

    @property
    def read_at(self) -> datetime | None:
        """When the recipient last had the thread open."""
        if self.user.id == self.request.client_id:
            return self.thread.client_read_at
        return self.thread.master_read_at


def _chat_target(db: Session, message_id: Any) -> ChatTarget | None:
    """The one person to tell about a message, while it still fits; else None.

    It fits while the message is visible, the request is not hidden, the master's profile is not
    hidden, both accounts are active and the recipient has not seen the message yet.
    """
    if not isinstance(message_id, int):
        return None
    message = db.get(ChatMessage, message_id)
    if message is None or message.hidden_at is not None:
        return None
    thread = db.get(ChatThread, message.thread_id)
    request = _live_request(db, thread.request_id) if thread is not None else None
    profile = db.get(MasterProfile, thread.master_id) if thread is not None else None
    if thread is None or request is None or profile is None or profile.hidden_at is not None:
        return None
    master = _owner(db, profile.id)
    if master is None:
        return None
    if message.sender_id == request.client_id:
        recipient = master
    elif message.sender_id == master.id:
        recipient = db.get(User, request.client_id)
    else:
        return None
    assert recipient is not None  # noqa: S101  (checked by _live_request)
    target = ChatTarget(recipient, request, thread, message)
    if target.read_at is not None and target.read_at >= message.created_at:
        return None  # already seen
    return target


def fan_out_chat_message(
    db: Session, payload: dict[str, Any], *, now: datetime | None = None
) -> None:
    """Queue the recipient's notify jobs for a chat message, unless the throttle says no."""
    target = _chat_target(db, payload.get("message_id"))
    if target is None:
        return
    now = now or utcnow()
    read_at = target.read_at
    if read_at is not None and read_at >= now - CHAT_RECENTLY_READ:
        return  # they are looking at the thread
    # Two messages handled at once must not both see "nothing sent yet"; released at commit.
    db.execute(_CHAT_LOCK, {"k": target.thread.id % 2**31})
    told = db.scalar(
        select(Job.id)
        .where(
            Job.kind == NOTIFY,
            Job.payload["event"].as_string() == "chat_message",
            Job.payload["thread_id"].as_integer() == target.thread.id,
            Job.payload["user_id"].as_integer() == target.user.id,
            Job.created_at >= now - CHAT_THROTTLE,
        )
        .limit(1)
    )
    if told is not None:
        return
    message_id, user_id = target.message.id, target.user.id
    for channel in _wants(db, target.user, "chat_message"):
        jobs.enqueue(
            db,
            NOTIFY,
            {
                "event": "chat_message",
                "message_id": message_id,
                "thread_id": target.thread.id,
                "user_id": user_id,
                "channel": channel,
            },
            dedupe_key=f"notify:chat_message:{message_id}:{user_id}:{channel}",
        )


# --- send one message -------------------------------------------------------------------------


def render(
    event: str, lang: str, request: JobRequest, db: Session, *, path: str | None = None
) -> tuple[str, str]:
    """(subject, text) of the message: what happened, which request, and its link (the request
    page unless `path` names another page of it)."""
    specialties = request_svc._specialties(db, [request.id])[request.id]
    summary = ", ".join(request_svc._pick(lang, s) for s in specialties)
    summary = f"{summary} · {request_svc._place(db, request, lang)}"
    site = get_settings().site_url.rstrip("/")
    key = "notify.direct_request" if event == "new_request" and request.direct_only else ""
    key = key or f"notify.{event}"
    body = "\n\n".join(
        (
            translate(lang, key, summary=summary),
            f"{site}{path or f'/requests/{request.id}'}",
            translate(lang, "notify.footer", link=f"{site}/account/notifications"),
        )
    )
    return translate(lang, f"{key}.subject"), body


def handle_notify(db: Session, payload: dict[str, Any]) -> None:
    """Send one message, if the event still fits and the user still wants it there."""
    event, channel, user_id = payload.get("event"), payload.get("channel"), payload.get("user_id")
    if event not in EVENTS or channel not in CHANNELS:
        log.warning("notify job with an unknown event or channel skipped")
        return
    if event == "admin_alert":
        alert = _admin_alert_message(db, payload)
        if alert is None or alert[0].id != user_id:
            return
        user, subject, body = alert
        if not channel_ready(user, channel) or not prefs(db, user.id)[(event, channel)]:
            return
    elif event == "claim_result":
        claimant = _claim_user(db, payload)
        if claimant is None or claimant.id != user_id:
            return
        user = claimant
        if not channel_ready(user, channel) or not prefs(db, user.id)[(event, channel)]:
            return
        subject, body = _claim_result_message(user, payload["result"])
    elif event == "support_reply":
        asker = _support_asker(db, payload)
        if asker is None or asker[0].id != user_id:
            return
        user, thread = asker
        if not channel_ready(user, channel) or not prefs(db, user.id)[(event, channel)]:
            return
        subject, body = _support_reply_message(user, thread)
    elif event == "chat_message":
        chat_target = _chat_target(db, payload.get("message_id"))
        if chat_target is None or chat_target.user.id != user_id:
            return
        user = chat_target.user
        if not channel_ready(user, channel) or not prefs(db, user.id)[(event, channel)]:
            return
        request = chat_target.request
        path = f"/requests/{request.id}/chat/{chat_target.thread.master_id}"
        subject, body = render(event, normalize_lang(user.locale), request, db, path=path)
    else:
        target = _resolve(db, event, payload)
        if target is None or target.user.id != user_id:
            return
        user = target.user
        if not channel_ready(user, channel) or not prefs(db, user.id)[(event, channel)]:
            return
        subject, body = render(event, normalize_lang(user.locale), target.request, db)
    if channel == "email":
        assert user.email is not None  # noqa: S101  (channel_ready)
        email_sender().send(OutgoingEmail(to=user.email, subject=subject, body=body))
        return
    assert user.telegram_id is not None  # noqa: S101  (channel_ready)
    outcome = telegram_send.send_message(user.telegram_id, body)
    if outcome is telegram_send.Delivery.BLOCKED:
        # No more Telegram for this user until they write to the bot again (spec D10.6).
        db.execute(
            update(User)
            .where(User.id == user.id, User.telegram_blocked_at.is_(None))
            .values(telegram_blocked_at=utcnow())
        )


def install() -> None:
    """Register the notification handlers (and the admin sign-in code) with the job runner."""
    jobs.register("new_request", fan_out_new_request)
    jobs.register("admin_alert", fan_out_admin_alert)
    jobs.register("chat_message", fan_out_chat_message)
    jobs.register("claim_result", fan_out_claim_result)
    jobs.register("support_reply", fan_out_support_reply)
    own = ("new_request", "admin_alert", "chat_message", "claim_result", "support_reply")
    for event in EVENTS:
        if event not in own:
            jobs.register(event, handle_event(event))
    jobs.register(NOTIFY, handle_notify)
    # The admin sign-in code is made and sent only here, in the worker (R-021, spec Part 1).
    jobs.register("admin_code", admin_auth.handle_admin_code)
