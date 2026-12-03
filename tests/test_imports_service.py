"""CSV import of masters (Task 9; spec Part 4, R-015, R-016, Review Focus 5)."""

import hashlib
import random
import uuid
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.db import get_db
from app.core.time import utcnow
from app.models import (
    AdminAction,
    ImportBatch,
    ImportBlocklist,
    ImportRow,
    Job,
    MasterArea,
    MasterProfile,
    MasterSearch,
    MasterSpecialty,
    User,
)
from app.services import feed, home, imports, moderation, search, seo, sitemap
from app.services.imports import ImportBatchError, ImportFileError
from tests import feed_support as fs

HEADER = "name,specialty,city,district,phone,source_url"


def admin_user(db: Session) -> User:
    row = User(email=f"admin-{uuid.uuid4().hex[:8]}@example.com", name="Админ", is_admin=True)
    db.add(row)
    db.flush()
    return row


def a_phone() -> str:
    return "+99290" + "".join(random.choices("0123456789", k=7))  # noqa: S311


def a_url() -> str:
    return f"https://somon.example.tj/masters/{uuid.uuid4().hex[:12]}"


def line(
    name: str = "Алишер Каримов",
    specialty: str = "santekhnik",
    city: str = "dushanbe",
    district: str = "",
    phone: str | None = None,
    url: str | None = None,
) -> str:
    cells = [name, specialty, city, district, phone or a_phone(), url or a_url()]
    return ",".join(f'"{c}"' if "," in c else c for c in cells)


def csv_bytes(*lines: str, header: str = HEADER) -> bytes:
    return ("\n".join([header, *lines]) + "\n").encode()


def rows_of(db: Session, batch: ImportBatch) -> list[ImportRow]:
    return list(
        db.scalars(
            select(ImportRow)
            .where(ImportRow.batch_id == batch.id)
            .order_by(ImportRow.line_no)
            .execution_options(populate_existing=True)
        )
    )


def statuses(db: Session, batch: ImportBatch) -> list[tuple[str, str | None]]:
    return [(r.status, r.error_code) for r in rows_of(db, batch)]


def block(db: Session, kind: str, value: str) -> None:
    db.add(ImportBlocklist(kind=kind, value_sha256=imports.blocklist_hmac(kind, value)))
    db.flush()


def batches(db: Session) -> int:
    return db.scalar(select(func.count()).select_from(ImportBatch)) or 0


# --- values -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("+992 90 123 45 67", "+992901234567"),
        ("992901234567", "+992901234567"),
        ("(90) 123-45-67", "+992901234567"),
        ("901234567", "+992901234567"),
        ("+7 900 123 45 67", None),
        ("+99290123456", None),
        ("00992 90 123 45 67", "+992901234567"),
        ("8 90 123 45 67", "+992901234567"),
        ("+992 (0) 90 123 45 67", "+992901234567"),
        ("+992 (0) 901234567", "+992901234567"),
        ("8 900 123 45 67 1", None),
        ("=1+2", None),
        ("90123456a", None),
        ("", None),
    ],
)
def test_phone_is_normalized_to_tajik_e164(raw: str, expected: str | None) -> None:
    assert imports.normalize_tj_phone(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://Somon.TJ/a/b/", "https://somon.tj/a/b"),
        ("HTTPS://somon.tj:443/a?x=1#top", "https://somon.tj/a?x=1"),
        ("https://somon.tj:8443/a", "https://somon.tj:8443/a"),
        ("http://somon.tj/a", None),
        ("javascript:alert(1)", None),
        ("https://user:pw@somon.tj/a", None),
        ("https://somon.tj/a b", None),
        ("https:///a", None),
        ('=HYPERLINK("https://x.tj")', None),
        ("https://" + "a" * 2050 + ".tj", None),
    ],
)
def test_source_url_must_be_https_and_is_canonical(raw: str, expected: str | None) -> None:
    assert imports.normalize_source_url(raw) == expected
    if expected is not None:
        assert imports.normalize_source_url(expected) == expected  # idempotent


