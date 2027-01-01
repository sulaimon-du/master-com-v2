"""Choices for the request form and the slug prefill (active rows only, no writes)."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.i18n import translate
from app.models import City, District, MasterProfile, MasterSearch, PortfolioCollection, Specialty
from app.models.catalog import Category
from app.schemas.requests import (
    DistrictGroup,
    FormValues,
    IdChoice,
    RequestFormOptions,
    SpecialtyGroup,
)
from app.services import search


def _pick(lang: str, row: City | District | Specialty | Category) -> str:
    return (row.name_tg if lang == "tg" else row.name_ru) or row.name_ru


def request_form_options(
    db: Session, *, lang: str, only: set[int] | None = None
) -> RequestFormOptions:
    """`only`: the trades to offer, for a request to one master (R-044)."""
    groups: dict[int, SpecialtyGroup] = {}
    for category, specialty in db.execute(
        select(Category, Specialty)
        .join(Specialty, (Specialty.category_id == Category.id) & Specialty.is_active)
        .where(Category.is_active)
        .order_by(Category.sort_order, Category.id, Specialty.sort_order, Specialty.id)
    ):
        if only and specialty.id not in only:
            continue
        group = groups.setdefault(
            category.id, SpecialtyGroup(name=_pick(lang, category), specialties=[])
        )
        group.specialties.append(IdChoice(id=specialty.id, name=_pick(lang, specialty)))
    cities = list(db.scalars(select(City).where(City.is_active).order_by(City.sort_order, City.id)))
    by_city: dict[int, DistrictGroup] = {}
    for city, district in db.execute(
        select(City, District)
        .join(District, (District.city_id == City.id) & District.is_active)
        .where(City.is_active)
        .order_by(City.sort_order, City.id, District.sort_order, District.id)
    ):
        group = by_city.setdefault(
            city.id, DistrictGroup(city_id=city.id, city=_pick(lang, city), districts=[])
        )
        group.districts.append(IdChoice(id=district.id, name=_pick(lang, district)))
    return RequestFormOptions(
        categories=list(groups.values()),
        cities=[IdChoice(id=c.id, name=_pick(lang, c)) for c in cities],
        district_groups=list(by_city.values()),
    )


def master_trades(db: Session, master: MasterProfile | None) -> set[int] | None:
    """The trades to offer when the request is for this master; None: all of them."""
    index = db.get(MasterSearch, master.id) if master is not None else None
    return set(index.specialty_ids or []) if index is not None else None


def for_master(
    db: Session, values: FormValues, master: MasterProfile, *, work: int | None, lang: str
) -> FormValues:
    """A new request to this master: what can only be one thing is filled in, and for «Хочу так
    же» the project it is about (if it is public)."""
    index = db.get(MasterSearch, master.id)
    values.master = master.slug
    if index is not None:
        if len(index.specialty_ids or []) == 1:
            values.specialty = [str(index.specialty_ids[0])]
        if len(index.city_ids or []) == 1:
            values.city = str(index.city_ids[0])
    if work is not None:
        title = db.scalar(
            select(PortfolioCollection.title).where(
                PortfolioCollection.id == work,
                PortfolioCollection.master_id == master.id,
                PortfolioCollection.hidden_at.is_(None),
            )
        )
        if title:
            values.description = translate(lang, "requests.same_as", title=title)
    return values


def trades_for(
    db: Session, text: str, *, lang: str, only: set[int] | None = None
) -> list[IdChoice]:
    """The trades a description names, as choices of the form (R-041)."""
    ids = [i for i in search.trades_in(db, text) if not only or i in only]
    rows = {s.id: s for s in db.scalars(select(Specialty).where(Specialty.id.in_(ids)))}
    return [IdChoice(id=i, name=_pick(lang, rows[i])) for i in ids if i in rows]


def prefill_values(
    db: Session, city_slug: str | None, specialty_slug: str | None, text: str | None = None
) -> FormValues:
    """A new form with the city and specialty the slugs name (invalid slugs are ignored) and the
    text of a search that found nobody (R-034), cleaned as the search cleans it."""
    values = FormValues()
    values.description = search.parse_query({"q": text or ""})[0].q or ""
    if city_slug and len(city_slug) <= search.SLUG_MAX:
        city_id = db.scalar(select(City.id).where(City.slug == city_slug, City.is_active))
        if city_id is not None:
            values.city = str(city_id)
    if specialty_slug and len(specialty_slug) <= search.SLUG_MAX:
        specialty_id = db.scalar(
            select(Specialty.id)
            .join(Category, Category.id == Specialty.category_id)
            .where(Specialty.slug == specialty_slug, Specialty.is_active, Category.is_active)
        )
        if specialty_id is not None:
            values.specialty = [str(specialty_id)]
    return values
