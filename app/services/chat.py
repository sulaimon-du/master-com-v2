"""Chat between a request's client and a master who responded (spec Part 3, R-029).

Who may read: the request's client and the owner of the thread's master profile, as long as
that master has a response row on the request (active or withdrawn) and the viewer's own account
is active. Anyone else gets "not found" for every id (request, master, thread, message, photo),
so an id reveals nothing.

Who may write (`_read_only_reason`), exactly as the plan's Global Constraints:
- while the request is `open`: the client and every master with an active response;
- once a master is chosen (`master_chosen`, `completed`): only the chosen master's thread;
- never after `closed`/`cancelled`, in a withdrawn master's thread, or when either side is
  blocked or deleted (also when the request or the master's profile is hidden by moderation).

Sending locks the request row first (FOR SHARE: sends do not wait for each other), then the two
accounts and the profile, then writes the thread row. Choose, withdraw, respond, close and the
timers take the request row FOR UPDATE, so a send and a state change never interleave: the send
re-checks the rules after its lock and sees the committed state. Callers commit.

Each message queues one `chat_message {message_id}` job; the handler throttles (Task 8).
Message content never goes into a job payload, a log or an error.
"""

import contextlib
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

from sqlalchemy import ColumnElement, and_, case, exists, func, or_, select, true, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.core.time import utcnow
from app.models import ChatMessage, ChatThread, JobRequest, JobResponse, MasterProfile, User
from app.models.chat import MAX_PHOTOS, MAX_TEXT
from app.schemas.chat import (
    ChatHeader,
    ChatListItem,
    MessageView,
    ReadOnlyReason,
    ThreadCard,
    ThreadView,
)
from app.services import jobs
from app.services import requests as request_svc
from app.services.auth import is_active
from app.services.images import ErrorCode, ImageError, process_portfolio
from app.services.storage import Storage, get_storage, new_key

ChatCode = Literal[
    "not_found",  # no such thread for this user (foreign, unknown, or the user is inactive)
    "read_only",  # the thread takes no new messages (see `ThreadView.read_only_reason`)
    "text",  # empty or longer than 2000 characters
    "address",  # only the client, and only to the chosen master
    "address_text",  # empty or longer than MAX_ADDRESS
    "photos",  # no files, or more than four
    "image",  # a file is not an image we accept; `image_code` and `file_number` say which
    "save",  # the storage or the database failed; nothing was stored
]

# The first page of a thread: its newest messages; polling then asks for what came after.
PAGE_SIZE = 200


class ChatError(Exception):
    """A rule was broken; `code` says which, so the page can show the matching message."""

    def __init__(
        self, code: ChatCode, *, image_code: ErrorCode | None = None, file_number: int = 0
    ) -> None:
        super().__init__(code)
        self.code = code
        self.image_code = image_code
        self.file_number = file_number


@dataclass
class _Scene:
    """Everything the rules look at for one (request, master) pair, as this user sees it."""

    request: JobRequest
    profile: MasterProfile
    client: User
    owner: User | None  # the master profile's account
    response: JobResponse
    is_client: bool


# --- access -----------------------------------------------------------------------------------


def _scene(
    db: Session, user: User, request_id: int, master_id: int, *, lock: bool = False
) -> _Scene:
    if not is_active(user):
        raise ChatError("not_found")
    stmt = select(JobRequest).where(JobRequest.id == request_id)
    if lock:
        stmt = stmt.with_for_update(read=True, of=JobRequest).execution_options(
            populate_existing=True
        )
    request = db.scalar(stmt)
    profile_stmt = select(MasterProfile).where(MasterProfile.id == master_id)
    if lock:
        profile_stmt = profile_stmt.with_for_update(read=True).execution_options(
            populate_existing=True
        )
    profile = db.scalar(profile_stmt) if request is not None else None
    if request is None or profile is None:
        raise ChatError("not_found")
    is_client = request.client_id == user.id
    if not is_client and profile.user_id != user.id:
        raise ChatError("not_found")
    response = db.scalar(
        select(JobResponse)
        .where(JobResponse.request_id == request.id, JobResponse.master_id == profile.id)
        .execution_options(populate_existing=lock)
    )
    if response is None:  # never responded: no chat with this master
        raise ChatError("not_found")
    ids = [request.client_id] + ([profile.user_id] if profile.user_id is not None else [])
    users_stmt = select(User).where(User.id.in_(ids)).order_by(User.id)
    if lock:
        users_stmt = users_stmt.with_for_update(read=True).execution_options(populate_existing=True)
    accounts = {u.id: u for u in db.scalars(users_stmt)}
    owner = accounts.get(profile.user_id) if profile.user_id is not None else None
    return _Scene(request, profile, accounts[request.client_id], owner, response, is_client)