CANONICAL_VARIANTS = [
    (
        "https://instagram.com/alisher",
        [
            "https://www.instagram.com/alisher/",
            "https://instagram.com/alisher?igshid=abc123",
            "https://instagram.com/Alisher",
            "https://INSTAGRAM.com./alisher",
            "https://instagram.com//alisher",
            "https://instagram.com/x/../alisher",
            "https://instagram.com/./alisher?utm_source=ig&utm_medium=x",
        ],
    ),
    (
        "https://somon.tj/a/b?x=1&y=2",
        [
            "https://somon.tj/a/b?y=2&x=1",
            "https://somon.tj/a/./b?x=1&y=2",
            "https://somon.tj//a//b/?x=1&fbclid=Z&y=2",
            "https://www.somon.tj/a/b?gclid=1&x=1&ref=home&si=s&y=2",
        ],
    ),
    (
        "https://somon.tj/%D0%B0",
        ["https://somon.tj/%d0%b0", "https://somon.tj/%D0%B0", "https://somon.tj/а"],
    ),
    ("https://xn--e1afmkfd.xn--p1ai/a", ["https://пример.рф/a", "https://ПРИМЕР.рф./a/"]),
    (
        "https://facebook.com/alisher",
        ["https://m.facebook.com/Alisher", "https://www.facebook.com/alisher"],
    ),
    ("https://t.me/alisher", ["https://t.me/Alisher/"]),
]


@pytest.mark.parametrize(("canonical", "variants"), CANONICAL_VARIANTS)
def test_variants_of_one_page_give_one_url_and_one_hmac(
    canonical: str, variants: list[str]
) -> None:
    assert imports.normalize_source_url(canonical) == canonical
    for variant in variants:
        assert imports.normalize_source_url(variant) == canonical, variant
        assert imports.blocklist_hmac("source_url", variant) == imports.blocklist_hmac(
            "source_url", canonical
        )


# Audit week 12 A11: a removed person must not come back through a share link or a mobile host.
MORE_VARIANTS = [
    (
        "https://instagram.com/alisher",
        [
            "https://instagram.com/alisher?igsh=MWx0dHZ5",
            "https://www.instagram.com/alisher/?hl=ru",
            "https://m.instagram.com/alisher",
            "https://instagr.am/alisher",
            "https://instagram.com/alisher?igsh=a&utm_source=qr&hl=tg",
        ],
    ),
    (
        "https://facebook.com/alisher",
        [
            "https://fb.com/alisher",
            "https://www.fb.com/Alisher",
            "https://mobile.facebook.com/alisher",
            "https://web.facebook.com/alisher",
            "https://facebook.com/alisher?mibextid=ZbWKwL",
            "https://m.facebook.com/alisher?rdid=xyz&fbclid=1",
        ],
    ),
    ("https://facebook.com/profile.php?id=42", ["https://fb.com/profile.php?id=42&mibextid=a"]),
    ("https://t.me/alisher", ["https://telegram.me/alisher", "https://www.telegram.me/Alisher"]),
]


@pytest.mark.parametrize(("canonical", "variants"), MORE_VARIANTS)
def test_share_links_and_mobile_hosts_give_one_url(canonical: str, variants: list[str]) -> None:
    assert imports.normalize_source_url(canonical) == canonical
    for variant in variants:
        assert imports.normalize_source_url(variant) == canonical, variant


def test_path_case_is_kept_on_other_hosts() -> None:
    assert imports.normalize_source_url("https://somon.tj/Alisher") == "https://somon.tj/Alisher"


def test_a_local_number_and_e164_give_one_hmac() -> None:
    e164 = imports.blocklist_hmac("phone", "+992901234567")
    for raw in ("901234567", "00992901234567", "8 90 123 45 67", "+992 (0) 90 123 45 67"):
        assert imports.blocklist_hmac("phone", raw) == e164, raw


