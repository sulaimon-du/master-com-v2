"""Moderation (spec Part 1): what an admin may do, and the read side of the admin screens.

Every write locks its target row, checks it is still in the state the admin saw (a second click
or a second admin gets "stale", shown as a friendly 409), changes it through the same rules as
the rest of the site (search index, sessions, rating) and logs one `admin_actions` row per
change — all in the caller's transaction. Callers commit.

Visibility needs no extra work here: search, SEO pages, the sitemap, the feed's master matching
and the home block all go through `search._visible` (the feed through `_visible_owned`), which
checks `hidden_at` and the owner's `blocked_at` directly, on top of the `master_search.is_visible`
flag refreshed below.

R-026 #13 (spec): blocking a master or hiding their profile does not change `responses_count`
of open requests; the client's list already leaves such responders out.
"""

from datetime import timedelta
from typing import Any, Literal

from sqlalchemy import Select, func, or_, select
from sqlalchemy.orm import Session

from app.core.time import utcnow
from app.models import (
    AdminAction,
    Category,
    ChatMessage,
    ChatThread,
    City,
    Complaint,
    DataRemovalRequest,
    District,
    JobRequest,
    MasterProfile,
    PlaceSynonym,
    Review,
    Specialty,
    SpecialtySynonym,
    User,
)
from app.schemas.admin import (
    ActionRow,
    CategoryCount,
    ComplaintPage,
    ComplaintRow,
    Dashboard,
    MessageDetail,
    ProfileDetail,
    ReferenceCounts,
    RequestDetail,
    ReviewDetail,
    UserDetail,
    UserPage,
    UserRow,
)
from app.services import auth, cache, chat, file_cleanup, jobs, masters, rate_limit, reviews
from app.services.search_index import refresh_search, refresh_search_for_user
from app.services.storage import new_key

PAGE_SIZE = 20
RECENT_ACTIONS = 20
MAX_NOTE = 1000
LABEL_MAX = 120

ModerationCode = Literal["not_found", "stale", "protected", "no_owner", "bad_input", "claimed"]
ComplaintStatus = Literal["resolved", "dismissed"]
Also = Literal["hide", "block"]


class ModerationError(Exception):
    """`not_found` → 404; `stale`, `protected`, `no_owner`, `claimed` → 409; `bad_input` → 422.

    `claimed`: a removal request whose imported profile was claimed meanwhile (Task 10)."""

    def __init__(self, code: ModerationCode) -> None:
        super().__init__(code)
        self.code = code


# --- audit log --------------------------------------------------------------------------------


def log(
    db: Session,
    admin: User | None,
    action: str,
    target_type: str,
    target_id: int,
    note: str | None = None,
    *,
    public: bool = True,
) -> AdminAction:
    """One audit row; `admin=None` is a system action (an automatic hide). Every moderation
    write logs, so this is also where the public caches are told to drop at commit — unless
    `public=False`: the change shows on no public page (a chat message)."""
    row = AdminAction(
        admin_id=admin.id if admin is not None else None,
        action=action,
        target_type=target_type,
        target_id=target_id,
        note=note,
    )
    db.add(row)
    db.flush()
    if public:
        cache.clear_after_commit(db)
    return row


def clean_note(note: str | None) -> str | None:
    value = (note or "").strip() or None
    # Postgres text cannot hold NUL; refuse it like any other bad note.
    if value is not None and (len(value) > MAX_NOTE or "\x00" in value):
        raise ModerationError("bad_input")
    return value


def _locked[T](db: Session, model: type[T], target_id: int) -> T:
    row = db.get(model, target_id, with_for_update=True, populate_existing=True)
    if row is None:
        raise ModerationError("not_found")
    return row


# --- users ------------------------------------------------------------------------------------


def block_user(db: Session, admin: User, user_id: int, note: str | None = None) -> User:
    """Block the account: every session of both kinds ends, the profile leaves search."""
    note = clean_note(note)
    user = _locked(db, User, user_id)
    if user.is_admin or user.id == admin.id:
        raise ModerationError("protected")  # admin rights are removed with the CLI only
    if user.blocked_at is not None:
        raise ModerationError("stale")
    auth.block_user(db, user)
    log(db, admin, "block_user", "user", user.id, note)
    return user


def unblock_user(db: Session, admin: User, user_id: int, note: str | None = None) -> User:
    note = clean_note(note)
    user = _locked(db, User, user_id)
    if user.blocked_at is None:
        raise ModerationError("stale")
    user.blocked_at = None
    db.flush()
    refresh_search_for_user(db, user)
    log(db, admin, "unblock_user", "user", user.id, note)
    return user


