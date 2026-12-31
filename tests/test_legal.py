"""The legal pages (week 11 Task 6; spec Part 3, builder answer 5) and the links to them."""

import re
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.time import utcnow
from app.models import User
from app.services import auth, consent, portfolio
from tests import feed_support as fs
from tests.test_admin_imports import imported
from tests.test_imports_service import a_phone

SITE_COOKIE = "mc_session"
CSRF_COOKIE = "mc_csrf"
LANG_COOKIE = "mc_lang"
TOKEN = "csrf-token-for-legal-tests"
BANNER = "Черновик. Текст будет проверен юристом."
OPERATOR = "владелец сервиса UstoiMan (физическое лицо), г. Душанбе"
EMAIL = "dushanbegreen@gmail.com"
PAGES = {
    "/privacy": "Политика конфиденциальности",
    "/terms": "Условия использования",
    "/tg/privacy": "Сиёсати махфият",
    "/tg/terms": "Шартҳои истифода",
}


@pytest.fixture
def web(client: TestClient, db: Session) -> Iterator[TestClient]:
    client.app.dependency_overrides[get_db] = lambda: db  # type: ignore[attr-defined]
    client.cookies.set(CSRF_COOKIE, TOKEN)
    yield client
    client.app.dependency_overrides.pop(get_db, None)  # type: ignore[attr-defined]


def as_user(web: TestClient, db: Session, user: User) -> User:
    web.cookies.delete(SITE_COOKIE)
    web.cookies.set(SITE_COOKIE, auth.open_session(db, user))
    db.commit()  # a savepoint
    return user


def hrefs(html: str) -> set[str]:
    return set(re.findall(r'href="([^"]+)"', html))


# --- the pages ----------------------------------------------------------------------------------


@pytest.mark.parametrize("path", list(PAGES))
def test_each_page_renders_with_the_banner_operator_and_email(web: TestClient, path: str) -> None:
    r = web.get(path)
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store"
    html = r.text
    assert BANNER in html and 'id="legal-draft"' in html
    assert OPERATOR in html
    assert f'href="mailto:{EMAIL}"' in html
    assert f'<h1 class="text-4xl">{PAGES[path]}</h1>' in html
    assert "UstoiMan" in html and "Ustoiman" not in html and "USTOIMAN" not in html


@pytest.mark.parametrize("doc", ["privacy", "terms"])
def test_the_tajik_page_shows_the_russian_text_with_a_note(web: TestClient, doc: str) -> None:
    ru, tg = web.get(f"/{doc}").text, web.get(f"/tg/{doc}").text
    assert '<html lang="tg">' in tg and '<html lang="ru">' in ru
    assert 'id="legal-tg-note"' in tg and "Тарҷумаи тоҷикӣ омода мешавад" in tg
    assert 'id="legal-tg-note"' not in ru
    # The same Russian body, marked as Russian on the Tajik page.
    body = re.search(r'<div class="legal-text grid gap-6" lang="ru">(.*?)</article>', ru, re.S)
    # Links inside it point at the pages of the same language.
    assert body is not None and body.group(1).replace('href="/privacy"', 'href="/tg/privacy"') in tg
    # The language links go to the other URL, as on the SEO pages.
    assert f'href="/tg/{doc}" hreflang="tg"' in ru and f'href="/{doc}" hreflang="ru"' in tg


def test_the_url_language_wins_and_is_remembered(web: TestClient) -> None:
    web.cookies.set(LANG_COOKIE, "ru")
    r = web.get("/tg/terms")
    assert '<html lang="tg">' in r.text
    assert f"{LANG_COOKIE}=tg" in r.headers.get("set-cookie", "")
    r = web.get("/privacy")  # the cookie now says tg; the Russian URL still renders Russian
    assert '<html lang="ru">' in r.text


def test_the_privacy_policy_covers_the_spec_sections(web: TestClient) -> None:
    html = web.get("/privacy").text
    for needle in (
        "Кто мы",
        "Telegram-бота",
        "Идентификатор Google",
        "портфолио",
        "Заявки и адреса",
        "Переписка",
        "Отзывы",
        "Жалобы",
        "Вопросы в поддержку",
        "Не подтверждено мастером",
        "Удалить мои данные",
        "HMAC",
        "Cookie и сессии",
        "нет рекламных",
        "Sentry",
        "Жалобы, которые вы отправили, и описания ваших заявок остаются",
        "Вопрос, заданный без входа на сайт, хранится вместе с email",
        'href="/account/delete"',
        "попросим вас принять новую версию",
    ):
        assert needle in html, needle
    # Staging providers never appear: the text describes production (week 12 Task 5).
    for gone in ("Neon", "Render", "Франкфурт", "Евросоюзе (Германия)"):
        assert gone not in html, gone