def test_blocklist_hmac_uses_its_own_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    before = imports.blocklist_hmac("phone", "+992901234567")
    monkeypatch.setenv("SECRET_KEY", "a-completely-different-secret-key-0123456789")
    get_settings.cache_clear()
    assert imports.blocklist_hmac("phone", "+992901234567") == before
    monkeypatch.setenv("BLOCKLIST_SECRET", "another-blocklist-secret-long-enough-0000")
    get_settings.cache_clear()
    assert imports.blocklist_hmac("phone", "+992901234567") != before
    get_settings.cache_clear()


@pytest.mark.parametrize("value", ["", "   ", "too-short"])
def test_blocklist_secret_blank_is_unset_and_short_is_refused(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    from pydantic import ValidationError

    monkeypatch.setenv("BLOCKLIST_SECRET", value)
    get_settings.cache_clear()
    if value.strip():
        with pytest.raises(ValidationError):
            get_settings()
    else:
        assert get_settings().blocklist_secret is None
    get_settings.cache_clear()


def test_without_the_secret_preview_and_confirm_refuse(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin = admin_user(db)
    batch = imports.preview(db, admin, "m.csv", csv_bytes(line()))
    before = batches(db)
    monkeypatch.setenv("BLOCKLIST_SECRET", "")
    get_settings.cache_clear()
    with pytest.raises(imports.BlocklistSecretMissing):
        imports.preview(db, admin, "m.csv", csv_bytes(line()))
    with pytest.raises(imports.BlocklistSecretMissing):
        imports.confirm(db, admin, batch.id)
    with pytest.raises(imports.BlocklistSecretMissing):
        imports.blocklist_hmac("phone", "+992901234567")
    assert batches(db) == before
    assert db.get(ImportBatch, batch.id).status == "preview"  # type: ignore[union-attr]
    get_settings.cache_clear()


def test_blocklist_hmac_is_keyed_and_canonical() -> None:
    a = imports.blocklist_hmac("phone", "+992 90 123 45 67")
    assert a == imports.blocklist_hmac("phone", "+992901234567")
    assert a != hashlib.sha256(b"+992901234567").hexdigest()
    assert a != imports.blocklist_hmac("source_url", "https://somon.tj/a")
    assert imports.blocklist_hmac("source_url", "https://SOMON.tj/a/") == imports.blocklist_hmac(
        "source_url", "https://somon.tj/a"
    )
    assert len(a) == 64 and int(a, 16) >= 0
    for kind, value in (("phone", "abc"), ("source_url", "http://x.tj"), ("email", "a@b.c")):
        with pytest.raises(ValueError):
            imports.blocklist_hmac(kind, value)


# --- the file as a whole ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        (b"x" * (imports.MAX_BYTES + 1), "size"),
        (
            HEADER.encode()
            + "\nАлишер,santekhnik,dushanbe,,901234567,https://a.tj/1\n".encode("cp1251"),
            "encoding",
        ),
        (b"", "header"),
        (b"name,specialty,city,phone,source_url\n", "header"),
        ((HEADER + ",email\n").encode(), "header"),
        (b"name,name,city,district,phone,source_url\n", "header"),
        ((HEADER + "\n").encode(), "rows"),
        ((HEADER + '\n"a"b,c\n').encode(), "format"),
    ],
)
def test_a_bad_file_is_refused_and_nothing_is_stored(db: Session, raw: bytes, code: str) -> None:
    admin = admin_user(db)
    before = batches(db)
    with pytest.raises(ImportFileError) as exc:
        imports.preview(db, admin, "m.csv", raw)
    assert exc.value.code == code
    assert batches(db) == before


def test_more_than_500_rows_is_refused(db: Session) -> None:
    assert imports.MAX_ROWS == 500
    admin = admin_user(db)
    body = csv_bytes(*[line() for _ in range(imports.MAX_ROWS + 1)])
    assert len(body) < imports.MAX_BYTES
    with pytest.raises(ImportFileError) as exc:
        imports.preview(db, admin, "m.csv", body)
    assert exc.value.code == "rows"


def test_exactly_500_rows_is_taken(db: Session) -> None:
    admin = admin_user(db)
    batch = imports.preview(db, admin, "m.csv", csv_bytes(*[line() for _ in range(500)]))
    assert len(rows_of(db, batch)) == 500


