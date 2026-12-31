"""The request form in three steps, the guest's draft and the suggested trades (R-041)."""

import re
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from app.core.db import get_sessionmaker
from app.core.security import hash_token
from app.core.time import utcnow
from app.models import JobRequest, RequestDraft, Specialty
from app.services import request_drafts, search
from tests.support import csrf_token, make_user, sign_in
from tests.test_requests_web import _form, _ids, _other, _post, _signed_in

pytestmark = pytest.mark.usefixtures("clean_auth", "clean_drafts")

NEW = "/requests/new"
DRAFT = "mc_draft"
AFTER_SIGN_IN = "/signin?next=/requests/new%3Fdraft%3D1"


@pytest.fixture
def clean_drafts(migrated_engine) -> None:  # type: ignore[no-untyped-def]
    with migrated_engine.begin() as conn:
        conn.execute(RequestDraft.__table__.delete())


def _drafts() -> list[RequestDraft]:
    with get_sessionmaker()() as db:
        return list(db.scalars(select(RequestDraft)))


def _requests() -> list[JobRequest]:
    with get_sessionmaker()() as db:
        return list(db.scalars(select(JobRequest)))


def _step(html: str) -> str:
    return re.search(r'data-start="(\d)"', html)[1]


# --- the form ---------------------------------------------------------------------------------


def test_a_guest_opens_the_form(client: TestClient) -> None:
    r = client.get(NEW)
    assert r.status_code == 200
    for title in ("Что нужно сделать?", "Где и когда?", "Есть бюджет?"):
        assert title in r.text
    assert [f"Шаг {n} из 3" in r.text for n in (1, 2, 3)] == [True] * 3
    assert "Черновик сохранится" in r.text
    assert _step(r.text) == "1"
    assert 'name="address"' not in r.text  # the address is asked by nobody here
    assert "style=" not in r.text


def test_someone_signed_in_is_not_told_about_signing_in(client: TestClient) -> None:
    _signed_in(client)
    assert "Черновик сохранится" not in client.get(NEW).text


@pytest.mark.parametrize(
    ("broken", "step"),
    [
        ({"description": "коротко"}, "1"),
        ({"specialty": []}, "1"),
        ({"city": "999999"}, "2"),
        ({"timing": "later"}, "2"),
        ({"budget_amount": "0", "budget_unit": "m2"}, "3"),
    ],
)
@pytest.mark.parametrize("guest", [True, False])
def test_a_refusal_opens_the_step_that_holds_the_mistake(
    client: TestClient, broken: dict[str, object], step: str, guest: bool
) -> None:
    if not guest:
        _signed_in(client)
    r = _post(client, NEW, _form(**broken))
    assert r.status_code == 422 and 'role="alert"' in r.text
    assert _step(r.text) == step
    assert _drafts() == [] and _requests() == []


# --- the draft --------------------------------------------------------------------------------


def test_the_draft_of_a_guest_survives_the_sign_in(client: TestClient) -> None:
    make_user("ana@example.com")
    r = _post(client, NEW, _form(budget_amount="60,5", budget_unit="m2"))
    assert r.status_code == 303 and r.headers["location"] == AFTER_SIGN_IN
    cookie = next(c for c in r.headers.get_list("set-cookie") if c.startswith(DRAFT))
    assert "HttpOnly" in cookie and "SameSite=lax" in cookie
    assert _requests() == []  # nothing is published before the sign-in

    [row] = _drafts()
    raw = client.cookies[DRAFT]
    assert row.token_hash == hash_token(raw) and raw not in str(row.data)
    assert "Секретная" not in str(row.data)  # an address is never kept in a draft

    assert sign_in(client, "ana@example.com").status_code == 303
    page = client.get(f"{NEW}?draft=1").text
    assert "Нужно переложить плитку в ванной комнате" in page
    assert 'value="60.5"' in page and _step(page) == "3"
    assert _requests() == []  # and nothing is published by opening the page

    done = _post(client, NEW, _form(budget_amount="60.5", budget_unit="m2"))
    assert done.status_code == 303 and "done=created" in done.headers["location"]
    assert len(_requests()) == 1 and _drafts() == []
    assert DRAFT not in client.cookies


def test_a_draft_opens_only_in_its_own_browser(client: TestClient) -> None:
    _post(client, NEW, _form())
    other = _other(client)
    assert "переложить плитку" not in other.get(f"{NEW}?draft=1").text
    for forged in ("x", "x" * 5000, hash_token(client.cookies[DRAFT])):
        other.cookies.set(DRAFT, forged)
        page = other.get(f"{NEW}?draft=1")
        assert page.status_code == 200 and "переложить плитку" not in page.text


