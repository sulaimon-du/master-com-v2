"""The installable site (week 11 Task 5; spec Part 3 PWA and builder answer 10).

Review Focus 5: the service worker caches only `/static/` files and the `/offline` page; no
HTML page, fragment, CSRF token or contact is ever cached. The SW is checked as text: there is
one `cache.put`, reached only from the precache and the `/static/` branch, behind a `no-store`
check.
"""

import json
import re
import tomllib
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageChops
from sqlalchemy.orm import Session

import app
from app.core.db import get_db
from app.services import consent
from app.web import pwa
from tests import feed_support as fs
from tests.test_consent import _routes, sign_in_as, to_accept_page

ROOT = Path(__file__).resolve().parent.parent
ICONS = ROOT / "app" / "static" / "icons"
PWA_PATHS = ("/manifest.webmanifest", "/sw.js", "/offline")


def _no_db() -> None:
    raise AssertionError("the PWA routes must not touch the database")


@pytest.fixture
def nodb(client: TestClient) -> TestClient:
    client.app.dependency_overrides[get_db] = _no_db  # type: ignore[attr-defined]
    return client


# --- manifest -----------------------------------------------------------------------------------


def test_manifest_has_the_installability_fields(nodb: TestClient) -> None:
    r = nodb.get("/manifest.webmanifest")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/manifest+json")
    m = json.loads(r.text)
    assert m["name"] == "UstoiMan" and m["short_name"] == "UstoiMan"
    assert m["start_url"].startswith("/") and m["scope"] == "/"
    assert m["display"] == "standalone"
    assert m["lang"] == "ru"
    # Variant 11 (docs/design_tokens.md): surface and background are white in the light theme.
    assert m["theme_color"] == "#FFFFFF" and m["background_color"] == "#FFFFFF"
    icons = {(i["sizes"], i["purpose"]): i for i in m["icons"]}
    assert {("192x192", "any"), ("512x512", "any"), ("512x512", "maskable")} <= icons.keys()
    for icon in m["icons"]:
        assert icon["type"] == "image/png"
        r = nodb.get(icon["src"])
        assert r.status_code == 200, icon["src"]


def test_manifest_follows_the_language_cookie(nodb: TestClient) -> None:
    # Browsers send cookies with the manifest request only for a `use-credentials` link
    # (review M2); TestClient always sends them, so the link is checked on its own below.
    nodb.cookies.set("mc_lang", "tg")
    m = nodb.get("/manifest.webmanifest").json()
    assert m["lang"] == "tg" and m["name"] == "UstoiMan"


def test_the_manifest_link_sends_credentials(client: TestClient) -> None:
    head = client.get("/").text.split("<body", 1)[0]
    link = re.search(r'<link rel="manifest"[^>]*>', head)
    assert link is not None
    assert link.group(0) == (
        '<link rel="manifest" href="/manifest.webmanifest" crossorigin="use-credentials">'
    )


def test_icons_have_their_sizes_and_the_maskable_one_is_full_bleed() -> None:
    for name, size in [
        ("icon-192.png", 192),
        ("icon-512.png", 512),
        ("icon-maskable-512.png", 512),
        ("apple-touch-icon.png", 180),
    ]:
        with Image.open(ICONS / name) as im:
            assert im.size == (size, size), name
    with Image.open(ICONS / "icon-maskable-512.png") as im:
        rgba = im.convert("RGBA")
        # The background reaches every corner (the platform cuts its own shape) ...
        for xy in [(0, 0), (511, 0), (0, 511), (511, 511)]:
            assert rgba.getpixel(xy)[3] == 255
        # ... and the mark stays inside the central 80 % safe zone.
        plain = Image.new("RGBA", rgba.size, rgba.getpixel((0, 0)))
        left, top, right, bottom = ImageChops.difference(rgba, plain).convert("RGB").getbbox()  # type: ignore[misc]
        assert left >= 51 and top >= 51 and right <= 461 and bottom <= 461


# --- service worker -----------------------------------------------------------------------------


def test_sw_headers(nodb: TestClient) -> None:
    r = nodb.get("/sw.js")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/javascript")
    assert r.headers["service-worker-allowed"] == "/"
    assert r.headers["cache-control"] == "no-cache"
    assert "set-cookie" not in r.headers