def test_bom_semicolons_any_column_order_and_blank_lines(db: Session) -> None:
    admin = admin_user(db)
    phone = a_phone()
    raw = (
        "\ufeffPhone; Source_URL ;name;city;district;specialty\n"
        f"{phone};https://a.tj/{uuid.uuid4().hex};Алишер;Душанбе;Сино;Сантехник\n"
        ";;;;;\n\n"
    ).encode()
    batch = imports.preview(db, admin, "C:\\Users\\a\\list\x07.csv", raw)
    [row] = rows_of(db, batch)
    assert (row.status, row.line_no) == ("ok", 2)
    assert row.data is not None and row.data["phone"] == phone
    assert row.data["district"] == "Сино"
    assert batch.filename == "list.csv"
    assert batch.status == "preview" and batch.resolved_at is None


def test_nul_bytes_are_stripped(db: Session) -> None:
    admin = admin_user(db)
    batch = imports.preview(db, admin, "m.csv", csv_bytes(line(name="Али\x00шер")))
    [row] = rows_of(db, batch)
    assert row.status == "ok" and row.data is not None and row.data["name"] == "Алишер"


# --- row statuses -----------------------------------------------------------------------------


def test_each_error_code(db: Session) -> None:
    admin = admin_user(db)
    body = csv_bytes(
        line(name="А"),
        line(name="12345"),
        line(name="Я" * 81),
        line(specialty="астронавт-кондитер"),
        line(specialty=""),
        line(city="Париж"),
        line(district="Сино", city="khujand"),
        line(district="Нет такого"),
        line(phone="+7 900 123 45 67"),
        line(url="http://somon.tj/x"),
        "Алишер,santekhnik,dushanbe",
    )
    batch = imports.preview(db, admin, "m.csv", body)
    assert statuses(db, batch) == [
        ("error", "name"),
        ("error", "name"),
        ("error", "name"),
        ("error", "specialty"),
        ("error", "specialty"),
        ("error", "city"),
        ("error", "district"),
        ("error", "district"),
        ("error", "phone"),
        ("error", "source_url"),
        ("error", "columns"),
    ]
    rows = rows_of(db, batch)
    assert rows[0].data is not None and rows[0].data["name"] == "А"  # shown as typed
    assert rows[-1].data is None


def test_names_slugs_and_synonyms_resolve(db: Session) -> None:
    admin = admin_user(db)
    body = csv_bytes(
        line(specialty="Сантехник", city="Худжанд"),
        line(specialty="elektrik", city="ленинабад"),
        line(specialty="сантехнка", city="Dushanbe", district="sino"),
    )
    batch = imports.preview(db, admin, "m.csv", body)
    rows = rows_of(db, batch)
    assert [r.status for r in rows] == ["ok", "ok", "ok"]
    assert [r.data["specialty_id"] for r in rows if r.data] == [
        fs.spec(db, "santekhnik").id,
        fs.spec(db, "elektrik").id,
        fs.spec(db, "santekhnik").id,
    ]
    assert [r.data["city_id"] for r in rows if r.data] == [
        fs.city(db, "khujand").id,
        fs.city(db, "khujand").id,
        fs.city(db, "dushanbe").id,
    ]
    assert rows[2].data is not None
    assert rows[2].data["district_id"] == fs.district(db, "dushanbe", "sino").id


def test_formula_looking_cells_are_text(db: Session) -> None:
    admin = admin_user(db)
    body = csv_bytes(
        line(name="=СУММ(А1:А2)"),
        line(name="@Алишер"),
        line(name="-Алишер-"),
        line(phone="=1+2"),
        line(specialty="=1+1"),
        line(phone="+992 90 555 44 33"),
    )
    batch = imports.preview(db, admin, "m.csv", body)
    rows = rows_of(db, batch)
    assert [(r.status, r.error_code) for r in rows] == [
        ("ok", None),
        ("ok", None),
        ("ok", None),
        ("error", "phone"),
        ("error", "specialty"),
        ("ok", None),
    ]
    assert rows[0].data is not None and rows[0].data["name"] == "=СУММ(А1:А2)"
    assert rows[3].data is not None and rows[3].data["phone"] == "=1+2"
    assert rows[5].data is not None and rows[5].data["phone"] == "+992905554433"


