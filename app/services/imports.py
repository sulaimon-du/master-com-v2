"""CSV import of masters (spec Part 4; R-015, R-016, R-029 #8).

`preview` reads the file without evaluating anything (a cell starting with `=`, `+`, `-` or `@`
is plain text; nothing is ever exported back) and stores one row per CSV line with its status:
ok, error (with a code), blocked (phone or source URL is in `import_blocklist`) or duplicate.
`confirm` runs the blocklist and duplicate checks again for every row, because a removal or a
registration may have happened in between (Review Focus 5), and creates the profiles through the
masters service so they are published and search-indexed like any other.

Privacy: a blocked row never stores its data; confirm and discard clear the data of every row, so
an import batch keeps no copy of people's data once it is decided. The blocklist itself holds
only keyed HMACs (R-018). Callers commit.
"""

import csv
import hashlib
import hmac
import io
import re
import secrets
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import urlsplit, urlunsplit

from sqlalchemy import select, text, tuple_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.time import utcnow
from app.models import ImportBatch, ImportBlocklist, ImportRow, MasterProfile, User
from app.models.master import SLUG_RE
from app.services import masters, moderation, search
from app.services.telegram import normalize_phone
from app.services.translit import translit

MAX_BYTES = 2 * 1024 * 1024
MAX_ROWS = 2000
COLUMNS = ("name", "specialty", "city", "district", "phone", "source_url")
NAME_MIN, NAME_MAX = 2, 80
URL_MAX = 2048  # master_profiles.source_url
CELL_MAX = 200  # any other cell; longer is an error, and is cut when kept for the preview
FILENAME_MAX = 255
SLUG_TRIES = 5
TJ_PHONE = re.compile(r"\+992[0-9]{9}")
# Confirms (and, in Task 10, approving a removal) take this lock, so two of them never pass the
# duplicate or blocklist check for the same person at the same time.
_LOCK = text("SELECT pg_advisory_xact_lock(hashtext('import_masters'))")

FileCode = Literal["size", "encoding", "header", "rows", "format"]
BatchCode = Literal["not_found", "stale"]
# Row codes: error → name, specialty, city, district, phone, source_url, columns;
# blocked → blocklist; duplicate → phone, source_url, in_file.
RowStatus = Literal["ok", "error", "blocked", "duplicate"]


class ImportFileError(Exception):
    """The file as a whole is refused (named so to keep the builtin `ImportError` intact).

    `size` over 2 MB, `encoding` not UTF-8, `header` not the six columns, `rows` none or over
    2000, `format` not readable as CSV."""

    def __init__(self, code: FileCode) -> None:
        super().__init__(code)
        self.code = code


class ImportBatchError(Exception):
    """`not_found` → 404; `stale` (already confirmed or discarded) → friendly 409."""

    def __init__(self, code: BatchCode) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class ImportResult:
    created: int
    skipped: int


# --- values -----------------------------------------------------------------------------------


def normalize_tj_phone(raw: str) -> str | None:
    """A Tajik number in E.164 (`+992` and 9 digits), or None.

    Takes `+992 90 123 45 67`, `992901234567` and a bare 9-digit local number."""
    cleaned = raw.strip()
    if not cleaned.startswith("+"):
        digits = re.sub(r"[\s\-.()]", "", cleaned)
        if len(digits) == 9 and digits.isascii() and digits.isdigit():
            cleaned = "+992" + digits
    phone = normalize_phone(cleaned)
    return phone if phone is not None and TJ_PHONE.fullmatch(phone) else None


def normalize_source_url(raw: str) -> str | None:
    """The canonical https URL used for duplicates and the blocklist, or None.

    Lowercase host, no default port, no fragment, no trailing slash; credentials, other schemes,
    whitespace and control characters are refused. Idempotent."""
    value = raw.strip()
    if not value or len(value) > URL_MAX:
        return None
    if any(ch.isspace() or unicodedata.category(ch).startswith("C") for ch in value):
        return None
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        return None
    host = parts.hostname or ""
    if parts.scheme.lower() != "https" or parts.username is not None or parts.password is not None:
        return None
    if not host or ":" in host or host.startswith(".") or ".." in host:
        return None
    netloc = host if port in (None, 443) else f"{host}:{port}"
    url = urlunsplit(("https", netloc, parts.path.rstrip("/"), parts.query, ""))
    return url if len(url) <= URL_MAX else None


def _canonical(kind: str, value: str) -> str:
    if kind == "phone":
        found = normalize_phone(value)
    elif kind == "source_url":
        found = normalize_source_url(value)
    else:
        raise ValueError(f"unknown blocklist kind {kind!r}")
    if found is None:
        raise ValueError(f"not a valid {kind}")
    return found


