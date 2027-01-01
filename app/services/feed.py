"""The masters' feed (spec D3): open requests that match a visible master, newest first:
by `opened_at`, so a request shown to all or reopened comes to the top.

Who: only a master who is visible in search right now (`master_search.is_visible` plus the
owner-active and profile re-checks of `search._visible_owned`), so an unpublished, hidden or
blocked master gets nothing even if the index is stale. Unclaimed imported profiles have no owner
and never match (R-016).
What: the request's specialties overlap the master's, and its place is in the master's work area
(district ∈ master districts, or the city is served whole, or the request has no district and
the city is one of the master's). Never hidden, never the master's own, never from a client whose
account is blocked or deleted.
"""

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import ColumnElement, Select, and_, exists, func, or_, select, tuple_
from sqlalchemy.orm import Session

from app.models import (
    JobRequest,
    JobResponse,
    MasterProfile,
    MasterSearch,
    RequestPhoto,
    RequestSpecialty,
    User,
)
from app.schemas.master import PhotoView
from app.schemas.requests import FeedCard, FeedFilter, FeedPage, FilterOption
from app.services import master_forms, portfolio, search
from app.services import requests as request_svc
from app.services.storage import get_storage

PAGE_SIZE = 20

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MICRO = timedelta(microseconds=1)
_CURSOR = re.compile(r"(\d{1,19})-(\d{1,19})")
_MAX_BIGINT = 2**63 - 1


@dataclass(frozen=True)
class EligibleMaster:
    """A master allowed to see the feed and respond, with their search arrays."""

    user: User
    profile: MasterProfile
    index: MasterSearch


def eligible_master(db: Session, user: User) -> EligibleMaster | None:
    """The user's master profile if it is visible in search right now, else None."""
    row = db.execute(
        search._visible_owned(select(MasterProfile, MasterSearch).select_from(MasterSearch)).where(
            MasterProfile.user_id == user.id
        )
    ).first()
    if row is None:
        return None
    profile, index = row
    return EligibleMaster(user=user, profile=profile, index=index)


# --- matching ---------------------------------------------------------------------------------


def _matches(master: EligibleMaster) -> list[ColumnElement[bool]]:
    """Request conditions shared by the feed and by looking up one request for this master."""
    index = master.index
    return [
        or_(
            # Sent to this very master (R-044): trade and place do not matter.
            JobRequest.direct_master_id == master.profile.id,
            and_(
                JobRequest.direct_only.is_(False),
                exists().where(
                    RequestSpecialty.request_id == JobRequest.id,
                    RequestSpecialty.specialty_id.in_(index.specialty_ids or []),
                ),
                or_(
                    JobRequest.district_id.in_(index.district_ids or []),
                    JobRequest.city_id.in_(index.whole_city_ids or []),
                    and_(
                        JobRequest.district_id.is_(None),
                        JobRequest.city_id.in_(index.city_ids or []),
                    ),
                ),
            ),
        ),
        JobRequest.hidden_at.is_(None),
        JobRequest.client_id != master.user.id,
        # The client's account must be active right now (a blocked client's requests vanish).
        exists().where(
            User.id == JobRequest.client_id, User.blocked_at.is_(None), User.deleted_at.is_(None)
        ),
    ]


def matching_request(
    db: Session, master: EligibleMaster, request_id: int, *, lock: bool = False
) -> JobRequest | None:
    """A request this master may see or answer, whatever its status or pause; else None.

    Status and pause are left to the caller so it can say "already closed" or "paused".
    """
    stmt = select(JobRequest).where(JobRequest.id == request_id, *_matches(master))
    if lock:
        stmt = stmt.with_for_update(of=JobRequest).execution_options(populate_existing=True)
    return db.scalar(stmt)