def test_sw_cache_name_carries_the_deploy_commit(
    nodb: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("APP_COMMIT", raising=False)
    monkeypatch.setenv("RENDER_GIT_COMMIT", "0123456789abcdef0123456789abcdef01234567")
    assert 'var CACHE = "ustoiman-0123456";' in nodb.get("/sw.js").text
    # Anything odd in the variable never reaches the script.
    monkeypatch.setenv("RENDER_GIT_COMMIT", '";alert(1)//')
    assert 'var CACHE = "ustoiman-alert1";' in nodb.get("/sw.js").text


def test_app_commit_wins_over_the_render_commit(
    nodb: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The week 12 VPS image passes the commit as APP_COMMIT (no Render variable there).
    monkeypatch.setenv("RENDER_GIT_COMMIT", "0123456789abcdef")
    monkeypatch.setenv("APP_COMMIT", "fedcba9876543210")
    assert 'var CACHE = "ustoiman-fedcba9";' in nodb.get("/sw.js").text
    monkeypatch.delenv("RENDER_GIT_COMMIT")
    assert pwa.cache_version() == "fedcba9"


def test_sw_cache_name_falls_back_to_the_app_version(
    nodb: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("RENDER_GIT_COMMIT", raising=False)
    monkeypatch.delenv("APP_COMMIT", raising=False)
    assert f'var CACHE = "ustoiman-{app.__version__}";' in nodb.get("/sw.js").text


def test_app_version_matches_pyproject() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert app.__version__ == project["version"]


def _sw(client: TestClient) -> str:
    return client.get("/sw.js").text


def test_sw_precaches_only_the_offline_page_and_static_files(
    nodb: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("APP_COMMIT", "abc1234def")
    sw = _sw(nodb)
    match = re.search(r"var PRECACHE = (\[.*?\]);", sw)
    assert match
    precache = json.loads(match.group(1))
    assert "/offline" in precache
    # The same versioned URLs the pages load, so the precache is what they hit (review I2).
    assert "/static/css/app.css?v=abc1234" in precache
    assert "/static/js/sw-register.js?v=abc1234" in precache
    for url in precache:
        assert url == "/offline" or (url.startswith("/static/") and url.endswith("?v=abc1234")), url
    # Precache requests carry no cookies, so nothing in them can depend on who is signed in.
    assert 'credentials: "omit"' in sw


def test_sw_has_one_cache_put_behind_the_no_store_check(nodb: TestClient) -> None:
    sw = _sw(nodb)
    assert sw.count("cache.put(") == 1
    assert sw.count(".put(") == 1 and ".add(" not in sw and ".addAll(" not in sw
    store = sw[sw.index("function store(") :]
    store = store[: store.index("\n}\n")]
    assert "cache.put(" in store
    assert store.index("if (!cacheable(response)) return") < store.index("cache.put(")
    check = sw[sw.index("function cacheable(") :]
    check = check[: check.index("\n}\n")]
    assert "no-store" in check and '"basic"' in check
    # A full 200 only: a 206 (Range) is `ok` too, and cache.put rejects it (review M1).
    assert "response.status !== 200" in check and "response.ok" not in check
    # `store` is called from the precache and the /static/ handler only.
    callers = [m.start() for m in re.finditer(r"\bstore\(", sw)]
    assert len(callers) == 3  # the definition and two calls
    install = sw[sw.index('addEventListener("install"') : sw.index('addEventListener("activate"')]
    assert "store(" in install
    swr = sw[sw.index("function staleWhileRevalidate(") :]
    swr = swr[: swr.index("\n}\n")]
    assert "store(" in swr


def test_a_failed_cache_write_does_not_fail_the_request(nodb: TestClient) -> None:
    # cache.put rejects on a quota error; the network response must still be returned (M1).
    sw = _sw(nodb)
    store = sw[sw.index("function store(") :]
    store = store[: store.index("\n}\n")]
    put = store[store.index("cache.put(") :]
    # `.then(onFulfilled, onRejected)`: both resolve, the rejection to `false`.
    assert re.search(
        r"cache\.put\([^)]*\)\)\.then\(\s*function \(\) \{\s*return true;\s*\},"
        r"\s*function \(\) \{\s*return false;\s*\}\s*\);",
        put,
    ), put
    # Range requests are left to the network, never answered from or written to the cache.
    fetch = sw[sw.index('addEventListener("fetch"') :]
    assert '!request.headers.has("Range")' in fetch


def test_sw_fetch_rules(nodb: TestClient) -> None:
    sw = _sw(nodb)
    fetch = sw[sw.index('addEventListener("fetch"') :]
    assert 'request.method !== "GET"' in fetch
    assert "self.location.origin" in fetch
    navigate = fetch[fetch.index('request.mode === "navigate"') :]
    navigate = navigate[: navigate.index("return;")]
    # A page goes to the network; only a network failure shows the cached offline page.
    assert "fetch(request)" in navigate and "OFFLINE" in navigate
    assert "store(" not in navigate and "put(" not in navigate
    assert 'url.pathname.indexOf("/static/") === 0' in fetch
    # Old caches of this app are dropped on activate.
    activate = sw[sw.index('addEventListener("activate"') : sw.index('addEventListener("fetch"')]
    assert "caches.delete" in activate and "PREFIX" in activate


def test_sw_carries_nothing_user_specific(client: TestClient, db: Session) -> None:
    client.app.dependency_overrides[get_db] = lambda: db  # type: ignore[attr-defined]
    user = fs.user(db)
    sign_in_as(client, db, user)
    sw = client.get("/sw.js").text
    # The code, not the comments (which name what is never cached).
    sw = "\n".join(line for line in sw.splitlines() if not line.lstrip().startswith("//"))
    assert user.email not in sw and "csrf" not in sw.lower()
    for word in ("/media/", "/partials/", "/account", "/chat"):
        assert word not in sw
    client.app.dependency_overrides.pop(get_db, None)  # type: ignore[attr-defined]


# --- offline page -------------------------------------------------------------------------------


def test_offline_page_renders_without_the_database_or_a_session(nodb: TestClient) -> None:
    nodb.cookies.set("mc_session", "not-a-real-session")
    r = nodb.get("/offline")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    html = r.text
    assert "Нет соединения" in html and "UstoiMan" in html
    assert 'href=""' in html  # retry: reloads the address the visitor wanted
    assert "csrf" not in html.lower()
    assert "set-cookie" not in r.headers
    # The SW may store it (no `no-store`), but nothing in between may keep it unchecked.
    assert "no-store" not in r.headers["cache-control"]
    assert r.headers["x-robots-tag"].startswith("noindex")


def test_pwa_routes_have_no_dependencies(client: TestClient) -> None:
    routes = {r.path: r for r in _routes(client.app.routes)}  # type: ignore[attr-defined]
    for path in PWA_PATHS:
        assert routes[path].dependant.dependencies == [], path
        assert routes[path].name in {pwa.manifest.__name__, pwa.service_worker.__name__} | {
            pwa.offline.__name__
        }


@pytest.mark.terms_unaccepted
def test_pwa_routes_are_open_before_the_terms_are_accepted(client: TestClient, db: Session) -> None:
    client.app.dependency_overrides[get_db] = lambda: db  # type: ignore[attr-defined]
    user = fs.user(db)
    assert consent.needs_acceptance(user)
    sign_in_as(client, db, user)
    assert to_accept_page(client.get("/"))
    for path in PWA_PATHS:
        r = client.get(path)
        assert r.status_code == 200, path
    client.app.dependency_overrides.pop(get_db, None)  # type: ignore[attr-defined]


# --- pages --------------------------------------------------------------------------------------


def test_pages_link_the_manifest_and_register_the_sw(client: TestClient) -> None:
    r = client.get("/")
    head = r.text.split("<body", 1)[0]
    assert '<link rel="manifest" href="/manifest.webmanifest"' in head
    assert '<meta name="theme-color" content="#FFFFFF"' in head
    assert '<link rel="apple-touch-icon" href="/static/icons/apple-touch-icon.png">' in head
    v = pwa.cache_version()
    assert f'<script src="/static/js/sw-register.js?v={v}" defer></script>' in head
    # Every page stays out of every cache, the SW's included (its `store` refuses no-store).
    assert r.headers["cache-control"] == "no-store"


def test_register_script_is_built_from_assets() -> None:
    source = (ROOT / "assets" / "js" / "sw-register.js").read_text(encoding="utf-8")
    assert "'serviceWorker' in navigator" in source or '"serviceWorker" in navigator' in source
    assert 'register("/sw.js", { scope: "/"' in source
    vendor = (ROOT / "scripts" / "vendor.mjs").read_text(encoding="utf-8")
    assert '"sw-register.js"' in vendor


# --- versioned static URLs (review I2) ----------------------------------------------------------

STATIC_REF = re.compile(r'(?:href|src)="(/static/(?:css|js)/[^"]+)"')


def test_pages_load_css_and_js_under_the_deploy_version(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("APP_COMMIT", "1111111aaaa")
    first = STATIC_REF.findall(client.get("/").text)
    assert "/static/css/app.css?v=1111111" in first
    assert first and all(url.endswith("?v=1111111") for url in first), first
    # The next deploy changes every URL, so no cache can hand out the previous file.
    monkeypatch.setenv("APP_COMMIT", "2222222bbbb")
    second = STATIC_REF.findall(client.get("/").text)
    assert all(url.endswith("?v=2222222") for url in second), second
    # The offline page the SW keeps loads the same versioned files.
    offline = STATIC_REF.findall(client.get("/offline").text)
    assert offline and all(url.endswith("?v=2222222") for url in offline), offline


def test_a_versioned_static_url_is_still_served_and_handled_by_the_sw(nodb: TestClient) -> None:
    v = pwa.cache_version()
    r = nodb.get(f"/static/css/app.css?v={v}")
    assert r.status_code == 200
    # The SW matches on the path, so the query string does not take a file out of its branch,
    # and the cache key is the full request (query included).
    sw = _sw(nodb)
    fetch = sw[sw.index('addEventListener("fetch"') :]
    assert 'url.pathname.indexOf("/static/") === 0' in fetch
    assert "staleWhileRevalidate(event, request)" in fetch
