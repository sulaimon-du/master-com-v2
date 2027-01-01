"""The client's request pages: post, list, open, edit, photos, close, cancel, reopen, choose a
master, mark the job done.

Every request id from a URL is resolved through the signed-in client by the service, so someone
else's request is "not found" (404) whatever the route. `/requests/{id}` shows the client's view
to the client and otherwise the master's view (`app.web.feed`), or a 404 (spec D10.9).
"""

import logging
from collections.abc import Callable
from functools import partial
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, File, Form, Path, Query, Request
from fastapi.datastructures import UploadFile
from fastapi.responses import HTMLResponse, Response
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.db import DbSession
from app.models.request import MAX_REQUEST_PHOTOS
from app.models.user import User
from app.schemas.requests import FormValues, RequestInput, RequestView
from app.services import chat, feed, request_drafts, request_options, requests, reviews
from app.services.auth import is_active
from app.services.images import ImageError, read_limited
from app.services.requests import DESCRIPTION_RANGE, MAX_ADDRESS, RequestCode, RequestError
from app.services.storage import Storage, StorageError, get_storage
from app.web._common import (
    DONE,
    RequestId,
    not_found_page,
    request_url,
    see_other,
    signin_redirect,
)
from app.web.cookies import DRAFT, cookie_name, delete_cookie, set_cookie
from app.web.csrf import CSRFProtected
from app.web.deps import client_ip, current_lang, current_user
from app.web.feed import master_request_page
from app.web.render import render

log = logging.getLogger(__name__)
router = APIRouter(include_in_schema=False)

CurrentUser = Annotated[User | None, Depends(current_user)]
Uploads = Annotated[list[UploadFile] | None, File()]

NEW = "/requests/new"
MINE = "/requests/mine"
MAX_FORM_SPECIALTIES = 20  # more than the 3 the service accepts; keeps a forged form cheap
MAX_ID_DIGITS = 9  # ids are 32-bit; longer digit strings can never match a row
FileError = tuple[int, str]
# 32-bit ids: a bigger number can never be a row, and the database would refuse it.
RowId = Annotated[int, Path(ge=1, le=2_147_483_647)]
# Refusals of a new request that are not about the form: the day's limit and the open cap.
CREATE_STATUS = {
    "rate_limited": 429,
    "rate_limited_ip": 429,
    "too_many_open": 409,
    "direct_gone": 409,
    "direct_open": 409,
}


# The step of the form that holds what a refusal is about (R-041).
STEP = {"specialty": 1, "description": 1, "place": 2, "district_required": 2, "timing": 2}
LAST_STEP = 3


def _err(code: str) -> str:
    return f"requests.err.{code}"


# --- the form: strings in, a validated RequestInput out ---------------------------------------


def _text(raw: str) -> str:
    """Free text from a textarea: browsers send CRLF; store and count LF. NULs are dropped."""
    return raw.replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n")


def _budget(raw: str) -> str | None:
    """ "1 000", "1 000" (NBSP / narrow NBSP) and "1,5" are what people type."""
    for space in (" ", "\u00a0", "\u202f"):
        raw = raw.replace(space, "")
    return raw.replace(",", ".").strip() or None


def request_form(
    specialty: Annotated[list[str], Form()] = [],  # noqa: B006  (FastAPI reads the default)
    city: Annotated[str, Form()] = "",
    district: Annotated[str, Form()] = "",
    description: Annotated[str, Form()] = "",
    budget_amount: Annotated[str, Form()] = "",
    budget_unit: Annotated[str, Form()] = "",
    timing: Annotated[str, Form()] = "flexible",
    timing_date: Annotated[str, Form()] = "",
    address: Annotated[str, Form()] = "",
    master: Annotated[str, Form()] = "",
) -> FormValues:
    return FormValues(
        specialty=specialty[:MAX_FORM_SPECIALTIES],
        city=city,
        district=district,
        description=_text(description),
        budget_amount=budget_amount,
        budget_unit=budget_unit,
        timing=timing,
        timing_date=timing_date,
        address=_text(address),
        master=master.replace("\x00", ""),
    )


FormData = Annotated[FormValues, Depends(request_form)]


