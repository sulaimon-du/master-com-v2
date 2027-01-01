"""The pages of a request to one chosen master (R-044)."""

import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import JobRequest, MasterProfile, PortfolioCollection, PortfolioPhoto
from app.schemas.requests import ResponseInput
from app.services import auth, moderation, responses
from app.services.storage import new_key
from tests import feed_support as fs
from tests.test_chat_web import CSRF_COOKIE, SITE_COOKIE, TOKEN, web  # noqa: F401  (fixture)
from tests.test_direct_request import send

TEXT = "Нужно заменить смеситель на кухне, срочно"


@pytest.fixture
def town(db: Session) -> int:
    return fs.city_without_districts(db).id


def _as(web: TestClient, db: Session, user) -> None:  # type: ignore[no-untyped-def]  # noqa: F811
    web.cookies.clear()
    web.cookies.set(CSRF_COOKIE, TOKEN)
    if user is not None:
        web.cookies.set(SITE_COOKIE, auth.open_session(db, user))
    db.commit()  # the test's own savepoint: a refused form rolls back only what came after it


def _post(web: TestClient, url: str, **data: object):  # type: ignore[no-untyped-def]  # noqa: F811
    return web.post(url, data={"csrf_token": TOKEN, **data}, follow_redirects=False)


def _form(db: Session, town: int, **kw: object) -> dict[str, object]:
    return {
        "specialty": str(fs.spec(db, "santekhnik").id),
        "city": str(town),
        "description": TEXT,
        "timing": "flexible",
        **kw,
    }


def _latest(db: Session) -> JobRequest:
    return db.scalars(select(JobRequest).order_by(JobRequest.id.desc()).limit(1)).one()


def test_the_profile_offers_it(web: TestClient, db: Session, town: int) -> None:  # noqa: F811
    owner, profile = fs.master(db, city_ids=(town,))
    href = f'href="/requests/new?m={profile.slug}"'
    for visitor in (None, fs.user(db)):
        _as(web, db, visitor)
        html = web.get(f"/m/{profile.slug}").text
        assert html.count(href) == 2  # in the card on computers, in the bar on phones
    _as(web, db, owner)
    assert href not in web.get(f"/m/{profile.slug}").text
    _as(web, db, None)
    profile.is_available = False
    db.flush()
    assert href not in web.get(f"/m/{profile.slug}").text


def test_the_form_names_the_master_and_offers_their_trades(
    web: TestClient,  # noqa: F811
    db: Session,
    town: int,
) -> None:
    _, profile = fs.master(db, city_ids=(town,))
    _as(web, db, None)
    html = web.get(f"/requests/new?m={profile.slug}").text
    assert "Заявка мастеру: Мастер" in html and "Её увидит только этот мастер." in html
    assert f'name="master" value="{profile.slug}"' in html
    trade = str(fs.spec(db, "santekhnik").id)
    assert re.findall(r'name="specialty" value="(\d+)" (\w*)', html) == [(trade, "checked")]
    assert re.search(rf'<option value="{town}" selected', html)
    assert f"/requests/new/trades?m={profile.slug}" in html
    chips = _post(web, f"/requests/new/trades?m={profile.slug}", description="архитектор").text
    assert "data-specialty" not in chips  # not a trade of this master
    ordinary = web.get("/requests/new").text
    assert "Заявка мастеру" not in ordinary
    assert len(re.findall(r'name="specialty"', ordinary)) > 1


@pytest.mark.parametrize("slug", ["no-such", "x" * 500, "%00", "'"])
def test_an_unknown_master_gives_an_ordinary_form_that_says_so(
    web: TestClient,  # noqa: F811
    db: Session,
    slug: str,
) -> None:
    _as(web, db, None)
    r = web.get(f"/requests/new?m={slug}")
    assert r.status_code == 200
    assert "Этот мастер сейчас не принимает заявки" in r.text and 'name="master"' not in r.text


