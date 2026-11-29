"""Complaints from signed-in users ("Пожаловаться", spec Part 1, R-016, R-029).

`file` is the one write. It locks the reporter's row (two clicks of one person never both pass
the duplicate check or the daily limit), checks that the target is one the reporter may see
and is not their own, validates the reason, then stores the complaint and queues the alert to
the admins (`admin_alert`, see `notifications`). A `wrong_number` complaint on an unclaimed
(imported) profile also hides it at once, as a system action, until an admin decides.

Callers commit; a `ComplaintError` means nothing was written.
"""

from dataclasses import dataclass
from datetime import timedelta
from typing import Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import ChatMessage, Complaint, JobRequest, MasterProfile, Review, User
from app.models.complaint import COMPLAINT_REASONS
from app.services import chat, imports, jobs, masters, moderation, rate_limit, responses
from app.services.auth import is_active

TargetType = Literal["master_profile", "request", "review", "chat_message"]
TARGET_TYPES = ("master_profile", "request", "review", "chat_message")
ALL_REASONS = COMPLAINT_REASONS
# The reasons anyone may pick on any target; `wrong_number` only on unclaimed profiles.
COMMON_REASONS = tuple(r for r in COMPLAINT_REASONS if r != "wrong_number")
DAILY_LIMIT = 10
LIMIT_WINDOW = timedelta(days=1)
MAX_TEXT = 1000

ComplaintCode = Literal[
    "not_found", "own", "reason", "text", "wrong_number", "duplicate", "rate_limited"
]
ERROR_CODES: tuple[ComplaintCode, ...] = (
    "not_found",
    "own",
    "reason",
    "text",
    "wrong_number",
    "duplicate",
    "rate_limited",
)


class ComplaintError(Exception):
    """`not_found` → 404; `own`, `reason`, `text`, `wrong_number` → 422; `duplicate` → 409;
    `rate_limited` → 429. The page answers each in words, never with a bare error."""

    def __init__(self, code: ComplaintCode) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Target:
    """A target the reporter may report: where to send them back, and which reasons fit."""

    type: str
    id: int
    back_url: str
    unclaimed: bool = False

    @property
    def reasons(self) -> tuple[str, ...]:
        return ALL_REASONS if self.unclaimed else COMMON_REASONS


def _target_column(target_type: str) -> str:
    return {
        "master_profile": "master_profile_id",
        "request": "request_id",
        "review": "review_id",
        "chat_message": "chat_message_id",
    }[target_type]


def resolve(db: Session, user: User, target_type: str, target_id: int) -> Target:
    """The target as this user may report it; `not_found` when they cannot see it at all and
    `own` when it is theirs. Never says which of "missing" and "not yours to see" it was."""
    if not is_active(user) or target_type not in TARGET_TYPES:
        raise ComplaintError("not_found")
    if target_type == "master_profile":
        profile = db.get(MasterProfile, target_id)
        if profile is None or masters.public_master(db, profile.slug, user) is None:
            raise ComplaintError("not_found")
        if profile.user_id == user.id:
            raise ComplaintError("own")
        return Target(target_type, profile.id, f"/m/{profile.slug}", profile.user_id is None)
    if target_type == "request":
        request = db.get(JobRequest, target_id)
        if request is None:
            raise ComplaintError("not_found")
        if request.client_id == user.id:
            raise ComplaintError("own")
        view = responses.request_for_master(db, user, request.id)
        if view is None or view.status == "unavailable":
            raise ComplaintError("not_found")
        return Target(target_type, request.id, f"/requests/{request.id}")
    if target_type == "chat_message":
        # Only the thread's two sides see a message; one's own message is not reportable.
        thread = chat.reportable_message(db, user, target_id)
        if thread is None:
            raise ComplaintError("not_found")
        message = db.get(ChatMessage, target_id)
        assert message is not None  # noqa: S101  (found just above)
        if message.sender_id == user.id:
            raise ComplaintError("own")
        return Target(
            target_type, message.id, f"/requests/{thread.request_id}/chat/{thread.master_id}"
        )
    review = db.get(Review, target_id)
    if review is None or review.hidden_at is not None:
        raise ComplaintError("not_found")
    profile = db.get(MasterProfile, review.master_id)
    if profile is None or masters.public_master(db, profile.slug, user) is None:
        raise ComplaintError("not_found")
    if review.author_id == user.id:
        raise ComplaintError("own")
    return Target(target_type, review.id, f"/m/{profile.slug}")


def clean_text(raw: str | None) -> str | None:
    value = (raw or "").replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(value) > MAX_TEXT:
        raise ComplaintError("text")
    return value or None


def file(
    db: Session,
    reporter: User,
    target_type: TargetType,
    target_id: int,
    reason: str,
    text: str | None,
) -> Complaint:
    """Store one complaint and queue the alert; see the module docstring for the rules.

    A `wrong_number` complaint takes the import lock first, like claims and removal requests
    (import lock, then rows), so it never deadlocks with a claim and never hides a profile
    that was claimed meanwhile: whether it is still unclaimed is checked under that lock."""
    if reason == "wrong_number":
        imports.lock(db)
    locked = db.get(User, reporter.id, with_for_update=True, populate_existing=True)
    if locked is None:
        raise ComplaintError("not_found")
    target = resolve(db, locked, target_type, target_id)
    if reason not in ALL_REASONS:
        raise ComplaintError("reason")
    if reason == "wrong_number":
        if not target.unclaimed:
            raise ComplaintError("wrong_number")
        profile = db.get(MasterProfile, target.id, with_for_update=True, populate_existing=True)
        # Checked again on the locked row: a claim may have made it someone's own number.
        if profile is None or not masters.is_unclaimed_import(profile):
            raise ComplaintError("wrong_number")
    body = clean_text(text)
    if reason == "other" and body is None:
        raise ComplaintError("text")
    column = getattr(Complaint, _target_column(target_type))
    open_before = db.scalar(
        select(Complaint.id).where(
            Complaint.reporter_id == locked.id, Complaint.status == "open", column == target.id
        )
    )
    if open_before is not None:
        raise ComplaintError("duplicate")
    # Counted only once the complaint is valid, so typos never use up the day's ten.
    if not rate_limit.allow(
        db, "complaint", str(locked.id), limit=DAILY_LIMIT, window=LIMIT_WINDOW
    ):
        raise ComplaintError("rate_limited")
    row = Complaint(
        reporter_id=locked.id, reason=reason, text=body, **{_target_column(target_type): target.id}
    )
    db.add(row)
    db.flush()
    if reason == "wrong_number":
        try:
            moderation.hide_profile(
                db, None, target.id, f"complaint #{row.id}", action="auto_hide_wrong_number"
            )
        except moderation.ModerationError as exc:
            if exc.code != "stale":  # already hidden by someone else: nothing more to do
                raise
    jobs.enqueue(
        db, "admin_alert", {"complaint_id": row.id}, dedupe_key=f"admin_alert:complaint:{row.id}"
    )
    return row