def _id(raw: str, code: RequestCode) -> int:
    raw = raw.strip()
    if not (raw.isascii() and raw.isdigit() and len(raw) <= MAX_ID_DIGITS):
        raise RequestError(code)
    return int(raw)


# Which service code a pydantic complaint about a field means.
_FIELD_CODE: dict[str, RequestCode] = {
    "budget_amount": "budget",
    "budget_unit": "budget",
    "timing": "timing",
    "timing_date": "timing",
}


def _to_input(values: FormValues) -> RequestInput:
    """Parse the typed strings; anything unparseable is a RequestError, never a 500."""
    specialty_ids = [_id(s, "specialty") for s in values.specialty]
    city_id = _id(values.city, "place")
    district_id = _id(values.district, "place") if values.district.strip() else None
    try:
        return RequestInput(
            specialty_ids=specialty_ids,
            city_id=city_id,
            district_id=district_id,
            description=values.description,
            budget_amount=_budget(values.budget_amount),  # type: ignore[arg-type]
            budget_unit=values.budget_unit.strip() or None,
            timing=values.timing,
            # The date input is always submitted; only "date" timing uses it.
            timing_date=(values.timing_date.strip() or None) if values.timing == "date" else None,  # type: ignore[arg-type]
            address=values.address,
            master=values.master or None,
        )
    except ValidationError as exc:
        field = str(exc.errors()[0]["loc"][0]) if exc.errors() else ""
        raise RequestError(_FIELD_CODE.get(field, "place")) from exc


def _values_of(view: RequestView | RequestInput) -> FormValues:
    return FormValues(
        specialty=[str(i) for i in view.specialty_ids],
        city=str(view.city_id),
        district=str(view.district_id or ""),
        description=view.description,
        budget_amount=f"{view.budget_amount:f}".rstrip("0").rstrip(".")
        if view.budget_amount is not None
        else "",
        budget_unit=view.budget_unit or "",
        timing=view.timing,
        timing_date=view.timing_date.isoformat() if view.timing_date else "",
        address=view.address or "",
        master=(view.master or "") if isinstance(view, RequestInput) else "",
    )


# --- pages ------------------------------------------------------------------------------------


def _form_context(
    db: Session, request: Request, trades: set[int] | None = None
) -> dict[str, object]:
    return {
        "options": request_options.request_form_options(
            db, lang=current_lang(request), only=trades
        ),
        "description_min": DESCRIPTION_RANGE[0],
        "description_max": DESCRIPTION_RANGE[1],
        "address_max": MAX_ADDRESS,
    }


def _new_page(
    request: Request,
    db: Session,
    user: User | None,
    values: FormValues,
    *,
    status: int = 200,
    error: RequestCode | None = None,
    start: int = 1,
    notice: str | None = None,
    draft_lost: bool = False,
) -> HTMLResponse:
    """`start` is the step the form opens at; a refusal opens the one that holds the mistake.

    A request for a master who takes none (any more) turns into an ordinary one, and the page
    says so, next to any other mistake: the client decides whether to publish it for everybody."""
    direct = requests.direct_target(db, values.master, user)
    direct_lost = bool(values.master) and direct is None
    if direct_lost:
        values.master, error = "", error or "direct_gone"
    only = request_options.master_trades(db, direct)
    lang = current_lang(request)
    avatar = direct.avatar_key if direct is not None else None
    extra: dict[str, object] = {}
    if direct is not None and request.method == "POST":
        # The language and theme links of a refused form come back to the same master.
        extra["here"] = lambda: f"{NEW}?m={direct.slug}"
    return render(
        request,
        "pages/requests/new.html",
        user=user,
        status=status,
        values=values,
        error=_err(error) if error else None,
        start=STEP.get(error, LAST_STEP) if error else start,
        notice=notice,
        draft_lost=draft_lost,
        trades=request_options.trades_for(db, values.description, lang=lang, only=only),
        direct=direct,
        direct_lost=direct_lost and error != "direct_gone",
        direct_avatar=get_storage().url(avatar) if avatar else None,
        **extra,
        **_form_context(db, request, only),
    )


