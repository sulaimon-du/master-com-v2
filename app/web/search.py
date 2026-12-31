"""The /search page (spec D2, D3, D11.3). Plain GET form; no contacts, no per-user data.

The page keeps every filter in the URL. Links (pills, sort, pages, suggestions) are built here
from the cleaned query, so values the service ignored never travel on.
"""

from typing import Annotated
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from app.core.db import DbSession
from app.core.i18n import translate
from app.models.user import User
from app.schemas.search import Choice, SearchOptions, SearchQuery, SearchResult, Sort
from app.services import search
from app.services.search_options import search_options
from app.web.deps import current_lang, current_user
from app.web.render import render
from app.web.templating import category_icon

router = APIRouter(include_in_schema=False)

CurrentUser = Annotated[User | None, Depends(current_user)]

# Parameter order in generated links.
ORDER = ("q", "s", "cat", "c", "d", "available", "photos", "sort", "page")


class Pill(BaseModel):
    label: str
    href: str


class SortLink(BaseModel):
    value: Sort
    text_key: str
    href: str
    current: bool


def href(params: dict[str, str]) -> str:
    """`/search` with the given parameters in a fixed order (blank values left out)."""
    ordered = [(k, params[k]) for k in ORDER if params.get(k)]
    return "/search" + (f"?{urlencode(ordered)}" if ordered else "")


def clean_params(query: SearchQuery, ignored: set[str]) -> dict[str, str]:
    """The URL parameters that took effect: unknown slugs and a stray district are dropped."""
    params: dict[str, str] = {}
    if query.q:
        params["q"] = query.q
    if query.specialty and "specialty" not in ignored:
        params["s"] = query.specialty
    if query.category and "category" not in ignored:
        params["cat"] = query.category
    if query.city and "city" not in ignored:
        params["c"] = query.city
        if query.district and "district" not in ignored:
            params["d"] = query.district
    if query.available:
        params["available"] = "1"
    if query.photos:
        params["photos"] = "1"
    if query.sort:
        params["sort"] = query.sort
    return params


def _names(options: SearchOptions) -> dict[str, dict[str, str]]:
    return {
        "s": {s.slug: s.name for c in options.categories for s in c.specialties},
        "cat": {c.slug: c.name for c in options.categories},
        "c": {c.slug: c.name for c in options.cities},
        "d": {d.slug: d.name for d in options.districts},
    }


def pills(params: dict[str, str], options: SearchOptions, flags: dict[str, str]) -> list[Pill]:
    names = _names(options)
    found = []
    for key in ORDER:
        if key not in params or key in ("sort", "page"):
            continue
        without = {k: v for k, v in params.items() if k != key}
        if key == "c":
            without.pop("d", None)  # a district means nothing without its city
        if key == "q":
            continue  # the search field shows the text and has its own "clear"
        label = flags[key] if key in flags else names[key].get(params[key], params[key])
        found.append(Pill(label=label, href=href(without)))
    return found


def suggestion_href(result: SearchResult, params: dict[str, str]) -> str | None:
    """The "did you mean" link: sets the suggested filter and drops the text it came from."""
    hint = result.suggestion
    if hint is None:
        return None
    if result.only_trade and result.trade is not None and hint.slug == result.trade.slug:
        return None  # the text was read as just this trade: the link would repeat the search
    link = {k: v for k, v in params.items() if k != "q"}
    if hint.kind == "specialty":
        link["s"] = hint.slug
        link.pop("cat", None)  # it may be a direction this trade does not belong to
    else:
        link.pop("d", None)
        link["c"] = hint.city_slug if hint.kind == "district" and hint.city_slug else hint.slug
        if hint.kind == "district":
            link["d"] = hint.slug
    return href(link)


def named_trade(result: SearchResult, params: dict[str, str], options: SearchOptions) -> Choice:
    """The specialty of the filter or of the text; blank when there is none."""
    slug = params.get("s", "")
    if slug:
        return Choice(slug=slug, name=_names(options)["s"].get(slug, slug))
    found = result.trade or result.specialty_hint
    return Choice(slug=found.slug, name=found.name) if found else Choice(slug="", name="")