def test_the_draft_is_shown_only_when_asked_for(client: TestClient) -> None:
    """Somebody else at the same phone who opens a new request does not read it."""
    _post(client, NEW, _form())
    assert "переложить плитку" not in client.get(NEW).text


def test_an_old_draft_is_gone(client: TestClient) -> None:
    _post(client, NEW, _form())
    with get_sessionmaker()() as db:
        db.execute(update(RequestDraft).values(expires_at=utcnow() - timedelta(seconds=1)))
        db.commit()
    page = client.get(f"{NEW}?draft=1")
    assert page.status_code == 200 and "переложить плитку" not in page.text
    assert _step(page.text) == "1"


def test_a_browser_keeps_one_draft(client: TestClient) -> None:
    _post(client, NEW, _form())
    _post(client, NEW, _form(description="Другая работа: поменять три розетки"))
    [row] = _drafts()
    assert "розетки" in row.data["description"]


def test_drafts_are_limited_per_address(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(request_drafts, "IP_DAILY_LIMIT", 2)
    for _ in range(2):
        assert _post(client, NEW, _form()).status_code == 303
    r = _post(client, NEW, _form())
    assert r.status_code == 429 and 'role="alert"' in r.text
    assert "переложить плитку" in r.text  # what was typed is kept
    assert len(_drafts()) == 1


def test_back_after_publishing_does_not_ask_to_fill_it_in_again(client: TestClient) -> None:
    _signed_in(client)
    page = client.get(f"{NEW}?draft=1").text
    assert "ещё раз" not in page
    notice = page.split('id="draft-lost"')[1].split("</div>")[0]
    assert 'href="/requests/mine"' in notice


def test_the_sign_in_page_says_where_the_request_waits(client: TestClient) -> None:
    waits = "Заявка ждёт в этом браузере"
    assert waits in client.get(AFTER_SIGN_IN).text
    assert waits not in client.get("/signin").text
    assert waits not in client.get("/signin?next=/requests/new").text


@pytest.mark.parametrize("way", ["/signout", "/account/sessions/revoke"])
def test_signing_out_drops_the_draft(client: TestClient, way: str) -> None:
    make_user("ana@example.com")
    _post(client, NEW, _form())
    sign_in(client, "ana@example.com")
    r = _post(client, way)
    assert r.status_code == 303 and DRAFT not in client.cookies
    assert _drafts() == []


# --- suggested trades -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "names"),
    [
        ("Уложить плитку в ванной: 12 м² стены и 4 м² пол", ["Плиточник"]),
        ("Нужна сварка ворот, 20 метров", ["Сварщик", "Ворота и заборы"]),
        ("Кафел мондан дар ҳаммом 12 метр", ["Плиточник"]),
        ("Построить дом, два этажа под ключ", []),
        # A room after "in" or "on" is a place: it counts only when nothing else names a trade.
        ("Починить кран на кухне", ["Сантехник"]),
        ("Протекает на крыше", ["Кровельщик"]),
        ("Привет, посмотрите завтра", []),
        ("", []),
        ("\x00 <b>&", []),
    ],
)
def test_the_description_names_the_trades(client: TestClient, text: str, names: list[str]) -> None:
    with get_sessionmaker()() as db:
        ids = search.trades_in(db, text)
        assert [db.get(Specialty, i).name_ru for i in ids] == names


def test_at_most_three_trades_and_a_long_text_is_cut(client: TestClient) -> None:
    with get_sessionmaker()() as db:
        text = "плитка кран проводка обои ламинат кондиционер"
        assert len(search.trades_in(db, text)) == 3
        assert search.trades_in(db, "слово " * 100_000 + text) == []
        words = " ".join(f"слово{n}" for n in range(search.MAX_TRADE_WORDS))
        assert search.trades_in(db, f"{words} кран") == []


def test_suggestions_for_the_page(client: TestClient) -> None:
    url = "/requests/new/trades"
    data = {"description": "Уложить плитку <script>"}
    assert client.post(url, data=data).status_code == 403
    r = client.post(url, data={**data, "csrf_token": csrf_token(client)})
    assert r.status_code == 200
    with get_sessionmaker()() as db:
        tiler = db.scalars(select(Specialty).where(Specialty.name_ru == "Плиточник")).one()
    assert f'data-specialty="{tiler.id}"' in r.text and "Плиточник" in r.text
    assert "<script" not in r.text


def test_the_page_asks_for_suggestions(client: TestClient) -> None:
    page = client.get(NEW).text
    assert 'hx-post="/requests/new/trades"' in page
    assert "request-form.js" in page
    assert f'data-city="{_ids()["dushanbe"]}"' in page  # districts follow the city


# --- small things -----------------------------------------------------------------------------


def test_the_privacy_page_names_the_draft(client: TestClient) -> None:
    assert client.get("/privacy").text.count("24 часа") >= 2
