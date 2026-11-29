"""Migration 0013 lets a completed request lose its client phone (account deletion); the
downgrade refuses while such a request exists (restores head afterwards)."""

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import City, JobRequest
from tests.conftest import ALEMBIC_INI
from tests.test_constraints import NOW, master, user


def test_completed_requests_may_lose_the_phone_and_the_downgrade_guards_it(
    migrated_engine,
) -> None:
    cfg = Config(ALEMBIC_INI)
    with Session(migrated_engine) as s:
        city = City(slug="t-mig13", name_ru="М", name_tg="М", region="dushanbe", kind="city")
        client, owner = user(), user()
        s.add_all([city, client, owner])
        s.flush()
        m = master(owner)
        s.add(m)
        s.flush()
        done = JobRequest(
            client_id=client.id,
            city_id=city.id,
            description="Tile it",
            timing="urgent",
            status="completed",
            completed_at=NOW,
            chosen_master_id=m.id,
            master_chosen_at=NOW,
            client_phone=None,  # a deleted client's
        )
        s.add(done)
        s.commit()
        done_id, ids = done.id, (client.id, owner.id, m.id, city.id)
    try:
        with Session(migrated_engine) as s:  # a chosen request still needs the phone
            s.add(
                JobRequest(
                    client_id=ids[0],
                    city_id=ids[3],
                    description="Tile it",
                    timing="urgent",
                    status="master_chosen",
                    chosen_master_id=ids[2],
                    master_chosen_at=NOW,
                )
            )
            with pytest.raises(IntegrityError, match="ck_requests_client_phone_when_chosen"):
                s.flush()
        with pytest.raises(RuntimeError, match="completed requests of deleted accounts"):
            command.downgrade(cfg, "0012")
        with migrated_engine.begin() as c:
            c.execute(text("DELETE FROM requests WHERE id = :i"), {"i": done_id})
        command.downgrade(cfg, "0012")
        command.upgrade(cfg, "head")
    finally:
        try:
            command.upgrade(cfg, "head")
        finally:
            with migrated_engine.begin() as c:
                c.execute(text("DELETE FROM requests WHERE id = :i"), {"i": done_id})
                c.execute(text("DELETE FROM master_profiles WHERE id = :m"), {"m": ids[2]})
                c.execute(text("DELETE FROM users WHERE id = ANY(:u)"), {"u": [ids[0], ids[1]]})
                c.execute(text("DELETE FROM cities WHERE id = :c"), {"c": ids[3]})
