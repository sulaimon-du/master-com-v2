"""«Это я»: a real master takes over their imported profile (spec Part 1; builder answers 2 and 8;
R-015, R-016, R-029).

The one rule that matters (Review Focus 1): a profile is handed over **at once only** when the
user's Telegram-verified phone equals the profile's `source_phone`, exactly (both E.164), and
the user owns no other profile (a disposable draft is deleted first). Everything else — a
different phone, a profile without a source phone, a user who already has a real profile — is a
`pending` claim for an admin. No verified phone at all is `need_phone` and writes nothing.

Refused outright: a profile that is not an unclaimed import, is hidden for any reason (a
removal request, a wrong-number complaint, an admin) or is not public, and an inactive user.

Every write takes the import lock first (`imports.lock`, shared with confirm and the removal
flow, since a claim races a removal), then the profile row, then the user row, then the user's
own profile and the claim rows — the same order everywhere, so two claims, or a claim and an
admin decision, are serialised and exactly one of them wins.

On a transfer: `user_id` and `claimed_at` are set, `origin='import'` and `source_url` stay,
`source_phone` is cleared (the contact becomes the owner's verified phone through
`masters.refresh_publication`, which also re-checks publication and reindexes search),
`is_available` stays as imported (false) until the master edits, other pending claims on the
profile are rejected with a notice, and the decision is logged (`auto_approve_claim` as a system
action, or the admin's `approve_claim`). R-029 #29: a future "unclaim" must never set `user_id`
back to NULL on a profile with responses, reviews or chats.

"Approve as duplicate" (answer 2, amended by R-030): the person is already on the site with
their own profile; the imported profile is deleted (as in `imports.approve_removal`) and its
`call_count` is added to their profile. Its `source_url` and `source_phone` go to the import
blocklist first (R-030: the listing must never be imported again, not even after the person
deletes their account), so without BLOCKLIST_SECRET the merge is refused (`no_secret`).

Callers commit; storage keys in `orphan_keys` are deleted by the caller after the commit.
"""

from dataclasses import dataclass, field
from datetime import timedelta
from typing import Literal

from sqlalchemy import exists, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.time import utcnow
from app.models import (
    ChatThread,
    Complaint,
    DataRemovalRequest,
    JobRequest,
    JobResponse,
    MasterProfile,
    MasterService,
    PortfolioCollection,
    ProfileClaim,
    Review,
    User,
)
from app.schemas.admin import ClaimPage, ClaimRow
from app.services import imports, jobs, masters, moderation, rate_limit
from app.services.auth import is_active

ClaimCode = Literal[
    "not_found",
    "claimed",
    "hidden",
    "inactive",
    "stale",
    "has_profile",
    "no_profile",
    "rate_limited",
    "bad_input",
    "removal_pending",
    "phone_unverified",
    "no_secret",
]
OutcomeKind = Literal["approved", "pending", "need_phone"]
Result = Literal["approved", "rejected", "merged"]

# New pending claims a user may file a day (each one alerts every admin).
DAILY_LIMIT = 5
WINDOW = timedelta(days=1)
PAGE_SIZE = 20


class ClaimError(Exception):
    """`not_found` → 404; `claimed`, `hidden`, `stale`, `has_profile`, `no_profile`,
    `removal_pending`, `phone_unverified` → 409; `inactive` → 403; `rate_limited` → 429;
    `bad_input` (the admin's note) → 422; `no_secret` (a merge without BLOCKLIST_SECRET) → 503.

    `removal_pending`: a "Remove my data" request waits for the profile (even if an admin
    unhid it meanwhile); the removal decides first. `phone_unverified`: an admin approve for a
    claimant whose phone is no longer verified."""

    def __init__(self, code: ClaimCode) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class ClaimOutcome:
    kind: OutcomeKind
    slug: str
    # "Здесь вам звонили N раз" (R-016): the taps counted before the claim.
    call_count: int = 0
    # Files of a deleted draft; the caller deletes them after the commit (best effort).
    orphan_keys: tuple[str, ...] = field(default_factory=tuple)
    # This call handed the profile over (not a repeated click on an owned one): a privilege
    # change, so the web route rotates the session (R-011).
    transferred: bool = False


# --- shared checks ----------------------------------------------------------------------------


def verified_phone(user: User) -> str | None:
    """The phone the user verified through the Telegram bot (`telegram.verify_phone`)."""
    return user.phone if user.phone is not None and user.phone_verified_at is not None else None


