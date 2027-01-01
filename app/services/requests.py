"""The client's side of a request: post, edit, photos, choose, complete, close, reopen, views.

Every id from a URL is resolved *through* the client, so a foreign id is "not found".
Lock order: a request row is locked before its photo or response rows (the same order as the
responses service). Callers commit; storage files of a deleted photo are removed by the caller
after the commit (the keys are returned).
"""

import contextlib
import re
from datetime import timedelta
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import Select, and_, delete, exists, func, or_, select, update
from sqlalchemy.orm import Session

from app.core.time import local_today, utcnow
from app.models import (
    City,
    District,
    JobRequest,
    JobResponse,
    MasterProfile,
    MasterSearch,
    RequestPhoto,
    RequestSpecialty,
    Specialty,
    User,
)
from app.models.catalog import Category
from app.models.master import SLUG_RE
from app.models.request import FEED_PAUSE_STEP, MAX_REQUEST_PHOTOS, TIMINGS
from app.schemas.master import ContactsView, PhotoView
from app.schemas.requests import (
    ClientContactView,
    ClientResponseCard,
    DirectView,
    RequestCard,
    RequestInput,
    RequestView,
)
from app.services import jobs, rate_limit, search
from app.services.auth import is_active
from app.services.images import ImageError, ProcessedImage, process_portfolio
from app.services.money import money_ok
from app.services.storage import Storage, get_storage, new_key
from app.services.telegram import normalize_phone

RequestCode = Literal[
    "specialty",
    "place",
    "district_required",
    "description",
    "budget",
    "timing",
    "address",
    "photos_limit",
    "not_found",
    "locked",
    "state",
    "inactive",
    "phone",  # the contact phone given when choosing a master is missing or not a phone
    "withdrawn",  # the chosen response was withdrawn meanwhile
    "rate_limited",  # more than DAILY_LIMIT new requests a day from this account
    "rate_limited_ip",  # more than IP_DAILY_LIMIT new requests a day from this address
    "too_many_open",  # MAX_OPEN requests are open already
    "direct_gone",  # the one master it is for takes no requests (now)
    "direct_open",  # this client has an open request to that master already
]

MAX_SPECIALTIES = 3
DESCRIPTION_RANGE = (20, 2000)
MAX_ADDRESS = 300
MAX_TIMING_DAYS = 180
# Audit week 12 A2: each new request can notify up to 200 masters (who get 20 such notices a
# day), so one account must not be able to post dozens. Only requests that pass every check
# count (a refusal is rolled back by the caller).
DAILY_LIMIT = 5  # new requests per client per day
IP_DAILY_LIMIT = 10  # new requests per IP address (an IPv6 /64) per day, across accounts
MAX_OPEN = 10  # open requests per client at a time
LIMIT_WINDOW = timedelta(days=1)


class RequestError(Exception):
    """A rule was broken; `code` says which, so the page can show the matching message."""

    def __init__(self, code: RequestCode) -> None:
        super().__init__(code)
        self.code = code


# --- lookups ----------------------------------------------------------------------------------


def _require_active(user: User) -> None:
    if not is_active(user):
        raise RequestError("inactive")


def _request(db: Session, user: User, request_id: int, *, lock: bool = False) -> JobRequest:
    stmt = select(JobRequest).where(JobRequest.id == request_id, JobRequest.client_id == user.id)
    if lock:
        stmt = stmt.with_for_update(of=JobRequest).execution_options(populate_existing=True)
    request = db.scalar(stmt)
    if request is None:
        raise RequestError("not_found")
    return request


def _require_editable(request: JobRequest) -> None:
    if request.status != "open":
        raise RequestError("state")
    if request.responses_count > 0:
        raise RequestError("locked")


# --- validation -------------------------------------------------------------------------------