def section(html: str, anchor: str) -> str:
    """The text of one numbered section of the privacy policy."""
    found = re.search(rf'<section aria-labelledby="{anchor}">(.*?)</section>', html, re.S)
    assert found is not None, anchor
    return found.group(1)


def test_privacy_section_6_names_the_production_hosting(web: TestClient) -> None:
    where = section(web.get("/privacy").text, "p-where")
    for needle in (
        "Hetzner в Германии (Евросоюз)",
        "база данных (PostgreSQL) работают на сервере",
        "Cloudflare R2 в Евросоюзе",
        "media.ustoiman.tj",
        "каждую ночь, шифруются",
        "Ключ для их расшифровки есть только у владельца сервиса",
        "почтовый сервис Brevo (компания из Евросоюза)",
        "адрес получателя и текст письма",
        "Журнала посещений нет",
        "(Hetzner, Cloudflare, Brevo)",
    ):
        assert needle in where, needle


def test_privacy_section_7_keeps_encrypted_backups_14_days_in_r2_eu(web: TestClient) -> None:
    retention = section(web.get("/privacy").text, "p-retention")
    for needle in (
        "Зашифрованные резервные копии базы хранятся в Cloudflare R2 (Евросоюз) 14 дней",
        # Review M6: prune never deletes the newest copy (deploy/backup/s3_backup.py).
        "Самая новая копия не удаляется никогда",
        "пока не появится следующая",
        "старые записи стираются автоматически",
        "Brevo",
    ):
        assert needle in retention, needle
    assert "не дольше 14 дней" not in retention
    # The purge job (app/worker/periodic.py) erases them after portfolio.UNDO_WINDOW.
    assert portfolio.UNDO_WINDOW.days == 30
    assert "её файлы стираются примерно через 30 дней" in retention
    # The section 2 line no longer promises an access log that does not exist.
    assert "адрес открытой страницы" not in web.get("/privacy").text


@pytest.mark.parametrize("path", ["/privacy", "/terms"])
def test_the_launch_edition_date_is_shown(web: TestClient, path: str) -> None:
    assert "Редакция от 1 января 2027 г." in web.get(path).text


def test_a_price_is_a_guide_and_not_an_offer(web: TestClient) -> None:
    """R-037: the terms say it for the price list, the responses and the budget."""
    money = web.get("/terms").text.split('id="t-money"')[1].split("</section>")[0]
    assert "Цены в профиле мастера" in money and "а не оферта и не договор" in money


@pytest.mark.parametrize("path", ["/privacy", "/terms"])
def test_the_texts_use_the_words_of_the_site(web: TestClient, path: str) -> None:
    assert "нкет" not in web.get(path).text  # the site says «профиль»


@pytest.mark.parametrize("path", ["/privacy", "/terms"])
def test_removal_is_promised_only_if_the_check_confirms_it(web: TestClient, path: str) -> None:
    # An admin can reject a "Remove my data" request and restore the profile (review M3).
    html = web.get(path).text
    assert "если проверка подтвердит запрос" in html
    assert "после проверки удаляется" not in html and "после проверки будет удалена" not in html


def test_the_terms_cover_the_spec_sections(web: TestClient) -> None:
    html = web.get("/terms").text
    for needle in (
        "Клиент",
        "Мастер",
        "Администратор",
        "не проходят никакие платежи",
        "Модерация и блокировка",
        "«Это я»",
        "Отзывы",
        "в течение 14 дней",
        "не являемся стороной",
        "Изменения условий",
        EMAIL,
    ):
        assert needle in html, needle
    # The content rules are the complaint reasons, in the same words as the report form.
    for reason in ("спам", "мошенничество", "оскорбления", "чужие или поддельные фото"):
        assert reason in html.lower(), reason
    assert "неверный или чужой номер телефона" in html


# --- links --------------------------------------------------------------------------------------


def test_the_footer_links_both_texts_support_and_the_email(web: TestClient) -> None:
    html = web.get("/").text
    footer = html[html.index("<footer") :]
    assert {"/privacy", "/terms", "/support"} <= hrefs(footer)
    assert "Политика конфиденциальности" in footer and ">Условия<" in footer
    assert f'<span class="break-all" id="footer-email">{EMAIL}</span>' in footer
    assert "Задать вопрос" in footer


