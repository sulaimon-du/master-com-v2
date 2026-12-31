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
from datetime import datetime, timedelta
from typing import Any, Literal
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit, urlunsplit

from sqlalchemy import delete, func, select, text, tuple_, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.time import utcnow
from app.models import (
    DataRemovalRequest,
    ImportBatch,
    ImportBlocklist,
    ImportRow,
    MasterProfile,
    ProfileClaim,
    User,
)
from app.models.master import SLUG_RE
from app.schemas.admin import BatchRow, BatchView, ImportRowView, RemovalPage, RemovalRow
from app.services import jobs, masters, moderation, rate_limit, reviews, search
from app.services.telegram import normalize_phone
from app.services.translit import translit

MAX_BYTES = 2 * 1024 * 1024
MAX_ROWS = 500  # v1 cap (R-029): a file the admin can still read through
COLUMNS = ("name", "specialty", "city", "district", "phone", "source_url")
NAME_MIN, NAME_MAX = 2, 80
URL_MAX = 2048  # master_profiles.source_url
CELL_MAX = 200  # any other cell; longer is an error, and is cut when kept for the preview
FILENAME_MAX = 255
SLUG_TRIES = 5
TJ_PHONE = re.compile(r"\+992[0-9]{9}")
# Preview batches nobody decided are deleted after this (with their rows' data).
PREVIEW_KEPT = timedelta(days=7)
# "Позвонить" counts one tap per user per profile in this window (R-016).
CALL_WINDOW = timedelta(days=1)
# "Удалить мои данные": open to guests, so limited per IP address; only valid requests count.
REMOVAL_DAILY_LIMIT = 5
# Audit week 12 A10: source phones revealed by "Позвонить" per account per day (R-015: the
# scraped numbers are personal data, so one account must not harvest the whole catalogue).
REVEAL_DAILY_LIMIT = 30
REMOVAL_WINDOW = timedelta(days=1)
REMOVAL_CONTACT_MAX = 254  # data_removal_requests.contact
REMOVAL_MESSAGE_MAX = 1000
REMOVAL_MERGED_MAX = 4000  # a merged request never grows past this
PAGE_SIZE = 20
RECENT_BATCHES = 20
# Confirms and approving a removal take this lock, so two of them never pass the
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
    500, `format` not readable as CSV."""

    def __init__(self, code: FileCode) -> None:
        super().__init__(code)
        self.code = code


class BlocklistSecretMissing(Exception):
    """BLOCKLIST_SECRET is not set: import and approving a removal refuse (fail closed), since
    the blocklist could neither be checked nor written."""


RemovalCode = Literal["not_found", "contact", "message", "rate_limited"]


class RemovalError(Exception):
    """A "Remove my data" request refused: `not_found` → 404; `contact`, `message` → 422;
    `rate_limited` → 429. Answered in words on the form."""

    def __init__(self, code: RemovalCode) -> None:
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

    Takes `+992 90 123 45 67`, `992901234567`, `00992 90 123 45 67`, `+992 (0) 90 123 45 67`,
    a bare 9-digit local number and the old trunk form `8 90 123 45 67`."""
    cleaned = raw.strip()
    if re.search(r"[^\d\s\-.()+]", cleaned):
        return None
    compact = re.sub(r"[\s\-.()]", "", cleaned)
    if compact.startswith("00992"):
        compact = "+" + compact[2:]
    elif not compact.startswith("+"):
        if len(compact) == 9:
            compact = "+992" + compact
        elif len(compact) == 10 and compact.startswith("8"):
            compact = "+992" + compact[1:]
    if len(compact) == 14 and compact.startswith("+9920"):  # "+992 (0) ..."
        compact = "+992" + compact[5:]
    phone = normalize_phone(compact)
    return phone if phone is not None and TJ_PHONE.fullmatch(phone) else None


