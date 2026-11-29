"""Migration 0014 adds the one-open-thread indexes, the guest's language, the `support_reply`
event and the `support_thread` audit target, and takes them away cleanly (restores head)."""

from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, text

from tests.conftest import ALEMBIC_INI


def _indexes(engine) -> set[str]:  # type: ignore[no-untyped-def]
    return {i["name"] for i in inspect(engine).get_indexes("support_threads")}


def test_support_changes_come_and_go(migrated_engine) -> None:
    cfg = Config(ALEMBIC_INI)
    user_id = None
    try:
        with migrated_engine.begin() as c:
            user_id = c.execute(
                text("INSERT INTO users (email) VALUES ('mig14@example.com') RETURNING id")
            ).scalar_one()
            c.execute(
                text(
                    "INSERT INTO notification_prefs (user_id, event, channel, enabled) "
                    "VALUES (:u, 'support_reply', 'email', false)"
                ),
                {"u": user_id},
            )
            c.execute(
                text(
                    "INSERT INTO admin_actions (admin_id, action, target_type, target_id) "
                    "VALUES (NULL, 'support_reply', 'support_thread', 1)"
                )
            )
            c.execute(
                text(
                    "INSERT INTO jobs (kind, payload) VALUES ('notify', "
                    '\'{"event": "support_reply"}\'::jsonb)'
                )
            )
        command.downgrade(cfg, "0013")
        assert not {"uq_support_threads_open_user", "uq_support_threads_open_guest"} & _indexes(
            migrated_engine
        )
        columns = {c["name"] for c in inspect(migrated_engine).get_columns("support_threads")}
        assert "guest_locale" not in columns
        with migrated_engine.begin() as c:
            for sql in (
                "SELECT 1 FROM notification_prefs WHERE event = 'support_reply'",
                "SELECT 1 FROM admin_actions WHERE target_type = 'support_thread'",
                "SELECT 1 FROM jobs WHERE payload->>'event' = 'support_reply'",
            ):
                assert not c.execute(text(sql)).first(), sql
        command.upgrade(cfg, "head")
        assert {"uq_support_threads_open_user", "uq_support_threads_open_guest"} <= _indexes(
            migrated_engine
        )
    finally:
        try:
            command.upgrade(cfg, "head")
        finally:
            with migrated_engine.begin() as c:
                c.execute(text("DELETE FROM notification_prefs WHERE user_id = :v"), {"v": user_id})
                c.execute(text("DELETE FROM users WHERE id = :v"), {"v": user_id})