def test_blocked_rows_keep_no_data(db: Session) -> None:
    admin = admin_user(db)
    phone, url = a_phone(), a_url()
    block(db, "phone", phone)
    block(db, "source_url", url)
    body = csv_bytes(
        line(phone=phone),
        line(url=url),
        # Blocked even when the rest of the row is wrong: the person was removed.
        line(phone=phone, city="Париж"),
        line(url=url + "/"),  # the same URL in another spelling
        line(url=url.replace("https://", "http://")),  # http: checked as its https twin
        line(url=url.replace("https://", "https://www.") + "?utm_source=x"),
        line(phone="8" + phone[4:]),  # the old trunk form of the same number
        line(phone="00" + phone[1:], name="А"),
    )
    batch = imports.preview(db, admin, "m.csv", body)
    rows = rows_of(db, batch)
    assert [(r.status, r.error_code, r.data) for r in rows] == [("blocked", "blocklist", None)] * 8


def test_a_phone_cell_too_long_is_an_error_not_cut(db: Session) -> None:
    admin = admin_user(db)
    phone = a_phone()
    block(db, "phone", phone)
    batch = imports.preview(
        db, admin, "m.csv", csv_bytes(line(phone=phone + " " * imports.CELL_MAX))
    )
    assert statuses(db, batch) == [("error", "phone")]


def test_imported_profiles_are_never_available_now(db: Session) -> None:
    db.execute(text("DELETE FROM master_search"))
    admin = admin_user(db)
    batch = imports.preview(db, admin, "m.csv", csv_bytes(line(name="Импортный Мастер")))
    imports.confirm(db, admin, batch.id)
    [row] = [r for r in rows_of(db, batch) if r.master_id]
    profile = db.get(MasterProfile, row.master_id)
    assert profile is not None and profile.is_available is False
    plain, _ = search.parse_query({"c": "dushanbe"})
    available, _ = search.parse_query({"c": "dushanbe", "available": "1"})
    assert profile.slug in {c.slug for c in search.search(db, plain, lang="ru").items}
    assert profile.slug not in {c.slug for c in search.search(db, available, lang="ru").items}


def test_confirm_names_the_district_when_an_area_went_inactive(db: Session) -> None:
    from app.models import District

    admin = admin_user(db)
    batch = imports.preview(db, admin, "m.csv", csv_bytes(line(district="Сино")))
    [district] = [d for d in db.scalars(select(District).where(District.slug == "sino"))]
    district.is_active = False
    db.flush()
    imports.confirm(db, admin, batch.id)
    assert statuses(db, batch) == [("error", "district")]


def test_each_duplicate_rule(db: Session) -> None:
    admin = admin_user(db)
    imported = fs.city(db, "dushanbe")
    existing = MasterProfile(
        user_id=None,
        slug=f"imp-{uuid.uuid4().hex[:8]}",
        display_name="Импорт",
        origin="import",
        source_url=a_url(),
        source_phone=a_phone(),
        imported_at=utcnow(),
    )
    db.add(existing)
    owner, profile = fs.master(db, cities=(imported.slug,))
    profile.contact_whatsapp = a_phone()
    unverified = User(email=f"{uuid.uuid4().hex[:8]}@example.com", phone=a_phone())
    db.add(unverified)
    db.flush()
    assert owner.phone is not None and existing.source_phone and profile.contact_whatsapp
    body = csv_bytes(
        line(phone=existing.source_phone),
        line(phone=owner.phone),  # a verified user phone (also the profile's contact phone)
        line(phone=profile.contact_whatsapp),
        line(url=existing.source_url + "/"),
        line(phone=unverified.phone),  # not verified: not a duplicate
    )
    batch = imports.preview(db, admin, "m.csv", body)
    assert statuses(db, batch) == [
        ("duplicate", "phone"),
        ("duplicate", "phone"),
        ("duplicate", "phone"),
        ("duplicate", "source_url"),
        ("ok", None),
    ]