# --- content ----------------------------------------------------------------------------------


def hide_profile(
    db: Session,
    admin: User | None,
    profile_id: int,
    note: str | None = None,
    *,
    action: str = "hide_profile",
) -> MasterProfile:
    """Hide at once from every public list; `published_at` is kept for the unhide.

    `admin=None` with an `action` such as `auto_hide_wrong_number` is the system hiding a profile
    on its own (spec: a wrong-number complaint or a removal request on an unclaimed profile)."""
    note = clean_note(note)
    profile = _locked(db, MasterProfile, profile_id)
    if profile.hidden_at is not None:
        raise ModerationError("stale")
    profile.hidden_at = utcnow()
    db.flush()
    refresh_search(db, profile)
    log(db, admin, action, "master_profile", profile.id, note)
    return profile


# Audit week 12 A6: a guest's "Remove my data" and any account's `wrong_number` complaint hide an
# unclaimed profile at once (R-016). Past this many automatic hides a day, site-wide, new ones
# wait for an admin instead (the request or complaint is still stored and alerted), so a script
# cannot wipe the imported catalogue in one night.
AUTO_HIDE_DAILY_CAP = 20
AUTO_HIDE_WINDOW = timedelta(days=1)


def auto_hide_profile(db: Session, profile_id: int, note: str, *, action: str) -> bool:
    """The system hides a profile on its own (`action` names why), within the daily cap.

    True if this call hid it. An already hidden profile is left as it is and uses none of the
    cap. Over the cap nothing is hidden and the admins get one alert a day saying so. The
    caller holds the import lock and the profile row (complaints and removal requests do)."""
    profile = _locked(db, MasterProfile, profile_id)
    if profile.hidden_at is not None:
        return False
    if not rate_limit.allow(
        db, "auto_hide", "site", limit=AUTO_HIDE_DAILY_CAP, window=AUTO_HIDE_WINDOW
    ):
        day = utcnow().date().isoformat()
        jobs.enqueue(
            db,
            "admin_alert",
            {"auto_hide_cap_day": day},
            dedupe_key=f"admin_alert:auto_hide_cap:{day}",
        )
        return False
    hide_profile(db, None, profile.id, note, action=action)
    return True


def unhide_profile(
    db: Session, admin: User, profile_id: int, note: str | None = None
) -> MasterProfile:
    note = clean_note(note)
    profile = _locked(db, MasterProfile, profile_id)
    if profile.hidden_at is None:
        raise ModerationError("stale")
    profile.hidden_at = None
    db.flush()
    if profile.user_id is not None:
        # The owner may have edited while hidden (that clears `published_at`): publish again
        # if the profile is complete. An unclaimed profile keeps its imported state as it is.
        masters.refresh_publication(db, profile)
    else:
        refresh_search(db, profile)
    log(db, admin, "unhide_profile", "master_profile", profile.id, note)
    return profile


def hide_request(db: Session, admin: User, request_id: int, note: str | None = None) -> JobRequest:
    note = clean_note(note)
    request = _locked(db, JobRequest, request_id)
    if request.hidden_at is not None:
        raise ModerationError("stale")
    request.hidden_at = utcnow()
    db.flush()
    log(db, admin, "hide_request", "request", request.id, note)
    return request


def unhide_request(
    db: Session, admin: User, request_id: int, note: str | None = None
) -> JobRequest:
    note = clean_note(note)
    request = _locked(db, JobRequest, request_id)
    if request.hidden_at is None:
        raise ModerationError("stale")
    request.hidden_at = None
    db.flush()
    log(db, admin, "unhide_request", "request", request.id, note)
    return request


def hide_review(db: Session, admin: User, review_id: int, note: str | None = None) -> Review:
    note = clean_note(note)
    review = _locked(db, Review, review_id)
    if review.hidden_at is not None:
        raise ModerationError("stale")
    review.hidden_at = utcnow()
    db.flush()
    reviews.recompute(db, review.master_id)
    log(db, admin, "hide_review", "review", review.id, note)
    return review


def unhide_review(db: Session, admin: User, review_id: int, note: str | None = None) -> Review:
    note = clean_note(note)
    review = _locked(db, Review, review_id)
    if review.hidden_at is None:
        raise ModerationError("stale")
    review.hidden_at = None
    db.flush()
    reviews.recompute(db, review.master_id)
    log(db, admin, "unhide_review", "review", review.id, note)
    return review