def heading(trade: Choice, params: dict[str, str], options: SearchOptions, lang: str) -> str:
    """Who and where: «Сантехник — Душанбе»."""
    names = _names(options)
    who = trade.name or names["cat"].get(params.get("cat", ""), "")
    place = names["c"].get(params.get("c", ""), "")
    if place and params.get("d"):
        district = names["d"].get(params["d"], "")
        place = translate(lang, "seo.place_district", district=district, city=place)
    who = who or translate(lang, "search.heading_any")
    return translate(lang, "seo.heading", specialty=who, place=place) if place else who


def empty_icon(trade: Choice, params: dict[str, str], options: SearchOptions) -> str:
    """The icon of the direction that was looked for."""
    for c in options.categories:
        if c.slug == params.get("cat") or any(s.slug == trade.slug for s in c.specialties):
            return category_icon(c.slug) or "search"
    return "search"


def request_href(trade: str, params: dict[str, str]) -> str:
    """A new request with what the visitor was looking for (R-034)."""
    prefill = [("q", params.get("q", "")), ("s", trade), ("c", params.get("c", ""))]
    kept = [(k, v) for k, v in prefill if v]
    return "/requests/new" + (f"?{urlencode(kept)}" if kept else "")


def nearby_links(result: SearchResult, params: dict[str, str]) -> list[Pill]:
    """Other specialties of the same direction, in the same city. Without "available now": the
    masters were counted without it, so with it the link could lead to another empty page."""
    place = {k: v for k, v in params.items() if k == "c"}
    return [Pill(label=s.name, href=href({**place, "s": s.slug})) for s in result.nearby]


def sort_links(params: dict[str, str], effective: Sort, has_text: bool) -> list[SortLink]:
    choices: list[tuple[Sort, str]] = [
        ("rating", "search.sort_rating"),
        ("newest", "search.sort_newest"),
    ]
    if has_text:
        choices.insert(0, ("relevance", "search.sort_relevance"))
    return [
        SortLink(
            value=value,
            text_key=key,
            href=href({**params, "sort": value}),
            current=value == effective,
        )
        for value, key in choices
    ]


@router.get("/search", name="search_page")
def search_page(request: Request, db: DbSession, user: CurrentUser) -> HTMLResponse:
    lang = current_lang(request)
    query, notices = search.parse_query(dict(request.query_params))
    result = search.search(db, query, lang=lang)
    codes = list(dict.fromkeys([*notices, *result.notices]))
    params = clean_params(query, set(codes))
    options = search_options(db, lang=lang, city=params.get("c"))
    has_text = bool(search.query_words(query.q))
    effective: Sort = query.sort or ("relevance" if has_text else "rating")
    if effective == "relevance" and not has_text:
        effective = "rating"
    trade = named_trade(result, params, options)
    hint_href = None
    if result.specialty_hint is not None:
        hint_href = href({**params, "s": result.specialty_hint.slug})

    def page_href(number: int) -> str:
        return href({**params, "page": str(number)} if number > 1 else params)

    return render(
        request,
        "pages/search.html",
        user=user,
        form=params,
        options=options,
        result=result,
        notices=[{"code": c, "text_key": f"search.notice_{c}"} for c in codes],
        heading=heading(trade, params, options, lang),
        nobody=result.only_trade and not (query.available or query.photos),
        empty_icon=empty_icon(trade, params, options),
        clear_href=href({k: v for k, v in params.items() if k != "q"}) if query.q else None,
        reset_href=href({k: v for k, v in params.items() if k in ("q", "c", "sort")})
        if any(k in params for k in ("s", "cat", "d", "available", "photos"))
        else None,
        pills=pills(
            params,
            options,
            {k: translate(lang, f"search.{k}") for k in ("available", "photos")},
        ),
        sorts=sort_links(params, effective, has_text),
        hint_href=hint_href,
        suggestion_href=suggestion_href(result, params),
        request_href=request_href(trade.slug, params),
        nearby=nearby_links(result, params),
        country_href=href({k: v for k, v in params.items() if k not in ("c", "d")}),
        prev_href=page_href(result.page - 1) if result.page > 1 else None,
        next_href=page_href(result.page + 1) if result.page < result.pages else None,
    )