def test_duplicate_within_the_same_file(db: Session) -> None:
    admin = admin_user(db)
    phone, url = a_phone(), a_url()
    body = csv_bytes(
        line(phone=phone, specialty="Париж"),  # an error row does not claim its phone
        line(phone=phone),
        line(phone="+992 " + phone[4:]),
        line(url=url),
        line(url=url + "/"),
    )
    batch = imports.preview(db, admin, "m.csv", body)
    assert statuses(db, batch) == [
        ("error", "specialty"),
        ("ok", None),
        ("duplicate", "in_file"),
        ("ok", None),
        ("duplicate", "in_file"),
    ]


def test_preview_logs_and_publishes_nothing(db: Session) -> None:
    admin = admin_user(db)
    profiles = db.scalar(select(func.count()).select_from(MasterProfile))
    batch = imports.preview(db, admin, "m.csv", csv_bytes(line()))
    assert db.scalar(select(func.count()).select_from(MasterProfile)) == profiles
    logged = db.scalars(select(AdminAction).where(AdminAction.admin_id == admin.id)).all()
    assert [(a.action, a.target_type, a.target_id) for a in logged] == [
        ("preview_import", "import_batch", batch.id)
    ]


# --- confirm ----------------------------------------------------------------------------------


@pytest.fixture
def only_new_masters(db: Session) -> None:
    """Search shows only what the test creates (rolled back afterwards)."""
    db.execute(text("DELETE FROM master_search"))


def test_confirm_creates_published_unclaimed_profiles(db: Session, only_new_masters) -> None:
    admin = admin_user(db)
    phone, url = a_phone(), a_url()
    jobs_before = db.scalar(select(func.count()).select_from(Job))
    body = csv_bytes(
        line(name="Алишер  Каримов", phone=phone, url=url),
        line(city="dushanbe", district="Сино"),
        line(name="X"),
    )
    batch = imports.preview(db, admin, "m.csv", body)
    result = imports.confirm(db, admin, batch.id)
    assert result == imports.ImportResult(created=2, skipped=1)
    assert batch.status == "confirmed" and batch.resolved_at is not None

    rows = rows_of(db, batch)
    assert all(r.data is None for r in rows)  # the batch keeps no copy of people's data
    kept = db.scalar(
        text("SELECT count(*) FROM import_rows WHERE batch_id = :b AND data IS NOT NULL"),
        {"b": batch.id},
    )
    assert kept == 0  # SQL NULL, not a JSON null
    assert [r.master_id is not None for r in rows] == [True, True, False]
    master = db.get(MasterProfile, rows[0].master_id)
    assert master is not None
    assert (master.user_id, master.origin, master.display_name) == (
        None,
        "import",
        "Алишер Каримов",
    )
    assert (master.source_phone, master.source_url) == (phone, url)
    assert master.imported_at is not None and master.published_at is not None
    assert master.contact_phone is None and master.hidden_at is None
    assert master.slug.startswith("alisher-karimov")
    assert db.scalars(
        select(MasterSpecialty.specialty_id).where(MasterSpecialty.master_id == master.id)
    ).all() == [fs.spec(db, "santekhnik").id]
    second = db.get(MasterProfile, rows[1].master_id)
    assert second is not None
    assert db.execute(
        select(MasterArea.city_id, MasterArea.district_id).where(MasterArea.master_id == second.id)
    ).all() == [(fs.city(db, "dushanbe").id, fs.district(db, "dushanbe", "sino").id)]
    index = db.get(MasterSearch, master.id)
    assert index is not None and index.is_visible

    assert db.scalar(select(func.count()).select_from(Job)) == jobs_before  # nothing sent
    logged = db.scalars(
        select(AdminAction).where(AdminAction.admin_id == admin.id).order_by(AdminAction.id)
    ).all()
    assert [(a.action, a.target_id, a.note) for a in logged] == [
        ("preview_import", batch.id, None),
        ("confirm_import", batch.id, "created 2, skipped 1"),
    ]


