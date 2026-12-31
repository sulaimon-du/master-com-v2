"""Migration 0018 adds `master_services` and the unit "day" (R-037) and takes them away cleanly.
A price per day has no older unit, so it becomes "by agreement"."""

from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, text

from tests.conftest import ALEMBIC_INI


def test_services_and_the_day_come_and_go(migrated_engine) -> None:
    cfg = Config(ALEMBIC_INI)
    with migrated_engine.begin() as c:
        user_id = c.execute(
            text("INSERT INTO users (email) VALUES ('mig18@example.com') RETURNING id")
        ).scalar_one()
        city_id = c.execute(text("SELECT id FROM cities LIMIT 1")).scalar_one_or_none()
        own_city = city_id is None
        if own_city:
            city_id = c.execute(
                text(
                    "INSERT INTO cities (slug, name_ru, name_tg, region, kind, sort_order) "
                    "VALUES ('mig18', 'Город', 'Шаҳр', 'dushanbe', 'city', 1) RETURNING id"
                )
            ).scalar_one()
        request_id = c.execute(
            text(
                "INSERT INTO requests (client_id, city_id, description, timing, status, "
                "budget_amount, budget_unit) "
                "VALUES (:u, :c, 'Работа', 'flexible', 'open', 300, 'day') RETURNING id"
            ),
            {"u": user_id, "c": city_id},
        ).scalar_one()
    try:
        command.downgrade(cfg, "0017")
        assert not inspect(migrated_engine).has_table("master_services")
        with migrated_engine.begin() as c:
            row = c.execute(
                text("SELECT budget_amount, budget_unit FROM requests WHERE id = :r"),
                {"r": request_id},
            ).one()
        assert tuple(row) == (None, None)
    finally:
        command.upgrade(cfg, "head")
        with migrated_engine.begin() as c:
            c.execute(text("DELETE FROM requests WHERE id = :r"), {"r": request_id})
            if own_city:
                c.execute(text("DELETE FROM cities WHERE id = :c"), {"c": city_id})
            c.execute(text("DELETE FROM users WHERE id = :u"), {"u": user_id})
    assert inspect(migrated_engine).has_table("master_services")