def _detail_page(
    request: Request,
    db: Session,
    user: User,
    request_id: int,
    *,
    status: int = 200,
    error: str | None = None,
    file_errors: list[FileError] | None = None,
    values: FormValues | None = None,
    form_error: str | None = None,
    review_error: str | None = None,
    review_values: tuple[str, str] | None = None,
) -> HTMLResponse:
    """`review_values` = (rating, text as typed) to show again after a refused review."""
    view = requests.request_for_client(db, user, request_id, lang=current_lang(request))
    cards = requests.responses_for_client(db, user, request_id)
    done = request.query_params.get("done", "")
    context = _form_context(db, request) if view.editable else {}
    review = reviews.review_for_request(db, user, request_id)
    try:
        threads = chat.threads_for_request(db, user, request_id)
    except chat.ChatError:  # an inactive client reaches no chat
        threads = []
    typed_rating, typed_text = review_values or (
        (str(review.rating), review.text) if review else ("", "")
    )
    return render(
        request,
        "pages/requests/detail_client.html",
        user=user,
        status=status,
        view=view,
        error=error,
        form_error=form_error,
        file_errors=file_errors or [],
        values=values or _values_of(view),
        done=done if done in DONE else None,
        uploads_enabled=bool(get_settings().uploads_enabled),
        max_photos=MAX_REQUEST_PHOTOS,
        responses=cards,
        suitable=None if cards else feed.suitable_masters_count(db, user, request_id),
        threads=threads,
        unread_masters={t.master_id for t in threads if t.unread},
        review=review,
        can_review=view.status == "completed" and review is None and is_active(user),
        review_error=review_error,
        review_rating=typed_rating,
        review_text=typed_text,
        review_text_range=reviews.TEXT_RANGE,
        **context,
    )


detail_page = _detail_page  # the review forms show this page again when they refuse


def _draft_key(request: Request) -> str | None:
    return request.cookies.get(cookie_name(DRAFT, get_settings()))


@router.get(NEW, name="request_new")
def request_new(
    request: Request,
    db: DbSession,
    user: CurrentUser,
    c: Annotated[str | None, Query()] = None,
    s: Annotated[str | None, Query()] = None,
    q: Annotated[str | None, Query()] = None,
    draft: Annotated[str | None, Query()] = None,
    m: Annotated[str | None, Query()] = None,
    w: Annotated[str | None, Query()] = None,
) -> Response:
    """Open to guests: signing in is asked for only when the request is published (R-041).
    `m` is the one master it is for, `w` the project the client wants alike (R-044)."""
    if draft is None:
        values = request_options.prefill_values(db, c, s, q)
        if m:
            direct = requests.direct_target(db, m, user)
            values.master = m
            if direct is not None:
                work = int(w) if w and w.isascii() and w.isdigit() and len(w) < 10 else None
                lang = current_lang(request)
                request_options.for_master(db, values, direct, work=work, lang=lang)
        return _new_page(request, db, user, values)
    # The way back from the sign-in. The request is shown once more, never published by itself.
    kept = request_drafts.load(db, _draft_key(request))
    if kept is None:
        return _new_page(request, db, user, FormValues(), draft_lost=True)
    notice = "requests.draft_back" if user else None
    return _new_page(request, db, user, _values_of(kept), start=LAST_STEP, notice=notice)


@router.post(NEW, name="request_create", dependencies=[CSRFProtected])
def request_create(
    request: Request, db: DbSession, user: CurrentUser, values: FormData
) -> Response:
    key, ip = _draft_key(request), client_ip(request)
    try:
        data = _to_input(values)
        if user is None:
            key = request_drafts.save(db, data, ip=ip, old=key)
        else:
            created = requests.create_request(db, user, data, ip=ip)
            request_drafts.discard(db, key)
    except RequestError as exc:
        db.rollback()  # a refused request counts toward no limit and queues nothing
        if exc.code in ("not_found", "inactive"):
            return not_found_page(request, user)
        status = CREATE_STATUS.get(exc.code, 422)
        return _new_page(request, db, user, values, status=status, error=exc.code)
    if user is None:
        response = signin_redirect(request_drafts.RESUME)
        max_age = int(request_drafts.KEPT.total_seconds())
        set_cookie(response, DRAFT, str(key), get_settings(), max_age=max_age)
        return response
    done = "sent" if created.direct_only else "created"
    response = see_other(request_url(created.id, f"?done={done}"))
    if key:
        delete_cookie(response, DRAFT, get_settings())
    return response