def test_imported_profiles_are_public_with_the_label_but_never_in_the_feed(
    db: Session, only_new_masters
) -> None:
    admin = admin_user(db)
    batch = imports.preview(db, admin, "m.csv", csv_bytes(line(name="Импортный Мастер")))
    imports.confirm(db, admin, batch.id)
    [row] = rows_of(db, batch)
    master = db.get(MasterProfile, row.master_id)
    assert master is not None
    # Two more masters so the SEO page has something besides; the owner-ed one is in the feed.
    owner, own = fs.master(db, cities=("dushanbe",))

    query, _ = search.parse_query({"c": "dushanbe"})
    cards = {c.slug: c for c in search.search(db, query, lang="ru").items}
    assert cards[master.slug].unclaimed is True
    assert cards[own.slug].unclaimed is False
    landing = seo.landing(
        db, lang="ru", city="dushanbe", district=None, specialty="santekhnik", page=1
    )
    assert landing is not None and master.slug in {m.slug for m in landing.result.items}
    assert f"/m/{master.slug}<".encode() in sitemap.build(db)
    assert master.slug in {
        m.slug for m in home.home_masters(db, lang="ru", city=None, available=None).items
    }
    assert search.counts_by_city(db).get(fs.city(db, "dushanbe").id) == 2

    request = fs.post(
        db,
        city_id=fs.city(db, "dushanbe").id,
        district_id=fs.district(db, "dushanbe", "sino").id,
    )
    matched = feed.matching_masters(db, request, limit=50)
    assert None not in matched
    assert [u.id for u in matched] == [owner.id]

    moderation.hide_profile(db, admin, master.id)
    assert master.slug not in {c.slug for c in search.search(db, query, lang="ru").items}
    assert f"/m/{master.slug}<".encode() not in sitemap.build(db)
    moderation.unhide_profile(db, admin, master.id)
    assert master.slug in {c.slug for c in search.search(db, query, lang="ru").items}


@pytest.fixture
def web(client: TestClient, db: Session) -> Iterator[TestClient]:
    db.execute(text("DELETE FROM master_search"))
    client.app.dependency_overrides[get_db] = lambda: db  # type: ignore[attr-defined]
    yield client
    client.app.dependency_overrides.pop(get_db, None)  # type: ignore[attr-defined]


def test_search_page_shows_the_not_confirmed_label(db: Session, web: TestClient) -> None:
    admin = admin_user(db)
    batch = imports.preview(db, admin, "m.csv", csv_bytes(line(name="Импортный Мастер")))
    imports.confirm(db, admin, batch.id)
    fs.master(db, cities=("dushanbe",))
    html = web.get("/search?c=dushanbe").text
    assert "Импортный Мастер" in html
    assert html.count("Не подтверждено мастером") == 1
    # No availability badge on an unclaimed card: nobody said they take orders (or not).
    assert "Сейчас не принимает заказы" not in html


def test_confirm_rechecks_blocklist_and_duplicates(db: Session) -> None:
    """Review Focus 5: what changed between preview and confirm is honoured."""
    admin = admin_user(db)
    blocked_phone, registered_phone, other_url = a_phone(), a_phone(), a_url()
    body = csv_bytes(
        line(phone=blocked_phone),
        line(phone=registered_phone),
        line(url=other_url),
        line(),
    )
    batch = imports.preview(db, admin, "m.csv", body)
    assert [s for s, _ in statuses(db, batch)] == ["ok"] * 4

    block(db, "phone", blocked_phone)  # a removal approved meanwhile
    db.add(  # the master registered and verified this phone meanwhile
        User(
            email=f"{uuid.uuid4().hex[:8]}@example.com",
            phone=registered_phone,
            phone_verified_at=utcnow(),
        )
    )
    db.flush()
    other = imports.preview(db, admin, "other.csv", csv_bytes(line(url=other_url)))
    imports.confirm(db, admin, other.id)

    result = imports.confirm(db, admin, batch.id)
    assert result == imports.ImportResult(created=1, skipped=3)
    assert statuses(db, batch) == [
        ("blocked", "blocklist"),
        ("duplicate", "phone"),
        ("duplicate", "source_url"),
        ("ok", None),
    ]
    assert (
        db.scalar(
            select(func.count())
            .select_from(MasterProfile)
            .where(MasterProfile.source_phone.in_([blocked_phone, registered_phone]))
        )
        == 0
    )