def _check_specialties(db: Session, ids: list[int]) -> list[int]:
    ids = list(dict.fromkeys(ids))
    if not 1 <= len(ids) <= MAX_SPECIALTIES:
        raise RequestError("specialty")
    found = set(
        db.scalars(
            select(Specialty.id)
            .join(Category, Category.id == Specialty.category_id)
            .where(Specialty.id.in_(ids), Specialty.is_active, Category.is_active)
        )
    )
    if found != set(ids):
        raise RequestError("specialty")
    return ids


def _check_place(db: Session, city_id: int, district_id: int | None) -> None:
    city = db.scalar(select(City).where(City.id == city_id, City.is_active))
    if city is None:
        raise RequestError("place")
    has_districts = (
        db.scalar(
            select(District.id).where(District.city_id == city.id, District.is_active).limit(1)
        )
        is not None
    )
    if district_id is None:
        if has_districts:
            raise RequestError("district_required")
        return
    district = db.scalar(
        select(District).where(
            District.id == district_id, District.city_id == city.id, District.is_active
        )
    )
    if district is None:
        raise RequestError("place")


def _check_budget(amount: Decimal | None, unit: str | None) -> None:
    if not money_ok(amount, unit):
        raise RequestError("budget")


def _check_timing(data: RequestInput) -> None:
    if data.timing not in TIMINGS:
        raise RequestError("timing")
    if data.timing != "date":
        if data.timing_date is not None:
            raise RequestError("timing")
        return
    today = local_today()  # the client's calendar, not UTC's
    if data.timing_date is None or not (
        today <= data.timing_date <= today + timedelta(days=MAX_TIMING_DAYS)
    ):
        raise RequestError("timing")


def _clean(db: Session, data: RequestInput) -> tuple[list[int], str, str | None]:
    """Validate everything; return the cleaned specialty ids, description and address."""
    specialty_ids = _check_specialties(db, data.specialty_ids)
    _check_place(db, data.city_id, data.district_id)
    description = data.description.strip()
    if not DESCRIPTION_RANGE[0] <= len(description) <= DESCRIPTION_RANGE[1]:
        raise RequestError("description")
    _check_budget(data.budget_amount, data.budget_unit)
    _check_timing(data)
    address = (data.address or "").strip() or None
    if address is not None and len(address) > MAX_ADDRESS:
        raise RequestError("address")
    return specialty_ids, description, address


def check_input(db: Session, data: RequestInput) -> None:
    """The rules of a request without posting it; raises RequestError (a guest's draft)."""
    _clean(db, data)
    if data.master and direct_target(db, data.master, None) is None:
        raise RequestError("direct_gone")


def _apply(request: JobRequest, data: RequestInput, description: str, address: str | None) -> None:
    request.city_id = data.city_id
    request.district_id = data.district_id
    request.description = description
    request.budget_amount = data.budget_amount
    request.budget_unit = data.budget_unit if data.budget_amount is not None else None
    request.timing = data.timing
    request.timing_date = data.timing_date
    request.address = address


# --- a request to one chosen master (R-044) ---------------------------------------------------


def _public_master(stmt: Select[Any]) -> Select[Any]:
    """Masters a request can reach right now: public, with an active owner."""
    return search._visible_owned(stmt.select_from(MasterSearch))


def direct_target(db: Session, slug: str | None, user: User | None) -> MasterProfile | None:
    """The master a request can be sent to, by the profile's address, or None: no such public
    profile, an unclaimed import (R-016), taking no orders now, or the visitor's own."""
    if not slug or not re.fullmatch(SLUG_RE, slug):
        return None
    return db.scalar(
        _public_master(select(MasterProfile)).where(
            MasterProfile.slug == slug,
            MasterProfile.is_available,
            MasterProfile.user_id != (user.id if user is not None else 0),
        )
    )


def _master_names(db: Session, ids: set[int]) -> dict[int, str]:
    """Names of the masters requests were sent to. A deleted account with a history keeps an
    emptied profile: it is left out, like a deleted one."""
    rows = db.execute(
        select(MasterProfile.id, MasterProfile.display_name)
        .outerjoin(User, User.id == MasterProfile.user_id)
        .where(MasterProfile.id.in_(ids), User.deleted_at.is_(None))
    )
    return dict(rows.tuples().all())


