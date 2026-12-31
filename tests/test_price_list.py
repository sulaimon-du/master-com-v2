"""Services and prices of a master (R-037)."""

import re
import threading
from collections.abc import Iterator
from decimal import Decimal
from html import unescape

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.core.db import get_db, get_sessionmaker
from app.core.time import utcnow
from app.models import MasterProfile, MasterSearch, MasterService, User
from app.schemas.master import ServiceInput
from app.services import accounts, auth, claims, jobs, price_list, search
from app.services.price_list import PriceListError
from app.services.storage import get_storage
from tests import feed_support as fs
from tests.support import csrf_token

STEP = "/master/onboarding/services"


@pytest.fixture
def web(client: TestClient, db: Session, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    db.execute(text("DELETE FROM master_search"))
    monkeypatch.setattr(jobs, "enqueue", lambda *a, **k: None)
    client.app.dependency_overrides[get_db] = lambda: db  # type: ignore[attr-defined]
    yield client
    client.app.dependency_overrides.pop(get_db, None)  # type: ignore[attr-defined]


@pytest.fixture
def owner(db: Session) -> tuple[User, MasterProfile]:
    return fs.master(db, cities=("dushanbe",))


def as_user(web: TestClient, db: Session, user: User | None) -> None:
    web.cookies.delete("mc_session")
    if user is not None:
        web.cookies.set("mc_session", auth.open_session(db, user))
    db.commit()  # a savepoint


def send(web: TestClient, path: str, **data: str):  # type: ignore[no-untyped-def]
    token = csrf_token(web)
    return web.post(path, data={"csrf_token": token, **data}, follow_redirects=False)


def service(
    name: str, kind: str = "negotiable", amount: str | None = None, unit: str | None = None
):  # type: ignore[no-untyped-def]
    return ServiceInput(name=name, kind=kind, amount=Decimal(amount) if amount else None, unit=unit)


def names(db: Session, master: MasterProfile) -> list[str]:
    return [s.name for s in price_list.services_of(db, master.id)]


def page(web: TestClient, path: str) -> str:
    r = web.get(path)
    assert r.status_code == 200
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", r.text)))


# --- rules --------------------------------------------------------------------------------------


def test_services_keep_the_masters_order(db: Session, owner: tuple[User, MasterProfile]) -> None:
    _, master = owner
    for name in ("Плитка", "Затирка", "Демонтаж"):
        price_list.save(db, master, service(name))
    assert names(db, master) == ["Плитка", "Затирка", "Демонтаж"]
    last = price_list.services_of(db, master.id)[-1]
    price_list.move_up(db, master, last.id)
    assert names(db, master) == ["Плитка", "Демонтаж", "Затирка"]
    price_list.move_up(db, master, price_list.services_of(db, master.id)[0].id)  # stays first
    price_list.remove(db, master, last.id)
    assert names(db, master) == ["Плитка", "Затирка"]
    price_list.save(db, master, service("Гидроизоляция"))
    assert names(db, master) == ["Плитка", "Затирка", "Гидроизоляция"]


@pytest.mark.parametrize(
    ("data", "code"),
    [
        (("   ",), "name"),
        (("а" * 61,), "name"),
        (("Плитка", "from"), "price"),
        (("Плитка", "exact", "80"), "price"),
        (("Плитка", "exact", None, "m2"), "price"),
        (("Плитка", "from", "0", "m2"), "price"),
        (("Плитка", "from", "-5", "m2"), "price"),
        (("Плитка", "from", "80.123", "m2"), "price"),
        (("Плитка", "from", "99999999999999", "m2"), "price"),
        (("Плитка", "from", "80", "km"), "price"),
        (("Плитка", "cheap"), "price"),
    ],
)
def test_wrong_values_are_refused(
    db: Session, owner: tuple[User, MasterProfile], data: tuple[str, ...], code: str
) -> None:
    with pytest.raises(PriceListError) as err:
        price_list.save(db, owner[1], service(*data))
    assert err.value.code == code


def test_a_price_without_a_sum_drops_what_was_typed(
    db: Session, owner: tuple[User, MasterProfile]
) -> None:
    """Without JavaScript the sum and the unit stay in the form when "free" is chosen."""
    price_list.save(db, owner[1], service("Замер", "free", "80", "m2"))
    row = db.scalars(select(MasterService)).one()
    assert (row.price_amount, row.price_unit) == (None, None)


def test_twenty_services_at_most(db: Session, owner: tuple[User, MasterProfile]) -> None:
    _, master = owner
    for n in range(20):
        price_list.save(db, master, service(f"Услуга {n}"))
    with pytest.raises(PriceListError) as err:
        price_list.save(db, master, service("Лишняя"))
    assert err.value.code == "limit"
    first = price_list.services_of(db, master.id)[0]
    price_list.save(db, master, service("Переименована"), service_id=first.id)  # editing is fine
    assert len(names(db, master)) == 20 and names(db, master)[0] == "Переименована"


def test_the_database_refuses_a_half_filled_price(
    db: Session, owner: tuple[User, MasterProfile]
) -> None:
    for kind, amount, unit in (
        ("from", None, None),
        ("exact", 80, None),
        ("free", 80, "m2"),
        ("from", 0, "m2"),
        ("from", 80, "km"),
        ("cheap", None, None),
    ):
        with pytest.raises(IntegrityError), db.begin_nested():
            db.add(
                MasterService(
                    master_id=owner[1].id, name="Х", price_kind=kind,
                    price_amount=amount, price_unit=unit, position=1,
                )
            )  # fmt: skip
            db.flush()


def test_a_day_is_a_unit_everywhere(db: Session) -> None:
    from app.models.common import PRICE_UNITS

    assert "day" in PRICE_UNITS
    checks = db.scalars(
        text(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname IN"
            " ('ck_requests_budget_unit', 'ck_responses_price_unit', 'ck_master_services_unit')"
        )
    ).all()
    assert len(checks) == 3 and all("'day'" in c for c in checks)


def test_clients_and_masters_can_choose_a_day(web: TestClient, db: Session) -> None:
    as_user(web, db, fs.user(db))
    assert 'value="day"' in web.get("/requests/new").text
    town = fs.city_without_districts(db)
    request = fs.post(db, fs.user(db), city_id=town.id)
    as_user(web, db, fs.master(db, city_ids=(town.id,))[0])
    assert 'value="day"' in web.get(f"/requests/{request.id}").text


# Two tabs at once: real commits, so these clean up after themselves.


@pytest.fixture
def tabs(migrated_engine) -> Iterator[tuple[sessionmaker[Session], int, int]]:  # type: ignore[no-untyped-def]
    factory = get_sessionmaker()
    with factory() as s:
        user, master = fs.master(s, cities=("dushanbe",))
        s.commit()
        ids = (user.id, master.id)
    yield (factory, *ids)
    with factory() as s:
        s.execute(delete(MasterProfile).where(MasterProfile.id == ids[1]))
        s.execute(delete(User).where(User.id == ids[0]))
        s.commit()


def second_tab(
    factory: sessionmaker[Session], master_id: int, act
) -> tuple[threading.Thread, list[str]]:  # type: ignore[no-untyped-def]
    """`act(session, master)` in another connection, with the profile read before the race."""
    out: list[str] = []
    read = threading.Event()

    def run() -> None:
        with factory() as s:
            master = s.get(MasterProfile, master_id)
            assert master is not None
            read.set()
            try:
                act(s, master)
                s.commit()
                out.append("ok")
            except PriceListError as exc:
                out.append(exc.code)

    thread = threading.Thread(target=run)
    thread.start()
    assert read.wait(10)
    thread.join(timeout=0.5)
    assert thread.is_alive()  # it waits for the first tab
    return thread, out


def test_two_tabs_do_not_pass_the_limit(tabs) -> None:  # type: ignore[no-untyped-def]
    factory, _, master_id = tabs
    with factory() as first:
        master = first.get(MasterProfile, master_id)
        for n in range(19):
            price_list.save(first, master, service(f"Услуга {n}"))
        first.commit()
        price_list.save(first, master, service("Двадцатая"))
        thread, out = second_tab(
            factory, master_id, lambda s, m: price_list.save(s, m, service("Лишняя"))
        )
        first.commit()
        thread.join(timeout=30)
    assert out == ["limit"]


def test_a_line_removed_in_another_tab_is_not_an_error(tabs) -> None:  # type: ignore[no-untyped-def]
    factory, _, master_id = tabs
    with factory() as first:
        master = first.get(MasterProfile, master_id)
        row = price_list.save(first, master, service("Осмотр"))
        first.commit()
        price_list.remove(first, master, row.id)
        thread, out = second_tab(
            factory,
            master_id,
            lambda s, m: price_list.save(s, m, service("Замер"), service_id=row.id),
        )
        first.commit()
        thread.join(timeout=30)
    assert out == ["not_found"]


def test_nothing_is_added_to_a_profile_deleted_meanwhile(tabs) -> None:  # type: ignore[no-untyped-def]
    factory, _, master_id = tabs
    with factory() as first:
        first.execute(
            update(MasterProfile)
            .where(MasterProfile.id == master_id)
            .values(user_id=None, origin="admin", consent_at=utcnow(), published_at=None)
        )
        thread, out = second_tab(
            factory, master_id, lambda s, m: price_list.save(s, m, service("Осмотр"))
        )
        first.commit()
        thread.join(timeout=30)
        assert out == ["not_found"]
        assert price_list.services_of(first, master_id) == []


# --- pages --------------------------------------------------------------------------------------


def test_the_step_adds_changes_and_removes(
    web: TestClient, db: Session, owner: tuple[User, MasterProfile]
) -> None:
    user, master = owner
    as_user(web, db, user)
    r = send(web, STEP, name=" Укладка  плитки ", kind="from", amount="1 800,50", unit="m2")
    assert r.status_code == 303 and r.headers["location"].startswith(STEP)
    row = price_list.services_of(db, master.id)[0]
    assert (row.name, row.amount, row.unit) == ("Укладка плитки", Decimal("1800.50"), "m2")
    shown = page(web, STEP)
    assert "Укладка плитки" in shown and "от 1 800,50 сомони" in shown and "за м²" in shown

    form = web.get(STEP, params={"edit": row.id}).text
    assert 'value="Укладка плитки"' in form and f'name="service_id" value="{row.id}"' in form
    send(web, STEP, service_id=str(row.id), name="Плитка", kind="exact", amount="90", unit="day")
    changed = price_list.services_of(db, master.id)
    assert [(s.name, s.kind, s.unit) for s in changed] == [("Плитка", "exact", "day")]

    r = send(web, f"{STEP}/{row.id}/remove")
    assert r.status_code == 303 and names(db, master) == []


def test_a_wrong_price_is_a_message_and_keeps_the_words(
    web: TestClient, db: Session, owner: tuple[User, MasterProfile]
) -> None:
    as_user(web, db, owner[0])
    for amount in ("дорого", "0", "", "1e999999", "NaN", "Infinity", "9" * 40):
        r = send(web, STEP, name="Штукатурка стен", kind="from", amount=amount, unit="m2")
        assert r.status_code == 422, amount
        assert 'value="Штукатурка стен"' in r.text and 'role="alert"' in r.text
    assert send(web, STEP, name="", kind="free").status_code == 422
    assert send(web, STEP, name="А\x00Б", kind="free").status_code in (303, 422)
    assert send(web, STEP, name="Х", kind="free", service_id="zzz").status_code == 404


def test_the_editor_uses_the_same_form(
    web: TestClient, db: Session, owner: tuple[User, MasterProfile]
) -> None:
    as_user(web, db, owner[0])
    r = send(web, f"{STEP}?next=edit", name="Замер", kind="free")
    assert r.headers["location"] == "/master/edit/services?saved=1"
    shown = page(web, "/master/edit/services")
    assert "Замер" in shown and "бесплатно" in shown
    assert "Замер" in page(web, "/master/edit")  # and in the list of sections
    line = db.scalars(select(MasterService)).one()
    form = web.get("/master/edit/services").text
    assert f'href="/master/edit/services?edit={line.id}#service-form"' in form
    assert 'value="Замер"' in web.get(f"/master/edit/services?edit={line.id}").text


def test_the_step_can_be_skipped(
    web: TestClient, db: Session, owner: tuple[User, MasterProfile]
) -> None:
    as_user(web, db, owner[0])
    html = web.get(STEP).text
    assert 'href="/master/onboarding/area"' in html and "Пропустить" in html
    assert "3 из 6" in page(web, STEP)
    send(web, STEP, name="Замер", kind="free")
    assert "Пропустить" not in web.get(STEP).text


def test_nobody_touches_another_masters_services(
    web: TestClient, db: Session, owner: tuple[User, MasterProfile]
) -> None:
    _, master = owner
    price_list.save(db, master, service("Плитка", "exact", "80", "m2"))
    price_list.save(db, master, service("Затирка"))
    row = price_list.services_of(db, master.id)[1]
    other, _ = fs.master(db, cities=("khujand",))
    for user in (other, fs.user(db), None):
        as_user(web, db, user)
        for path, data in (
            (STEP, {"service_id": str(row.id), "name": "Взлом", "kind": "free"}),
            (f"{STEP}/{row.id}/remove", {}),
            (f"{STEP}/{row.id}/up", {}),
        ):
            r = send(web, path, **data)
            if user is other:
                assert r.status_code == 404
            else:  # no profile, or no account: sent elsewhere, nothing done
                assert (
                    r.status_code == 303 and "services" not in r.headers["location"].split("?")[0]
                )
        assert "Затирка" not in web.get(STEP, params={"edit": row.id}).text
    db.expire_all()
    assert names(db, master) == ["Плитка", "Затирка"]


def test_the_profile_shows_prices_to_guests(
    web: TestClient, db: Session, owner: tuple[User, MasterProfile]
) -> None:
    _, master = owner
    path = f"/m/{master.slug}"
    assert "Услуги и цены" not in page(web, path)
    price_list.save(db, master, service("Кухня <b>на заказ</b>", "from", "1800", "running_m"))
    price_list.save(db, master, service("Сборка", "exact", "60", "hour"))
    price_list.save(db, master, service("Реставрация"))
    price_list.save(db, master, service("Замер", "free"))
    shown = page(web, path)
    assert "Услуги и цены" in shown
    assert "Кухня <b>на заказ</b> от 1 800 сомони за погонный метр" in shown
    assert "Сборка 60 сомони за час" in shown
    assert "Реставрация цена договорная" in shown and "Замер бесплатно" in shown


# --- search -------------------------------------------------------------------------------------


def _find(db: Session, q: str):  # type: ignore[no-untyped-def]
    return search.search(db, search.parse_query({"q": q})[0], lang="ru").items


def test_the_card_shows_the_service_that_was_looked_for(
    web: TestClient, db: Session, owner: tuple[User, MasterProfile]
) -> None:
    _, master = owner
    price_list.save(db, master, service("Замена смесителя", "exact", "120", "piece"))
    price_list.save(db, master, service("Аквариум под ключ", "from", "900", "fixed"))
    (card,) = _find(db, "аквариум")  # the word is only in the price list
    assert card.service is not None and card.service.name == "Аквариум под ключ"
    (card,) = _find(db, "")
    assert card.service is not None and card.service.name == "Замена смесителя"
    shown = page(web, "/search")
    assert "120 сомони за штуку · Замена смесителя" in shown


def test_the_index_follows_the_list(db: Session, owner: tuple[User, MasterProfile]) -> None:
    db.execute(text("DELETE FROM master_search"))
    _, master = owner
    row = price_list.save(db, master, service("Аквариум"))

    def document() -> str:
        db.expire_all()
        return db.scalars(
            select(MasterSearch.document).where(MasterSearch.master_id == master.id)
        ).one()

    assert "akvarium" in document()
    price_list.remove(db, master, row.id)
    assert "akvarium" not in document()


# --- the account --------------------------------------------------------------------------------


def test_a_deleted_account_leaves_no_services(
    db: Session, owner: tuple[User, MasterProfile], monkeypatch: pytest.MonkeyPatch
) -> None:
    user, master = owner
    price_list.save(db, master, service("Плитка"))
    monkeypatch.setattr(accounts, "_profile_in_use", lambda *a: True)  # the row stays, anonymous
    accounts._remove_profile(db, master, accounts.DeletedFiles(get_storage()))
    assert db.get(MasterProfile, master.id) is not None
    assert names(db, master) == [] and user is not None


def test_a_draft_with_services_is_not_thrown_away(db: Session) -> None:
    _, draft = fs.master(db, ready=False)
    assert claims.is_disposable_draft(db, draft)
    price_list.save(db, draft, service("Плитка"))
    assert not claims.is_disposable_draft(db, draft)


def test_a_word_that_names_a_trade_still_means_the_trade(db: Session) -> None:
    """R-034 #1 holds with a price list: «смеситель» asks for a plumber."""
    db.execute(text("DELETE FROM master_search"))
    _, plumber = fs.master(db, specs=("santekhnik",), cities=("dushanbe",))
    _, painter = fs.master(db, specs=("malyar",), cities=("dushanbe",))
    price_list.save(db, painter, service("Замена смесителя"))
    query, _ = search.parse_query({"q": "смеситель"})
    assert [c.slug for c in search.search(db, query, lang="ru").items] == [plumber.slug]
