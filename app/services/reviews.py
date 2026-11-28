"""Reviews and the master's rating (spec Part 2).

Week 10 Task 3 needs only `recompute`, which moderation calls when it hides or unhides a review.
It is a no-op until Task 5 brings the rating formula; callers already call it in the same
transaction, so nothing changes for them when it becomes real.
"""

from sqlalchemy.orm import Session


def recompute(db: Session, master_id: int) -> None:
    """Recompute the master's review count and rating (Task 5). No-op for now."""
    del db, master_id
