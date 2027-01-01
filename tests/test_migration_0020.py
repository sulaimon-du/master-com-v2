"""Migration 0020 (R-044) goes back without showing a private request to everybody."""

from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, text

from tests.conftest import ALEMBIC_INI

INSERT = (
    "INSERT INTO requests (client_id, city_id, description, timing, status, direct_only) "
    "VALUES (:u, :c, 'Работа', 'flexible', 'open', :d) RETURNING id"
)


def test_a_private_request_is_hidden_by_the_downgrade(migrated_engine) -> None:
    cfg = Config(ALEMBIC_INI)
    with migrated_engine.begin() as c:
        user = c.execute(
            text("INSERT INTO users (email) VALUES ('mig20@example.com') RETURNING id")
        ).scalar_one()
        city = c.execute(
            text(
                "INSERT INTO cities (slug, name_ru, name_tg, region, kind, sort_order) "
                "VALUES ('mig20', 'Город', 'Шаҳр', 'dushanbe', 'city', 1) RETURNING id"
            )
        ).scalar_one()
        private, ordinary, done = (
            c.execute(text(INSERT), {"u": user, "c": city, "d": d}).scalar_one()
            for d in (True, False, True)
        )
        c.execute(
            text(
                "UPDATE requests SET status = 'closed', close_reason = 'client_closed', "
                "closed_at = now() WHERE id = :id"
            ),
            {"id": done},
        )
    try:
        command.downgrade(cfg, "0019")
        assert "direct_only" not in {
            col["name"] for col in inspect(migrated_engine).get_columns("requests")
        }
        with migrated_engine.begin() as c:
            hidden = dict(
                c.execute(
                    text("SELECT id, hidden_at IS NOT NULL FROM requests WHERE client_id = :u"),
                    {"u": user},
                ).all()
            )
        # Only an open request is in anybody's feed; the others stay as their people know them.
        assert hidden == {private: True, ordinary: False, done: False}
    finally:
        command.upgrade(cfg, "head")
        with migrated_engine.begin() as c:
            c.execute(text("DELETE FROM requests WHERE client_id = :u"), {"u": user})
            c.execute(text("DELETE FROM cities WHERE id = :c"), {"c": city})
            c.execute(text("DELETE FROM users WHERE id = :u"), {"u": user})
