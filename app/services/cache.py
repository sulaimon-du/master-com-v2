"""A tiny in-process TTL cache (spec D6): one value per key, recomputed after `seconds`.

Process-local on purpose (no Redis in v1): each worker keeps its own copy, so a change shows up
within one TTL everywhere. The clock is module-level so tests can move it.
"""

import threading
import time
from collections.abc import Callable
from typing import Any

from sqlalchemy import event
from sqlalchemy.orm import Session

_lock = threading.Lock()
_entries: dict[Any, tuple[float, Any]] = {}


def now() -> float:
    return time.monotonic()


def get_or_compute[T](key: Any, seconds: float, compute: Callable[[], T]) -> T:
    """The cached value for `key` while it is younger than `seconds`, else `compute()`.

    Computing happens outside the lock (a slow query must not block other keys); two
    simultaneous misses may both compute, and the last one stored wins.
    """
    with _lock:
        hit = _entries.get(key)
        if hit is not None and now() - hit[0] < seconds:
            return hit[1]
    value = compute()
    with _lock:
        _entries[key] = (now(), value)
    return value


def clear() -> None:
    with _lock:
        _entries.clear()


# Session.info flag: this transaction changed what the public sees (a hide, a block).
_CLEAR = "cache_clear_on_commit"


def clear_after_commit(db: Session) -> None:
    """Drop the whole cache once this transaction commits (sitemap, SEO and home counts), so a
    hidden profile or a blocked master is gone from them at once. Process-local: the site runs
    one process (deploy/entrypoint.sh); another process would catch up within its TTL."""
    db.info[_CLEAR] = True


@event.listens_for(Session, "after_commit")
def _clear_after_commit(session: Session) -> None:
    if session.in_nested_transaction():
        return  # a savepoint released: nothing is committed until the outer transaction is
    if session.info.pop(_CLEAR, False):
        clear()


@event.listens_for(Session, "after_transaction_end")
def _forget_at_outer_end(session: Session, transaction: Any) -> None:
    # Only the outermost transaction: a savepoint's end keeps the flag for the outer commit.
    # After a commit the flag is already popped; after a rollback this drops it.
    if transaction.parent is None:
        session.info.pop(_CLEAR, None)