# Query parameters that only track the visitor or pick a language; they never name a different
# page (`utm_*` too). Instagram's share links carry `igsh` (formerly `igshid`), Facebook's
# `mibextid` and `rdid` (audit week 12 A11).
TRACKING_PARAMS = frozenset(
    {"fbclid", "gclid", "igshid", "igsh", "si", "ref", "hl", "mibextid", "rdid"}
)
# Hosts whose profile paths ignore case (instagram.com/Alisher is instagram.com/alisher).
CASELESS_HOSTS = frozenset({"instagram.com", "facebook.com", "t.me"})
# Other names of the same sites (after `www.` is dropped), so a mobile or short link of a removed
# person is the same blocklist entry.
HOST_ALIASES = {
    "m.instagram.com": "instagram.com",
    "instagr.am": "instagram.com",
    "m.facebook.com": "facebook.com",
    "mobile.facebook.com": "facebook.com",
    "web.facebook.com": "facebook.com",
    "fb.com": "facebook.com",
    "telegram.me": "t.me",
}
HOST_RE = re.compile(r"[a-z0-9_-]+(?:\.[a-z0-9_-]+)*")
# Characters kept as they are when the decoded path and query are encoded again.
PATH_SAFE = "/-._~!$&'()*+,;=:@"
QUERY_SAFE = "-._~!$'()*,:@/"


def _canonical_host(raw_host: str) -> str | None:
    host = raw_host.rstrip(".")
    try:
        host = host.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return None
    host = host.removeprefix("www.")
    host = HOST_ALIASES.get(host, host)
    return host if HOST_RE.fullmatch(host) else None


def _canonical_path(raw_path: str, host: str) -> str | None:
    """Percent-decoded, `//` collapsed, dot segments resolved, no trailing slash, encoded again
    with upper-case hex; lower-cased on the case-insensitive hosts."""
    try:
        decoded = unquote(raw_path, errors="strict")
    except UnicodeDecodeError:
        return None
    segments: list[str] = []
    for segment in decoded.split("/"):
        if segment in ("", "."):
            continue
        if segment == "..":
            if segments:
                segments.pop()
            continue
        segments.append(segment)
    path = "/" + "/".join(segments) if segments else ""
    if host in CASELESS_HOSTS:
        path = path.lower()
    return quote(path, safe=PATH_SAFE)


def _canonical_query(raw_query: str) -> str | None:
    try:
        pairs = parse_qsl(raw_query, keep_blank_values=True, errors="strict")
    except (UnicodeDecodeError, ValueError):
        return None
    kept = sorted(
        (k, v)
        for k, v in pairs
        if k.lower() not in TRACKING_PARAMS and not k.lower().startswith("utm_")
    )
    return urlencode(kept, quote_via=quote, safe=QUERY_SAFE)


def normalize_source_url(raw: str) -> str | None:
    """The canonical https URL used for duplicates and the blocklist, or None.

    Host: IDNA-encoded, lower case, no trailing dot, no `www.`, aliases folded (`HOST_ALIASES`:
    `m.facebook.com`, `fb.com` → `facebook.com`, `m.instagram.com` → `instagram.com`,
    `telegram.me` → `t.me`, ...), no default port. Path: percent-decoded, `//` collapsed, dot
    segments resolved, re-encoded with upper-case hex, no trailing slash, lower case on
    instagram.com, facebook.com and t.me. Query: tracking parameters (`utm_*` and
    `TRACKING_PARAMS`) dropped, the rest sorted. No
    fragment. Credentials, other schemes, whitespace and control characters are refused.
    Idempotent, so the same page always gives the same duplicate and blocklist key."""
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
    if parts.scheme.lower() != "https" or parts.username is not None or parts.password is not None:
        return None
    host = _canonical_host(parts.hostname or "")
    if host is None:
        return None
    path = _canonical_path(parts.path, host)
    query = _canonical_query(parts.query)
    if path is None or query is None:
        return None
    netloc = host if port in (None, 443) else f"{host}:{port}"
    url = urlunsplit(("https", netloc, path, query, ""))
    return url if len(url) <= URL_MAX else None


def _blocklist_url(raw: str) -> str | None:
    """The canonical URL to check against the blocklist: an `http://` page is checked as its
    `https://` twin, so a removed person is caught even when the row itself is an error."""
    url = normalize_source_url(raw)
    if url is None and raw.strip()[:7].lower() == "http://":
        url = normalize_source_url("https://" + raw.strip()[7:])
    return url