def test_a_tajik_footer_links_the_tajik_pages(web: TestClient) -> None:
    web.cookies.set(LANG_COOKIE, "tg")
    footer = web.get("/").text.split("<footer", 1)[1]
    assert {"/tg/privacy", "/tg/terms"} <= hrefs(footer)


def test_the_sign_up_box_links_both_texts_in_its_label(web: TestClient) -> None:
    html = web.get("/register").text
    label = re.search(r'<label class="flex items-start gap-2">(.*?)</label>', html, re.S)
    assert label is not None
    assert 'name="terms" value="1" required' in label.group(1)
    assert {"/terms", "/privacy"} <= hrefs(label.group(1))
    text = re.sub(r"<[^>]+>|\s+", " ", label.group(1)).split()
    assert " ".join(text) == (
        "Я принимаю условия использования и политику конфиденциальности UstoiMan"
    )


def _label(html: str) -> str:
    match = re.search(r'<label class="flex items-start gap-2">(.*?)</label>', html, re.S)
    assert match is not None
    return match.group(1)


def test_the_tajik_sign_up_box_links_the_tajik_texts(web: TestClient) -> None:
    web.cookies.set(LANG_COOKIE, "tg")
    links = hrefs(_label(web.get("/register").text))
    assert {"/tg/terms", "/tg/privacy"} <= links
    assert not {"/terms", "/privacy"} & links


@pytest.mark.terms_unaccepted
def test_the_tajik_accept_box_links_the_tajik_texts(web: TestClient, db: Session) -> None:
    user = fs.user(db)
    as_user(web, db, user)
    web.cookies.set(LANG_COOKIE, "tg")
    r = web.get("/terms/accept")
    assert r.status_code == 200
    links = hrefs(_label(r.text))
    assert {"/tg/terms", "/tg/privacy"} <= links
    assert not {"/terms", "/privacy"} & links


def test_the_claim_page_links_the_privacy_policy(web: TestClient, db: Session) -> None:
    profile = imported(db, phone=a_phone())
    as_user(web, db, fs.user(db))
    r = web.get(f"/m/{profile.slug}/claim")
    assert r.status_code == 200
    main = r.text.split('<main id="main"', 1)[1].split("</main>", 1)[0]
    assert "/privacy" in hrefs(main)


def test_the_remove_my_data_page_links_the_privacy_policy(web: TestClient, db: Session) -> None:
    profile = imported(db, phone=a_phone())
    r = web.get(f"/m/{profile.slug}/remove-my-data")
    assert r.status_code == 200
    main = r.text.split('<main id="main"', 1)[1].split("</main>", 1)[0]
    assert "/privacy" in hrefs(main)


# --- consent ------------------------------------------------------------------------------------


@pytest.mark.terms_unaccepted
@pytest.mark.parametrize("path", list(PAGES))
def test_the_pages_open_for_a_user_who_has_not_accepted(
    web: TestClient, db: Session, path: str
) -> None:
    user = as_user(web, db, fs.user(db))
    assert consent.needs_acceptance(user)
    r = web.get(path)
    assert r.status_code == 200 and BANNER in r.text
    # Everything else still sends them to the acceptance page.
    assert web.get("/").headers["location"].startswith("/terms/accept")


@pytest.mark.terms_unaccepted
@pytest.mark.parametrize("accepted", ["2026-11", "2026-12", "2026-12-launch"])
def test_the_new_version_asks_again_a_user_who_accepted_an_older_text(
    web: TestClient, db: Session, accepted: str
) -> None:
    # "2026-11": the week 11 placeholder pages; "2026-12": the drafts before the production
    # rewrite of privacy §6-7 (week 12 Task 5); "2026-12-launch": before prices in profiles.
    assert consent.TERMS_VERSION == "2027-01"
    user = fs.user(db)
    user.terms_version = accepted
    user.terms_accepted_at = utcnow()
    db.flush()
    assert consent.needs_acceptance(user)
    as_user(web, db, user)
    r = web.get("/account")
    assert r.status_code == 303 and r.headers["location"].startswith("/terms/accept")
    page = web.get("/terms/accept").text
    assert {"/terms", "/privacy"} <= hrefs(page)
    r = web.post("/terms/accept", data={"agree": "1", "next": "/account", "csrf_token": TOKEN})
    assert r.status_code == 303 and r.headers["location"] == "/account"
    db.refresh(user)
    assert user.terms_version == consent.TERMS_VERSION
    assert web.get("/account").status_code == 200
