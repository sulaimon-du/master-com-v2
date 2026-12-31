"""Bans of addresses that attack the site (R-033): escalating, hashed, public addresses only."""

import threading
from datetime import timedelta

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app import cli
from app.core.db import get_sessionmaker
from app.core.time import utcnow
from app.models.auth import IpBan
from app.models.user import User
from app.services import ip_bans, rate_limit
from app.services.ip_bans import ADMIN, SIGNIN, SITE
from app.worker import periodic
from tests.support import make_user

pytestmark = pytest.mark.usefixtures("clean_auth")

IP = "8.8.8.8"
OTHER = "9.9.9.9"
HOUR = timedelta(hours=1)


@pytest.mark.parametrize("scope", [SIGNIN, ADMIN])
def test_a_repeated_guesser_is_banned_for_an_hour_a_day_then_a_week(
    db: Session, scope: str
) -> None:
    now = utcnow()
    for length in (HOUR, 24 * HOUR, 7 * 24 * HOUR, 7 * 24 * HOUR):
        until = ip_bans.strike(db, scope, IP, now=now)
        assert until == now + length
        assert ip_bans.banned_until(db, scope, IP, now=until - timedelta(seconds=1)) == until
        assert ip_bans.banned_until(db, scope, IP, now=until) is None
        now = until + timedelta(minutes=1)


def test_a_ban_from_the_whole_site_is_always_one_hour(db: Session) -> None:
    """People behind one operator address share it: a neighbour must not cost them a week."""
    now = utcnow()
    for _ in range(4):
        until = ip_bans.strike(db, SITE, IP, now=now)
        assert until == now + HOUR
        now = until


def test_a_strike_during_a_ban_does_not_make_it_longer(db: Session) -> None:
    now = utcnow()
    until = ip_bans.strike(db, SIGNIN, IP, now=now)
    assert ip_bans.strike(db, SIGNIN, IP, now=now + timedelta(minutes=5)) == until
    assert ip_bans.strike(db, SIGNIN, IP, now=until) == until + 24 * HOUR  # only the second one


def test_strikes_at_the_same_moment_count_once() -> None:
    results = []

    def hit() -> None:
        with get_sessionmaker()() as session:
            results.append(ip_bans.strike(session, SITE, IP))
            session.commit()

    threads = [threading.Thread(target=hit) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    with get_sessionmaker()() as session:
        assert session.scalar(select(IpBan.strikes)) == 1
    assert len(results) == 6 and len(set(results)) == 1


def test_a_ban_touches_only_its_address_and_scope(db: Session) -> None:
    ip_bans.strike(db, SIGNIN, IP)
    assert ip_bans.banned_until(db, SIGNIN, IP) is not None
    assert ip_bans.banned_until(db, SITE, IP) is None
    assert ip_bans.banned_until(db, SIGNIN, OTHER) is None


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.0.0.5",
        "172.30.0.1",
        "192.168.1.7",
        "100.64.0.9",
        "::1",
        "fd00:30::/64",
        "fe80::/64",
        "testclient",
        "unknown",
        "",
    ],
)
def test_an_address_that_is_not_public_is_never_banned(db: Session, address: str) -> None:
    """A wrong proxy setting makes every visitor look like the proxy: one scanner must not be
    able to ban them all."""
    assert not ip_bans.bannable(address)
    assert ip_bans.strike(db, SITE, address) is None
    assert ip_bans.banned_until(db, SITE, address) is None
    assert db.scalar(select(func.count()).select_from(IpBan)) == 0


def test_an_ipv6_subscriber_is_one_address(db: Session) -> None:
    first = rate_limit.ip_key("2a00:1450:4001:81b::200e")
    assert ip_bans.bannable(first)
    ip_bans.strike(db, SITE, first)
    same_subscriber = rate_limit.ip_key("2a00:1450:4001:81b:ffff::1")
    neighbour = rate_limit.ip_key("2a00:1450:4001:81c::1")
    assert ip_bans.banned_until(db, SITE, same_subscriber) is not None
    assert ip_bans.banned_until(db, SITE, neighbour) is None


