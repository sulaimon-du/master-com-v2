"""Passwords and tokens. Only hashes of random secrets are ever stored."""

import hashlib
import hmac
import secrets
from contextlib import suppress
from functools import lru_cache
from threading import BoundedSemaphore

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

# Argon2id with argon2-cffi defaults (RFC 9106 low-memory profile). Decision R-019.
_hasher = PasswordHasher()
# Each hash or check takes 64 MiB. Sync routes run in up to 40 threads, so a burst of sign-ins
# could take 2.5 GiB of the 4 GiB server (audit a1 M7): at most 4 at once, the rest wait.
MAX_PARALLEL_HASHES = 4
_slots = BoundedSemaphore(MAX_PARALLEL_HASHES)


def new_token() -> str:
    """256 random bits, URL-safe. Used for session IDs and one-time links."""
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    """SHA-256 is enough for random 256-bit tokens (no offline guessing is possible)."""
    return hashlib.sha256(token.encode()).hexdigest()


def tokens_match(expected: str, given: str) -> bool:
    return hmac.compare_digest(expected.encode(), given.encode())


def hash_password(password: str) -> str:
    with _slots:
        return _hasher.hash(password)


def verify_password(password_hash: str | None, password: str) -> bool:
    if password_hash is None:
        # Spend the same time as a real check, so unknown accounts are not faster to probe.
        _dummy_verify(password)
        return False
    try:
        with _slots:
            return _hasher.verify(password_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


@lru_cache
def _dummy_hash() -> str:
    return hash_password(secrets.token_urlsafe(16))


def _dummy_verify(password: str) -> None:
    dummy = _dummy_hash()  # before taking a slot: the first call takes one itself
    with _slots, suppress(VerificationError):
        _hasher.verify(dummy, password)