def _read_only_reason(scene: _Scene) -> ReadOnlyReason | None:
    request, profile = scene.request, scene.profile
    if (
        request.hidden_at is not None
        or profile.hidden_at is not None
        or not is_active(scene.client)
        or scene.owner is None
        or not is_active(scene.owner)
    ):
        return "unavailable"
    if request.status in ("closed", "cancelled"):
        return "closed"
    if scene.response.withdrawn_at is not None:
        return "withdrawn"
    if request.chosen_master_id is not None and request.chosen_master_id != profile.id:
        return "other_chosen"
    return None


def _thread(db: Session, user: User, thread_id: int) -> ChatThread:
    """The thread if the user is one of its two sides; never says which check failed."""
    if not is_active(user):
        raise ChatError("not_found")
    thread = db.scalar(
        select(ChatThread)
        .join(JobRequest, JobRequest.id == ChatThread.request_id)
        .join(MasterProfile, MasterProfile.id == ChatThread.master_id)
        .where(
            ChatThread.id == thread_id,
            (JobRequest.client_id == user.id) | (MasterProfile.user_id == user.id),
        )
    )
    if thread is None:
        raise ChatError("not_found")
    return thread


def _readable(db: Session, user: User, thread_id: int) -> tuple[ChatThread, _Scene]:
    thread = _thread(db, user, thread_id)
    return thread, _scene(db, user, thread.request_id, thread.master_id)


def _writable(db: Session, user: User, thread_id: int, *, lock: bool) -> tuple[ChatThread, _Scene]:
    thread = _thread(db, user, thread_id)
    scene = _scene(db, user, thread.request_id, thread.master_id, lock=lock)
    if _read_only_reason(scene) is not None:
        raise ChatError("read_only")
    return thread, scene


def can_write(db: Session, user: User, thread: ChatThread) -> bool:
    try:
        _writable(db, user, thread.id, lock=False)
    except ChatError:
        return False
    return True


# --- views ------------------------------------------------------------------------------------


def _name(account: User | None, name: str | None) -> str | None:
    return None if account is None or account.deleted_at is not None else name


def _gone(account: User | None) -> bool:
    return account is None or account.deleted_at is not None


def _view(thread: ChatThread, scene: _Scene) -> ThreadView:
    reason = _read_only_reason(scene)
    if scene.is_client:
        other, other_name = scene.owner, scene.profile.display_name
    else:
        other, other_name = scene.client, scene.client.name
    return ThreadView(
        id=thread.id,
        request_id=thread.request_id,
        master_id=thread.master_id,
        is_client=scene.is_client,
        other_name=_name(other, other_name),
        other_deleted=_gone(other),
        writable=reason is None,
        read_only_reason=reason,
        can_send_address=reason is None and scene.is_client and _address_allowed(scene),
    )


def _address_allowed(scene: _Scene) -> bool:
    """The address goes only to the chosen master, once chosen (BRIEF §4.6)."""
    request = scene.request
    return (
        request.status in ("master_chosen", "completed")
        and request.chosen_master_id == scene.profile.id
    )