def test_sending_and_answering_it(web: TestClient, db: Session, town: int) -> None:  # noqa: F811
    ali, profile = fs.master(db, city_ids=(town,))
    bek, _ = fs.master(db, city_ids=(town,))
    client = fs.user(db)
    _as(web, db, client)
    r = _post(web, "/requests/new", **_form(db, town, master=profile.slug))
    request = _latest(db)
    assert r.headers["location"] == f"/requests/{request.id}?done=sent"
    assert request.direct_only and request.direct_master_id == profile.id
    page = web.get(r.headers["location"]).text
    assert "Заявка отправлена мастеру" in page and "Показать всем мастерам" in page
    assert "Заявка мастеру: Мастер" in web.get("/requests/mine").text
    _as(web, db, bek)  # someone else tries
    assert web.get(f"/requests/{request.id}").status_code == 404
    assert _post(web, f"/requests/{request.id}/respond").status_code == 404
    assert _post(web, f"/requests/{request.id}/show-to-all").status_code == 404
    assert "Лично вам" not in web.get("/feed").text
    _as(web, db, ali)
    assert "Лично вам" in web.get("/feed").text
    assert "Клиент отправил эту заявку только вам." in web.get(f"/requests/{request.id}").text
    assert _post(web, f"/requests/{request.id}/respond").status_code == 303


def test_show_to_all(web: TestClient, db: Session, town: int) -> None:  # noqa: F811
    _, profile = fs.master(db, city_ids=(town,))
    bek, _ = fs.master(db, city_ids=(town,))
    client = fs.user(db)
    _as(web, db, client)
    _post(web, "/requests/new", **_form(db, town, master=profile.slug))
    url = f"/requests/{_latest(db).id}"
    _as(web, db, None)
    assert _post(web, f"{url}/show-to-all").headers["location"].startswith("/signin")
    _as(web, db, client)
    r = _post(web, f"{url}/show-to-all")
    assert r.headers["location"] == f"{url}?done=shown"
    db.commit()  # as the route does on the site; the refusal below rolls back
    page = web.get(r.headers["location"]).text
    assert "Теперь заявку видят все" in page and "Показать всем мастерам" not in page
    assert _post(web, f"{url}/show-to-all").status_code == 409
    _as(web, db, bek)
    assert web.get(url).status_code == 200


def test_a_master_gone_meanwhile_keeps_the_answers(
    web: TestClient,  # noqa: F811
    db: Session,
    town: int,
) -> None:
    """Nothing is posted for everybody by itself: the client reads why and presses again."""
    _, profile = fs.master(db, city_ids=(town,))
    profile.is_available = False
    db.flush()
    before = db.scalar(select(JobRequest.id).order_by(JobRequest.id.desc()).limit(1))
    for visitor in (fs.user(db), None):
        _as(web, db, visitor)
        r = _post(web, "/requests/new", **_form(db, town, master=profile.slug))
        assert r.status_code == 409
        assert "Этот мастер сейчас не принимает заявки" in r.text and TEXT in r.text
        assert 'name="master"' not in r.text
    assert db.scalar(select(JobRequest.id).order_by(JobRequest.id.desc()).limit(1)) == before


GONE = "Этот мастер сейчас не принимает заявки"


def test_a_master_gone_is_said_next_to_another_mistake(
    web: TestClient,  # noqa: F811
    db: Session,
    town: int,
) -> None:
    """The form is for everybody from now on: silence about it would publish a private request."""
    _, profile = fs.master(db, city_ids=(town,))
    profile.is_available = False
    db.flush()
    _as(web, db, fs.user(db))
    r = _post(web, "/requests/new", **_form(db, town, master=profile.slug, description="мало"))
    assert r.status_code == 422 and r.text.count(GONE) == 1
    assert "Описание должно быть от 20" in r.text and 'name="master"' not in r.text
    r = _post(web, "/requests/new", **_form(db, town, master=profile.slug))
    assert r.status_code == 409 and r.text.count(GONE) == 1


def test_a_second_request_to_the_same_master(web: TestClient, db: Session, town: int) -> None:  # noqa: F811
    _, profile = fs.master(db, city_ids=(town,))
    _as(web, db, fs.user(db))
    assert _post(web, "/requests/new", **_form(db, town, master=profile.slug)).status_code == 303
    db.commit()
    r = _post(web, "/requests/new", **_form(db, town, master=profile.slug))
    assert r.status_code == 409 and "Вы уже отправили этому мастеру заявку" in r.text
    assert TEXT in r.text and f'name="master" value="{profile.slug}"' in r.text
    assert re.search(r'class="link" href="/requests/mine"', r.text)


def test_the_language_switch_after_a_refusal_keeps_the_master(
    web: TestClient,  # noqa: F811
    db: Session,
    town: int,
) -> None:
    _, profile = fs.master(db, city_ids=(town,))
    _as(web, db, fs.user(db))
    r = _post(web, "/requests/new", **_form(db, town, master=profile.slug, description="мало"))
    assert r.status_code == 422
    back = re.findall(r'href="([^"]*\?next=[^"]*)"', r.text)
    assert back and all(f"%3Fm%3D{profile.slug}" in href for href in back)


