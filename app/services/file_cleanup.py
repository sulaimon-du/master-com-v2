"""Delete storage files once the transaction that dropped their rows has committed.

A file is removed only after its row is gone for good: a rolled-back transaction keeps both, and
a failed delete leaves an orphan file (harmless, cheap) rather than a row pointing at nothing.
Deletes are best effort and logged by kind only (never the key, the user or the error text),
like account deletion (`accounts.DeletedFiles`). Used by the worker's purge of old deleted
portfolio photos and by an admin hiding a chat photo message (audit week 12 A3).
"""

import logging
from typing import Any

from sqlalchemy import event
from sqlalchemy.orm import Session

from app.services.storage import StorageError, get_storage

log = logging.getLogger(__name__)

# Session.info: [(transaction, kind, key), ...]. Each file belongs to the (sub)transaction that
# queued it: a savepoint rolled back drops its files, a savepoint released hands them to its
# parent, and the outermost commit deletes what is left.
_PENDING = "files_to_delete_on_commit"
_ROLLED_BACK = "files_transaction_rolled_back"


def delete_after_commit(db: Session, kind: str, keys: list[str]) -> None:
    """Queue `keys` (of one `kind`, for the log) for deletion when `db` commits for good."""
    transaction = db.get_nested_transaction() or db.get_transaction()
    db.info.setdefault(_PENDING, []).extend((transaction, kind, key) for key in keys if key)


def _delete(pending: list[tuple[str, str]]) -> int:
    """Delete every file; returns how many could not be deleted."""
    storage = get_storage()
    failed = 0
    for kind, key in pending:
        try:
            storage.delete(key)
        except (StorageError, OSError, ValueError):
            failed += 1
            log.warning("could not delete a %s file", kind)
    return failed


@event.listens_for(Session, "after_commit")
def _delete_after_commit(session: Session) -> None:
    if session.in_nested_transaction():
        return  # a savepoint released: its files move to the parent at its end (below)
    pending = session.info.pop(_PENDING, None)
    if pending:
        _delete([(kind, key) for _, kind, key in pending])


@event.listens_for(Session, "after_rollback")
def _note_rollback(session: Session) -> None:
    # Fires for a savepoint too, just before its `after_transaction_end`.
    session.info[_ROLLED_BACK] = True


@event.listens_for(Session, "after_transaction_end")
def _at_transaction_end(session: Session, transaction: Any) -> None:
    rolled_back = session.info.pop(_ROLLED_BACK, False)
    if transaction.parent is None:
        # After a commit the list is already popped; after a rollback the rows are back, so
        # their files must stay.
        session.info.pop(_PENDING, None)
        return
    pending = session.info.get(_PENDING)
    if not pending:
        return
    if rolled_back:
        kept = [entry for entry in pending if entry[0] is not transaction]
    else:
        kept = [
            (transaction.parent, kind, key) if owner is transaction else (owner, kind, key)
            for owner, kind, key in pending
        ]
    session.info[_PENDING] = kept
