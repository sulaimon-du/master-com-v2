"""Owner commands.

    uv run python -m app.cli admin grant <email>
    uv run python -m app.cli admin revoke <email>
    uv run python -m app.cli admin emergency-code <email>
    uv run python -m app.cli admin unlock <email> [--ip <address>]

    uv run python -m app.cli bans count
    uv run python -m app.cli bans lift --ip <address>

    uv run python -m app.cli claims list
    uv run python -m app.cli claims approve <id>
    uv run python -m app.cli claims reject <id>
    uv run python -m app.cli search rebuild
    uv run python -m app.cli worker run-once
    uv run python -m app.cli demo seed [--count 10]
    uv run python -m app.cli demo remove

Demo accounts (R-027) on staging: run from a laptop with the staging settings in the
git-ignored `.env.staging`: `uv run --env-file .env.staging python -m app.cli demo seed`.

On staging (no shell on Render free) the same decision is one statement in the Neon SQL Editor:
    UPDATE google_claims SET status = 'approved', resolved_at = now()
    WHERE id = <id> AND status = 'pending';
"""

import argparse
import getpass
import sys

from sqlalchemy.engine import make_url

from app.core.config import Settings, get_settings
from app.core.db import get_sessionmaker
from app.models.user import User
from app.schemas.auth import PASSWORD_MAX, PASSWORD_MIN
from app.services import admin_auth, auth, ip_bans, jobs, rate_limit, search_index
from app.services.storage import get_storage
from app.worker import loop, periodic

DEMO_COUNT = 10  # app.seed.demo.MASTERS; a literal so other commands never import demo code


def demo_target(settings: Settings) -> str:
    """Where the demo command writes: environment, database host and name, storage.

    Never the database user or password.
    """
    url = make_url(str(settings.database_url))
    return (
        f"target: APP_ENV={settings.app_env}, database={url.host or 'local socket'}/"
        f"{url.database or ''}, storage={'R2' if settings.r2_enabled else 'disk'}"
    )


def run_demo(args: argparse.Namespace) -> int:
    """Seed or remove the demo accounts. Prints counts only, never the password."""
    from app.seed import demo  # lazy: the deploy-time `search rebuild` never loads demo code

    settings = get_settings()
    if settings.app_env == "production":
        print("demo accounts are never created or removed in production", file=sys.stderr)
        return 2
    if settings.is_production_like and not settings.r2_enabled:
        # Local disk on a laptop would hold the photos while the staging site points at R2.
        print("staging needs the R2 settings for demo photos; nothing was done", file=sys.stderr)
        return 2
    storage = get_storage()
    print(demo_target(settings))
    with get_sessionmaker()() as db:
        if args.action == "seed":
            written: list[str] = []
            try:
                stats = demo.seed(
                    db,
                    storage,
                    count=args.count,
                    accounts_file=demo.ACCOUNTS_FILE,
                    written=written,
                )
                db.commit()
            except BaseException as exc:
                db.rollback()
                demo.delete_files(storage, written)  # nothing points at them any more
                if isinstance(exc, demo.DemoError):
                    print(str(exc), file=sys.stderr)
                    return 1
                raise
            print(demo.describe(stats))
            print(f"sign-in details: {demo.ACCOUNTS_FILE.relative_to(demo.ROOT)}")
            return 0
        try:
            removed = demo.remove(db)
        except demo.DemoError as exc:
            db.rollback()
            print(str(exc), file=sys.stderr)
            return 1
        db.commit()
        failed = demo.delete_files(storage, removed.keys)
        print(
            f"removed {removed.users} demo users, {removed.masters} masters, "
            f"{removed.photos} portfolio photos, {removed.requests} requests; "
            f"{removed.unlinked} closed real requests unlinked from a demo master; "
            f"{len(removed.keys) - failed} files deleted, {failed} failed"
        )
        return 0


ADMIN_ERRORS = {
    "not_found": "no account with this email",
    "inactive": "the account is blocked or deleted",
    "no_telegram": "link Telegram to this account first: the sign-in code is sent there",
    "not_admin": "this account is not an admin (or is blocked, or has no Telegram)",
    "no_secret": "ADMIN_CODE_SECRET is not set (it must equal the site's)",
    "no_challenge": "no sign-in is waiting: enter the email and password at /admin/signin "
    "first, then run this again within 5 minutes",
}


def _ask_password() -> str | None:
    """Ask twice without echo. Never printed or logged."""
    first = getpass.getpass("New admin password: ")
    if not PASSWORD_MIN <= len(first) <= PASSWORD_MAX:
        print(f"the password needs {PASSWORD_MIN}-{PASSWORD_MAX} characters", file=sys.stderr)
        return None
    if getpass.getpass("Repeat it: ") != first:
        print("the passwords differ; nothing was changed", file=sys.stderr)
        return None
    return first