def _direct_view(db: Session, request: JobRequest) -> DirectView | None:
    if not request.direct_only:
        return None
    can_show = request.hidden_at is None  # the rule of `show_to_all`
    profile = db.get(MasterProfile, request.direct_master_id) if request.direct_master_id else None
    if profile is None or profile.id not in _master_names(db, {profile.id}):
        return DirectView(name=None, slug=None, reachable=False, can_show=can_show)
    public = (
        db.scalar(_public_master(select(MasterProfile.id)).where(MasterProfile.id == profile.id))
        is not None
    )
    shown = public and profile.avatar_key
    return DirectView(
        name=profile.display_name,
        slug=profile.slug if public else None,
        avatar_url=get_storage().url(profile.avatar_key) if shown else None,
        reachable=public,
        can_show=can_show,
    )


def show_to_all(db: Session, user: User, request_id: int) -> JobRequest:
    """The chosen master does not answer: put the client's request into everybody's feed. It
    starts anew there (the C4 clock) and the matching masters are told, once."""
    _require_active(user)
    request = _request(db, user, request_id, lock=True)
    if request.status != "open" or not request.direct_only or request.hidden_at is not None:
        raise RequestError("state")
    request.direct_only = False
    request.opened_at = utcnow()
    request.expiry_reminded_at = None
    db.flush()
    jobs.enqueue(
        db, "new_request", {"request_id": request.id}, dedupe_key=f"new_request:{request.id}:all"
    )
    return request


# --- create and edit --------------------------------------------------------------------------


def create_request(
    db: Session, user: User, data: RequestInput, *, ip: str | None = None
) -> JobRequest:
    """Post a request. `ip` is the rate-limit key of the client's address (`deps.client_ip`);
    the site always passes it, only the demo seed and tests leave it out.

    Limits (checked after validation, so a typo never uses them up): at most MAX_OPEN open
    requests (`too_many_open`), DAILY_LIMIT a day per client and IP_DAILY_LIMIT a day per
    address (`rate_limited`, `rate_limited_ip`), and one open request to the same chosen master
    (`direct_open`). The caller rolls back on any error, so a
    refusal counts nothing and queues nothing."""
    _require_active(user)
    # FOR SHARE: an account deletion (which locks the user FOR UPDATE) either waits for this
    # request and then cancels and clears it, or has committed and this one is refused.
    locked = db.get(User, user.id, with_for_update={"read": True}, populate_existing=True)
    if locked is None or not is_active(locked):
        raise RequestError("inactive")
    specialty_ids, description, address = _clean(db, data)
    master = direct_target(db, data.master, user) if data.master else None
    if data.master and master is None:
        raise RequestError("direct_gone")
    # The per-user counter row is locked by its upsert until the commit, so it serialises two
    # creates by one client: the open count below is read under it and cannot be passed twice.
    if not rate_limit.allow(
        db, "request_create", str(user.id), limit=DAILY_LIMIT, window=LIMIT_WINDOW
    ):
        raise RequestError("rate_limited")
    open_now = db.scalar(
        select(func.count())
        .select_from(JobRequest)
        .where(JobRequest.client_id == user.id, JobRequest.status == "open")
    )
    if (open_now or 0) >= MAX_OPEN:
        raise RequestError("too_many_open")
    if master is not None and db.scalar(
        select(
            exists().where(
                JobRequest.client_id == user.id,
                JobRequest.status == "open",
                JobRequest.direct_only,
                JobRequest.direct_master_id == master.id,
            )
        )
    ):
        raise RequestError("direct_open")  # one master is not rung again and again
    if ip is not None and not rate_limit.allow(
        db, "request_create_ip", ip, limit=IP_DAILY_LIMIT, window=LIMIT_WINDOW
    ):
        raise RequestError("rate_limited_ip")
    request = JobRequest(client_id=user.id)
    if master is not None:
        request.direct_only, request.direct_master_id = True, master.id
    _apply(request, data, description, address)
    db.add(request)
    db.flush()
    db.add_all(RequestSpecialty(request_id=request.id, specialty_id=i) for i in specialty_ids)
    db.flush()
    # Ids only: the handler re-reads the request and re-checks who may still see it (spec D6).
    jobs.enqueue(
        db, "new_request", {"request_id": request.id}, dedupe_key=f"new_request:{request.id}"
    )
    return request