def header(db: Session, user: User, view: ThreadView, *, lang: str) -> ChatHeader:
    """What the top of the page says. It shows no contact the viewer could not see already: the
    master's as on the response (R-029), the client's only for the chosen master."""
    scene = _scene(db, user, view.request_id, view.master_id)
    request, profile = scene.request, scene.profile
    trades = request_svc.specialty_names(db, [request.id], lang=lang)[request.id]
    if not scene.is_client:
        contact = request_svc.client_contact_for_master(db, user, request.id)
        # That is the contact of whoever was chosen: this thread's master, or nobody.
        ours = contact if request.chosen_master_id == profile.id else None
        return ChatHeader(
            avatar_url=None,
            about=None,
            slug=None,
            phone=ours.phone if ours else None,
            trades=trades,
            response_id=None,
            address=None,
        )
    here = (
        scene.owner is not None
        and is_active(scene.owner)
        and profile.hidden_at is None
        and scene.response.withdrawn_at is None
    )
    choosable = here and request.status == "open" and request.hidden_at is None
    return ChatHeader(
        avatar_url=get_storage().url(profile.avatar_key) if here and profile.avatar_key else None,
        about=profile.headline if here else None,
        slug=profile.slug if here and profile.published_at is not None else None,
        phone=profile.contact_phone if here else None,
        trades=trades,
        response_id=scene.response.id if choosable else None,
        address=request.address if view.can_send_address else None,
    )


def thread_for(db: Session, user: User, request_id: int, master_id: int) -> ThreadView:
    """The thread of this request and master as the user sees it; made on first open.

    `ChatError('not_found')` unless the user is the request's client or that master, and the
    master has responded; a withdrawn master's thread is returned only if it already exists.
    The caller commits (a new thread row).
    """
    scene = _scene(db, user, request_id, master_id)
    if scene.response.withdrawn_at is not None:
        # A withdrawn master keeps an existing thread (read-only) but never starts one.
        thread = db.scalar(
            select(ChatThread).where(
                ChatThread.request_id == request_id, ChatThread.master_id == master_id
            )
        )
        if thread is None:
            raise ChatError("not_found")
        return _view(thread, scene)
    db.execute(
        insert(ChatThread)
        .values(request_id=request_id, master_id=master_id)
        .on_conflict_do_nothing(index_elements=[ChatThread.request_id, ChatThread.master_id])
    )
    thread = db.scalar(
        select(ChatThread).where(
            ChatThread.request_id == request_id, ChatThread.master_id == master_id
        )
    )
    assert thread is not None  # noqa: S101  (inserted or already there)
    return _view(thread, scene)


def existing_thread(db: Session, user: User, request_id: int, master_id: int) -> ThreadView:
    """Like `thread_for`, but never creates the thread: `ChatError('not_found')` if it does not
    exist yet. Polling, sending and the photo route use it, so only opening the page makes one."""
    scene = _scene(db, user, request_id, master_id)
    thread = db.scalar(
        select(ChatThread).where(
            ChatThread.request_id == request_id, ChatThread.master_id == master_id
        )
    )
    if thread is None:
        raise ChatError("not_found")
    return _view(thread, scene)


def thread_view(db: Session, user: User, thread_id: int) -> ThreadView:
    thread, scene = _readable(db, user, thread_id)
    return _view(thread, scene)


def _message_view(message: ChatMessage, user: User, scene: _Scene) -> MessageView:
    from_client = message.sender_id == scene.client.id
    sender = scene.client if from_client else scene.owner
    name = scene.client.name if from_client else scene.profile.display_name
    if sender is None or sender.id != message.sender_id:
        sender, name = None, None  # cannot happen: only the two sides ever send
    hidden = message.hidden_at is not None
    return MessageView(
        id=message.id,
        kind=message.kind,
        mine=message.sender_id == user.id,
        sender_name=_name(sender, name),
        sender_deleted=_gone(sender),
        created_at=message.created_at,
        hidden=hidden,
        text=None if hidden else message.text,
        photo_count=0 if hidden or not message.photo_keys else len(message.photo_keys),
    )


