"""Temporary bans of addresses that attack the site (R-033).

Three scopes: `site` (someone looking for other software's sign-in pages: nothing is served),
`signin` (someone guessing passwords: only the password sign-in is refused, so neighbours behind
the same mobile operator address can still browse and use Telegram or Google) and `admin` (someone
guessing at the admin sign-in: both sign-ins are refused). Failures on the site never close the
admin sign-in, or a neighbour could lock the owner out.
A guesser's bans get longer: 1 hour, 24 hours, 7 days. A ban from the whole site is always one
hour, because honest people behind that address meet it too.

`ip` is always the rate-limit key of the address (`rate_limit.ip_key`, from `deps.client_ip`).
A site ban may name one browser instead (`browser_key`): a browser with a mark passes the ban of
its address and answers only for itself (services/known_browser.py).
Only its hash is stored, and the row is deleted 30 days after its last change, as the privacy
page says. Functions never commit; the caller does.
"""

import ipaddress
from datetime import datetime, timedelta

from sqlalchemy import case, delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.core.security import hash_token
from app.core.time import utcnow
from app.models.auth import BAN_SCOPES, IpBan
from app.services import rate_limit

SCOPES = BAN_SCOPES
SITE, SIGNIN, ADMIN = SCOPES
GUESSER_STEPS = (timedelta(hours=1), timedelta(hours=24), timedelta(days=7))
STEPS = {SITE: (timedelta(hours=1),), SIGNIN: GUESSER_STEPS, ADMIN: GUESSER_STEPS}
BANS_KEPT = timedelta(days=30)

# Requests for pages this site never had (app/core/guard.py), then a site ban.
PROBE_LIMIT = 3
PROBE_WINDOW = timedelta(minutes=10)
# Failed sign-ins from one address, then a sign-in ban: on the site, and in the admin panel.
SIGNIN_LIMIT = 20
ADMIN_LIMIT = 5
FAILURE_WINDOW = timedelta(hours=1)
BROWSER = "browser:"
PROBES, SIGNIN_FAILURES, ADMIN_FAILURES = "ban_probe", "ban_signin", "ban_admin"


def _network(ip: str) -> ipaddress.IPv4Network | ipaddress.IPv6Network | None:
    try:
        return ipaddress.ip_network(ip)
    except ValueError:
        return None


def is_address(ip: str) -> bool:
    return _network(ip) is not None


def bannable(ip: str) -> bool:
    """Only a public address. A private, loopback or missing one means the site sees its own
    proxy instead of the visitor: banning that would close the site to everybody."""
    network = _network(ip)
    return network is not None and network.is_global


def browser_key(browser_id: str) -> str:
    """Stands where an address does, for a ban of one marked browser."""
    return BROWSER + browser_id


def _can_ban(ip: str) -> bool:
    return ip.startswith(BROWSER) or bannable(ip)


def ban_key(scope: str, ip: str) -> str:
    return hash_token(f"ban:{scope}:{ip}")


def strike(db: Session, scope: str, ip: str, *, now: datetime | None = None) -> datetime | None:
    """Ban the address for the scope's next step and return the end. A strike during a ban changes
    nothing, so parallel requests count once. None for an address that is never banned."""
    if not _can_ban(ip):
        return None
    now = now or utcnow()
    steps = STEPS[scope]
    over = IpBan.banned_until <= now
    following = case(
        *((IpBan.strikes == n, now + step) for n, step in enumerate(steps)),
        else_=now + steps[-1],
    )
    statement = (
        insert(IpBan)
        .values(
            key_hash=ban_key(scope, ip),
            scope=scope,
            strikes=1,
            banned_until=now + steps[0],
            updated_at=now,
        )
        .on_conflict_do_update(
            index_elements=[IpBan.key_hash],
            set_={
                "strikes": case((over, IpBan.strikes + 1), else_=IpBan.strikes),
                "banned_until": case((over, following), else_=IpBan.banned_until),
                "updated_at": case((over, now), else_=IpBan.updated_at),
            },
        )
        .returning(IpBan.banned_until)
    )
    return db.execute(statement).scalar_one()


def banned_until(
    db: Session, scope: str, ip: str, *, now: datetime | None = None
) -> datetime | None:
    """The end of the address's current ban, or None."""
    if not _can_ban(ip):
        return None
    return db.scalar(
        select(IpBan.banned_until).where(
            IpBan.key_hash == ban_key(scope, ip), IpBan.banned_until > (now or utcnow())
        )
    )


def active(db: Session, scope: str, *, now: datetime | None = None) -> dict[str, datetime]:
    """Every current ban of the scope: key hash and end."""
    rows = db.execute(
        select(IpBan.key_hash, IpBan.banned_until).where(
            IpBan.scope == scope, IpBan.banned_until > (now or utcnow())
        )
    )
    return {key: until for key, until in rows}


def count_failure(
    db: Session, counter: str, ip: str, *, limit: int, window: timedelta, ban: str
) -> datetime | None:
    """Count one failure; the `limit`-th in the window bans the address and starts a new count.
    Returns the end of the ban it caused, else None."""
    if not _can_ban(ip) or rate_limit.allow(db, counter, ip, limit=limit - 1, window=window):
        return None
    until = strike(db, ban, ip)
    rate_limit.forget(db, counter, ip)
    return until


def count_probe(db: Session, ip: str) -> datetime | None:
    return count_failure(db, PROBES, ip, limit=PROBE_LIMIT, window=PROBE_WINDOW, ban=SITE)


def count_signin_failure(db: Session, ip: str) -> datetime | None:
    return count_failure(
        db, SIGNIN_FAILURES, ip, limit=SIGNIN_LIMIT, window=FAILURE_WINDOW, ban=SIGNIN
    )


def count_admin_failure(db: Session, ip: str) -> datetime | None:
    until = count_failure(
        db, ADMIN_FAILURES, ip, limit=ADMIN_LIMIT, window=FAILURE_WINDOW, ban=ADMIN
    )
    if until is not None:
        strike(db, SIGNIN, ip)  # the admin password is also that account's site password
    return until


def lift(db: Session, ip: str) -> int:
    """Remove every ban of the address and what was counted against it (owner's command). The
    next ban is a first one again. Returns how many current bans ended."""
    keys = [ban_key(scope, ip) for scope in SCOPES]
    ended = db.scalars(
        delete(IpBan).where(IpBan.key_hash.in_(keys)).returning(IpBan.banned_until)
    ).all()
    for counter in (PROBES, SIGNIN_FAILURES, ADMIN_FAILURES):
        rate_limit.forget(db, counter, ip)
    return sum(until > utcnow() for until in ended)


def purge(db: Session, now: datetime) -> int:
    result = db.execute(delete(IpBan).where(IpBan.updated_at <= now - BANS_KEPT))
    return result.rowcount  # type: ignore[attr-defined, no-any-return]