def is_public_unclaimed(master: MasterProfile | None) -> bool:
    """An unclaimed import anyone can see: the only kind of profile a claim can start on."""
    return (
        master is not None
        and masters.is_unclaimed_import(master)
        and master.published_at is not None
        and master.hidden_at is None
    )


def claimable_profile(db: Session, slug: str) -> MasterProfile | None:
    """The profile behind `/m/{slug}/claim`, if a claim can start on it."""
    master = db.scalar(select(MasterProfile).where(MasterProfile.slug == slug))
    return master if is_public_unclaimed(master) else None


def _check_profile(db: Session, master: MasterProfile | None, *, public: bool) -> MasterProfile:
    if master is None or master.origin != "import":
        raise ClaimError("not_found")
    if master.user_id is not None:
        raise ClaimError("claimed")
    if master.hidden_at is not None:
        raise ClaimError("hidden")  # any reason: it cannot be claimed until unhidden
    if public and master.published_at is None:
        raise ClaimError("not_found")
    if removal_pending(db, master.id):
        raise ClaimError("removal_pending")
    return master


def removal_pending(db: Session, master_id: int) -> bool:
    """A "Remove my data" request still waits for this profile (the caller holds the import
    lock, which every removal write takes too)."""
    return (
        db.scalar(
            select(DataRemovalRequest.id)
            .where(
                DataRemovalRequest.master_id == master_id,
                DataRemovalRequest.status == "pending",
            )
            .limit(1)
        )
        is not None
    )


def _lock_user(db: Session, user_id: int) -> User:
    user = db.get(User, user_id, with_for_update=True, populate_existing=True)
    if user is None or not is_active(user):
        raise ClaimError("inactive")
    return user