def messages_since(db: Session, user: User, thread_id: int, after_id: int = 0) -> list[MessageView]:
    """Messages oldest first: with `after_id` 0 the newest page, else those after that id."""
    thread, scene = _readable(db, user, thread_id)
    stmt = select(ChatMessage).where(ChatMessage.thread_id == thread.id)
    if after_id > 0:
        rows = list(
            db.scalars(
                stmt.where(ChatMessage.id > after_id).order_by(ChatMessage.id).limit(PAGE_SIZE)
            )
        )
    else:
        rows = list(db.scalars(stmt.order_by(ChatMessage.id.desc()).limit(PAGE_SIZE)))[::-1]
    return [_message_view(m, user, scene) for m in rows]


# A poll every 5 s would otherwise write the thread row every 5 s: the marker is moved only when
# it is this old, or when a message came after it (week 10 review M3, week 11 polish).
READ_MARK_EVERY = timedelta(seconds=30)


def mark_read(db: Session, user: User, thread_id: int, *, now: datetime | None = None) -> bool:
    """The user has seen the thread now (unread marks, the notification throttle).

    Writes only when the stored marker is missing, at least 30 s old, or older than the thread's
    last message, so unread marks and the "read in the last 2 minutes" check stay exact while an
    idle open tab costs no writes. Returns whether it wrote.
    """
    thread, scene = _readable(db, user, thread_id)
    column = ChatThread.client_read_at if scene.is_client else ChatThread.master_read_at
    now = now or utcnow()
    result = db.execute(
        update(ChatThread)
        .where(
            ChatThread.id == thread.id,
            column.is_(None)
            | (column <= now - READ_MARK_EVERY)
            | (ChatThread.last_message_at > column),
        )
        .values({column.key: now})
        .execution_options(synchronize_session=False)
    )
    return bool(result.rowcount)  # type: ignore[attr-defined]


def threads_for_request(db: Session, client: User, request_id: int) -> list[ThreadCard]:
    """The client's threads on their own request, latest activity first."""
    if not is_active(client):
        raise ChatError("not_found")
    request = db.scalar(
        select(JobRequest).where(JobRequest.id == request_id, JobRequest.client_id == client.id)
    )
    if request is None:
        raise ChatError("not_found")
    threads = db.scalars(
        select(ChatThread)
        .where(ChatThread.request_id == request.id)
        .order_by(ChatThread.last_message_at.desc().nulls_last(), ChatThread.id.desc())
    ).all()
    cards: list[ThreadCard] = []
    for thread in threads:
        scene = _scene(db, client, request.id, thread.master_id)
        unread = db.scalar(
            select(
                exists().where(
                    ChatMessage.thread_id == thread.id,
                    ChatMessage.sender_id != client.id,
                    ChatMessage.hidden_at.is_(None),
                    true()
                    if thread.client_read_at is None
                    else ChatMessage.created_at > thread.client_read_at,
                )
            )
        )
        cards.append(
            ThreadCard(
                thread_id=thread.id,
                master_id=thread.master_id,
                master_name=_name(scene.owner, scene.profile.display_name),
                master_deleted=_gone(scene.owner),
                last_message_at=thread.last_message_at,
                unread=bool(unread),
                writable=_read_only_reason(scene) is None,
            )
        )
    return cards


# --- the list of chats ------------------------------------------------------------------------

LIST_LIMIT = 100
PREVIEW = 120  # characters of the last message


def _own_threads(user: User) -> ColumnElement[bool]:
    """Threads of the user's requests and of their master profile. Two lookups, each by an index:
    one condition over both tables would read every thread of the site."""
    as_client = (
        select(ChatThread.id)
        .join(JobRequest, JobRequest.id == ChatThread.request_id)
        .where(JobRequest.client_id == user.id)
    )
    as_master = (
        select(ChatThread.id)
        .join(MasterProfile, MasterProfile.id == ChatThread.master_id)
        .where(MasterProfile.user_id == user.id)
    )
    return ChatThread.id.in_(as_client.union(as_master))