def hide_message(db: Session, admin: User, message_id: int, note: str | None = None) -> ChatMessage:
    """Both sides then see "Сообщение скрыто модератором". The text is kept (the moderation
    record); a photo message's files are deleted after the commit (audit week 12 A3: the bucket
    is public, so a hidden photo must not stay at its URL). Unhiding brings the message back
    without its photos."""
    note = clean_note(note)
    message = _locked(db, ChatMessage, message_id)
    if message.hidden_at is not None:
        raise ModerationError("stale")
    message.hidden_at = utcnow()
    db.flush()
    if message.photo_keys:
        file_cleanup.delete_after_commit(db, "chat photo", chat.photo_files(message))
    log(db, admin, "hide_message", "chat_message", message.id, note, public=False)
    return message


def unhide_message(
    db: Session, admin: User, message_id: int, note: str | None = None
) -> ChatMessage:
    note = clean_note(note)
    message = _locked(db, ChatMessage, message_id)
    if message.hidden_at is None:
        raise ModerationError("stale")
    message.hidden_at = None
    db.flush()
    log(db, admin, "unhide_message", "chat_message", message.id, note, public=False)
    return message


# --- complaints -------------------------------------------------------------------------------


def _target(complaint: Complaint) -> tuple[str, int]:
    if complaint.master_profile_id is not None:
        return "master_profile", complaint.master_profile_id
    if complaint.request_id is not None:
        return "request", complaint.request_id
    if complaint.review_id is not None:
        return "review", complaint.review_id
    assert complaint.chat_message_id is not None  # noqa: S101  (CHECK one_target)
    return "chat_message", complaint.chat_message_id


def _target_owner_id(db: Session, target_type: str, target_id: int) -> int | None:
    if target_type == "master_profile":
        return db.scalar(select(MasterProfile.user_id).where(MasterProfile.id == target_id))
    if target_type == "request":
        return db.scalar(select(JobRequest.client_id).where(JobRequest.id == target_id))
    if target_type == "chat_message":
        return db.scalar(select(ChatMessage.sender_id).where(ChatMessage.id == target_id))
    return db.scalar(select(Review.author_id).where(Review.id == target_id))


_HIDE = {
    "master_profile": hide_profile,
    "request": hide_request,
    "review": hide_review,
    "chat_message": hide_message,
}


def resolve_complaint(
    db: Session,
    admin: User,
    complaint_id: int,
    status: ComplaintStatus,
    note: str | None = None,
    also: Also | None = None,
) -> Complaint:
    """Close an open complaint; with `also`, hide its target or block the target's owner too.

    A target that is already hidden, or an owner already blocked, is left as it is (the
    complaint still closes); each change made is logged on its own row.
    """
    if status not in ("resolved", "dismissed") or also not in (None, "hide", "block"):
        raise ModerationError("bad_input")
    if status == "dismissed" and also is not None:
        raise ModerationError("bad_input")  # dismissing means nothing was wrong
    note = clean_note(note)
    complaint = _locked(db, Complaint, complaint_id)
    if complaint.status != "open":
        raise ModerationError("stale")
    target_type, target_id = _target(complaint)
    if also == "hide":
        try:
            _HIDE[target_type](db, admin, target_id, note)
        except ModerationError as exc:
            if exc.code != "stale":
                raise
    elif also == "block":
        owner_id = _target_owner_id(db, target_type, target_id)
        if owner_id is None:
            raise ModerationError("no_owner")
        try:
            block_user(db, admin, owner_id, note)
        except ModerationError as exc:
            if exc.code != "stale":
                raise
    complaint.status = status
    complaint.resolved_by_id = admin.id
    complaint.resolved_at = utcnow()
    complaint.resolution_note = note
    db.flush()
    action = "resolve_complaint" if status == "resolved" else "dismiss_complaint"
    log(db, admin, action, "complaint", complaint.id, note)
    if status == "dismissed":
        _undo_wrong_number_hide(db, admin, complaint, note)
    return complaint


def _undo_wrong_number_hide(
    db: Session, admin: User, complaint: Complaint, note: str | None
) -> None:
    """A dismissed `wrong_number` complaint lifts its own automatic hide, so a false report
    does not hide an imported profile for good (see `undo_auto_hide`)."""
    if complaint.reason != "wrong_number" or complaint.master_profile_id is None:
        return
    undo_auto_hide(db, admin, complaint.master_profile_id, note, except_complaint=complaint.id)