def update_request(db: Session, user: User, request_id: int, data: RequestInput) -> JobRequest:
    """Edit while the request is open and nobody has responded (spec D2)."""
    _require_active(user)
    request = _request(db, user, request_id, lock=True)
    _require_editable(request)
    specialty_ids, description, address = _clean(db, data)
    _apply(request, data, description, address)
    db.execute(delete(RequestSpecialty).where(RequestSpecialty.request_id == request.id))
    db.add_all(RequestSpecialty(request_id=request.id, specialty_id=i) for i in specialty_ids)
    db.flush()
    return request


# --- photos -----------------------------------------------------------------------------------


def add_request_photos(
    db: Session, storage: Storage, user: User, request_id: int, files: list[bytes]
) -> list[tuple[int, str]]:
    """Store up to the free slots of the 4; return (1-based file number, error code) per failure.

    Photos are part of what masters see, so they are locked together with the other fields.
    A storage or database failure removes every file written by this call and propagates.
    """
    _require_active(user)
    _require_editable(_request(db, user, request_id))  # cheap checks before heavy work
    errors: list[tuple[int, str]] = []
    processed: list[tuple[int, ProcessedImage, ProcessedImage]] = []
    for number, data in enumerate(files, start=1):
        try:
            full, thumb = process_portfolio(data)
        except ImageError as exc:
            errors.append((number, exc.code))
        else:
            processed.append((number, full, thumb))
    # Two uploads at the limit must not both pass the count: serialise on the request row.
    request = _request(db, user, request_id, lock=True)
    _require_editable(request)
    used = set(
        db.scalars(select(RequestPhoto.position).where(RequestPhoto.request_id == request.id))
    )
    free = [p for p in range(MAX_REQUEST_PHOTOS) if p not in used]
    written: list[str] = []
    try:
        for number, full, thumb in processed:
            if not free:
                errors.append((number, "photos_limit"))
                continue
            key = new_key("r")
            thumb_key = new_key("r", thumb_of=key)
            storage.put(key, full.data, "image/webp")
            written.append(key)
            storage.put(thumb_key, thumb.data, "image/webp")
            written.append(thumb_key)
            with db.begin_nested():
                db.add(
                    RequestPhoto(
                        request_id=request.id,
                        storage_key=key,
                        thumb_key=thumb_key,
                        width=full.width,
                        height=full.height,
                        position=free.pop(0),
                    )
                )
                db.flush()
    except BaseException:
        for written_key in written:
            # Cleanup must not hide the original error.
            with contextlib.suppress(Exception):
                storage.delete(written_key)
        raise
    return sorted(errors)


def delete_request_photo(db: Session, user: User, request_id: int, photo_id: int) -> list[str]:
    """Remove the row (request photos have no undo) and return its storage keys.

    The caller deletes the files after the commit, so a failed commit never loses a file.
    """
    _require_active(user)
    request = _request(db, user, request_id, lock=True)
    _require_editable(request)
    photo = db.scalar(
        select(RequestPhoto).where(
            RequestPhoto.id == photo_id, RequestPhoto.request_id == request.id
        )
    )
    if photo is None:
        raise RequestError("not_found")
    keys = [photo.storage_key, photo.thumb_key]
    db.delete(photo)
    db.flush()
    return keys


# --- lifecycle --------------------------------------------------------------------------------

_CLOSE = {"closed": ("closed", "client_closed"), "cancelled": ("cancelled", "client_cancelled")}