def matching_masters_query(db: Session, request: JobRequest) -> Select[Any]:
    """Owners (`User`) of the visible masters whose feed this request is in: the D3 rule of
    `_matches` seen from the request's side, newest published first. Callers may add columns,
    conditions and a limit.

    Only the master side is checked here; the caller checks the request itself (status, hidden,
    client active). The two directions are kept in step by a matrix test.
    """
    specialty_ids = list(
        db.scalars(
            select(RequestSpecialty.specialty_id).where(RequestSpecialty.request_id == request.id)
        )
    )
    place = [MasterSearch.whole_city_ids.contains([request.city_id])]
    if request.district_id is None:
        place.append(MasterSearch.city_ids.contains([request.city_id]))
    else:
        place.append(MasterSearch.district_ids.contains([request.district_id]))
    who = MasterSearch.master_id == request.direct_master_id  # matches nobody when it is NULL
    if not request.direct_only:
        who = or_(who, and_(MasterSearch.specialty_ids.overlap(specialty_ids), or_(*place)))
    return (
        search._visible_owned(select(User).select_from(MasterSearch))
        .where(who, User.id != request.client_id)
        .order_by(MasterSearch.published_at.desc().nulls_last(), MasterSearch.master_id.desc())
    )


def suitable_masters_count(db: Session, user: User, request_id: int) -> int | None:
    """How many masters have the client's own request in their feed. None when the request is not
    this user's or is not in the feed at all (closed, hidden or paused)."""
    request = db.scalar(
        select(JobRequest).where(
            JobRequest.id == request_id,
            JobRequest.client_id == user.id,
            JobRequest.status == "open",
            JobRequest.hidden_at.is_(None),
            JobRequest.feed_paused_at.is_(None),
        )
    )
    if request is None:
        return None
    masters = matching_masters_query(db, request).order_by(None)
    return db.scalar(masters.with_only_columns(func.count())) or 0


def matching_masters(db: Session, request: JobRequest, *, limit: int) -> list[User]:
    """`matching_masters_query`, at most `limit` owners."""
    return list(db.scalars(matching_masters_query(db, request).limit(limit)))


# --- cursor -----------------------------------------------------------------------------------


def make_cursor(opened_at: datetime, request_id: int) -> str:
    return f"{(opened_at - _EPOCH) // _MICRO}-{request_id}"


def parse_cursor(cursor: str | None) -> tuple[datetime, int] | None:
    """(opened_at, id) of the last card shown, or None for anything malformed (first page)."""
    found = _CURSOR.fullmatch(cursor or "")
    if found is None:
        return None
    micros, request_id = int(found.group(1)), int(found.group(2))
    if request_id > _MAX_BIGINT:
        return None
    try:
        return _EPOCH + micros * _MICRO, request_id
    except OverflowError:
        return None


# --- the feed ---------------------------------------------------------------------------------


def _card(
    db: Session, request: JobRequest, specialties: list[Any], photos: list[Any], lang: str
) -> FeedCard:
    storage = get_storage()
    return FeedCard(
        id=request.id,
        specialties=[request_svc._pick(lang, s) for s in specialties],
        place=request_svc._place(db, request, lang),
        description=request.description,
        budget_amount=request.budget_amount,
        budget_unit=request.budget_unit,
        timing=request.timing,
        timing_date=request.timing_date,
        created_at=request.created_at,
        opened_at=request.opened_at,
        photos=[
            PhotoView(
                id=p.id,
                url=storage.url(p.storage_key),
                thumb_url=storage.url(p.thumb_key),
                width=p.width,
                height=p.height,
                position=p.position,
                deleted=False,
            )
            for p in photos
        ],
        direct=request.direct_only,
    )


# The quick filters above the list; one at a time.
_SHOW: dict[str, ColumnElement[bool]] = {
    "urgent": JobRequest.timing == "urgent",
    "photo": exists().where(RequestPhoto.request_id == JobRequest.id),
    "budget": JobRequest.budget_amount.is_not(None),
}