def undo_auto_hide(
    db: Session,
    admin: User,
    profile_id: int,
    note: str | None,
    *,
    except_complaint: int | None = None,
) -> None:
    """Unhide a profile the system hid on its own once no reason for the hide is left. Only
    when the profile is still hidden, the latest hide of it was automatic (any of
    `AUTO_HIDES`; an admin's hide always wins), and nothing still asks for the hide: no
    other open `wrong_number` complaint about it and no pending removal request.

    Any automatic hide counts, not only the caller's own: the second of two automatic reasons
    finds the profile already hidden and logs nothing, so its own hide never shows up last."""
    profile = db.get(MasterProfile, profile_id)
    if profile is None or profile.hidden_at is None:
        return
    last_hide = db.scalar(
        select(AdminAction.action)
        .where(
            AdminAction.target_type == "master_profile",
            AdminAction.target_id == profile_id,
            AdminAction.action.in_(("hide_profile", *AUTO_HIDES)),
        )
        .order_by(AdminAction.id.desc())
        .limit(1)
    )
    if last_hide not in AUTO_HIDES:
        return
    still_open = db.scalar(
        select(Complaint.id).where(
            Complaint.master_profile_id == profile_id,
            Complaint.reason == "wrong_number",
            Complaint.status == "open",
            Complaint.id != (except_complaint or 0),
        )
    )
    still_pending = db.scalar(
        select(DataRemovalRequest.id).where(
            DataRemovalRequest.master_id == profile_id, DataRemovalRequest.status == "pending"
        )
    )
    if still_open is None and still_pending is None:
        unhide_profile(db, admin, profile_id, note)


# --- read side: dashboard ---------------------------------------------------------------------


def target_url(target_type: str, target_id: int) -> str | None:
    return {
        "user": f"/admin/users/{target_id}",
        "master_profile": f"/admin/profiles/{target_id}",
        "request": f"/admin/requests/{target_id}",
        "review": f"/admin/reviews/{target_id}",
        "chat_message": f"/admin/messages/{target_id}",
        "removal_request": "/admin/removals",
        "import_batch": f"/admin/imports/{target_id}",
        "profile_claim": "/admin/claims",
        "support_thread": f"/admin/support/{target_id}",
    }.get(target_type)


# The hides the system makes on its own (Tasks 4 and 10); only these are ever undone by it.
AUTO_HIDES = ("auto_hide_wrong_number", "auto_hide_removal_request")
# Action names the system logs without an admin; each has an admin.action label. Week 11: a
# claim approved because the phones matched, and the claimant's disposable draft it deleted
# (`delete_draft`, logged by the admin too when they approve).
SYSTEM_ACTIONS = (*AUTO_HIDES, "auto_approve_claim", "delete_draft")


def _display(user: User | None) -> str:
    if user is None or user.deleted_at is not None:
        return ""
    return user.name or user.email or f"#{user.id}"


def dashboard(db: Session) -> Dashboard:
    open_complaints = db.scalar(
        select(func.count()).select_from(Complaint).where(Complaint.status == "open")
    )
    pending_removals = db.scalar(
        select(func.count())
        .select_from(DataRemovalRequest)
        .where(DataRemovalRequest.status == "pending")
    )
    rows = db.execute(
        select(AdminAction, User)
        .outerjoin(User, User.id == AdminAction.admin_id)
        .order_by(AdminAction.created_at.desc(), AdminAction.id.desc())
        .limit(RECENT_ACTIONS)
    ).all()
    return Dashboard(
        open_complaints=open_complaints or 0,
        pending_removals=pending_removals or 0,
        actions=[
            ActionRow(
                created_at=a.created_at,
                admin_name=_display(u) if a.admin_id is not None else None,
                action=a.action,
                target_type=a.target_type,
                target_id=a.target_id,
                target_url=target_url(a.target_type, a.target_id),
                note=a.note,
            )
            for a, u in rows
        ],
    )


# --- read side: complaints --------------------------------------------------------------------