def _canonical(kind: str, value: str) -> str:
    if kind == "phone":
        found = normalize_tj_phone(value) or normalize_phone(value)
    elif kind == "source_url":
        found = normalize_source_url(value)
    else:
        raise ValueError(f"unknown blocklist kind {kind!r}")
    if found is None:
        raise ValueError(f"not a valid {kind}")
    return found


def require_secret() -> bytes:
    """The blocklist key, or `BlocklistSecretMissing`."""
    secret = get_settings().blocklist_secret
    if secret is None:
        raise BlocklistSecretMissing
    return secret.get_secret_value().encode()


def blocklist_hmac(kind: str, value: str, *, raw: bool = False) -> str:
    """HMAC-SHA256 (BLOCKLIST_SECRET, `blocklist:<kind>:<canonical value>`) as stored in
    `import_blocklist.value_sha256`. The value is canonicalised first (E.164 phone, or
    `normalize_source_url`), so the same person always gives the same hash.

    Never rotate BLOCKLIST_SECRET: every stored hash would stop matching (the values themselves
    are not kept), and removed people could be imported again.

    `raw=True` hashes the stripped value as stored, for a value that no longer canonicalises
    (better a hash that matches the same text again than no entry at all)."""
    key = require_secret()
    canonical = value.strip() if raw else _canonical(kind, value)
    message = f"blocklist:{kind}:{canonical}".encode()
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

    Raises `ImportFileError` for a file that cannot be taken at all (nothing is stored then),
    `BlocklistSecretMissing` without BLOCKLIST_SECRET."""
    require_secret()
    lines = _read(raw_bytes)
    catalog = _catalog(db)
    parsed = []
    for line_no, cells in lines:
        phone = any_phone = url = any_url = None
        if cells is not None:
            raw_phone = cells["phone"]
            if len(raw_phone) <= CELL_MAX:  # longer is the error `phone`, never cut
                phone = normalize_tj_phone(raw_phone)
                # A number that is not Tajik is an error, but is still checked against the
                # blocklist; so is an http:// page, as its https:// twin.
                any_phone = phone or normalize_phone(raw_phone)
            url = normalize_source_url(cells["source_url"])
            any_url = url or _blocklist_url(cells["source_url"])
        parsed.append((line_no, cells, phone, any_phone, url, any_url))
    known = _Known.load(db, {p[3] for p in parsed if p[3]}, {p[5] for p in parsed if p[5]})

    batch = ImportBatch(admin_id=admin.id, filename=_clean_filename(filename))
    db.add(batch)
    db.flush()
    for line_no, cells, phone, any_phone, url, any_url in parsed:
        row = ImportRow(batch_id=batch.id, line_no=line_no)
        if cells is None:
            row.status, row.error_code, row.data = "error", "columns", None
        elif known.is_blocked(any_phone, any_url):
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
            # Nobody has said they take orders: never in the "available now" filter (R-029).
            is_available=False,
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
    require_secret()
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
            if exc.code == "unknown":
                row.status, row.error_code = "error", "specialty"
            else:
                place = "district" if data["district_id"] is not None else "city"
                row.status, row.error_code = "error", place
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


# --- the public side: "Позвонить" and "Удалить мои данные" (Task 10; R-016, R-029 #7) --------


def record_call(db: Session, user: User, master: MasterProfile) -> bool:
    """Count one "Позвонить" tap: at most one per user per profile per day. True if counted."""
    if not rate_limit.allow(
        db, "import_call", f"{user.id}:{master.id}", limit=1, window=CALL_WINDOW
    ):
        return False
    db.execute(
        update(MasterProfile)
        .where(MasterProfile.id == master.id)
        .values(call_count=MasterProfile.call_count + 1)
    )
    return True


def reveal_phone(db: Session, user: User, master: MasterProfile) -> str | None:
    """The source phone after a "Позвонить" tap, counted (`record_call`); None once the user
    has had REVEAL_DAILY_LIMIT reveals in the last day. Every reveal counts, a repeat on the
    same profile too (the page keeps the number after the first one). Callers commit."""
    if not rate_limit.allow(
        db, "import_reveal", str(user.id), limit=REVEAL_DAILY_LIMIT, window=CALL_WINDOW
    ):
        return None
    record_call(db, user, master)
    return master.source_phone


def removable_profile(db: Session, slug: str) -> MasterProfile | None:
    """An unclaimed imported profile, hidden or not: a removal request may follow a hide (a
    `wrong_number` complaint, an earlier request) and is still the person's right."""
    master = db.scalar(select(MasterProfile).where(MasterProfile.slug == slug))
    return master if master is not None and masters.is_unclaimed_import(master) else None