def blocklist_hmac(kind: str, value: str) -> str:
    """HMAC-SHA256 (SECRET_KEY, `blocklist:<kind>:<canonical value>`) as stored in
    `import_blocklist.value_sha256`. The value is canonicalised first (E.164 phone, or
    `normalize_source_url`), so the same person always gives the same hash.

    Changing SECRET_KEY makes every stored hash unmatchable: rotate it only with a plan to
    re-hash (the values themselves are not kept)."""
    message = f"blocklist:{kind}:{_canonical(kind, value)}".encode()
    key = get_settings().secret_key.get_secret_value().encode()
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def _clean_name(raw: str) -> str | None:
    name = " ".join(raw.split())
    if not NAME_MIN <= len(name) <= NAME_MAX:
        return None
    if any(unicodedata.category(ch).startswith("C") for ch in name):
        return None
    return name if any(ch.isalpha() for ch in name) else None


def _clean_filename(raw: str) -> str:
    name = re.split(r"[\\/]", raw or "")[-1]
    name = "".join(ch for ch in name if not unicodedata.category(ch).startswith("C")).strip()
    return name[:FILENAME_MAX] or "import.csv"


# --- reference data ---------------------------------------------------------------------------


@dataclass
class _Catalog:
    specialties: list[Any]
    cities: list[Any]
    districts: list[Any]
    # A file repeats the same few specialty and place spellings: resolve each one once.
    found: dict[tuple[str, str], Any] = field(default_factory=dict)

    def resolve(self, kind: str, value: str, candidates: list[Any]) -> Any | None:
        key = (kind, value)
        if key not in self.found:
            self.found[key] = _match(value, candidates)
        return self.found[key]


def _catalog(db: Session) -> _Catalog:
    places = search._place_candidates(db)
    return _Catalog(
        specialties=search._specialty_candidates(db),
        cities=[c for c in places if c.kind == "city"],
        districts=[c for c in places if c.kind == "district"],
    )


def _match(value: str, candidates: list[Any]) -> Any | None:
    """The search resolver's rule: a slug, then an exact name or synonym, then the closest name
    at the specialty-hint threshold (strict enough to leave a wrong guess unresolved)."""
    if not candidates:
        return None
    value = value.strip()
    for c in candidates:
        if c.slug == value.lower():
            return c
    key = translit(value)
    if not key:
        return None
    for c in candidates:
        if any(translit(t) == key for t in c.texts):
            return c
    words = search.query_words(value)
    return search._best(words, candidates, search.HINT_THRESHOLD) if words else None


# --- reading the file -------------------------------------------------------------------------


def _read(raw: bytes) -> list[tuple[int, dict[str, str] | None]]:
    """(line number, cells by column) per data line; None for a line with a wrong cell count."""
    if len(raw) > MAX_BYTES:
        raise ImportFileError("size")
    try:
        content = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ImportFileError("encoding") from None
    content = content.replace("\x00", "")
    first = content.split("\n", 1)[0]
    # Excel with a Russian locale saves ";"-separated files.
    delimiter = ";" if first.count(";") > first.count(",") else ","
    reader = csv.reader(io.StringIO(content, newline=""), delimiter=delimiter, strict=True)
    rows: list[tuple[int, dict[str, str] | None]] = []
    try:
        header = next(reader, None)
        names = [h.strip().lower() for h in header or []]
        if sorted(names) != sorted(COLUMNS):
            raise ImportFileError("header")
        for record in reader:
            if not any(cell.strip() for cell in record):
                continue
            if len(rows) == MAX_ROWS:
                raise ImportFileError("rows")
            cells = dict(zip(names, record, strict=False)) if len(record) == len(names) else None
            rows.append((reader.line_num, cells))
    except csv.Error:
        raise ImportFileError("format") from None
    if not rows:
        raise ImportFileError("rows")
    return rows


# --- checks shared by preview and confirm -----------------------------------------------------


def _blocked(db: Session, phones: set[str], urls: set[str]) -> set[str]:
    """The HMACs among these values that are in the blocklist."""
    wanted = [("phone", blocklist_hmac("phone", p)) for p in phones]
    wanted += [("source_url", blocklist_hmac("source_url", u)) for u in urls]
    if not wanted:
        return set()
    return set(
        db.scalars(
            select(ImportBlocklist.value_sha256).where(
                tuple_(ImportBlocklist.kind, ImportBlocklist.value_sha256).in_(wanted)
            )
        )
    )


def _taken_phones(db: Session, phones: set[str]) -> set[str]:
    """Phones already on the site: a source phone, a verified user phone, a profile contact."""
    if not phones:
        return set()
    found: set[str] = set()
    for column in (
        MasterProfile.source_phone,
        MasterProfile.contact_phone,
        MasterProfile.contact_whatsapp,
    ):
        found.update(db.scalars(select(column).where(column.in_(phones))))
    found.update(
        db.scalars(
            select(User.phone).where(User.phone.in_(phones), User.phone_verified_at.is_not(None))
        )
    )
    return found


