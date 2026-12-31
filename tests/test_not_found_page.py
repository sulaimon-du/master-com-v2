"""An address no route knows shows the site's 404 page, not raw JSON."""

from fastapi.testclient import TestClient

HTML = {"accept": "text/html"}


def test_unknown_one_word_address_shows_the_site_page(client: TestClient) -> None:
    answer = client.get("/nope", headers=HTML)
    assert answer.status_code == 404
    assert "text/html" in answer.headers["content-type"]
    assert "Страница не найдена" in answer.text


def test_json_clients_and_media_keep_a_plain_404(client: TestClient) -> None:
    assert client.get("/nope", headers={"accept": "application/json"}).json() == {
        "detail": "Not Found"
    }
    answer = client.get("/media/nope.webp", headers=HTML)
    assert answer.status_code == 404
    assert "application/json" in answer.headers["content-type"]


def test_a_wrong_method_still_names_the_right_one(client: TestClient) -> None:
    r = client.post("/search")
    assert r.status_code == 405 and "GET" in r.headers["Allow"]
