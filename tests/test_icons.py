"""The owner's icon sheet (01.01.2027) is used wherever it names a purpose (R-039)."""

import re
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.services import auth, jobs
from tests import feed_support as fs

ROOT = Path(__file__).resolve().parents[1]
SPRITE = (ROOT / "app/static/icons/ui.svg").read_text(encoding="utf-8")

# On the sheet, but the site has nothing to put them on.
WAITING = {
    "drag",  # projects and photos move with arrows: works without a script and by keyboard
    "more",  # no "more" menus
    "expand",  # a photo already fills the gallery
    "loading",  # pages load as a whole
    "sort", "caret-down", "language", "settings",  # words or the bold form stand there
    "pin-bold",  # the thin pin stands beside the thin icons of the other facts
}  # fmt: skip


@pytest.fixture
def web(client: TestClient, db: Session, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setattr(jobs, "enqueue", lambda *a, **k: None)
    client.app.dependency_overrides[get_db] = lambda: db  # type: ignore[attr-defined]
    yield client
    client.app.dependency_overrides.pop(get_db, None)  # type: ignore[attr-defined]


def icons(html: str) -> set[str]:
    return set(re.findall(r'ui\.svg[^"#]*#([^"]+)"', html.split("<main")[1].split("</main>")[0]))


def test_every_icon_of_the_sheet_has_its_place() -> None:
    ids = set(re.findall(r'<symbol id="([^"]+)"', SPRITE))
    source = "".join(
        p.read_text(encoding="utf-8") for p in (ROOT / "app/templates").rglob("*.html")
    )
    source += (ROOT / "app/web/templating.py").read_text(encoding="utf-8")
    source += (ROOT / "assets/css/app.css").read_text(encoding="utf-8")
    unused = {
        i for i in ids if not i.startswith("cat-") and not re.search(rf"['\"]{i}['\"]", source)
    }
    built = {"home-on", "search-on", "chats-on", "profile-on"}  # partials/shell.html: name + "-on"
    built |= {"info", "warning", "success", "error"}  # the messages: masks, see below
    assert unused - built <= WAITING


def test_account_and_sign_in_have_icons(web: TestClient, db: Session) -> None:
    signin = web.get("/signin").text
    assert "data-show-password" in signin and "/static/js/password.js" in signin
    owner, _ = fs.master(db, cities=("dushanbe",))
    web.cookies.set("mc_session", auth.open_session(db, owner))
    found = icons(web.get("/account").text)
    assert {"bell", "plus", "requests", "edit", "feed", "responses", "sign-out"} <= found
    assert "delete-account" in found


def test_a_request_shows_what_it_is_by_icons(web: TestClient, db: Session) -> None:
    town = fs.city_without_districts(db)
    client = fs.user(db)
    request = fs.post(db, client, city_id=town.id)
    master, _ = fs.master(db, city_ids=(town.id,))
    web.cookies.set("mc_session", auth.open_session(db, client))
    assert {"back", "pin", "closed"} <= icons(web.get(f"/requests/{request.id}").text)
    web.cookies.set("mc_session", auth.open_session(db, master))
    page = icons(web.get(f"/requests/{request.id}").text)
    assert {"back", "pin", "send", "report"} <= page
    assert "pin" in icons(web.get("/feed").text)


def test_messages_carry_their_icon() -> None:
    css = (ROOT / "assets/css/app.css").read_text(encoding="utf-8")
    for name in ("info", "warning", "success", "error"):
        assert f"/static/icons/notice-{name}.svg" in css
        assert (ROOT / f"app/static/icons/notice-{name}.svg").is_file()


def test_the_password_button_is_hidden_without_a_script(web: TestClient) -> None:
    button = re.search(r"<button[^>]*data-show-password[^>]*>", web.get("/signin").text)
    assert button and " hidden" in button.group(0) and 'type="button"' in button.group(0)
    assert web.get("/static/js/password.js").status_code == 200


@pytest.mark.parametrize(
    ("code", "look"),
    [
        ("linked", "notice-ok"),
        ("already", ""),
        ("taken", "notice-error"),
        ("failed", "notice-error"),
    ],
)
def test_a_failed_link_does_not_look_like_a_success(
    web: TestClient, db: Session, code: str, look: str
) -> None:
    web.cookies.set("mc_session", auth.open_session(db, fs.user(db)))
    notice = re.search(r'<p role="status" class="([^"]+)"', web.get(f"/account?notice={code}").text)
    assert notice and notice.group(1).split() == ["notice", *look.split()]