def _own_profile(db: Session, user: User) -> MasterProfile | None:
    return db.scalar(
        select(MasterProfile)
        .where(MasterProfile.user_id == user.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def is_disposable_draft(db: Session, own: MasterProfile) -> bool:
    """Builder answer 2: the user's own profile is a draft nobody has seen or used — made by
    the user, not published, not hidden, with no portfolio, price list, reviews, responses, chats,
    complaints, never chosen in a request and never sent one: it can go without asking anyone."""
    if own.origin != "self" or own.published_at is not None or own.hidden_at is not None:
        return False
    if own.reviews_count or own.completed_requests_count:
        return False
    used = select(
        or_(
            exists().where(PortfolioCollection.master_id == own.id),
            exists().where(MasterService.master_id == own.id),
            exists().where(Review.master_id == own.id),
            exists().where(JobResponse.master_id == own.id),
            exists().where(JobRequest.chosen_master_id == own.id),
            exists().where(JobRequest.direct_master_id == own.id),
            exists().where(ChatThread.master_id == own.id),
            exists().where(Complaint.master_profile_id == own.id),
        )
    )
    return not db.scalar(used)


def _delete_draft(db: Session, actor: User | None, own: MasterProfile, claim_id: int) -> list[str]:
    keys = [own.avatar_key] if own.avatar_key else []
    own_id = own.id
    db.delete(own)
    db.flush()  # before the imported profile takes `user_id` (unique)
    moderation.log(db, actor, "delete_draft", "master_profile", own_id, f"claim #{claim_id}")
    return keys


def _notify(db: Session, claim_id: int, user_id: int, result: Result) -> None:
    """The user's `claim_result` notice. The job is queued in the deciding transaction, so it
    exists only if the decision committed; it carries the result because the claim row may be
    gone by the time it runs (a deleted profile takes its claims with it)."""
    jobs.enqueue(
        db,
        "claim_result",
        {"claim_id": claim_id, "user_id": user_id, "result": result},
        dedupe_key=f"claim_result:{claim_id}",
    )


def _reject_others(db: Session, actor: User | None, master_id: int, winner_id: int) -> None:
    """Every other pending claim on the profile loses, with a notice (builder answer 8)."""
    others = db.scalars(
        select(ProfileClaim)
        .where(
            ProfileClaim.master_id == master_id,
            ProfileClaim.status == "pending",
            ProfileClaim.id != winner_id,
        )
        .order_by(ProfileClaim.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).all()
    now, note = utcnow(), f"claim #{winner_id}"
    for other in others:
        other.status, other.resolved_at = "rejected", now
        other.resolved_by_id = actor.id if actor is not None else None
        other.resolution_note = note
        db.flush()
        moderation.log(db, actor, "reject_claim", "profile_claim", other.id, note)
        _notify(db, other.id, other.user_id, "rejected")


def _resolve(claim: ProfileClaim, actor: User | None, note: str | None) -> None:
    claim.status, claim.resolved_at = "approved", utcnow()
    claim.resolved_by_id = actor.id if actor is not None else None
    claim.resolution_note = note


def _transfer(
    db: Session,
    master: MasterProfile,
    user: User,
    claim: ProfileClaim,
    *,
    actor: User | None,
    note: str | None,
) -> None:
    """Hand the imported profile to `user` (the caller holds every lock and checked the rules)."""
    _resolve(claim, actor, note)
    master.user_id = user.id
    master.claimed_at = utcnow()
    master.source_phone = None  # the contact is the owner's own verified phone from now on
    try:
        with db.begin_nested():
            db.flush()
    except IntegrityError:
        # A profile of this user appeared meanwhile (made outside the import lock).
        raise ClaimError("has_profile") from None
    masters.refresh_publication(db, master)  # contact_phone, published_at, search index
    _reject_others(db, actor, master.id, claim.id)
    action = "approve_claim" if actor is not None else "auto_approve_claim"
    moderation.log(db, actor, action, "profile_claim", claim.id, note)
    _notify(db, claim.id, user.id, "approved")


# --- the user's side --------------------------------------------------------------------------


def pending_claim(db: Session, user: User, master_id: int) -> ProfileClaim | None:
    return db.scalar(
        select(ProfileClaim).where(
            ProfileClaim.master_id == master_id,
            ProfileClaim.user_id == user.id,
            ProfileClaim.status == "pending",
        )
    )


def start(db: Session, user: User, profile_id: int) -> ClaimOutcome:
    """«Это я» on an unclaimed imported profile; see the module doc for the rules."""
    if not is_active(user):
        raise ClaimError("inactive")
    imports.lock(db)
    master = db.get(MasterProfile, profile_id, with_for_update=True, populate_existing=True)
    if master is not None and master.origin == "import" and master.user_id == user.id:
        # A second click after the profile became theirs.
        return ClaimOutcome("approved", master.slug, master.call_count)
    master = _check_profile(db, master, public=True)
    user = _lock_user(db, user.id)
    phone = verified_phone(user)
    if phone is None:
        return ClaimOutcome("need_phone", master.slug)
    if pending_claim(db, user, master.id) is not None:
        return ClaimOutcome("pending", master.slug)
    own = _own_profile(db, user)
    matches = master.source_phone is not None and phone == master.source_phone
    if matches and (own is None or is_disposable_draft(db, own)):
        claim = ProfileClaim(master_id=master.id, user_id=user.id, phone=phone)
        db.add(claim)
        db.flush()
        orphans = _delete_draft(db, None, own, claim.id) if own is not None else []
        calls = master.call_count
        _transfer(db, master, user, claim, actor=None, note=None)
        return ClaimOutcome("approved", master.slug, calls, tuple(orphans), transferred=True)
    if not rate_limit.allow(db, "claim", str(user.id), limit=DAILY_LIMIT, window=WINDOW):
        raise ClaimError("rate_limited")
    claim = ProfileClaim(master_id=master.id, user_id=user.id, phone=phone)
    db.add(claim)
    db.flush()
    jobs.enqueue(
        db, "admin_alert", {"claim_id": claim.id}, dedupe_key=f"admin_alert:claim:{claim.id}"
    )
    return ClaimOutcome("pending", master.slug)


# --- the admin's side -------------------------------------------------------------------------


def _note(note: str | None) -> str | None:
    try:
        return moderation.clean_note(note)
    except moderation.ModerationError:
        raise ClaimError("bad_input") from None


def _lock_pending(db: Session, claim_id: int) -> tuple[ProfileClaim, MasterProfile | None, User]:
    """Lock in the shared order (import lock, profile, user, claim) and check it still waits."""
    imports.lock(db)
    found = db.get(ProfileClaim, claim_id)
    if found is None:
        raise ClaimError("not_found")
    master = db.get(MasterProfile, found.master_id, with_for_update=True, populate_existing=True)
    user = db.get(User, found.user_id, with_for_update=True, populate_existing=True)
    claim = db.get(ProfileClaim, claim_id, with_for_update=True, populate_existing=True)
    if claim is None or user is None:
        raise ClaimError("not_found")
    if claim.status != "pending":
        raise ClaimError("stale")
    return claim, master, user


def approve(
    db: Session, admin: User, claim_id: int, *, duplicate: bool, note: str | None = None
) -> ClaimOutcome:
    """The admin approves a pending claim: the same transfer as the automatic path (the phones
    need not match), or, `duplicate`, the person keeps their own profile and the imported one
    is deleted with its `call_count` added to theirs. Refused while the profile is hidden."""
    note = _note(note)
    claim, master, user = _lock_pending(db, claim_id)
    master = _check_profile(db, master, public=False)
    if not is_active(user):
        raise ClaimError("inactive")
    if verified_phone(user) is None:
        raise ClaimError("phone_unverified")  # the claim was filed with a verified phone
    own = _own_profile(db, user)
    if duplicate:
        if own is None:
            raise ClaimError("no_profile")
        try:
            imports.require_secret()
        except imports.BlocklistSecretMissing:
            raise ClaimError("no_secret") from None
        # R-030: the person is on the site; the listing must never be imported again. A stored
        # value that no longer canonicalises is blocklisted as it is (as on deletion).
        imports.block(db, "source_url", master.source_url, raw_fallback=True)
        imports.block(db, "phone", master.source_phone, raw_fallback=True)
        own.call_count += master.call_count
        _resolve(claim, admin, note)
        db.flush()
        _reject_others(db, admin, master.id, claim.id)
        moderation.log(db, admin, "approve_claim_duplicate", "profile_claim", claim.id, note)
        master_id, slug, calls = master.id, own.slug, master.call_count
        db.delete(master)  # its claims, complaints and search row go with it (as on removal)
        db.flush()
        db.expire(claim)
        moderation.log(
            db, admin, "delete_profile", "master_profile", master_id, f"claim #{claim_id}"
        )
        _notify(db, claim_id, user.id, "merged")
        return ClaimOutcome("approved", slug, calls)
    orphans: list[str] = []
    if own is not None:
        if not is_disposable_draft(db, own):
            raise ClaimError("has_profile")  # "approve as duplicate" is the way
        orphans = _delete_draft(db, admin, own, claim.id)
    calls = master.call_count
    _transfer(db, master, user, claim, actor=admin, note=note)
    return ClaimOutcome("approved", master.slug, calls, tuple(orphans), transferred=True)


def reject(db: Session, admin: User, claim_id: int, note: str | None = None) -> ProfileClaim:
    note = _note(note)
    imports.lock(db)
    claim = db.get(ProfileClaim, claim_id, with_for_update=True, populate_existing=True)
    if claim is None:
        raise ClaimError("not_found")
    if claim.status != "pending":
        raise ClaimError("stale")
    claim.status, claim.resolved_at = "rejected", utcnow()
    claim.resolved_by_id, claim.resolution_note = admin.id, note
    db.flush()
    moderation.log(db, admin, "reject_claim", "profile_claim", claim.id, note)
    _notify(db, claim.id, claim.user_id, "rejected")
    return claim


# --- read side for the admin screen -----------------------------------------------------------


def _display(user: User) -> str:
    return user.name or user.email or f"#{user.id}"


def pending_claims(db: Session, page: int = 1) -> ClaimPage:
    """Pending claims, oldest first, `PAGE_SIZE` a page."""
    page = max(page, 1)
    waiting = ProfileClaim.status == "pending"
    total = db.scalar(select(func.count()).select_from(ProfileClaim).where(waiting)) or 0
    rows = db.execute(
        select(ProfileClaim, MasterProfile, User)
        .join(MasterProfile, MasterProfile.id == ProfileClaim.master_id)
        .join(User, User.id == ProfileClaim.user_id)
        .where(waiting)
        .order_by(ProfileClaim.created_at, ProfileClaim.id)
        .offset((page - 1) * PAGE_SIZE)
        .limit(PAGE_SIZE + 1)
    ).all()
    now = utcnow()
    items = []
    for claim, master, user in rows[:PAGE_SIZE]:
        own = masters.master_for_user(db, user)
        phone = verified_phone(user)
        items.append(
            ClaimRow(
                id=claim.id,
                created_at=claim.created_at,
                master_id=master.id,
                master_name=master.display_name,
                master_slug=master.slug,
                source_url=master.source_url,
                source_phone=master.source_phone,
                call_count=master.call_count,
                user_id=user.id,
                user_name=_display(user),
                user_phone=phone,
                phones_match=phone is not None and phone == master.source_phone,
                account_created_at=user.created_at,
                account_age_days=max((now - user.created_at).days, 0),
                own_profile_id=own.id if own else None,
                own_profile_slug=own.slug if own else None,
            )
        )
    return ClaimPage(items=items, page=page, has_next=len(rows) > PAGE_SIZE, total=total)