def test_the_address_is_stored_only_as_a_hash(db: Session) -> None:
    ip_bans.strike(db, SITE, IP)
    row = db.execute(text("SELECT * FROM ip_bans")).mappings().one()
    assert len(row["key_hash"]) == 64
    assert IP not in str(dict(row))


def test_failures_ban_on_the_last_allowed_one_and_start_again_after(db: Session) -> None:
    def fail() -> bool:
        return ip_bans.count_failure(db, "t", IP, limit=3, window=HOUR, ban=SIGNIN) is not None

    assert [fail() for _ in range(3)] == [False, False, True]
    # The counter starts over, so the next ban needs three new failures.
    db.execute(text("UPDATE ip_bans SET banned_until = now() - interval '1 minute'"))
    assert [fail() for _ in range(3)] == [False, False, True]


def test_failures_of_an_unbannable_address_write_nothing(db: Session) -> None:
    before = db.execute(text("SELECT count(*) FROM rate_limits")).scalar_one()
    for _ in range(5):
        assert ip_bans.count_failure(db, "t", "10.0.0.5", limit=3, window=HOUR, ban=SITE) is None
    assert db.execute(text("SELECT count(*) FROM rate_limits")).scalar_one() == before


def test_active_lists_only_current_bans_of_the_scope(db: Session) -> None:
    now = utcnow()
    ip_bans.strike(db, SITE, IP, now=now)
    ip_bans.strike(db, SIGNIN, OTHER, now=now)
    ip_bans.strike(db, SITE, OTHER, now=now - 2 * HOUR)  # over
    assert ip_bans.active(db, SITE, now=now) == {ip_bans.ban_key(SITE, IP): now + HOUR}


def test_old_bans_are_purged_30_days_after_their_last_change(db: Session) -> None:
    now = utcnow()
    ip_bans.strike(db, SITE, IP, now=now - ip_bans.BANS_KEPT)
    ip_bans.strike(db, SITE, OTHER, now=now - ip_bans.BANS_KEPT + timedelta(minutes=1))
    periodic._run_purge(db, {})
    assert list(db.scalars(select(IpBan.key_hash))) == [ip_bans.ban_key(SITE, OTHER)]


# --- owner's commands -------------------------------------------------------------------------


def _ban(*scopes: str, ip: str = IP) -> None:
    with get_sessionmaker()() as session:
        for scope in scopes:
            ip_bans.strike(session, scope, ip)
        session.commit()


def _banned(scope: str, ip: str = IP) -> bool:
    with get_sessionmaker()() as session:
        return ip_bans.banned_until(session, scope, ip) is not None


def test_cli_lift_removes_every_ban_of_one_address(capsys) -> None:
    _ban(SITE, SIGNIN, ADMIN)
    _ban(SITE, ip=OTHER)
    assert cli.main(["bans", "count"]) == 0
    assert "site: 2" in capsys.readouterr().out
    assert cli.main(["bans", "lift", "--ip", IP]) == 0
    assert "3 bans" in capsys.readouterr().out
    assert not any(_banned(scope) for scope in ip_bans.SCOPES)
    assert _banned(SITE, OTHER)


def test_cli_lift_refuses_something_that_is_not_an_address(capsys) -> None:
    assert cli.main(["bans", "lift", "--ip", "ustoiman.tj"]) == 1
    assert "not an IP address" in capsys.readouterr().err


def test_lift_also_forgets_the_failures_counted_so_far(db: Session) -> None:
    for _ in range(ip_bans.PROBE_LIMIT - 1):
        ip_bans.count_probe(db, IP)
    ip_bans.lift(db, IP)
    assert ip_bans.count_probe(db, IP) is None


def test_admin_unlock_with_an_address_lifts_its_signin_ban() -> None:
    user_id = make_user("boss@example.com")
    with get_sessionmaker()() as session:
        user = session.get(User, user_id)
        assert user is not None
        user.is_admin, user.telegram_id = True, 777001
        session.commit()
    _ban(SIGNIN, ADMIN)
    assert cli.main(["admin", "unlock", "boss@example.com", "--ip", IP]) == 0
    assert not _banned(SIGNIN) and not _banned(ADMIN)
