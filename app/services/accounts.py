"""«Удалить аккаунт»: a user deletes their own account (spec Part 1; builder answers 1, 3, 4, 7
and 11; BRIEF §7; Review Focus 2).

One transaction, in the shared lock order: `imports.lock`, then the user's master profile, then
every request of the user as a client (by id), then the user row. Chat locks request → profile
→ users, so the requests must come before the user, or the two deadlock (review I1). A profile
`masters.create_profile` committed while this waited for the user row is looked up again after
it (review M5). Afterwards nothing personal of the user is left in any row:

- `users`: name, email, password, phone, Telegram and Google ids are cleared and `deleted_at`
  is set; the row stays so reviews, chats and requests keep their links and show «Удалённый
  пользователь». Sessions (site and admin), one-time tokens, Google flows and claims, Telegram
  sign-ins, notification switches, the user's «Это я» claims and support threads (also those
  asked as a guest with the account's email) are deleted;
  the admins' notes on those claims are blanked in the audit log, whose rows stay (R-030).
- Master profile (answer 3): deleted with its portfolio, areas, specialties and search row if
  it has no responses, reviews, chat threads and was never chosen; otherwise anonymised —
  an empty name, a random slug, no texts, contacts, avatar, source link, portfolio, areas or
  specialties; unpublished and hidden — so other people's reviews and requests stay whole
  (their responses stay, without the message). Pages call it «Удалённый пользователь» in the
  viewer's language, from the owner's `deleted_at`. "Remove my data" requests about the
  profile lose their contact and message. Before that the HMACs of the verified phone and
  (for a claimed import) the source URL, as stored if it no longer canonicalises, go to the
  import blocklist (answer 4); without BLOCKLIST_SECRET the deletion is refused
  ("try later") and the admins are alerted.
- Requests (answer 3): `open` and `master_chosen` ones are cancelled as the client would
  (`client_cancelled`; the chosen master is told); on every request the address, the client
  phone and the photos are removed. The address messages the client sent in chats go too (they
  repeat the address); their other chat messages and photos stay, as the other side's history.
- Reviews they wrote stay, anonymous (BRIEF §7).

Admins are refused: their admin rights must be revoked first. Files (avatar, portfolio and
request photos) are deleted by the caller after the commit, best effort (answer 11).
"""

import logging
import secrets
from dataclasses import dataclass, field
from typing import Literal

from sqlalchemy import delete, exists, or_, select, update
from sqlalchemy.orm import Session

from app.core.time import utcnow
from app.models import (
    AdminAction,
    AuthSession,
    AuthToken,
    ChatMessage,
    ChatThread,
    DataRemovalRequest,
    GoogleClaim,
    Job,
    JobRequest,
    JobResponse,
    MasterArea,
    MasterProfile,
    MasterService,
    MasterSpecialty,
    NotificationPref,
    OAuthFlow,
    PortfolioCollection,
    PortfolioPhoto,
    ProfileClaim,
    RequestPhoto,
    Review,
    SupportMessage,
    SupportThread,
    TelegramSignin,
    User,
)
from app.services import cache, imports, jobs, search_index
from app.services import requests as request_svc
from app.services.auth import is_active
from app.services.storage import Storage, StorageError

log = logging.getLogger(__name__)

AccountCode = Literal["inactive", "admin", "try_later"]
FileKind = Literal["avatar", "portfolio", "request"]

# The name of an anonymised master profile (the column is NOT NULL). Pages never show it: they
# render `chat.deleted_user` (or `admin.deleted_user`) from the owner's `deleted_at`, in the
# viewer's language (review M3).
DELETED_NAME = ""


class AccountError(Exception):
    """`inactive` → 403 (already deleted or blocked); `admin` → 403 (revoke the admin first);
    `try_later` → 503 (BLOCKLIST_SECRET is missing; the admins were alerted, and the caller
    commits that alert)."""

    def __init__(self, code: AccountCode) -> None:
        super().__init__(code)
        self.code = code


@dataclass
class DeletedFiles:
    """Storage keys whose rows the deletion removed, by kind; `remove()` after the commit."""

    storage: Storage
    keys: dict[FileKind, list[str]] = field(default_factory=dict)

    def add(self, kind: FileKind, *keys: str | None) -> None:
        self.keys.setdefault(kind, []).extend(k for k in keys if k)

    def count(self) -> int:
        return sum(len(v) for v in self.keys.values())

    def remove(self) -> int:
        """Delete every file, best effort; a failure is logged with the kind only (never the
        key or the user). Returns how many could not be deleted (the weekly orphan sweep is a
        followup)."""
        failed = 0
        for kind, keys in self.keys.items():
            for key in keys:
                try:
                    self.storage.delete(key)
                except (StorageError, OSError, ValueError):
                    failed += 1
                    log.warning("account deletion: could not delete a %s file", kind)
        return failed