def _news(user: User, read_at: ColumnElement[Any]) -> ColumnElement[bool]:
    """The other side wrote after this side last looked; hidden messages do not count."""
    return (
        exists()
        .where(
            ChatMessage.thread_id == ChatThread.id,
            ChatMessage.sender_id != user.id,
            ChatMessage.hidden_at.is_(None),
            or_(read_at.is_(None), ChatMessage.created_at > read_at),
        )
        .correlate(ChatThread, JobRequest)
    )


def any_unread(user: User) -> ColumnElement[bool]:
    """For the mark on "Chats" in the menu. Every page asks, so each side is a lookup of its own
    (see `_own_threads`)."""
    threads = select(ChatThread.id).where(ChatThread.last_message_at.is_not(None))
    as_client = threads.join(JobRequest, JobRequest.id == ChatThread.request_id).where(
        JobRequest.client_id == user.id, _news(user, ChatThread.client_read_at)
    )
    as_master = threads.join(MasterProfile, MasterProfile.id == ChatThread.master_id).where(
        MasterProfile.user_id == user.id, _news(user, ChatThread.master_read_at)
    )
    return or_(exists(as_client), exists(as_master))


def chats_of(db: Session, user: User, *, lang: str) -> list[ChatListItem]:
    """The user's conversations, as a client and as a master, latest message first. A thread that
    was only opened is left out."""
    if not is_active(user):
        return []
    last_id = (
        select(func.max(ChatMessage.id))
        .where(ChatMessage.thread_id == ChatThread.id)
        .correlate(ChatThread)
        .scalar_subquery()
    )
    read_at = case(
        (JobRequest.client_id == user.id, ChatThread.client_read_at),
        else_=ChatThread.master_read_at,
    )
    rows = db.execute(
        select(ChatThread, ChatMessage, JobRequest, MasterProfile, _news(user, read_at))
        .join(JobRequest, JobRequest.id == ChatThread.request_id)
        .join(MasterProfile, MasterProfile.id == ChatThread.master_id)
        .join(ChatMessage, and_(ChatMessage.thread_id == ChatThread.id, ChatMessage.id == last_id))
        .where(_own_threads(user))
        .order_by(ChatThread.last_message_at.desc().nulls_last(), ChatThread.id.desc())
        .limit(LIST_LIMIT)
    ).all()
    others = {r.client_id for _, _, r, _, _ in rows} | {p.user_id for _, _, _, p, _ in rows}
    accounts = {u.id: u for u in db.scalars(select(User).where(User.id.in_(others - {None})))}
    trades = request_svc.specialty_names(db, [r.id for _, _, r, _, _ in rows], lang=lang)
    storage = get_storage()
    found = []
    for thread, message, request, profile, unread in rows:
        is_client = request.client_id == user.id
        other = accounts.get(profile.user_id if is_client else request.client_id)
        name = profile.display_name if is_client else (other.name if other else None)
        hidden = message.hidden_at is not None
        shown = is_client and not _gone(other) and profile.hidden_at is None
        found.append(
            ChatListItem(
                request_id=thread.request_id,
                master_id=thread.master_id,
                other_name=_name(other, name),
                other_deleted=_gone(other),
                avatar_url=storage.url(profile.avatar_key)
                if shown and profile.avatar_key
                else None,
                specialties=trades[request.id],
                last_message_at=thread.last_message_at or message.created_at,
                kind=message.kind,
                mine=message.sender_id == user.id,
                hidden=hidden,
                text=None if hidden or message.text is None else message.text[:PREVIEW],
                unread=unread,
            )
        )
    return found


def photo_url(
    db: Session,
    storage: Storage,
    user: User,
    thread_id: int,
    message_id: int,
    index: int,
    *,
    thumb: bool = False,
) -> str:
    """Where photo `index` (0-based) of a message is, for one of the thread's two sides only.

    Chat photos sit in the public bucket under unguessable keys and are never linked outside
    the thread (builder-check answer); the page reaches them only through this check.
    """
    thread, _ = _readable(db, user, thread_id)
    message = db.scalar(
        select(ChatMessage).where(ChatMessage.id == message_id, ChatMessage.thread_id == thread.id)
    )
    keys = message.photo_keys if message is not None and message.hidden_at is None else None
    if not keys or not 0 <= index < len(keys):
        raise ChatError("not_found")
    key = str(keys[index])
    return storage.url(new_key("c", thumb_of=key) if thumb else key)