def test_confirm_marks_a_row_whose_specialty_went_inactive(db: Session) -> None:
    admin = admin_user(db)
    batch = imports.preview(db, admin, "m.csv", csv_bytes(line(specialty="elektrik"), line()))
    spec = fs.spec(db, "elektrik")
    spec.is_active = False
    db.flush()
    assert imports.confirm(db, admin, batch.id) == imports.ImportResult(created=1, skipped=1)
    assert statuses(db, batch) == [("error", "specialty"), ("ok", None)]


def test_confirm_twice_or_after_discard_is_stale(db: Session) -> None:
    admin = admin_user(db)
    batch = imports.preview(db, admin, "m.csv", csv_bytes(line()))
    imports.confirm(db, admin, batch.id)
    profiles = db.scalar(select(func.count()).select_from(MasterProfile))
    for action in (imports.confirm, imports.discard):
        with pytest.raises(ImportBatchError) as exc:
            action(db, admin, batch.id)
        assert exc.value.code == "stale"
    assert db.scalar(select(func.count()).select_from(MasterProfile)) == profiles

    dropped = imports.preview(db, admin, "m.csv", csv_bytes(line(), line(name="Z")))
    imports.discard(db, admin, dropped.id)
    assert dropped.status == "discarded" and dropped.resolved_at is not None
    assert all(r.data is None and r.master_id is None for r in rows_of(db, dropped))
    with pytest.raises(ImportBatchError) as exc:
        imports.confirm(db, admin, dropped.id)
    assert exc.value.code == "stale"
    with pytest.raises(ImportBatchError) as exc:
        imports.confirm(db, admin, 2**62)
    assert exc.value.code == "not_found"
    logged = db.scalars(select(AdminAction.action).where(AdminAction.target_id == dropped.id)).all()
    assert "discard_import" in logged


def test_same_names_get_distinct_slugs(db: Session) -> None:
    admin = admin_user(db)
    batch = imports.preview(db, admin, "m.csv", csv_bytes(line(name="Рустам"), line(name="Рустам")))
    imports.confirm(db, admin, batch.id)
    slugs = [db.get(MasterProfile, r.master_id).slug for r in rows_of(db, batch)]  # type: ignore[union-attr]
    assert len(set(slugs)) == 2


def test_row_and_batch_constraints(db: Session) -> None:
    from tests.test_constraints import reject

    admin = admin_user(db)
    batch = ImportBatch(admin_id=admin.id, filename="a.csv")
    db.add(batch)
    db.flush()

    def row(**kw) -> ImportRow:
        return ImportRow(**{"batch_id": batch.id, "line_no": 2, "status": "ok", **kw})

    reject(
        db,
        "ck_import_rows_blocked_has_no_data",
        row(status="blocked", error_code="blocklist", data={"phone": "x"}),
    )
    reject(db, "ck_import_rows_error_code", row(error_code="phone"))
    reject(db, "ck_import_rows_error_code", row(status="error"))
    reject(db, "ck_import_rows_status", row(status="maybe", error_code="x"))
    reject(db, "ck_import_rows_line_no", row(line_no=1))
    reject(db, "uq_import_rows_batch_id_line_no", row(), row())
    reject(
        db,
        "ck_import_batches_resolved_at",
        ImportBatch(admin_id=admin.id, filename="b", status="confirmed"),
    )
    reject(
        db,
        "ck_import_batches_status",
        ImportBatch(admin_id=admin.id, filename="b", status="x", resolved_at=utcnow()),
    )