def _taken_urls(db: Session, urls: set[str]) -> set[str]:
    if not urls:
        return set()
    stmt = select(MasterProfile.source_url).where(MasterProfile.source_url.in_(urls))
    return set(db.scalars(stmt))


@dataclass
class _Known:
    """What the database already holds for the values of one batch, plus what this pass has
    accepted so far (duplicates inside the same file)."""

    blocked: set[str]
    phones: set[str]
    urls: set[str]
    seen_phones: set[str]
    seen_urls: set[str]

    @classmethod
    def load(cls, db: Session, phones: set[str], urls: set[str]) -> "_Known":
        return cls(
            blocked=_blocked(db, phones, urls),
            phones=_taken_phones(db, phones),
            urls=_taken_urls(db, urls),
            seen_phones=set(),
            seen_urls=set(),
        )

    def is_blocked(self, phone: str | None, url: str | None) -> bool:
        return (phone is not None and blocklist_hmac("phone", phone) in self.blocked) or (
            url is not None and blocklist_hmac("source_url", url) in self.blocked
        )

    def duplicate(self, phone: str, url: str) -> str | None:
        if phone in self.phones:
            return "phone"
        if url in self.urls:
            return "source_url"
        if phone in self.seen_phones or url in self.seen_urls:
            return "in_file"
        return None

    def accept(self, phone: str, url: str) -> None:
        self.seen_phones.add(phone)
        self.seen_urls.add(url)


# --- preview ----------------------------------------------------------------------------------


def _shown(cells: dict[str, str]) -> dict[str, str]:
    """An invalid row as the admin typed it (cut), kept only until the batch is decided."""
    return {c: cells.get(c, "")[: URL_MAX if c == "source_url" else CELL_MAX] for c in COLUMNS}


def _validate(
    cells: dict[str, str], phone: str | None, url: str | None, catalog: _Catalog
) -> tuple[str | None, dict[str, Any]]:
    """(error code or None, cleaned data)."""
    for column in ("name", "specialty", "city", "district"):
        if len(cells[column]) > CELL_MAX:
            return column, {}
    name = _clean_name(cells["name"])
    if name is None:
        return "name", {}
    raw_spec, raw_city, raw_district = (cells[c].strip() for c in ("specialty", "city", "district"))
    specialty = catalog.resolve("specialty", raw_spec, catalog.specialties) if raw_spec else None
    if specialty is None:
        return "specialty", {}
    city = catalog.resolve("city", raw_city, catalog.cities) if raw_city else None
    if city is None:
        return "city", {}
    district = None
    if raw_district:
        in_city = [d for d in catalog.districts if d.city_slug == city.slug]
        district = catalog.resolve(f"district:{city.slug}", raw_district, in_city)
        if district is None:
            return "district", {}
    if phone is None:
        return "phone", {}
    if url is None:
        return "source_url", {}
    return None, {
        "name": name,
        "specialty_id": specialty.id,
        "specialty": specialty.name_ru,
        "city_id": city.id,
        "city": city.name_ru,
        "district_id": district.id if district else None,
        "district": district.name_ru if district else None,
        "phone": phone,
        "source_url": url,
    }


def preview(db: Session, admin: User, filename: str, raw_bytes: bytes) -> ImportBatch:
    """Check the file and store the batch with one row per line; nothing is published yet.

    Raises `ImportFileError` for a file that cannot be taken at all (nothing is stored then)."""
    lines = _read(raw_bytes)
    catalog = _catalog(db)
    parsed = []
    for line_no, cells in lines:
        phone = any_phone = url = None
        if cells is not None:
            raw_phone = cells["phone"][:CELL_MAX]
            phone = normalize_tj_phone(raw_phone)
            # A number that is not Tajik is an error, but is still checked against the blocklist.
            any_phone = phone or normalize_phone(raw_phone)
            url = normalize_source_url(cells["source_url"])
        parsed.append((line_no, cells, phone, any_phone, url))
    known = _Known.load(db, {p for *_, p, _ in parsed if p}, {u for *_, u in parsed if u})

    batch = ImportBatch(admin_id=admin.id, filename=_clean_filename(filename))
    db.add(batch)
    db.flush()
    for line_no, cells, phone, any_phone, url in parsed:
        row = ImportRow(batch_id=batch.id, line_no=line_no)
        if cells is None:
            row.status, row.error_code, row.data = "error", "columns", None
        elif known.is_blocked(any_phone, url):
            # Checked before anything else, so a removed person's data is never stored again.
            row.status, row.error_code, row.data = "blocked", "blocklist", None
        else:
            code, data = _validate(cells, phone, url, catalog)
            if code is not None:
                row.status, row.error_code, row.data = "error", code, _shown(cells)
            else:
                duplicate = known.duplicate(data["phone"], data["source_url"])
                row.status, row.error_code = ("duplicate", duplicate) if duplicate else ("ok", None)
                row.data = data
                if duplicate is None:
                    known.accept(data["phone"], data["source_url"])
        db.add(row)
    db.flush()
    moderation.log(db, admin, "preview_import", "import_batch", batch.id, public=False)
    return batch


