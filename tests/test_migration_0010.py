"""Migration 0010 adds the chat tables and takes them away cleanly (restores head afterwards)."""

from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, text

from tests.conftest import ALEMBIC_INI


def test_chat_tables_come_and_go_with_their_complaints(migrated_engine) -> None:
    cfg = Config(ALEMBIC_INI)
    ids: dict[str, int] = {}
    try:
        with migrated_engine.begin() as c:
            ids["user"] = c.execute(
                text(
                    "INSERT INTO users (email, name) VALUES ('mig10@example.com', 'M') RETURNING id"
                )
            ).scalar_one()
            ids["city"] = c.execute(
                text(
                    "INSERT INTO cities (slug, name_ru, name_tg, region, kind) "
                    "VALUES ('t-mig10', 'М', 'М', 'dushanbe', 'city') RETURNING id"
                )
            ).scalar_one()
            ids["master"] = c.execute(
                text(
                    "INSERT INTO master_profiles (user_id, slug, display_name) "
                    "VALUES (:u, 'mig10-master', 'M') RETURNING id"
                ),
                {"u": ids["user"]},
            ).scalar_one()
            ids["request"] = c.execute(
                text(
                    "INSERT INTO requests (client_id, city_id, description, timing) "
                    "VALUES (:u, :c, 'Fix it', 'urgent') RETURNING id"
                ),
                {"u": ids["user"], "c": ids["city"]},
            ).scalar_one()
            thread = c.execute(
                text(
                    "INSERT INTO chat_threads (request_id, master_id) VALUES (:r, :m) RETURNING id"
                ),
                {"r": ids["request"], "m": ids["master"]},
            ).scalar_one()
            message = c.execute(
                text(
                    "INSERT INTO chat_messages (thread_id, sender_id, kind, text) "
                    "VALUES (:t, :u, 'text', 'hi') RETURNING id"
                ),
                {"t": thread, "u": ids["user"]},
            ).scalar_one()
            c.execute(
                text(
                    "INSERT INTO complaints (reporter_id, reason, chat_message_id) "
                    "VALUES (:u, 'spam', :m)"
                ),
                {"u": ids["user"], "m": message},
            )
            c.execute(
                text(
                    "INSERT INTO notification_prefs (user_id, event, channel, enabled) "
                    "VALUES (:u, 'chat_message', 'email', false)"
                ),
                {"u": ids["user"]},
            )
            c.execute(
                text("INSERT INTO jobs (kind, payload) VALUES ('chat_message', :p)"),
                {"p": f'{{"message_id": {message}}}'},
            )
        command.downgrade(cfg, "0009")
        tables = set(inspect(migrated_engine).get_table_names())
        assert not {"chat_threads", "chat_messages"} & tables
        columns = {c["name"] for c in inspect(migrated_engine).get_columns("complaints")}
        assert "chat_message_id" not in columns
        with migrated_engine.connect() as c:
            left = c.execute(
                text(
                    "SELECT (SELECT count(*) FROM complaints WHERE reporter_id = :u)"
                    " + (SELECT count(*) FROM notification_prefs WHERE user_id = :u)"
                    " + (SELECT count(*) FROM jobs WHERE kind = 'chat_message')"
                ),
                {"u": ids["user"]},
            ).scalar_one()
        assert left == 0
        command.upgrade(cfg, "head")
        assert {"chat_threads", "chat_messages"} <= set(inspect(migrated_engine).get_table_names())
    finally:
        try:
            command.upgrade(cfg, "head")
        finally:
            with migrated_engine.begin() as c:
                for sql, key in (
                    ("DELETE FROM complaints WHERE reporter_id = :v", "user"),
                    ("DELETE FROM requests WHERE id = :v", "request"),
                    ("DELETE FROM master_profiles WHERE id = :v", "master"),
                    ("DELETE FROM users WHERE id = :v", "user"),
                    ("DELETE FROM cities WHERE id = :v", "city"),
                ):
                    c.execute(text(sql), {"v": ids.get(key)})