def reportable_message(db: Session, user: User, message_id: int) -> ChatThread | None:
    """The thread of a message this user may report (they see it in their thread), else None."""
    message = db.get(ChatMessage, message_id)
    if message is None or message.hidden_at is not None:
        return None
    try:
        thread, _ = _readable(db, user, message.thread_id)
    except ChatError:
        return None
    return thread


# --- sending ----------------------------------------------------------------------------------


def clean_text(raw: str | None) -> str:
    value = (raw or "").replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not value or len(value) > MAX_TEXT:
        raise ChatError("text")
    return value


def _add(
    db: Session,
    user: User,
    thread: ChatThread,
    kind: str,
    *,
    text: str | None = None,
    photo_keys: list[str] | None = None,
) -> ChatMessage:
    message = ChatMessage(
        thread_id=thread.id, sender_id=user.id, kind=kind, text=text, photo_keys=photo_keys
    )
    db.add(message)
    db.flush()
    now = utcnow()
    db.execute(
        update(ChatThread)
        .where(ChatThread.id == thread.id)
        .values(last_message_at=func.greatest(func.coalesce(ChatThread.last_message_at, now), now))
        .execution_options(synchronize_session=False)
    )
    db.refresh(thread, ["last_message_at"])
    jobs.enqueue(
        db, "chat_message", {"message_id": message.id}, dedupe_key=f"chat_message:{message.id}"
    )
    return message


def send_text(db: Session, user: User, thread_id: int, text: str) -> ChatMessage:
    body = clean_text(text)
    thread, _ = _writable(db, user, thread_id, lock=True)
    return _add(db, user, thread, "text", text=body)


def send_address(db: Session, user: User, thread_id: int, address: str) -> ChatMessage:
    """The client sends the address ("Отправить адрес") to the chosen master only. The page
    offers the request's own; what is sent is what the client saw and could correct."""
    thread, scene = _writable(db, user, thread_id, lock=True)
    if not scene.is_client or not _address_allowed(scene):
        raise ChatError("address")
    body = address.replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not body or len(body) > request_svc.MAX_ADDRESS:
        raise ChatError("address_text")
    return _add(db, user, thread, "address", text=body)


def send_photos(
    db: Session, storage: Storage, user: User, thread_id: int, files: list[bytes]
) -> ChatMessage:
    """One message with 1-4 photos through the portfolio pipeline; all or nothing.

    The rules are checked before the heavy work and again under the lock. A storage or database
    failure removes every file this call wrote and propagates; after a failed commit the caller
    removes them (`photo_files`).
    """
    if not 1 <= len(files) <= MAX_PHOTOS:
        raise ChatError("photos")
    _writable(db, user, thread_id, lock=False)  # cheap checks before the image work
    processed = []
    for number, data in enumerate(files, start=1):
        try:
            processed.append(process_portfolio(data))
        except ImageError as exc:
            raise ChatError("image", image_code=exc.code, file_number=number) from None
    thread, _ = _writable(db, user, thread_id, lock=True)
    written: list[str] = []
    try:
        keys: list[str] = []
        for full, thumb in processed:
            key = new_key("c")
            storage.put(key, full.data, "image/webp")
            written.append(key)
            thumb_key = new_key("c", thumb_of=key)
            storage.put(thumb_key, thumb.data, "image/webp")
            written.append(thumb_key)
            keys.append(key)
        return _add(db, user, thread, "photo", photo_keys=keys)
    except BaseException:
        for written_key in written:
            with contextlib.suppress(Exception):  # cleanup must not hide the original error
                storage.delete(written_key)
        raise


def photo_files(message: ChatMessage) -> list[str]:
    """Every storage key of a photo message (full and thumbnail), for cleanup."""
    keys = [str(k) for k in message.photo_keys or []]
    return [k for key in keys for k in (key, new_key("c", thumb_of=key))]
