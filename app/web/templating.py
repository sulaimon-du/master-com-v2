import re
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from fastapi.templating import Jinja2Templates

from app.core.time import LOCAL_TZ, utcnow
from app.models.common import PRICE_UNITS
from app.models.request import CLOSE_REASONS, REQUEST_STATUSES, TIMINGS

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
STATIC_DIR = TEMPLATES_DIR.parent / "static"
# The directions that have a photo and an icon. Part of the image, so read once.
_CATEGORY_PHOTOS = frozenset(p.stem for p in (STATIC_DIR / "categories").glob("*.webp"))
_CATEGORY_ICONS = frozenset(
    re.findall(r'<symbol id="(cat-[a-z0-9-]+)"', (STATIC_DIR / "icons" / "ui.svg").read_text())
)

# Jinja2Templates enables autoescaping for .html files. Never mark user content with |safe.
templates = Jinja2Templates(directory=TEMPLATES_DIR)

# Banner codes after a request redirect (`?done=`).
REQUEST_DONE_CODES = (
    "created",
    "sent",
    "shown",
    "saved",
    "photos",
    "closed",
    "reopened",
    "chosen",
    "completed",
    "responded",
    "withdrawn",
    "reviewed",
    "review_saved",
)
# A request's state for a master (MyResponseStatus), as on "My responses" and the master view.
MASTER_STATUSES = ("open", "other_chosen", "chosen", "closed", "cancelled", "unavailable")

# Translation keys picked by value (status, unit, ...), spelled out so the key-usage test can see
# them; templates read them as `request_keys.status[x]`.
templates.env.globals["request_keys"] = {
    "status": {s: f"requests.status.{s}" for s in REQUEST_STATUSES},
    "close_reason": {r: f"requests.close_reason.{r}" for r in CLOSE_REASONS},
    # The same for a moderator: the texts above speak to the client («Вы сняли»).
    "end_reason": {
        **{r: f"requests.close_reason.{r}" for r in CLOSE_REASONS},
        "client_closed": "requests.end_closed",
        "client_cancelled": "requests.end_cancelled",
    },
    "unit": {u: f"requests.unit.{u}" for u in PRICE_UNITS},
    "timing": {k: f"requests.timing.{k}" for k in TIMINGS},
    "done": {d: f"requests.done.{d}" for d in REQUEST_DONE_CODES},
    "master_status": {s: f"feed.status.{s}" for s in MASTER_STATUSES},
    # Icons (R-039), for the statuses of the client's side and of the master's.
    "status_icon": {
        "open": "requests",
        "master_chosen": "chosen",
        "chosen": "chosen",
        "completed": "done",
        "closed": "closed",
        "cancelled": "closed",
        "other_chosen": "closed",
        "unavailable": "unavailable",
    },
    "timing_icon": {"urgent": "urgent-bold", "date": "calendar", "flexible": "anytime"},
}


def category_photo(slug: str) -> str | None:
    """The photo of a direction of work (R-036); None until somebody adds the file."""
    return f"/static/categories/{slug}.webp" if slug in _CATEGORY_PHOTOS else None


def category_icon(slug: str) -> str | None:
    name = f"cat-{slug}"
    return name if name in _CATEGORY_ICONS else None


def local_month_year(value: datetime) -> tuple[int, int]:
    """(month, year) of a stored UTC timestamp in the local calendar: reviews show no day."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    local = value.astimezone(LOCAL_TZ)
    return local.month, local.year


def local_date(value: datetime) -> str:
    """A stored UTC timestamp as the client's calendar date (Asia/Dushanbe), dd.mm.yyyy."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(LOCAL_TZ).strftime("%d.%m.%Y")


def local_datetime(value: datetime) -> str:
    """A stored UTC timestamp as local date and time (Asia/Dushanbe), dd.mm.yyyy HH:MM."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(LOCAL_TZ).strftime("%d.%m.%Y %H:%M")


def message_time(value: datetime) -> str:
    """When a message was written: «14:02» today, «31.12, 14:02» before (Asia/Dushanbe)."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    local, today = value.astimezone(LOCAL_TZ), utcnow().astimezone(LOCAL_TZ)
    if local.date() == today.date():
        return local.strftime("%H:%M")
    return local.strftime("%d.%m, %H:%M" if local.year == today.year else "%d.%m.%Y, %H:%M")


def days_ago(value: datetime) -> int:
    """0 today, 1 yesterday, by the calendar of Dushanbe."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return (utcnow().astimezone(LOCAL_TZ).date() - value.astimezone(LOCAL_TZ).date()).days


def initials(name: str) -> str:
    """Up to two first letters of a name as it is written: «Рустам Давлатов» is «РД»."""
    words = [w for w in re.split(r"[^\w]+", name) if w]
    return "".join(w[0] for w in words[:2]).upper() or "?"


def money(value: Decimal) -> str:
    """ "1 800" or "1 800,50", with no-break spaces."""
    text = f"{value:,.2f}".removesuffix(".00")
    return text.replace(",", "\u00a0").replace(".", ",")


templates.env.filters["initials"] = initials
templates.env.filters["money"] = money
templates.env.filters["local_date"] = local_date
templates.env.filters["local_datetime"] = local_datetime
templates.env.filters["days_ago"] = days_ago
templates.env.filters["message_time"] = message_time
templates.env.filters["local_month_year"] = local_month_year
# The contact and privacy email (spec builder answer 5): the footer and the legal pages.
CONTACT_EMAIL = "dushanbegreen@gmail.com"
templates.env.globals["contact_email"] = CONTACT_EMAIL
# The other language's short name in the header, and the three themes with their icons.
templates.env.globals["lang_short"] = {"ru": "lang.ru_short", "tg": "lang.tg_short"}
templates.env.globals["lang_name"] = {"ru": "lang.ru", "tg": "lang.tg"}
templates.env.globals["themes"] = (
    ("auto", "device", "theme.auto"),
    ("light", "sun", "theme.light"),
    ("dark", "moon", "theme.dark"),
)
templates.env.globals["review_months"] = {m: f"reviews.month.{m}" for m in range(1, 13)}
