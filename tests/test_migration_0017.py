"""Migration 0017 adds `ip_bans` (R-033) and takes it away cleanly."""

from alembic import command
from alembic.config import Config
from sqlalchemy import inspect

from tests.conftest import ALEMBIC_INI


def test_ip_bans_come_and_go(migrated_engine) -> None:
    cfg = Config(ALEMBIC_INI)
    try:
        columns = {c["name"] for c in inspect(migrated_engine).get_columns("ip_bans")}
        assert columns == {"key_hash", "scope", "strikes", "banned_until", "updated_at"}
        command.downgrade(cfg, "0016")
        assert not inspect(migrated_engine).has_table("ip_bans")
    finally:
        command.upgrade(cfg, "head")
    assert inspect(migrated_engine).has_table("ip_bans")
