"""Migration 0008 on rows written under the 0007 schema (restores head afterwards)."""

from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, text

from tests.conftest import ALEMBIC_INI
from tests.test_constraints import NOW


def test_existing_sessions_become_site_sessions(migrated_engine) -> None:
    cfg = Config(ALEMBIC_INI)
    try:
        command.downgrade(cfg, "0007")
        assert not inspect(migrated_engine).has_table("admin_actions")
        with migrated_engine.begin() as c:
            user_id = c.execute(
                text(
                    "INSERT INTO users (email, name) VALUES ('mig8@example.com', 'M') RETURNING id"
                )
            ).scalar_one()
            c.execute(
                text(
                    "INSERT INTO auth_sessions (user_id, token_hash, last_seen_at, expires_at) "
                    "VALUES (:u, :h, :t, :t)"
                ),
                {"u": user_id, "h": "e" * 64, "t": NOW},
            )
        command.upgrade(cfg, "head")
        with migrated_engine.connect() as c:
            kind = c.execute(
                text("SELECT kind FROM auth_sessions WHERE user_id = :u"), {"u": user_id}
            ).scalar_one()
        assert kind == "site"
        tables = set(inspect(migrated_engine).get_table_names())
        assert {"admin_actions", "admin_login_challenges"} <= tables
    finally:
        try:
            command.upgrade(cfg, "head")
        finally:
            with migrated_engine.begin() as c:
                c.execute(text("DELETE FROM users WHERE email = 'mig8@example.com'"))
