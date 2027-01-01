"""The master's profile and the photo gallery by the mockups (R-038)."""

import re
from html import unescape

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from app.core.db import get_sessionmaker
from app.core.time import utcnow
from app.models import MasterProfile, MasterService, PortfolioPhoto
from tests.test_profile_web import (
    PHONE,
    TELEGRAM,
    _add_collection,
    _client,
    _make_master,
    _reset_known,  # noqa: F401  (autouse here too: it forgets the users of the last test)
)
from tests.test_seo_meta import AVATAR_KEY

pytestmark = pytest.mark.usefixtures("clean_auth")

SLUG = "/m/ali-rahimov"
BAR = 'id="contact-bar"'


def html_of(client: TestClient, path: str = SLUG) -> str:
    r = client.get(path)
    assert r.status_code == 200
    return unescape(r.text)


def _set(**values: object) -> None:
    with get_sessionmaker()() as db:
        db.execute(update(MasterProfile).values(**values))
        db.commit()


def bar(html: str) -> str:
    return html.split(BAR)[1].split("</nav>")[0]


def test_order_of_the_blocks(client: TestClient) -> None:
    _make_master()
    _add_collection("Кухня", photos=1)
    _set(bio="Делаю кухни")
    with get_sessionmaker()() as db:
        master_id = db.scalar(select(MasterProfile.id))
        db.add(MasterService(master_id=master_id, name="Осмотр", price_kind="free", position=1))
        db.commit()
    html = html_of(client)
    marks = ["<h1", 'id="facts"', 'id="works"', 'id="contacts"', 'id="services"', 'id="about"']
    places = [html.index(m) for m in [*marks, 'id="reviews"']]
    assert places == sorted(places)


def test_facts_say_only_what_is_known(client: TestClient) -> None:
    _make_master()
    facts = html_of(client).split('id="facts"')[1].split("</dl>")[0]
    assert "5 лет" in facts and "опыт" in facts
    assert "подтверждён" in facts
    assert "проект" not in facts and "заяв" not in facts  # none yet
    _add_collection("Кухня", photos=1)
    _set(completed_requests_count=2, experience_years=None)
    facts = html_of(client).split('id="facts"')[1].split("</dl>")[0]
    assert "проект" in facts and "выполненные заявки" in facts and "лет" not in facts


def test_an_unverified_phone_is_not_called_verified(client: TestClient) -> None:
    _make_master(publish=False)
    owner = _client(client, "owner@example.com")
    assert ">подтверждён<" not in html_of(owner)


def test_another_number_than_the_confirmed_one_is_not_called_verified(client: TestClient) -> None:
    _make_master()
    assert ">подтверждён<" in html_of(client)
    _set(contact_phone="+992900000001")
    assert ">подтверждён<" not in html_of(client)


def test_guest_bar_leads_to_sign_in_and_shows_no_contact(client: TestClient) -> None:
    _make_master()
    html = html_of(client)
    assert f'href="/signin?next={SLUG}"' in bar(html)
    assert "tel:" not in html and PHONE[1:] not in html and TELEGRAM not in html
    assert 'id="bottom-bar"' not in html  # one bar at the bottom of a phone, not two


def test_signed_in_bar_calls_and_sends_a_request(client: TestClient) -> None:
    _make_master()
    html = bar(html_of(_client(client, "viewer@example.com")))
    assert f'href="tel:{PHONE}"' in html and f'href="/requests/new?m={SLUG[3:]}"' in html
    assert TELEGRAM not in html  # it stands with the contacts on the page


def test_bar_of_a_master_who_takes_no_requests_calls_and_writes(client: TestClient) -> None:
    _make_master()
    _set(is_available=False)
    html = bar(html_of(_client(client, "viewer@example.com")))
    assert f'href="tel:{PHONE}"' in html and f'href="https://t.me/{TELEGRAM}"' in html


def test_bar_without_a_phone_or_messenger(client: TestClient) -> None:
    _make_master()
    viewer = _client(client, "viewer@example.com")
    _set(contact_telegram=None, is_available=False)
    assert "https://wa.me/" in bar(html_of(viewer))
    _set(contact_whatsapp=None)
    assert "tel:" in bar(html_of(viewer)) and "https://" not in bar(html_of(viewer))
    _set(contact_phone=None)
    html = html_of(viewer)
    assert BAR not in html and 'id="bottom-bar"' in html
    _set(is_available=True)
    assert "/requests/new?m=" in bar(html_of(viewer))


def test_the_owner_keeps_the_usual_bar(client: TestClient) -> None:
    _make_master()
    html = html_of(_client(client, "owner@example.com"))
    assert BAR not in html and 'id="bottom-bar"' in html


def test_the_page_can_be_shared(client: TestClient) -> None:
    _make_master()
    html = html_of(client)
    button = re.search(r"<button[^>]*data-share[^>]*>", html)
    assert button and " hidden" in button.group(0)  # shown by the script where it can work
    assert "/static/js/share.js" in html
    assert f'data-url="{SLUG}"' in button.group(0)  # the page also answers forms
    assert client.get("/static/js/share.js").status_code == 200


def test_a_work_is_the_picture_of_the_shared_link(client: TestClient) -> None:
    _make_master()
    _set(avatar_key=AVATAR_KEY)
    _add_collection("Кухня", photos=1)
    image = re.search(r'property="og:image" content="([^"]+)"', html_of(client))
    assert image and AVATAR_KEY not in image.group(1) and not image.group(1).endswith("-t.webp")


def test_a_hidden_work_is_never_the_picture_of_the_link(client: TestClient) -> None:
    _make_master()
    _, hidden = _add_collection("Спрятанная", photos=1, hidden=True)
    _, shown = _add_collection("Кухня", photos=2)
    with get_sessionmaker()() as db:
        secret = db.get(PortfolioPhoto, hidden[0]).storage_key
        db.get(PortfolioPhoto, shown[0]).hidden_at = utcnow()
        first, second = (db.get(PortfolioPhoto, i).storage_key for i in shown)
        db.commit()
    html = html_of(client)
    image = re.search(r'property="og:image" content="([^"]+)"', html)
    assert image and image.group(1).endswith(second)
    assert secret not in html and first not in html


def test_gallery_has_arrows_and_a_way_back(client: TestClient) -> None:
    _make_master()
    collection_id, _ = _add_collection("Кухня", photos=3)
    html = html_of(client, f"{SLUG}/c/{collection_id}")
    stage = html.split('x-data="gallery"')[1].split("</section>")[0]
    assert f'href="{SLUG}"' in stage and "Предыдущее фото" in stage and "Следующее фото" in stage
    for button in re.findall(r"<button[^>]*>", stage):
        assert " hidden" in button  # without a script the strip scrolls and thumbnails are links
    assert "1 / 3" in stage and 'href="#photo-3"' in stage


def test_one_photo_needs_no_thumbnails(client: TestClient) -> None:
    _make_master()
    collection_id, _ = _add_collection("Кухня", photos=1)
    html = html_of(client, f"{SLUG}/c/{collection_id}")
    assert "Миниатюры" not in html and "Следующее фото" not in html
