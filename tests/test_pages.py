from pathlib import Path

import pytest
from fastapi.testclient import TestClient

SCRIPTS = Path(__file__).resolve().parents[1] / "assets" / "js"


def test_home_renders_with_static_assets(client: TestClient) -> None:
    r = client.get("/")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    html = r.text
    assert '<html lang="ru">' in html
    assert "/static/css/app.css" in html
    assert "/static/js/htmx.min.js" in html
    assert "/static/js/alpine-csp.min.js" in html
    # No third-party origins on the page.
    assert "https://" not in html.split("<body", 1)[0]


@pytest.mark.parametrize("script", sorted(p.name for p in SCRIPTS.glob("*.js")))
def test_every_script_of_ours_is_built(client: TestClient, script: str) -> None:
    """`npm run build` copies the whole folder: a fixed list once left a new script out."""
    built = client.get(f"/static/js/{script}")
    assert built.status_code == 200, "run `npm run build`"
    assert built.text == (SCRIPTS / script).read_text(encoding="utf-8")