def _clean_contact(raw: str | None) -> str | None:
    value = (raw or "").replace("\x00", "").strip()
    if len(value) > REMOVAL_CONTACT_MAX or any(
        unicodedata.category(ch).startswith("C") for ch in value
    ):
        raise RemovalError("contact")
    return value or None


def _clean_message(raw: str | None) -> str | None:
    """The review-text rule (`reviews.CONTROL_RE` and friends): CRLF becomes LF, NUL is dropped,
    other control characters are refused; zero-width and bidi control characters are removed."""
    value = (raw or "").replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n")
    if reviews.CONTROL_RE.search(value):
        raise RemovalError("message")
    value = reviews.BIDI_RE.sub("", reviews.ZERO_WIDTH_RE.sub("", value)).strip()
    if len(value) > REMOVAL_MESSAGE_MAX:
        raise RemovalError("message")
    return value or None


def request_removal(
    db: Session, slug: str, *, ip: str, contact: str | None, message: str | None
) -> DataRemovalRequest:
    """File a "Remove my data" request (guests too: the person may have no account).

    The profile is hidden at once as the system action `auto_hide_removal_request` (within the
    site-wide daily cap, `moderation.auto_hide_profile`; past it the request waits); a second
    pending request for the same profile merges into the first (one alert). Takes the import
    lock first, like approve and reject, so a request racing an admin's decision waits for it
    instead of deadlocking (then profile, then request row, always in that order). Limited per
    IP address; only valid requests count. Callers commit."""
    contact, message = _clean_contact(contact), _clean_message(message)
    found = removable_profile(db, slug)
    if found is None:
        raise RemovalError("not_found")
    lock(db)
    master = db.get(MasterProfile, found.id, with_for_update=True, populate_existing=True)
    if master is None or not masters.is_unclaimed_import(master):
        raise RemovalError("not_found")
    if not rate_limit.allow(
        db, "removal_request", ip, limit=REMOVAL_DAILY_LIMIT, window=REMOVAL_WINDOW
    ):
        raise RemovalError("rate_limited")
    row = db.scalar(
        select(DataRemovalRequest)
        .where(DataRemovalRequest.master_id == master.id, DataRemovalRequest.status == "pending")
        .order_by(DataRemovalRequest.id)
        .limit(1)
        .with_for_update()
    )
    if row is not None:
        row.contact = row.contact or contact
        if message:
            merged = f"{row.message}\n---\n{message}" if row.message else message
            row.message = merged[:REMOVAL_MERGED_MAX]
        db.flush()
        return row
    row = DataRemovalRequest(master_id=master.id, contact=contact, message=message)
    db.add(row)
    db.flush()
    # Already hidden (an admin, a wrong-number complaint): left as it is. Past the site-wide
    # daily cap the request waits for an admin without hiding (audit week 12 A6).
    moderation.auto_hide_profile(
        db, master.id, f"removal request #{row.id}", action="auto_hide_removal_request"
    )
    jobs.enqueue(
        db, "admin_alert", {"removal_id": row.id}, dedupe_key=f"admin_alert:removal:{row.id}"
    )
    return row


def removal_profile_hidden(db: Session, row: DataRemovalRequest) -> bool:
    """Whether the profile of this removal request is hidden now (it is not when the daily cap
    of automatic hides was reached, so the page says it waits for an admin instead)."""
    master = db.get(MasterProfile, row.master_id)
    return master is not None and master.hidden_at is not None