# --- checks -----------------------------------------------------------------------------------


def refusal(user: User) -> AccountCode | None:
    """Why this account cannot be deleted right now (shown on the confirmation page)."""
    if not is_active(user):
        return "inactive"
    if user.is_admin:
        return "admin"
    return None


def _profile_in_use(db: Session, profile: MasterProfile) -> bool:
    """Builder answer 3: other people's history points at the profile, so it is anonymised,
    not deleted."""
    if profile.reviews_count or profile.completed_requests_count:
        return True
    used = select(
        or_(
            exists().where(JobResponse.master_id == profile.id),
            exists().where(Review.master_id == profile.id),
            exists().where(ChatThread.master_id == profile.id),
            exists().where(JobRequest.chosen_master_id == profile.id),
        )
    )
    return bool(db.scalar(used))


def _verified_phone(user: User) -> str | None:
    return user.phone if user.phone is not None and user.phone_verified_at is not None else None


def _alert_secret_missing(db: Session, user: User) -> None:
    jobs.enqueue(
        db,
        "admin_alert",
        {"deletion_user_id": user.id},
        dedupe_key=f"admin_alert:deletion:{user.id}:{utcnow().date().isoformat()}",
    )


def _blocklist(db: Session, user: User, profile: MasterProfile) -> None:
    """Answer 4: scraping must never bring the person back."""
    values = [("phone", _verified_phone(user))]
    if profile.origin == "import" and profile.claimed_at is not None:
        values.append(("source_url", profile.source_url))
    for kind, value in values:
        # A stored value that no longer canonicalises is blocklisted as it is (never skipped).
        imports.block(db, kind, value, raw_fallback=True)


# --- the master profile -----------------------------------------------------------------------


def _portfolio_keys(db: Session, profile: MasterProfile) -> list[str]:
    rows = db.execute(
        select(PortfolioPhoto.storage_key, PortfolioPhoto.thumb_key)
        .join(PortfolioCollection, PortfolioCollection.id == PortfolioPhoto.collection_id)
        .where(PortfolioCollection.master_id == profile.id)
    )
    return [key for pair in rows for key in pair]


def _remove_profile(db: Session, profile: MasterProfile, files: DeletedFiles) -> None:
    files.add("avatar", profile.avatar_key)
    files.add("portfolio", *_portfolio_keys(db, profile))
    # "Remove my data" requests about the profile: their contact and message are the person's
    # (on a deleted profile the rows would even outlive it, `master_id` set to NULL).
    db.execute(
        update(DataRemovalRequest)
        .where(DataRemovalRequest.master_id == profile.id)
        .values(contact=None, message=None)
        .execution_options(synchronize_session="fetch")
    )
    if not _profile_in_use(db, profile):
        # Portfolio, areas, specialties, search row, complaints and claims go with it.
        db.delete(profile)
        db.flush()
        return
    db.execute(delete(PortfolioCollection).where(PortfolioCollection.master_id == profile.id))
    db.execute(delete(MasterSpecialty).where(MasterSpecialty.master_id == profile.id))
    db.execute(delete(MasterArea).where(MasterArea.master_id == profile.id))
    db.execute(delete(MasterService).where(MasterService.master_id == profile.id))
    # The responses stay in the clients' requests; the master's words go with the name.
    db.execute(
        update(JobResponse)
        .where(JobResponse.master_id == profile.id)
        .values(message=None)
        .execution_options(synchronize_session="fetch")
    )
    now = utcnow()
    profile.slug = f"deleted-{secrets.token_hex(8)}"  # the old slug may spell the name
    profile.display_name = DELETED_NAME
    profile.avatar_key = profile.headline = profile.bio = None
    profile.experience_years = None
    profile.contact_phone = profile.contact_telegram = None
    profile.contact_whatsapp = profile.contact_instagram = None
    profile.is_available = False
    profile.published_at = None
    profile.hidden_at = profile.hidden_at or now
    if profile.origin == "import":
        # The source link names the person; an anonymised profile is no longer an import.
        profile.origin = "self"
        profile.source_url = profile.source_phone = None
        profile.imported_at = None
    db.flush()
    search_index.refresh_search(db, profile)


# --- the client side --------------------------------------------------------------------------