@router.post(f"{NEW}/trades", name="request_trades", dependencies=[CSRFProtected])
def request_trades(
    request: Request,
    db: DbSession,
    description: Annotated[str, Form()] = "",
    m: Annotated[str | None, Query()] = None,
) -> Response:
    """The trades the typed description names, for the form's first step (HTMX). `m`: only those
    of the master the request is for."""
    only = request_options.master_trades(db, requests.direct_target(db, m, None))
    lang = current_lang(request)
    trades = request_options.trades_for(db, _text(description), lang=lang, only=only)
    return render(request, "partials/request_trades.html", trades=trades)


@router.get(MINE, name="requests_mine")
def requests_mine(request: Request, db: DbSession, user: CurrentUser) -> Response:
    if user is None:
        return signin_redirect(MINE)
    cards = requests.client_requests(db, user, lang=current_lang(request))
    return render(request, "pages/requests/mine.html", user=user, cards=cards)


@router.get("/requests/{request_id}", name="request_detail")
def request_detail(
    request: Request, db: DbSession, user: CurrentUser, request_id: RequestId
) -> Response:
    if user is None:
        return signin_redirect(request_url(request_id))
    try:
        return _detail_page(request, db, user, request_id)
    except RequestError:
        pass  # not this user's request: maybe a master's
    page = master_request_page(request, db, user, request_id)
    return page if page is not None else not_found_page(request, user)


# --- edit -------------------------------------------------------------------------------------


@router.post("/requests/{request_id}/edit", name="request_edit", dependencies=[CSRFProtected])
def request_edit(
    request: Request, db: DbSession, user: CurrentUser, request_id: RequestId, values: FormData
) -> Response:
    if user is None:
        return signin_redirect(request_url(request_id))
    try:
        requests.update_request(db, user, request_id, _to_input(values))
    except RequestError as exc:
        db.rollback()
        if exc.code in ("not_found", "inactive"):
            return not_found_page(request, user)
        # A rule broken by the typed values is the form's 422; a state that moved is a 409.
        stale = exc.code in ("locked", "state")
        try:
            return _detail_page(
                request, db, user, request_id,
                status=409 if stale else 422,
                error=_err(exc.code) if stale else None,
                form_error=None if stale else _err(exc.code),
                values=None if stale else values,
            )  # fmt: skip
        except RequestError:
            return not_found_page(request, user)
    return see_other(request_url(request_id, "?done=saved"))


# --- photos -----------------------------------------------------------------------------------


class _RecordingStorage:
    """Wraps the storage and remembers the keys put, so a failed commit can remove them."""

    def __init__(self, inner: Storage) -> None:
        self._inner = inner
        self.written: list[str] = []

    def put(self, key: str, data: bytes, content_type: str) -> None:
        self._inner.put(key, data, content_type)
        self.written.append(key)

    def delete(self, key: str) -> None:
        self._inner.delete(key)

    def url(self, key: str) -> str:
        return self._inner.url(key)


def _delete_files(storage: Storage, keys: set[str] | list[str]) -> None:
    for key in keys:
        try:
            storage.delete(key)
        except Exception:
            log.warning("could not delete a request photo file")


def _read_all(files: list[UploadFile]) -> tuple[list[bytes], list[FileError]]:
    """Each file through `read_limited`; an unreadable one becomes an empty slot plus its error."""
    data: list[bytes] = []
    errors: list[FileError] = []
    for number, upload in enumerate(files, start=1):
        try:
            data.append(read_limited(upload.file))
        except ImageError as exc:
            data.append(b"")
            errors.append((number, f"portfolio.file_err.{exc.code}"))
    return data, errors


def _file_error_key(code: str) -> str:
    return "portfolio.file_err.limit" if code == "photos_limit" else f"portfolio.file_err.{code}"


