"""Search input and output models (spec D2, D3). Cards carry no contacts and no ORM rows."""

from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel

from app.schemas.master import ServiceView

Sort = Literal["relevance", "rating", "newest"]
# A piece of a display string and whether it matched the query; templates wrap matches in
# <mark> with autoescape, so a segment is always plain text.
Segment = tuple[str, bool]


@dataclass(frozen=True)
class SearchQuery:
    """What the URL asked for, already cleaned; slugs are resolved by the search itself."""

    q: str | None
    specialty: str | None
    category: str | None
    city: str | None
    district: str | None
    available: bool
    sort: Sort | None
    page: int
    photos: bool = False  # only masters who show photos of works


class CardPhoto(BaseModel):
    url: str  # the thumbnail
    title: str  # of the project it belongs to


class MasterCard(BaseModel):
    slug: str
    display_name: list[Segment]
    headline: list[Segment]
    avatar_url: str | None
    specialties: list[list[Segment]]  # primary first, at most 3
    area: str
    rating: float | None
    photos: list[CardPhoto]  # at most 3
    experience_years: int | None = None
    is_available: bool
    completed: int = 0  # requests finished through the site; shown from the first one
    service: ServiceView | None = None  # the one the text names, else the first of the list
    unclaimed: bool = False  # imported, not yet claimed: shows "not confirmed" (R-015)


class Suggestion(BaseModel):
    """The "did you mean" offer: one specialty or place whose filter the link sets."""

    kind: Literal["specialty", "city", "district"]
    slug: str
    name: str
    city_slug: str | None = None  # for a district, the city it belongs to


class SpecialtyHint(BaseModel):
    """The query names a specialty: offer to filter by it (D11.3). The chip only
    drops the others who say the word in their name or headline (R-034)."""

    slug: str
    name: str


class SearchResult(BaseModel):
    items: list[MasterCard]
    total: int
    page: int
    pages: int
    suggestion: Suggestion | None = None
    specialty_hint: SpecialtyHint | None = None
    timed_out: bool = False
    # Ways out of an empty result (R-034); unset when something was found.
    trade: SpecialtyHint | None = None  # the specialty the filter or the text names
    # True when a trade or direction, and maybe a place, is all the search names.
    only_trade: bool = False
    nearby: list[SpecialtyHint] = []  # others of its direction that have masters here
    country_total: int = 0  # masters without the city filter
    # Codes of URL values that were ignored because no active row has that slug.
    notices: list[str] = []


class Choice(BaseModel):
    """A catalog or place entry for a select box or a pill: its URL slug and display name."""

    slug: str
    name: str


class CategoryChoice(Choice):
    specialties: list[Choice]


class SearchOptions(BaseModel):
    categories: list[CategoryChoice]
    cities: list[Choice]
    districts: list[Choice]  # of the selected city only; district slugs are unique per city


class HomeMasters(BaseModel):
    """The home page's masters block (R-028): city chips, the filters that took effect, cards."""

    cities: list[Choice]  # the top cities by visible masters, most first
    city: str | None  # one of `cities`, or None for "all"
    available: bool
    rated: bool  # best rated first; False: newest first, too few ratings yet (R-034)
    items: list[MasterCard]
