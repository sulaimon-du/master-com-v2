"""Migration 0015 recounts every rating with one review per author, the newest (R-031)."""

from datetime import timedelta
from decimal import Decimal

from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.models import City, JobRequest, MasterProfile, MasterSearch, Review
from tests.conftest import ALEMBIC_INI
from tests.test_constraints import NOW, master, user


def test_ratings_are_recounted_one_review_per_author(migrated_engine) -> None:
    cfg = Config(ALEMBIC_INI)
    with Session(migrated_engine) as s:
        city = City(slug="t-mig15", name_ru="М", name_tg="М", region="dushanbe", kind="city")
        farmer, real, owner, idle_owner = user(), user(), user(), user()
        s.add_all([city, farmer, real, owner, idle_owner])
        s.flush()
        busy = master(owner)
        idle = master(idle_owner, reviews_count=7, rating_avg=Decimal("5"))
        s.add_all([busy, idle])
        s.flush()
        s.add(MasterSearch(master_id=busy.id, rating_score=Decimal("1")))
        reviews = [
            # author, rating, age in days, hidden
            (farmer, 1, 3, False),
            (farmer, 2, 2, False),
            (farmer, 5, 1, False),  # the farmer's newest: counts
            (real, 4, 5, False),  # counts
            (real, 1, 0, True),  # newer, but hidden: never counts
        ]
        requests, rows = [], []
        for author, rating, age, hidden in reviews:
            request = JobRequest(
                client_id=author.id,
                city_id=city.id,
                description="Tile it",
                timing="urgent",
                status="completed",
                chosen_master_id=busy.id,
                master_chosen_at=NOW,
                completed_at=NOW,
                client_phone="+992901234567",
            )
            s.add(request)
            s.flush()
            requests.append(request.id)
            rows.append(
                Review(
                    request_id=request.id,
                    master_id=busy.id,
                    author_id=author.id,
                    rating=rating,
                    text="Всё хорошо сделал",
                    created_at=NOW - timedelta(days=age),
                    hidden_at=NOW if hidden else None,
                )
            )
        s.add_all(rows)
        s.commit()
        review_ids = [r.id for r in rows]
        users = [farmer.id, real.id, owner.id, idle_owner.id]
        masters, city_id = [busy.id, idle.id], city.id

    try:
        command.downgrade(cfg, "0014")
        command.upgrade(cfg, "head")
        with Session(migrated_engine) as s:
            busy_row, idle_row = s.get(MasterProfile, masters[0]), s.get(MasterProfile, masters[1])
            assert (busy_row.reviews_count, busy_row.rating_avg, busy_row.rating_score) == (
                2,
                Decimal("4.50"),
                Decimal("4.143"),  # (20 + 9) / 7
            )
            assert (idle_row.reviews_count, idle_row.rating_avg, idle_row.rating_score) == (
                0,
                None,
                None,
            )
            assert s.get(MasterSearch, masters[0]).rating_score == Decimal("4.143")
    finally:
        try:
            command.upgrade(cfg, "head")
        finally:
            with migrated_engine.begin() as c:
                c.execute(text("DELETE FROM reviews WHERE id = ANY(:r)"), {"r": review_ids})
                c.execute(text("DELETE FROM requests WHERE id = ANY(:r)"), {"r": requests})
                c.execute(
                    text("DELETE FROM master_search WHERE master_id = ANY(:m)"), {"m": masters}
                )
                c.execute(text("DELETE FROM master_profiles WHERE id = ANY(:m)"), {"m": masters})
                c.execute(text("DELETE FROM users WHERE id = ANY(:u)"), {"u": users})
                c.execute(text("DELETE FROM cities WHERE id = :c"), {"c": city_id})