@router.post("/requests/{request_id}/photos", name="request_photos", dependencies=[CSRFProtected])
def request_photos(
    request: Request,
    db: DbSession,
    user: CurrentUser,
    request_id: RequestId,
    photos: Uploads = None,
) -> Response:
    if not get_settings().uploads_enabled:
        return not_found_page(request, user)
    if user is None:
        return signin_redirect(request_url(request_id))

    def again(status: int, **kw: object) -> Response:
        try:
            return _detail_page(request, db, user, request_id, status=status, **kw)  # type: ignore[arg-type]
        except RequestError:
            return not_found_page(request, user)

    try:
        requests.request_for_client(db, user, request_id)  # ownership first: foreign id is 404
    except RequestError:
        return not_found_page(request, user)
    files = [u for u in photos or [] if u.filename]
    if len(files) > MAX_REQUEST_PHOTOS:
        return again(422, error="requests.err.too_many")
    if not files:
        return again(422, error="requests.err.no_files")
    data, errors = _read_all(files)
    unreadable = {number for number, _ in errors}
    storage = _RecordingStorage(get_storage())
    try:
        failed = requests.add_request_photos(db, storage, user, request_id, data)
    except RequestError as exc:
        db.rollback()
        if exc.code in ("not_found", "inactive"):
            return not_found_page(request, user)
        return again(409, error=_err(exc.code))
    except (StorageError, OSError, IntegrityError):  # the service already removed its files
        db.rollback()
        log.warning("could not store request photos")
        return again(422, error="requests.err.save")
    except Exception as exc:
        db.rollback()
        _delete_files(storage, storage.written)  # the service cleans up too; this is idempotent
        log.warning("could not store request photos: %s", type(exc).__name__)
        return again(422, error="requests.err.save")
    try:
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        _delete_files(storage, storage.written)  # the rows are gone: so must be the files
        log.warning("could not save request photos")
        return again(422, error="requests.err.save")
    errors += [(n, _file_error_key(code)) for n, code in failed if n not in unreadable]
    errors.sort()
    if errors:
        return again(200 if storage.written else 422, file_errors=errors)
    return see_other(request_url(request_id, "?done=photos"))


@router.post(
    "/requests/{request_id}/photos/{photo_id}/delete",
    name="request_photo_delete",
    dependencies=[CSRFProtected],
)
def request_photo_delete(
    request: Request, db: DbSession, user: CurrentUser, request_id: RequestId, photo_id: RowId
) -> Response:
    if user is None:
        return signin_redirect(request_url(request_id))
    try:
        keys = requests.delete_request_photo(db, user, request_id, photo_id)
    except RequestError as exc:
        db.rollback()
        if exc.code in ("not_found", "inactive"):
            return not_found_page(request, user)
        try:
            return _detail_page(request, db, user, request_id, status=409, error=_err(exc.code))
        except RequestError:
            return not_found_page(request, user)
    try:
        db.commit()
    except SQLAlchemyError:
        db.rollback()  # the row stays, so its files stay
        log.warning("could not delete a request photo")
        try:
            return _detail_page(
                request, db, user, request_id, status=422, error="requests.err.save"
            )
        except RequestError:
            return not_found_page(request, user)
    _delete_files(get_storage(), keys)  # only now: a failed commit never loses a file
    return see_other(request_url(request_id))


# --- take down, reopen ------------------------------------------------------------------------

END_REASONS: dict[str, Literal["closed", "cancelled"]] = {
    "closed": "closed",
    "cancelled": "cancelled",
}


def _lifecycle(
    request: Request,
    db: Session,
    user: User | None,
    request_id: int,
    act: Callable[[Session, User, int], object],
    done: str,
) -> Response:
    """One step of the client's own request; `done` names the notice of the page after it."""
    if user is None:
        return signin_redirect(request_url(request_id))
    try:
        act(db, user, request_id)
    except RequestError as exc:
        db.rollback()
        if exc.code in ("not_found", "inactive"):
            return not_found_page(request, user)
        try:  # a stale double click: say so, change nothing
            return _detail_page(request, db, user, request_id, status=409, error=_err(exc.code))
        except RequestError:
            return not_found_page(request, user)
    return see_other(request_url(request_id, f"?done={done}"))


@router.post("/requests/{request_id}/end", name="request_end", dependencies=[CSRFProtected])
def request_end(
    request: Request,
    db: DbSession,
    user: CurrentUser,
    request_id: RequestId,
    reason: Annotated[str, Form()] = "",
) -> Response:
    """Take the request down for a reason from the form."""
    why = END_REASONS.get(reason)
    if user is not None and why is None:
        try:
            error = "requests.err.end_reason"
            return _detail_page(request, db, user, request_id, status=422, error=error)
        except RequestError:
            return not_found_page(request, user)
    close = partial(requests.close_request, reason=why)
    return _lifecycle(request, db, user, request_id, close, "closed")


