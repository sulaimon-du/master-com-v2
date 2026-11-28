"""Migration 0009 counts completed requests written before week 10 (restores head afterwards)."""

from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.models import City, JobRequest, MasterProfile
from tests.conftest import ALEMBIC_INI
from tests.test_constraints import NOW, master, user


def test_completed_requests_are_counted_for_their_master(migrated_engine) -> None:
    cfg = Config(ALEMBIC_INI)
    with Session(migrated_engine) as s:
        city = City(slug="t-mig9", name_ru="М", name_tg="М", region="dushanbe", kind="city")
        client, owner, idle_owner = user(), user(), user()
        s.add_all([city, client, owner, idle_owner])
        s.flush()
        busy, idle = master(owner), master(idle_owner, completed_requests_count=7)
        s.add_all([busy, idle])
        s.flush()
        base = {
            "client_id": client.id,
            "city_id": city.id,
            "description": "Tile it",
            "timing": "urgent",
            "chosen_master_id": busy.id,
            "master_chosen_at": NOW,
            "client_phone": "+992901234567",
        }
        rows = [
            JobRequest(**base, status="completed", completed_at=NOW),
            JobRequest(**base, status="completed", completed_at=NOW, hidden_at=NOW),
            JobRequest(**base, status="master_chosen"),
        ]
        s.add_all(rows)
        s.commit()
        request_ids = [r.id for r in rows]
        ids = (client.id, owner.id, idle_owner.id, busy.id, idle.id, city.id)

    try:
        command.downgrade(cfg, "0008")
        with migrated_engine.begin() as c:
            c.execute(
                text("UPDATE master_profiles SET completed_requests_count = 0 WHERE id = :m"),
                {"m": ids[3]},
            )
        command.upgrade(cfg, "head")
        with Session(migrated_engine) as s:
            assert s.get(MasterProfile, ids[3]).completed_requests_count == 2
            assert s.get(MasterProfile, ids[4]).completed_requests_count == 0
    finally:
        try:
            command.upgrade(cfg, "head")
        finally:
            with migrated_engine.begin() as c:
                c.execute(text("DELETE FROM requests WHERE id = ANY(:r)"), {"r": request_ids})
                c.execute(
                    text("DELETE FROM master_profiles WHERE id = ANY(:m)"),
                    {"m": [ids[3], ids[4]]},
                )
                c.execute(text("DELETE FROM users WHERE id = ANY(:u)"), {"u": list(ids[:3])})
                c.execute(text("DELETE FROM cities WHERE id = :c"), {"c": ids[5]})