def _clip(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= LABEL_MAX else text[: LABEL_MAX - 1].rstrip() + "…"


def _complaint_row(db: Session, complaint: Complaint, reporter: User | None) -> ComplaintRow:
    target_type, target_id = _target(complaint)
    hidden = False
    can_block = True
    if target_type == "master_profile":
        profile = db.get(MasterProfile, target_id)
        assert profile is not None  # noqa: S101  (FK, cascade)
        label = profile.display_name
        hidden = profile.hidden_at is not None
        can_block = profile.user_id is not None
    elif target_type == "request":
        request = db.get(JobRequest, target_id)
        assert request is not None  # noqa: S101  (FK)
        label = _clip(request.description)
        hidden = request.hidden_at is not None
    elif target_type == "review":
        review = db.get(Review, target_id)
        assert review is not None  # noqa: S101  (FK)
        label = f"{review.rating}★ {_clip(review.text)}"
        hidden = review.hidden_at is not None
    else:
        message = db.get(ChatMessage, target_id)
        assert message is not None  # noqa: S101  (FK, cascade)
        # The reported words, so the admin can judge them; never an address or a photo key.
        label = _clip(message.text) if message.kind == "text" and message.text else f"#{message.id}"
        hidden = message.hidden_at is not None
    url = target_url(target_type, target_id)
    return ComplaintRow(
        id=complaint.id,
        created_at=complaint.created_at,
        reason=complaint.reason,
        text=complaint.text,
        reporter_name=_display(reporter),
        target_type=target_type,
        target_label=label,
        target_url=url,
        target_hidden=hidden,
        can_block=can_block,
    )


def complaint_row(db: Session, complaint_id: int) -> ComplaintRow | None:
    complaint = db.get(Complaint, complaint_id)
    if complaint is None:
        return None
    return _complaint_row(db, complaint, db.get(User, complaint.reporter_id))


def open_complaints(db: Session, page: int = 1) -> ComplaintPage:
    """Open complaints, oldest first, `PAGE_SIZE` a page."""
    page = max(page, 1)
    total = (
        db.scalar(select(func.count()).select_from(Complaint).where(Complaint.status == "open"))
        or 0
    )
    rows = db.execute(
        select(Complaint, User)
        .join(User, User.id == Complaint.reporter_id)
        .where(Complaint.status == "open")
        .order_by(Complaint.created_at, Complaint.id)
        .offset((page - 1) * PAGE_SIZE)
        .limit(PAGE_SIZE + 1)
    ).all()
    return ComplaintPage(
        items=[_complaint_row(db, c, u) for c, u in rows[:PAGE_SIZE]],
        page=page,
        has_next=len(rows) > PAGE_SIZE,
        total=total,
    )


# --- read side: users -------------------------------------------------------------------------


def _like(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _user_row(user: User) -> UserRow:
    return UserRow(
        id=user.id,
        name=user.name,
        email=user.email,
        phone=user.phone,
        created_at=user.created_at,
        blocked=user.blocked_at is not None,
        deleted=user.deleted_at is not None,
        is_admin=user.is_admin,
    )


def search_users(db: Session, q: str = "", page: int = 1) -> UserPage:
    """Accounts whose email or name contains `q`, or whose phone contains its digits."""
    q = q.replace("\x00", "").strip()[:100]  # Postgres text cannot hold NUL
    page = max(page, 1)
    stmt: Select[Any] = select(User)
    if q:
        pattern = _like(q)
        found = [User.email.ilike(pattern, escape="\\"), User.name.ilike(pattern, escape="\\")]
        digits = "".join(ch for ch in q if ch.isascii() and ch.isdigit())
        if len(digits) >= 3:
            found.append(User.phone.contains(digits, autoescape=True))
        stmt = stmt.where(or_(*found))
    users = list(
        db.scalars(
            stmt.order_by(User.id.desc()).offset((page - 1) * PAGE_SIZE).limit(PAGE_SIZE + 1)
        )
    )
    return UserPage(
        items=[_user_row(u) for u in users[:PAGE_SIZE]],
        q=q,
        page=page,
        has_next=len(users) > PAGE_SIZE,
    )


def _count(db: Session, model: Any, *where: Any) -> int:
    return db.scalar(select(func.count()).select_from(model).where(*where)) or 0


def user_detail(db: Session, user_id: int) -> UserDetail | None:
    user = db.get(User, user_id)
    if user is None:
        return None
    return UserDetail(
        **_user_row(user).model_dump(),
        profile_id=db.scalar(select(MasterProfile.id).where(MasterProfile.user_id == user.id)),
        requests_count=_count(db, JobRequest, JobRequest.client_id == user.id),
        reviews_count=_count(db, Review, Review.author_id == user.id),
        complaints_filed=_count(db, Complaint, Complaint.reporter_id == user.id),
    )


# --- read side: content -----------------------------------------------------------------------


def profile_detail(db: Session, profile_id: int) -> ProfileDetail | None:
    profile = db.get(MasterProfile, profile_id)
    if profile is None:
        return None
    owner = db.get(User, profile.user_id) if profile.user_id is not None else None
    return ProfileDetail(
        id=profile.id,
        slug=profile.slug,
        display_name=profile.display_name,
        headline=profile.headline,
        origin=profile.origin,
        owner_id=profile.user_id,
        owner_name=_display(owner) or None,
        published=profile.published_at is not None,
        hidden=profile.hidden_at is not None,
        reviews_count=profile.reviews_count,
    )


def request_detail(db: Session, request_id: int) -> RequestDetail | None:
    request = db.get(JobRequest, request_id)
    if request is None:
        return None
    chosen = db.get(MasterProfile, request.direct_master_id) if request.direct_master_id else None
    return RequestDetail(
        id=request.id,
        client_id=request.client_id,
        client_name=_display(db.get(User, request.client_id)) or None,
        status=request.status,
        close_reason=request.close_reason,
        description=request.description,
        created_at=request.created_at,
        hidden=request.hidden_at is not None,
        direct=request.direct_only,
        direct_master_id=request.direct_master_id,
        direct_master_name=chosen.display_name if chosen is not None else None,
    )


def review_detail(db: Session, review_id: int) -> ReviewDetail | None:
    review = db.get(Review, review_id)
    if review is None:
        return None
    master = db.get(MasterProfile, review.master_id)
    assert master is not None  # noqa: S101  (FK)
    return ReviewDetail(
        id=review.id,
        request_id=review.request_id,
        master_id=review.master_id,
        master_name=master.display_name,
        author_id=review.author_id,
        author_name=_display(db.get(User, review.author_id)) or None,
        rating=review.rating,
        text=review.text,
        master_reply=review.master_reply,
        created_at=review.created_at,
        hidden=review.hidden_at is not None,
    )


def _first_name(user: User | None) -> str | None:
    if user is None or user.deleted_at is not None or not user.name:
        return None
    return user.name.split()[0]


def message_detail(db: Session, message_id: int) -> MessageDetail | None:
    message = db.get(ChatMessage, message_id)
    if message is None:
        return None
    thread = db.get(ChatThread, message.thread_id)
    assert thread is not None  # noqa: S101  (FK, cascade)
    request = db.get(JobRequest, thread.request_id)
    master = db.get(MasterProfile, thread.master_id)
    assert request is not None and master is not None  # noqa: S101  (FK, cascade)
    owner = db.get(User, master.user_id) if master.user_id is not None else None
    return MessageDetail(
        id=message.id,
        kind=message.kind,
        text=message.text if message.kind == "text" else None,
        photo_count=len(message.photo_keys or []),
        request_id=request.id,
        master_id=master.id,
        client_id=request.client_id,
        client_first_name=_first_name(db.get(User, request.client_id)),
        master_user_id=master.user_id,
        master_first_name=_first_name(owner),
        from_client=message.sender_id == request.client_id,
        created_at=message.created_at,
        hidden=message.hidden_at is not None,
    )


def message_photo_key(
    db: Session, message_id: int, index: int, *, thumb: bool = False
) -> str | None:
    """The storage key of photo `index` (0-based) of a chat message, for the admin only; hidden
    messages included, so the moderator can judge what was reported. Read-only: not logged."""
    message = db.get(ChatMessage, message_id)
    keys = message.photo_keys if message is not None and message.kind == "photo" else None
    if not keys or not 0 <= index < len(keys):
        return None
    key = str(keys[index])
    return new_key("c", thumb_of=key) if thumb else key


# --- read side: reference data ----------------------------------------------------------------


def reference_counts(db: Session, *, lang: str) -> ReferenceCounts:
    per_category = db.execute(
        select(Category, func.count(Specialty.id))
        .outerjoin(Specialty, Specialty.category_id == Category.id)
        .group_by(Category.id)
        .order_by(Category.sort_order, Category.id)
    ).all()
    return ReferenceCounts(
        categories=_count(db, Category),
        specialties=_count(db, Specialty),
        specialty_synonyms=_count(db, SpecialtySynonym),
        cities=_count(db, City),
        districts=_count(db, District),
        place_synonyms=_count(db, PlaceSynonym),
        by_category=[
            CategoryCount(
                name=(c.name_tg if lang == "tg" else c.name_ru) or c.name_ru,
                is_active=c.is_active,
                specialties=n,
            )
            for c, n in per_category
        ],
    )