def _clear_requests(db: Session, user: User, files: DeletedFiles) -> None:
    open_ids = db.scalars(
        select(JobRequest.id)
        .where(
            JobRequest.client_id == user.id,
            JobRequest.status.in_(("open", "master_chosen")),
        )
        .order_by(JobRequest.id)
        .with_for_update()
    ).all()
    for request_id in open_ids:
        # Exactly as the client's own "cancel": the chosen master is told, others are not.
        request_svc.close_request(db, user, request_id, "cancelled")
    mine = select(JobRequest.id).where(JobRequest.client_id == user.id)
    photos = db.execute(
        select(RequestPhoto.storage_key, RequestPhoto.thumb_key).where(
            RequestPhoto.request_id.in_(mine)
        )
    )
    files.add("request", *(key for pair in photos for key in pair))
    db.execute(delete(RequestPhoto).where(RequestPhoto.request_id.in_(mine)))
    db.execute(
        update(JobRequest)
        .where(JobRequest.client_id == user.id)
        .values(address=None, client_phone=None)
        .execution_options(synchronize_session="fetch")
    )
    # The address the client sent in a chat is the same personal data as the column.
    db.execute(
        delete(ChatMessage).where(ChatMessage.sender_id == user.id, ChatMessage.kind == "address")
    )


# --- the account ------------------------------------------------------------------------------


def _blank_claim_notes(db: Session, user: User) -> None:
    """R-030: an admin's note on one of the user's «Это я» claims may name them or their phone.
    The audit rows stay; their notes go. The user's claims are the rows still there plus, for a
    claim deleted with its profile (a merge, a removal), the `claim_result` notice, which names
    the claimant and is never purged (its dedupe key stops a second send)."""
    rows = select(ProfileClaim.id).where(ProfileClaim.user_id == user.id)
    notices = select(Job.payload["claim_id"].as_integer()).where(
        Job.kind == "claim_result", Job.payload["user_id"].as_integer() == user.id
    )
    db.execute(
        update(AdminAction)
        .where(
            AdminAction.target_type == "profile_claim",
            or_(AdminAction.target_id.in_(rows), AdminAction.target_id.in_(notices)),
        )
        .values(note=None)
        .execution_options(synchronize_session=False)
    )


def _forget_account(db: Session, user: User) -> None:
    uid = user.id
    if user.telegram_id is not None:
        db.execute(delete(TelegramSignin).where(TelegramSignin.telegram_id == user.telegram_id))
    for model in (AuthSession, AuthToken, OAuthFlow, GoogleClaim, NotificationPref, ProfileClaim):
        db.execute(delete(model).where(model.user_id == uid))  # type: ignore[attr-defined]
    # Builder answer 1: support correspondence is personal; it goes entirely.
    db.execute(delete(SupportMessage).where(SupportMessage.author_id == uid))
    db.execute(delete(SupportThread).where(SupportThread.user_id == uid))
    # So are the questions they asked as a guest with this address (before it is cleared);
    # their messages go with the threads (ON DELETE CASCADE).
    if user.email:
        db.execute(delete(SupportThread).where(SupportThread.guest_email == user.email.lower()))
    user.name = user.email = user.email_verified_at = user.password_hash = None
    user.google_sub = user.telegram_id = user.telegram_blocked_at = None
    user.phone = user.phone_verified_at = None
    user.deleted_at = utcnow()
    db.flush()


def delete_account(db: Session, storage: Storage, user: User) -> DeletedFiles:
    """Delete the user's account (see the module doc). The caller commits, then calls
    `remove()` on the result; on `AccountError("try_later")` it commits the admins' alert."""
    code = refusal(user)
    if code is not None:
        raise AccountError(code)
    imports.lock(db)
    profile = db.scalar(
        select(MasterProfile)
        .where(MasterProfile.user_id == user.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    # Before the user row (chat's order is request → profile → users). `_clear_requests` selects
    # again after the user lock, which also catches a request `create_request` committed while
    # it held the user FOR SHARE.
    db.scalars(
        select(JobRequest.id)
        .where(JobRequest.client_id == user.id)
        .order_by(JobRequest.id)
        .with_for_update()
    ).all()
    locked = db.get(User, user.id, with_for_update=True, populate_existing=True)
    if locked is None:
        raise AccountError("inactive")
    user = locked
    code = refusal(user)
    if code is not None:
        raise AccountError(code)
    if profile is None:
        # `masters.create_profile` holds the user FOR SHARE: one that committed while this
        # waited for the user row is seen only now (review M5).
        profile = db.scalar(
            select(MasterProfile)
            .where(MasterProfile.user_id == user.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    files = DeletedFiles(storage)
    if profile is not None:
        try:
            imports.require_secret()
        except imports.BlocklistSecretMissing:
            _alert_secret_missing(db, user)  # the only write; the caller commits it
            raise AccountError("try_later") from None
        _blocklist(db, user, profile)
    _clear_requests(db, user, files)  # while the user is still active (close_request checks)
    _blank_claim_notes(db, user)  # before the claims go (with the profile or the account)
    if profile is not None:
        _remove_profile(db, profile, files)
    _forget_account(db, user)
    cache.clear_after_commit(db)
    log.info("account deleted: user id=%s", user.id)
    return files
