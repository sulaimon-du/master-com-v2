"""Migration 0016 adds `telegram_link_confirms` (week 12, A7) and takes it away cleanly.
A confirmation goes with its link token."""

from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, text

from tests.conftest import ALEMBIC_INI


def test_link_confirms_come_and_go(migrated_engine) -> None:
    cfg = Config(ALEMBIC_INI)
    try:
        assert inspect(migrated_engine).has_table("telegram_link_confirms")
        with migrated_engine.begin() as c:
            user_id = c.execute(
                text("INSERT INTO users (email) VALUES ('mig16@example.com') RETURNING id")
            ).scalar_one()
            token_id = c.execute(
                text(
                    "INSERT INTO auth_tokens (user_id, purpose, token_hash, expires_at) "
                    "VALUES (:u, 'tg_link', repeat('a', 64), now()) RETURNING id"
                ),
                {"u": user_id},
            ).scalar_one()
            c.execute(
                text(
                    "INSERT INTO telegram_link_confirms "
                    "(token_hash, link_token_id, telegram_id, telegram_name, expires_at) "
                    "VALUES (repeat('b', 64), :t, 777, '@x', now())"
                ),
                {"t": token_id},
            )
            c.execute(text("DELETE FROM auth_tokens WHERE id = :t"), {"t": token_id})
            left = c.execute(text("SELECT count(*) FROM telegram_link_confirms")).scalar_one()
            assert left == 0
            c.execute(text("DELETE FROM users WHERE id = :u"), {"u": user_id})
        command.downgrade(cfg, "0015")
        assert not inspect(migrated_engine).has_table("telegram_link_confirms")
    finally:
        command.upgrade(cfg, "head")
    assert inspect(migrated_engine).has_table("telegram_link_confirms")