def run_admin(args: argparse.Namespace) -> int:
    """Grant or revoke admin rights, clear the sign-in lockout of an admin's email, or print an
    emergency sign-in code (spec Part 1)."""
    password = _ask_password() if args.action == "grant" else None
    if args.action == "grant" and password is None:
        return 1
    with get_sessionmaker()() as db:
        try:
            if args.action == "grant":
                assert password is not None  # noqa: S101
                admin_auth.grant(db, args.email, password)
                message = "admin rights granted; every session of the account was ended"
            elif args.action == "unlock":
                admin_auth.unlock(db, args.email, getattr(args, "ip", None))
                message = "unlocked"
            elif args.action == "revoke":
                admin_auth.revoke(db, args.email)
                message = "admin rights revoked; every session of the account was ended"
            else:
                code = admin_auth.emergency_code(db, args.email)
                message = f"one-time code (5 minutes, shown only now): {code}"
        except admin_auth.AdminAuthError as exc:
            db.rollback()
            print(ADMIN_ERRORS.get(exc.code, exc.code), file=sys.stderr)
            return 1
        db.commit()
    print(message)
    return 0


def run_bans(args: argparse.Namespace) -> int:
    """Count the current bans, or lift those of one address (R-033). Only hashes are stored, so
    banned addresses cannot be listed. The site notices a lifted ban within seconds."""
    with get_sessionmaker()() as db:
        if args.action == "count":
            for scope in ip_bans.SCOPES:
                print(f"{scope}: {len(ip_bans.active(db, scope))}")
            return 0
        key = rate_limit.ip_key(args.ip)
        if not ip_bans.is_address(key):
            print("not an IP address; nothing was changed", file=sys.stderr)
            return 1
        lifted = ip_bans.lift(db, key)
        db.commit()
    print(f"{lifted} bans lifted")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    groups = parser.add_subparsers(dest="group", required=True)
    claims = groups.add_parser("claims", help="Google requests for unconfirmed accounts (R-019)")
    actions = claims.add_subparsers(dest="action", required=True)
    actions.add_parser("list")
    for name in ("approve", "reject"):
        actions.add_parser(name).add_argument("claim_id", type=int)
    search = groups.add_parser("search", help="The master search index (week 7)")
    search.add_subparsers(dest="action", required=True).add_parser("rebuild")
    worker = groups.add_parser("worker", help="Background jobs (weeks 8-9)")
    worker.add_subparsers(dest="action", required=True).add_parser(
        "run-once", help="queue this window's timers and run every job due now"
    )
    demo_cmd = groups.add_parser("demo", help="Demo master accounts for staging (R-027)")
    demo_actions = demo_cmd.add_subparsers(dest="action", required=True)
    demo_actions.add_parser("seed").add_argument("--count", type=int, default=DEMO_COUNT)
    demo_actions.add_parser("remove")
    admin_cmd = groups.add_parser("admin", help="Admin rights and sign-in (week 10)")
    admin_actions = admin_cmd.add_subparsers(dest="action", required=True)
    for name in ("grant", "revoke", "emergency-code", "unlock"):
        admin_actions.add_parser(name).add_argument("email")
    admin_actions.choices["unlock"].add_argument(
        "--ip",
        help="also clear the admin sign-in counters and bans of this address (IPv6: its /64)",
    )
    bans_cmd = groups.add_parser("bans", help="Addresses banned for attacking the site (R-033)")
    bans_actions = bans_cmd.add_subparsers(dest="action", required=True)
    bans_actions.add_parser("count")
    bans_actions.add_parser("lift").add_argument("--ip", required=True)
    args = parser.parse_args(argv)
    if args.group == "bans":
        return run_bans(args)
    if args.group == "admin":
        return run_admin(args)
    if args.group == "demo":
        return run_demo(args)

    if args.group == "worker":
        return _worker_run_once()
    with get_sessionmaker()() as db:
        if args.group == "search":
            count = search_index.rebuild_all(db)
            db.commit()
            print(f"{count} search rows rebuilt")
            return 0
        if args.action == "list":
            for claim in auth.pending_google_claims(db):
                created = f"{claim.created_at:%Y-%m-%d %H:%M}"
                user = db.get(User, claim.user_id)
                # Approving these would do nothing: the owner proved the account meanwhile.
                note = "" if user and auth.claimable(user) else "\t(account no longer claimable)"
                print(f"{claim.id}\t{created}\t{claim.email}\t{claim.google_name or ''}{note}")
            return 0
        outcome, claim = auth.resolve_google_claim(
            db, args.claim_id, approve=args.action == "approve"
        )
        if outcome is not auth.Outcome.OK or claim is None:
            print(f"claim {args.claim_id} not found or already decided", file=sys.stderr)
            return 1
        db.commit()
        print(f"claim {claim.id} for {claim.email}: {claim.status}")
        if claim.status == "approved":
            print("It takes effect at the next Google sign-in, if the account is still unproven.")
        return 0


# Enough for a local run; jobs that keep queueing due jobs cannot spin forever.
RUN_ONCE_MAX_BATCHES = 100


def _worker_run_once() -> int:
    """Timers once, then batches until nothing is due (jobs a handler queues run too)."""
    factory = get_sessionmaker()
    loop.install_handlers()
    worker_id = jobs.new_worker_id()
    with factory() as db:
        periodic.schedule(db)
        db.commit()
    total = 0
    for _ in range(RUN_ONCE_MAX_BATCHES):
        claimed = jobs.run_once(factory, worker_id)
        total += claimed
        if claimed == 0:
            break
    print(f"{total} jobs run")
    return 0


if __name__ == "__main__":
    sys.exit(main())