def _with_master(stmt: Select[Any]) -> Select[Any]:
    """Active (not withdrawn) responses joined to the master's profile and its owner."""
    return (
        stmt.join(MasterProfile, MasterProfile.id == JobResponse.master_id)
        .join(User, User.id == MasterProfile.user_id)
        .where(JobResponse.withdrawn_at.is_(None))
    )


# The master's profile is not hidden by moderation and its owner is active right now.
# A master who merely unpublished stays available: existing responses are kept.
_MASTER_AVAILABLE = and_(
    MasterProfile.hidden_at.is_(None), User.blocked_at.is_(None), User.deleted_at.is_(None)
)


def _shown_master(stmt: Select[Any]) -> Select[Any]:
    """Active responses the client may see and choose (spec D10.5)."""
    return _with_master(stmt).where(_MASTER_AVAILABLE)


def contact_phone_prefill(user: User) -> str | None:
    """The phone to offer in the choose form: the client's verified phone, if any (D10.1)."""
    return user.phone if user.phone_verified_at is not None else None


def choose_master(
    db: Session, user: User, request_id: int, response_id: int, client_phone: str
) -> JobRequest:
    """Pick one active response of an open request; store the contact phone for that master.

    A second click (or a second tab) finds the request no longer open: "state", no effect.
    """
    _require_active(user)
    phone = normalize_phone(client_phone or "")
    if phone is None:
        raise RequestError("phone")
    request = _request(db, user, request_id, lock=True)
    # Hidden by moderation: the chosen master could never see the contact (no dead-end choice).
    if request.status != "open" or request.hidden_at is not None:
        raise RequestError("state")
    response = db.scalar(
        select(JobResponse)
        .where(JobResponse.id == response_id, JobResponse.request_id == request.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if response is None:
        raise RequestError("not_found")
    if response.withdrawn_at is not None:
        raise RequestError("withdrawn")
    shown = db.scalar(_shown_master(select(JobResponse.id)).where(JobResponse.id == response.id))
    if shown is None:  # a blocked or hidden master is not in the client's list either
        raise RequestError("not_found")
    request.status = "master_chosen"
    request.chosen_master_id = response.master_id
    request.master_chosen_at = utcnow()
    request.client_phone = phone
    db.flush()
    jobs.enqueue(db, "chosen", {"request_id": request.id}, dedupe_key=f"chosen:{request.id}")
    return request


def complete_request(db: Session, user: User, request_id: int) -> JobRequest:
    """The chosen master did the job: master_chosen -> completed, then ask for a review."""
    _require_active(user)
    request = _request(db, user, request_id, lock=True)
    if request.status != "master_chosen":
        raise RequestError("state")
    request.status = "completed"
    request.completed_at = utcnow()
    # Once per request: only this master_chosen -> completed step gets here.
    db.execute(
        update(MasterProfile)
        .where(MasterProfile.id == request.chosen_master_id)
        .values(completed_requests_count=MasterProfile.completed_requests_count + 1)
        .execution_options(synchronize_session="fetch")
    )
    db.flush()
    jobs.enqueue(
        db, "review_prompt", {"request_id": request.id}, dedupe_key=f"review_prompt:{request.id}"
    )
    return request


def close_request(
    db: Session, user: User, request_id: int, reason: Literal["closed", "cancelled"]
) -> JobRequest:
    """Close ("no longer needed") or cancel ("posted by mistake") an open or chosen request.

    After a master was chosen, that master is told (spec D10.3); other responders are not.
    """
    _require_active(user)
    request = _request(db, user, request_id, lock=True)
    if reason not in _CLOSE or request.status not in ("open", "master_chosen"):
        raise RequestError("state")
    was_chosen = request.status == "master_chosen"
    request.status, request.close_reason = _CLOSE[reason]
    request.closed_at = utcnow()
    db.flush()
    if was_chosen:
        jobs.enqueue(
            db,
            "request_cancelled",
            {"request_id": request.id},
            dedupe_key=f"request_cancelled:{request.id}",
        )
    return request


def reopen_feed(db: Session, user: User, request_id: int) -> JobRequest:
    """Put a paused request back in the feed for 15 more responses; restarts the C4 clock."""
    _require_active(user)
    request = _request(db, user, request_id, lock=True)
    if request.status != "open" or request.feed_paused_at is None:
        raise RequestError("state")
    request.feed_paused_at = None
    request.feed_pause_at = request.responses_count + FEED_PAUSE_STEP
    request.opened_at = utcnow()
    request.expiry_reminded_at = None  # the reminder is due again +27 days from now
    db.flush()
    # Not a new request: masters are not told again (R-026), so no "new_request" job here.
    return request


# --- views ------------------------------------------------------------------------------------


def _pick(lang: str, row: City | District | Specialty) -> str:
    return (row.name_tg if lang == "tg" else row.name_ru) or row.name_ru


def _place(db: Session, request: JobRequest, lang: str) -> str:
    city = db.get(City, request.city_id)
    assert city is not None  # noqa: S101  (foreign key)
    if request.district_id is None:
        return _pick(lang, city)
    district = db.get(District, request.district_id)
    assert district is not None  # noqa: S101
    return f"{_pick(lang, city)} — {_pick(lang, district)}"


def _specialties(db: Session, request_ids: list[int]) -> dict[int, list[Specialty]]:
    rows = db.execute(
        select(RequestSpecialty.request_id, Specialty)
        .join(Specialty, Specialty.id == RequestSpecialty.specialty_id)
        .join(Category, Category.id == Specialty.category_id)
        .where(RequestSpecialty.request_id.in_(request_ids))
        .order_by(Category.sort_order, Specialty.sort_order, Specialty.id)
    ).all()
    result: dict[int, list[Specialty]] = {i: [] for i in request_ids}
    for request_id, specialty in rows:
        result[request_id].append(specialty)
    return result


def specialty_names(db: Session, request_ids: list[int], *, lang: str) -> dict[int, list[str]]:
    """Specialty names of several requests, in the catalog's order."""
    found = _specialties(db, request_ids)
    return {i: [_pick(lang, s) for s in specialties] for i, specialties in found.items()}


def _photos(db: Session, request_ids: list[int]) -> dict[int, list[RequestPhoto]]:
    result: dict[int, list[RequestPhoto]] = {i: [] for i in request_ids}
    for photo in db.scalars(
        select(RequestPhoto)
        .where(RequestPhoto.request_id.in_(request_ids))
        .order_by(RequestPhoto.position)
    ):
        result[photo.request_id].append(photo)
    return result


def client_requests(db: Session, user: User, *, lang: str = "ru") -> list[RequestCard]:
    """The user's own requests, newest first."""
    requests = db.scalars(
        select(JobRequest)
        .where(JobRequest.client_id == user.id)
        .order_by(JobRequest.created_at.desc(), JobRequest.id.desc())
    ).all()
    ids = [r.id for r in requests]
    specialties, photos, storage = _specialties(db, ids), _photos(db, ids), get_storage()
    sent = {r.direct_master_id for r in requests if r.direct_only and r.direct_master_id}
    names = _master_names(db, sent)
    return [
        RequestCard(
            id=r.id,
            specialties=[_pick(lang, s) for s in specialties[r.id]],
            place=_place(db, r, lang),
            status=r.status,
            responses_count=r.responses_count,
            created_at=r.created_at,
            thumb_url=storage.url(photos[r.id][0].thumb_key) if photos[r.id] else None,
            sent_to_one=r.direct_only,
            direct_to=names.get(r.direct_master_id) if r.direct_only else None,
        )
        for r in requests
    ]


def request_for_client(
    db: Session, user: User, request_id: int, *, lang: str = "ru"
) -> RequestView:
    request = _request(db, user, request_id)
    specialties = _specialties(db, [request.id])[request.id]
    photos = _photos(db, [request.id])[request.id]
    storage = get_storage()
    return RequestView(
        id=request.id,
        specialties=[_pick(lang, s) for s in specialties],
        place=_place(db, request, lang),
        status=request.status,
        responses_count=request.responses_count,
        created_at=request.created_at,
        thumb_url=storage.url(photos[0].thumb_key) if photos else None,
        description=request.description,
        budget_amount=request.budget_amount,
        budget_unit=request.budget_unit,
        timing=request.timing,
        timing_date=request.timing_date,
        address=request.address,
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
        specialty_ids=[s.id for s in specialties],
        city_id=request.city_id,
        district_id=request.district_id,
        close_reason=request.close_reason,
        feed_paused=request.feed_paused_at is not None,
        editable=request.status == "open" and request.responses_count == 0,
        sent_to_one=request.direct_only,
        direct=_direct_view(db, request),
    )


def responses_for_client(db: Session, user: User, request_id: int) -> list[ClientResponseCard]:
    """Active responses on the client's own request, newest (re)response first.

    Withdrawn responses and masters who are blocked, deleted or hidden by moderation are left
    out, except the chosen master: the client keeps that card, marked unavailable, without
    contacts and without a profile link. The client sees each available master's contacts, as
    on a profile for a signed-in user (D4).
    """
    request = _request(db, user, request_id)
    listed = (
        _MASTER_AVAILABLE
        if request.chosen_master_id is None
        else or_(_MASTER_AVAILABLE, JobResponse.master_id == request.chosen_master_id)
    )
    rows = db.execute(
        _with_master(
            select(
                JobResponse,
                MasterProfile,
                _MASTER_AVAILABLE.label("available"),
                User.deleted_at.is_not(None).label("gone"),
            )
        )
        .where(JobResponse.request_id == request.id, listed)
        .order_by(JobResponse.updated_at.desc(), JobResponse.id.desc())
    ).all()
    storage = get_storage()
    active = is_active(user)
    can_choose = request.status == "open" and request.hidden_at is None and active
    return [
        ClientResponseCard(
            response_id=response.id,
            master_id=profile.id,
            slug=profile.slug,
            display_name=profile.display_name,
            master_deleted=gone,
            avatar_url=storage.url(profile.avatar_key) if profile.avatar_key else None,
            headline=profile.headline,
            published=available and profile.published_at is not None,
            available=available,
            responded_at=response.updated_at,
            message=response.message,
            price_amount=response.price_amount,
            price_unit=response.price_unit,
            contacts=ContactsView(
                phone=profile.contact_phone,
                telegram=profile.contact_telegram,
                whatsapp=profile.contact_whatsapp,
                instagram=profile.contact_instagram,
            )
            if active and available
            else None,
            chosen=request.chosen_master_id == profile.id,
            choosable=can_choose and available,
        )
        for response, profile, available, gone in rows
    ]


def client_contact_for_master(db: Session, user: User, request_id: int) -> ClientContactView | None:
    """The client's name and contact phone, for the chosen master only; else None.

    Only while the job is on (master_chosen) or done (completed); not after a close or cancel,
    not when the request or the master's profile is hidden (moderation, audit week 12 A9), and
    not when either account is blocked or deleted.
    """
    if not is_active(user):
        return None
    row = db.execute(
        select(JobRequest, User)
        .join(User, User.id == JobRequest.client_id)
        .join(MasterProfile, MasterProfile.id == JobRequest.chosen_master_id)
        .where(
            JobRequest.id == request_id,
            MasterProfile.user_id == user.id,
            JobRequest.status.in_(("master_chosen", "completed")),
            JobRequest.hidden_at.is_(None),
            MasterProfile.hidden_at.is_(None),
            User.blocked_at.is_(None),
            User.deleted_at.is_(None),
        )
    ).first()
    if row is None:
        return None
    request, client = row
    if request.client_phone is None:  # only a deleted client's (excluded above); never shown
        return None
    return ClientContactView(name=client.name, phone=request.client_phone)