@router.post("/requests/{request_id}/reopen", name="request_reopen", dependencies=[CSRFProtected])
def request_reopen(
    request: Request, db: DbSession, user: CurrentUser, request_id: RequestId
) -> Response:
    return _lifecycle(request, db, user, request_id, requests.reopen_feed, "reopened")


@router.post(
    "/requests/{request_id}/show-to-all", name="request_show_to_all", dependencies=[CSRFProtected]
)
def request_show_to_all(
    request: Request, db: DbSession, user: CurrentUser, request_id: RequestId
) -> Response:
    return _lifecycle(request, db, user, request_id, requests.show_to_all, "shown")


# --- choose a master, the job is done ---------------------------------------------------------

MAX_PHONE_CHARS = 32  # a phone is ~13 characters; a longer value is never one


def _choose_page(
    request: Request,
    db: Session,
    user: User,
    request_id: int,
    response_id: int,
    *,
    phone: str | None = None,
    error: str | None = None,
) -> Response:
    """One question before the choice (site audit part 2, item 6): this master, this phone. A
    response that cannot be chosen any more shows the request itself, with a word about it."""
    try:
        cards = requests.responses_for_client(db, user, request_id)
        card = next((c for c in cards if c.response_id == response_id and c.choosable), None)
        if card is None:
            view = requests.request_for_client(db, user, request_id, lang=current_lang(request))
            if view.status != "open":  # chosen or closed by now: "back" of the browser leads here
                return see_other(request_url(request_id))
            gone = _err("response_gone")
            return _detail_page(request, db, user, request_id, status=409, error=gone)
    except RequestError:
        return not_found_page(request, user)
    return render(
        request,
        "pages/requests/choose.html",
        user=user,
        status=422 if error else 200,
        request_id=request_id,
        card=card,
        phone=phone if phone is not None else requests.contact_phone_prefill(user) or "",
        error=error,
    )


@router.get("/requests/{request_id}/choose/{response_id}", name="request_choose_confirm")
def request_choose_confirm(
    request: Request, db: DbSession, user: CurrentUser, request_id: RequestId, response_id: RowId
) -> Response:
    if user is None:
        return signin_redirect(request_url(request_id))
    return _choose_page(request, db, user, request_id, response_id)


@router.post("/requests/{request_id}/choose", name="request_choose", dependencies=[CSRFProtected])
def request_choose(
    request: Request,
    db: DbSession,
    user: CurrentUser,
    request_id: RequestId,
    response_id: Annotated[str, Form()] = "",
    phone: Annotated[str, Form()] = "",
) -> Response:
    if user is None:
        return signin_redirect(request_url(request_id))
    if len(phone) > MAX_PHONE_CHARS:
        phone = ""  # never a phone; refused below without echoing a forged value back
    chosen = 0
    try:
        chosen = _id(response_id, "not_found")
        requests.choose_master(db, user, request_id, chosen, phone)
    except RequestError as exc:
        db.rollback()
        if exc.code == "inactive":
            return not_found_page(request, user)
        if exc.code == "phone":
            return _choose_page(
                request, db, user, request_id, chosen, phone=phone, error=_err("phone")
            )
        # On the client's own request, a response that is gone is a stale page, not a 404.
        code = "response_gone" if exc.code == "not_found" else exc.code
        try:
            return _detail_page(request, db, user, request_id, status=409, error=_err(code))
        except RequestError:
            return not_found_page(request, user)
    return see_other(request_url(request_id, "?done=chosen"))


@router.post(
    "/requests/{request_id}/complete", name="request_complete", dependencies=[CSRFProtected]
)
def request_complete(
    request: Request, db: DbSession, user: CurrentUser, request_id: RequestId
) -> Response:
    if user is None:
        return signin_redirect(request_url(request_id))
    try:
        requests.complete_request(db, user, request_id)
    except RequestError as exc:
        db.rollback()
        if exc.code in ("not_found", "inactive"):
            return not_found_page(request, user)
        try:
            return _detail_page(request, db, user, request_id, status=409, error=_err(exc.code))
        except RequestError:
            return not_found_page(request, user)
    return see_other(request_url(request_id, "?done=completed"))