def test_a_guest_who_turns_out_to_be_that_master(web: TestClient, db: Session, town: int) -> None:  # noqa: F811
    owner, profile = fs.master(db, city_ids=(town,))
    _as(web, db, None)
    _post(web, "/requests/new", **_form(db, town, master=profile.slug))
    web.cookies.set(SITE_COOKIE, auth.open_session(db, owner))
    db.commit()
    html = web.get("/requests/new?draft=1").text
    assert GONE in html and TEXT in html and 'name="master"' not in html


def test_the_clients_page_says_what_showing_it_to_all_means(
    web: TestClient,  # noqa: F811
    db: Session,
    town: int,
) -> None:
    ali, profile = fs.master(db, city_ids=(town,))
    client = fs.user(db)
    request = send(db, client, profile)
    url, button = f"/requests/{request.id}", "Показать всем мастерам"
    wait, public = "Если мастер не отвечает", "Текст и фото заявки увидят"
    _as(web, db, client)
    html = web.get(url).text
    assert button in html and wait in html and public in html
    responses.respond(db, ali, request.id, ResponseInput())
    db.flush()
    html = web.get(url).text  # answered: no word about waiting, the button stays
    assert button in html and wait not in html and public in html
    request.hidden_at = fs.utcnow()
    db.flush()
    html = web.get(url).text  # hidden by a moderator: the button would only be refused
    assert button not in html and public not in html and "Заявка мастеру: Мастер" in html


def test_my_requests_say_that_the_masters_profile_is_gone(
    web: TestClient,  # noqa: F811
    db: Session,
    town: int,
) -> None:
    _, profile = fs.master(db, city_ids=(town,))
    client = fs.user(db)
    request = send(db, client, profile)
    request.direct_master_id = None
    _as(web, db, client)
    assert "профиль мастера удалён" in web.get("/requests/mine").text


def test_a_guests_draft_keeps_the_master(web: TestClient, db: Session, town: int) -> None:  # noqa: F811
    _, profile = fs.master(db, city_ids=(town,))
    _as(web, db, None)
    r = _post(web, "/requests/new", **_form(db, town, master=profile.slug))
    assert r.headers["location"].startswith("/signin")
    html = web.get("/requests/new?draft=1").text
    assert f'name="master" value="{profile.slug}"' in html and TEXT in html


def test_want_the_same(web: TestClient, db: Session, town: int) -> None:  # noqa: F811
    owner, profile = fs.master(db, city_ids=(town,))
    other = fs.master(db, city_ids=(town,))[1]
    work = PortfolioCollection(master_id=profile.id, title='Кухня "Лофт" <b>')
    db.add(work)
    db.flush()
    db.add(
        PortfolioPhoto(
            collection_id=work.id,
            storage_key=new_key("p"),
            thumb_key=new_key("p"),
            width=10,
            height=10,
        )
    )
    db.flush()
    _as(web, db, None)
    page = web.get(f"/m/{profile.slug}/c/{work.id}").text
    href = f"/requests/new?m={profile.slug}&amp;w={work.id}"
    assert "Хочу так же" in page and href in page
    html = web.get(href.replace("&amp;", "&")).text
    assert "Хочу так же, как в проекте «Кухня &#34;Лофт&#34; &lt;b&gt;»." in html
    work.hidden_at = fs.utcnow()
    db.flush()
    assert "Лофт" not in web.get(f"/requests/new?m={profile.slug}&w={work.id}").text
    work.hidden_at = None
    db.flush()
    assert "Лофт" not in web.get(f"/requests/new?m={other.slug}&w={work.id}").text  # another's
    for junk in ("x", "9" * 40, "-1", "²"):
        assert web.get(f"/requests/new?m={profile.slug}&w={junk}").status_code == 200
    _as(web, db, owner)
    assert "Хочу так же" not in web.get(f"/m/{profile.slug}/c/{work.id}").text


def test_the_profile_of_a_request_is_named_to_the_moderator(db: Session, town: int) -> None:
    _, profile = fs.master(db, city_ids=(town,))
    detail = moderation.request_detail(db, send(db, fs.user(db), profile).id)
    assert detail is not None and detail.direct and detail.direct_master_name == "Мастер"
    assert isinstance(profile, MasterProfile)
