import ipaddress
from datetime import timedelta

from sqlalchemy import case, delete, func
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.core.security import hash_token
from app.models.auth import RateLimit


def allow(db: Session, scope: str, identity: str, *, limit: int, window: timedelta) -> bool:
    """Count one attempt in a fixed window. True while the count is within `limit`.

    Rejected attempts are counted too, so a flood keeps the block in place. The key is hashed,
    so emails and addresses are not stored as plain text.
    """
    key = hash_token(f"{scope}:{identity}")
    window_over = RateLimit.window_start <= func.now() - window
    stmt = (
        insert(RateLimit)
        .values(key_hash=key, window_start=func.now(), hits=1)
        .on_conflict_do_update(
            index_elements=[RateLimit.key_hash],
            set_={
                "window_start": case((window_over, func.now()), else_=RateLimit.window_start),
                "hits": case((window_over, 1), else_=RateLimit.hits + 1),
            },
        )
        .returning(RateLimit.hits)
    )
    hits = db.execute(stmt).scalar_one()
    return hits <= limit


def forget(db: Session, scope: str, identity: str) -> None:
    """Drop the counter of one scope and identity (an owner's unlock)."""
    db.execute(delete(RateLimit).where(RateLimit.key_hash == hash_token(f"{scope}:{identity}")))


IP_KEY_MAX = 64


def ip_key(raw: str) -> str:
    """The identity an IP rate limit counts: an IPv4 address as it is, an IPv6 address as its
    /64 (audit week 12 A6). One IPv6 subscriber usually holds a whole /64, so counting each
    /128 would give an attacker 2^64 fresh counters. An IPv4-mapped IPv6 address counts as its
    IPv4 address. Anything that is not an address (no client, an odd proxy header) is kept as
    it is, cut to 64 characters."""
    value = raw.strip()
    try:
        address = ipaddress.ip_address(value.split("%", 1)[0])  # drop an IPv6 zone id
    except ValueError:
        return value[:IP_KEY_MAX]
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return str(address.ipv4_mapped)
        return str(ipaddress.IPv6Network((address, 64), strict=False))
    return str(address)