@dataclass(frozen=True)
class _Place:
    value: str
    name: str
    where: ColumnElement[bool]


def _places(db: Session, master: EligibleMaster, lang: str) -> list[_Place]:
    """The master's own places. A whole city is offered by its districts, if it has them."""
    found = []
    cities = [
        c
        for c in master_forms.area_options(db, master.profile, lang)
        if c.whole or any(d.selected for d in c.districts)
    ]
    for city in cities:
        here = JobRequest.city_id == city.id
        if city.whole and not city.districts:
            found.append(_Place(f"c{city.id}", city.name, here))
        for d in city.districts:
            if city.whole or d.selected:
                # A request without a district is for the whole city, so for each of them.
                nowhere = and_(here, JobRequest.district_id.is_(None))
                where = or_(JobRequest.district_id == d.id, nowhere)
                name = f"{city.name}, {d.name}" if len(cities) > 1 else d.name
                found.append(_Place(f"d{d.id}", name, where))
    return found


def feed(
    db: Session,
    user: User,
    cursor: str | None,
    *,
    lang: str = "ru",
    chosen: FeedFilter | None = None,
) -> FeedPage:
    """One page of open, unpaused, matching requests the master has not (actively) answered.

    `chosen` only narrows it: every filter is one of the master's own trades and places, joined
    to the rules of `_matches`, so no value can show a request that is not theirs. A request sent
    to this very master stays whatever trades and places are ticked: those did not decide it.
    """
    master = eligible_master(db, user)
    if master is None:
        return FeedPage(eligible=False)
    chosen = chosen or FeedFilter()
    show = chosen.show if chosen.show in _SHOW else ""
    own = [
        s
        for group in master_forms.specialty_options(db, master.profile, lang)
        for s in group.specialties
        if s.selected
    ]
    trades = {s.id for s in own} & set(chosen.trades)
    places = _places(db, master, lang)
    here = [p for p in places if p.value in chosen.places]
    stmt = select(JobRequest).where(
        *_matches(master),
        JobRequest.status == "open",
        JobRequest.feed_paused_at.is_(None),
        ~exists().where(
            JobResponse.request_id == JobRequest.id,
            JobResponse.master_id == master.profile.id,
            JobResponse.withdrawn_at.is_(None),
        ),
    )
    personal = JobRequest.direct_master_id == master.profile.id
    if show:
        stmt = stmt.where(_SHOW[show])
    if trades:
        stmt = stmt.where(
            or_(
                personal,
                exists().where(
                    RequestSpecialty.request_id == JobRequest.id,
                    RequestSpecialty.specialty_id.in_(trades),
                ),
            )
        )
    if here:
        stmt = stmt.where(or_(personal, *(p.where for p in here)))
    after = parse_cursor(cursor)
    if after is not None:
        stmt = stmt.where(tuple_(JobRequest.opened_at, JobRequest.id) < tuple_(*after))
    rows = db.scalars(
        stmt.order_by(JobRequest.opened_at.desc(), JobRequest.id.desc()).limit(PAGE_SIZE + 1)
    ).all()
    page = list(rows[:PAGE_SIZE])
    ids = [r.id for r in page]
    specialties, photos = request_svc._specialties(db, ids), request_svc._photos(db, ids)
    last = page[-1] if len(rows) > PAGE_SIZE else None
    return FeedPage(
        eligible=True,
        show=show,
        trades=[
            FilterOption(value=str(s.id), name=s.name, on=not trades or s.id in trades) for s in own
        ],
        places=[FilterOption(value=p.value, name=p.name, on=not here or p in here) for p in places],
        narrowed=bool(show or trades or here),
        ticked=len(trades) + len(here),
        projects=portfolio.public_count(db, master.profile),
        items=[_card(db, r, specialties[r.id], photos[r.id], lang) for r in page],
        next_cursor=make_cursor(last.opened_at, last.id) if last is not None else None,
    )
