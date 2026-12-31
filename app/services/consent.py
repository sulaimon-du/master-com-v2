"""Terms acceptance (spec builder answer 6): stored, not just shown.

A user has accepted the current terms when `users.terms_version` equals `TERMS_VERSION`. Bumping
the constant asks everyone again: the site gate (`app.web.deps.require_terms`) sends a signed-in
user without the current version to `/terms/accept` before anything else.
"""

from sqlalchemy.orm import Session

from app.core.time import utcnow
from app.models.user import User

# The version of /terms and /privacy a user agrees to. Change it when either text changes
# materially: every user then accepts again on their next request.
# "2026-11": the placeholder pages of week 11 PR A; "2026-12": the first full drafts (Task 6);
# "2026-12-launch": privacy §6-7 for production (Hetzner, R2 EU, Brevo; week 12 Task 5);
# "2027-01": the prices in a profile are a guide, not an offer (terms §3, R-037).
TERMS_VERSION = "2027-01"


def needs_acceptance(user: User) -> bool:
    """The user has not accepted the current terms (never, or an older version)."""
    return user.terms_version != TERMS_VERSION


def mark_accepted(user: User) -> None:
    """Record acceptance of the current terms on `user` (also used for a brand-new account)."""
    user.terms_accepted_at = utcnow()
    user.terms_version = TERMS_VERSION


def forget_acceptance(user: User) -> None:
    """The account changes hands (an unproven sign-up taken over by the real owner): whoever
    ticked the box before was not this person, so the owner is asked on their next request."""
    user.terms_accepted_at = None
    user.terms_version = None


def accept(db: Session, user: User) -> None:
    """The user accepted the current terms. Not a sign-in: the session is left as it is."""
    if needs_acceptance(user):
        mark_accepted(user)
        db.flush()
