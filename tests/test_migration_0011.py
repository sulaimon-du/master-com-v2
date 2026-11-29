"""Migration 0011 adds the import tables and takes them away cleanly (restores head afterwards)."""

from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, text

from tests.conftest import ALEMBIC_INI

TABLES = {"import_batches", "import_rows"}


def test_import_tables_come_and_go(migrated_engine) -> None:
    cfg = Config(ALEMBIC_INI)
    user_id = None
    try:
        with migrated_engine.begin() as c:
            user_id = c.execute(
                text("INSERT INTO users (email) VALUES ('mig11@example.com') RETURNING id")
            ).scalar_one()
            batch = c.execute(
                text(
                    "INSERT INTO import_batches (admin_id, filename) VALUES (:u, 'a.csv') "
                    "RETURNING id"
                ),
                {"u": user_id},
            ).scalar_one()
            c.execute(
                text(
                    "INSERT INTO import_rows (batch_id, line_no, status, error_code) "
                    "VALUES (:b, 2, 'blocked', 'blocklist')"
                ),
                {"b": batch},
            )
        command.downgrade(cfg, "0010")
        assert not TABLES & set(inspect(migrated_engine).get_table_names())
        command.upgrade(cfg, "head")
        assert set(inspect(migrated_engine).get_table_names()) >= TABLES
    finally:
        try:
            command.upgrade(cfg, "head")
        finally:
            with migrated_engine.begin() as c:
                c.execute(text("DELETE FROM import_batches WHERE admin_id = :v"), {"v": user_id})
                c.execute(text("DELETE FROM users WHERE id = :v"), {"v": user_id})