# --- the admin side: approve or reject a removal ----------------------------------------------


def _pending_removal(db: Session, removal_id: int) -> DataRemovalRequest:
    row = db.get(DataRemovalRequest, removal_id, with_for_update=True, populate_existing=True)
    if row is None:
        raise moderation.ModerationError("not_found")
    if row.status != "pending":
        raise moderation.ModerationError("stale")
    return row


def block(db: Session, kind: str, value: str | None, *, raw_fallback: bool = False) -> None:
    """Add the HMAC of `value` to the import blocklist (idempotent); `None` adds nothing.
    Raises `BlocklistSecretMissing` without BLOCKLIST_SECRET, and `ValueError` for a value
    that does not canonicalise — unless `raw_fallback`, which then blocks the raw value."""
    if value is None or not value.strip():
        return
    try:
        digest = blocklist_hmac(kind, value)
    except ValueError:
        if not raw_fallback:
            raise
        digest = blocklist_hmac(kind, value, raw=True)
    stmt = (
        insert(ImportBlocklist)
        .values(kind=kind, value_sha256=digest)
        .on_conflict_do_nothing(index_elements=["kind", "value_sha256"])
    )
    db.execute(stmt)


def _close_pending_claims(db: Session, admin: User, master_id: int, note: str) -> None:
    """Pending «Это я» claims on a profile about to be removed lose, with a notice: the claim
    rows go with the profile, so each `claim_result` job carries its result (as in
    `claims._reject_others`)."""
    pending = db.scalars(
        select(ProfileClaim)
        .where(ProfileClaim.master_id == master_id, ProfileClaim.status == "pending")
        .order_by(ProfileClaim.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).all()
    now = utcnow()
    for claim in pending:
        claim.status, claim.resolved_at = "rejected", now
        claim.resolved_by_id, claim.resolution_note = admin.id, note
        db.flush()
        moderation.log(db, admin, "reject_claim", "profile_claim", claim.id, note)
        jobs.enqueue(
            db,
            "claim_result",
            {"claim_id": claim.id, "user_id": claim.user_id, "result": "rejected"},
            dedupe_key=f"claim_result:{claim.id}",
        )


def approve_removal(
    db: Session, admin: User, removal_id: int, note: str | None = None
) -> DataRemovalRequest:
    """Delete the profile (with its complaints, claims and work data, R-018), add the HMACs of
    its source phone and source URL to the blocklist so it is never imported again, and log
    `approve_removal` plus `delete_profile` (with the profile id). The request keeps no contact
    or message once decided. Takes the import lock first (shared with confirm and the other
    removal writes), so a confirm cannot pass the blocklist check for this person meanwhile and
    a guest's request waits instead of deadlocking. Fails closed without BLOCKLIST_SECRET."""
    require_secret()
    note = moderation.clean_note(note)
    lock(db)
    row = _pending_removal(db, removal_id)
    master = (
        db.get(MasterProfile, row.master_id, with_for_update=True, populate_existing=True)
        if row.master_id is not None
        else None
    )
    if master is not None:
        if not masters.is_unclaimed_import(master):
            raise moderation.ModerationError("claimed")  # claimed meanwhile: the owner's now
        block(db, "phone", master.source_phone)
        block(db, "source_url", master.source_url)
    now = utcnow()
    others = select(DataRemovalRequest).where(
        DataRemovalRequest.master_id == row.master_id, DataRemovalRequest.status == "pending"
    )
    for other in list(db.scalars(others)) if row.master_id is not None else [row]:
        other.status, other.resolved_at = "done", now
        other.resolved_by_id, other.resolution_note = admin.id, note
        other.contact = other.message = None  # the person's data goes with the profile
    db.flush()
    moderation.log(db, admin, "approve_removal", "removal_request", row.id, note)
    if master is not None:
        master_id = master.id
        _close_pending_claims(db, admin, master_id, f"removal #{row.id}")
        db.execute(delete(MasterProfile).where(MasterProfile.id == master_id))
        db.expire(row)
        note_id = f"removal #{row.id}"
        moderation.log(db, admin, "delete_profile", "master_profile", master_id, note_id)
    return row


def reject_removal(
    db: Session, admin: User, removal_id: int, note: str | None = None
) -> DataRemovalRequest:
    """Keep the profile; lift an automatic hide (never an admin's) unless a `wrong_number`
    complaint about it is still open (`moderation.undo_auto_hide`)."""
    note = moderation.clean_note(note)
    lock(db)  # the same order as request_removal and approve_removal
    row = _pending_removal(db, removal_id)
    row.status, row.resolved_at = "rejected", utcnow()
    row.resolved_by_id, row.resolution_note = admin.id, note
    db.flush()
    moderation.log(db, admin, "reject_removal", "removal_request", row.id, note)
    if row.master_id is not None:
        moderation.undo_auto_hide(db, admin, row.master_id, note)
    return row


# --- read side for the admin screens ----------------------------------------------------------


def recent_batches(db: Session) -> list[BatchRow]:
    counts = (
        select(ImportRow.batch_id, func.count().label("n")).group_by(ImportRow.batch_id).subquery()
    )
    rows = db.execute(
        select(ImportBatch, counts.c.n)
        .outerjoin(counts, counts.c.batch_id == ImportBatch.id)
        .order_by(ImportBatch.created_at.desc(), ImportBatch.id.desc())
        .limit(RECENT_BATCHES)
    ).all()
    return [
        BatchRow(
            id=b.id, created_at=b.created_at, filename=b.filename, status=b.status, rows=n or 0
        )
        for b, n in rows
    ]


def _cell(value: Any) -> str | None:
    return None if value is None else str(value)


def batch_view(db: Session, batch_id: int) -> BatchView | None:
    batch = db.get(ImportBatch, batch_id, populate_existing=True)
    if batch is None:
        return None
    rows = _rows(db, batch)
    counts: dict[str, int] = {}
    for row in rows:
        counts[row.status] = counts.get(row.status, 0) + 1
    return BatchView(
        id=batch.id,
        created_at=batch.created_at,
        filename=batch.filename,
        status=batch.status,
        rows=[
            ImportRowView(
                line_no=r.line_no,
                status=r.status,
                error_code=r.error_code,
                data={c: _cell(r.data.get(c)) for c in COLUMNS} if r.data else None,
                master_id=r.master_id,
            )
            for r in rows
        ],
        counts=counts,
        created=sum(1 for r in rows if r.master_id is not None),
    )


def pending_removals(db: Session, page: int = 1) -> RemovalPage:
    """Pending "Remove my data" requests, oldest first, `PAGE_SIZE` a page."""
    page = max(page, 1)
    pending = DataRemovalRequest.status == "pending"
    total = db.scalar(select(func.count()).select_from(DataRemovalRequest).where(pending)) or 0
    rows = db.execute(
        select(DataRemovalRequest, MasterProfile)
        .outerjoin(MasterProfile, MasterProfile.id == DataRemovalRequest.master_id)
        .where(pending)
        .order_by(DataRemovalRequest.created_at, DataRemovalRequest.id)
        .offset((page - 1) * PAGE_SIZE)
        .limit(PAGE_SIZE + 1)
    ).all()
    return RemovalPage(
        items=[
            RemovalRow(
                id=r.id,
                created_at=r.created_at,
                master_id=m.id if m else None,
                master_name=m.display_name if m else None,
                master_slug=m.slug if m else None,
                contact=r.contact,
                message=r.message,
            )
            for r, m in rows[:PAGE_SIZE]
        ],
        page=page,
        has_next=len(rows) > PAGE_SIZE,
        total=total,
    )


def purge_previews(db: Session, now: datetime) -> int:
    """Delete preview batches nobody decided within a week, rows and their data with them."""
    result = db.execute(
        delete(ImportBatch).where(
            ImportBatch.status == "preview", ImportBatch.created_at <= now - PREVIEW_KEPT
        )
    )
    return result.rowcount  # type: ignore[attr-defined, no-any-return]