# --- confirm and discard ----------------------------------------------------------------------


def lock(db: Session) -> None:
    """Serialise every write that decides whether a person is on the site from an import."""
    db.execute(_LOCK)


def _open_batch(db: Session, batch_id: int) -> ImportBatch:
    batch = db.get(ImportBatch, batch_id, with_for_update=True, populate_existing=True)
    if batch is None:
        raise ImportBatchError("not_found")
    if batch.status != "preview":
        raise ImportBatchError("stale")
    return batch


def _rows(db: Session, batch: ImportBatch) -> list[ImportRow]:
    return list(
        db.scalars(
            select(ImportRow)
            .where(ImportRow.batch_id == batch.id)
            .order_by(ImportRow.line_no)
            .execution_options(populate_existing=True)
        )
    )


def _new_slug(db: Session, name: str, attempt: int) -> str:
    """The name's slug if free, else with a random suffix: one query, however many masters share
    the name (`masters.suggest_slug` counts up and would cost a query per namesake)."""
    base = masters.slugify(name)
    if attempt == 0 and masters.check_slug(db, base) == "free":
        return base
    suffix = f"-{secrets.token_hex(3)}"
    slug = base[: 40 - len(suffix)].rstrip("-") + suffix
    return slug if re.fullmatch(SLUG_RE, slug) else f"master{suffix}"


def _create_profile(db: Session, data: dict[str, Any]) -> MasterProfile:
    """An unclaimed, published profile made through the masters service (search index too)."""
    for attempt in range(SLUG_TRIES):
        master = MasterProfile(
            user_id=None,
            origin="import",
            slug=_new_slug(db, data["name"], attempt),
            display_name=data["name"],
            source_url=data["source_url"],
            source_phone=data["phone"],
            imported_at=utcnow(),
        )
        try:
            with db.begin_nested():
                db.add(master)
        except IntegrityError:
            continue  # a profile took the slug meanwhile
        break
    else:
        raise RuntimeError("no free slug for an imported profile")
    masters.set_specialties(db, master, [data["specialty_id"]], [data["specialty_id"]])
    if data["district_id"] is None:
        masters.set_areas(db, master, [data["city_id"]], [])
    else:
        masters.set_areas(db, master, [], [data["district_id"]])
    return master


def confirm(db: Session, admin: User, batch_id: int) -> ImportResult:
    """Create the profiles of the batch's ok rows that still pass every check.

    A row blocked or duplicated since the preview is skipped and marked so; a specialty or
    place made inactive since then makes it an error. Logged once in `admin_actions`."""
    lock(db)
    batch = _open_batch(db, batch_id)
    rows = _rows(db, batch)
    payloads = {row.id: row.data for row in rows if row.status == "ok"}
    for row in rows:
        row.data = None
    db.flush()

    known = _Known.load(
        db,
        {d["phone"] for d in payloads.values() if d},
        {d["source_url"] for d in payloads.values() if d},
    )
    created = 0
    for row in rows:
        data = payloads.get(row.id)
        if data is None:
            continue
        if known.is_blocked(data["phone"], data["source_url"]):
            row.status, row.error_code = "blocked", "blocklist"
            continue
        duplicate = known.duplicate(data["phone"], data["source_url"])
        if duplicate is not None:
            row.status, row.error_code = "duplicate", duplicate
            continue
        try:
            with db.begin_nested():
                master = _create_profile(db, data)
        except masters.MasterError as exc:
            row.status, row.error_code = "error", "specialty" if exc.code == "unknown" else "city"
            continue
        known.accept(data["phone"], data["source_url"])
        row.master_id = master.id
        created += 1

    batch.status, batch.resolved_at = "confirmed", utcnow()
    db.flush()
    skipped = len(rows) - created
    note = f"created {created}, skipped {skipped}"
    moderation.log(db, admin, "confirm_import", "import_batch", batch.id, note)
    return ImportResult(created=created, skipped=skipped)


def discard(db: Session, admin: User, batch_id: int) -> ImportBatch:
    """Drop the batch without importing anything; its rows' data is cleared."""
    batch = _open_batch(db, batch_id)
    for row in _rows(db, batch):
        row.data = None
    batch.status, batch.resolved_at = "discarded", utcnow()
    db.flush()
    moderation.log(db, admin, "discard_import", "import_batch", batch.id, public=False)
    return batch
