"""Chat pages (spec Part 3): the thread, the polling fragment, sending, photos, the photo route.

Every rule lives in `app.services.chat`; anyone who is not one of the thread's two sides gets a
404 from every route, whatever the id. Only the page creates a thread (`thread_for`); the other
routes work on a thread that already exists (`existing_thread`), so a forged POST never makes one.

Without JavaScript every form is a plain POST answered by a redirect back to the page. With it,
the text form posts through HTMX and gets back the messages after the last one shown, and
`chat-poll.js` asks the fragment route for new messages (5 s, 30 s after two idle minutes,
paused while the tab is hidden). The page and every poll mark the thread read for the viewer,
which is what keeps message notifications quiet while they look at it.

Photos are never linked by their storage URL: the page links the photo route, which checks the
viewer and only then redirects to the file (R-029 #4).
"""

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, Path, Query, Request
from fastapi.datastructures import UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.db import DbSession
from app.models.chat import MAX_PHOTOS, MAX_TEXT
from app.models.user import User
from app.schemas.chat import ThreadView
from app.services import chat
from app.services.chat import ChatError
from app.services.images import MAX_UPLOAD_BYTES, ImageError, read_limited
from app.services.requests import MAX_ADDRESS
from app.services.storage import StorageError, get_storage
from app.web._common import RequestId, not_found_page, see_other, signin_redirect
from app.web.csrf import CSRFProtected
from app.web.deps import current_lang, current_user
from app.web.render import render

log = logging.getLogger(__name__)
router = APIRouter(include_in_schema=False)

CurrentUser = Annotated[User | None, Depends(current_user)]
# 32-bit ids: a bigger number can never be a row, and the database would refuse it.
MasterId = Annotated[int, Path(ge=1, le=2_147_483_647)]
MessageId = Annotated[int, Path(ge=1, le=2_147_483_647)]
PhotoIndex = Annotated[int, Path(ge=0, lt=MAX_PHOTOS)]
PollAfter = Annotated[int, Query(ge=0, le=2_147_483_647)]
Uploads = Annotated[list[UploadFile] | None, File()]

PHOTO_HEADERS = {"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer"}
# Codes the person can fix by typing again (422); the rest are states that moved (409).
_FORM_CODES = {"text", "photos", "image", "address_text", "save"}


def chat_url(request_id: int, master_id: int, tail: str = "") -> str:
    return f"/requests/{request_id}/chat/{master_id}{tail}"


def _is_htmx(request: Request) -> bool:
    return request.headers.get("hx-request") == "true"


def _error_key(exc: ChatError) -> str:
    return f"chat.err.{exc.code}"


def _status(exc: ChatError) -> int:
    if exc.image_code == "busy":
        return 503  # no decode slot came free in time: try again (review M3)
    return 422 if exc.code in _FORM_CODES else 409


# --- the page ---------------------------------------------------------------------------------


def _page(
    request: Request,
    db: Session,
    user: User,
    view: ThreadView,
    *,
    status: int = 200,
    error: str | None = None,
    file_number: int = 0,
    image_code: str | None = None,
    typed: str = "",
    typed_address: str | None = None,
) -> HTMLResponse:
    messages = chat.messages_since(db, user, view.id)
    chat.mark_read(db, user, view.id)
    return render(
        request,
        "pages/chat.html",
        user=user,
        status=status,
        view=view,
        head=chat.header(db, user, view, lang=current_lang(request)),
        messages=messages,
        base=chat_url(view.request_id, view.master_id),
        error=error,
        file_number=file_number,
        image_code=image_code,
        typed=typed,
        typed_address=typed_address,
        address_max=MAX_ADDRESS,
        text_max=MAX_TEXT,
        max_photos=MAX_PHOTOS,
        max_photo_bytes=MAX_UPLOAD_BYTES,
        uploads_enabled=bool(get_settings().uploads_enabled),
    )


@router.get("/chats", name="chats_page")
def chats_page(request: Request, db: DbSession, user: CurrentUser) -> Response:
    if user is None:
        return signin_redirect("/chats")
    chats = chat.chats_of(db, user, lang=current_lang(request))
    return render(request, "pages/chats.html", user=user, chats=chats)


@router.get("/requests/{request_id}/chat/{master_id}", name="chat_page")
def chat_page(
    request: Request, db: DbSession, user: CurrentUser, request_id: RequestId, master_id: MasterId
) -> Response:
    if user is None:
        return signin_redirect(chat_url(request_id, master_id))
    try:
        view = chat.thread_for(db, user, request_id, master_id)
    except ChatError:
        return not_found_page(request, user)
    return _page(request, db, user, view)


def _fragment(request: Request, db: Session, user: User, view: ThreadView, after: int) -> Response:
    """The messages after `after` as list items, or 204 when there are none."""
    messages = chat.messages_since(db, user, view.id, after)
    chat.mark_read(db, user, view.id)
    if not messages:
        return Response(status_code=204)
    return render(
        request,
        "partials/chat_messages.html",
        user=user,
        view=view,
        messages=messages,
        base=chat_url(view.request_id, view.master_id),
    )


@router.get("/requests/{request_id}/chat/{master_id}/messages", name="chat_messages")
def chat_messages(
    request: Request,
    db: DbSession,
    user: CurrentUser,
    request_id: RequestId,
    master_id: MasterId,
    after: PollAfter = 0,
) -> Response:
    if user is None:
        return not_found_page(request, user)
    try:
        view = chat.existing_thread(db, user, request_id, master_id)
    except ChatError:
        return not_found_page(request, user)
    return _fragment(request, db, user, view, after)


# --- sending ----------------------------------------------------------------------------------


def _thread_or_none(db: Session, user: User, request_id: int, master_id: int) -> ThreadView | None:
    try:
        return chat.existing_thread(db, user, request_id, master_id)
    except ChatError:
        return None


def _refused(
    request: Request,
    db: Session,
    user: User,
    view: ThreadView,
    exc: ChatError,
    *,
    typed: str = "",
    typed_address: str | None = None,
) -> Response:
    """A friendly 409/422: the error alone for HTMX (into #chat-error), else the whole page."""
    db.rollback()
    if exc.code == "not_found":
        return not_found_page(request, user)
    try:
        view = chat.thread_view(db, user, view.id)  # the state may have moved
    except ChatError:
        return not_found_page(request, user)
    if _is_htmx(request):
        response = render(
            request,
            "partials/chat_error.html",
            user=user,
            status=_status(exc),
            error=_error_key(exc),
            file_number=exc.file_number,
            image_code=exc.image_code,
        )
        response.headers["HX-Retarget"] = "#chat-error"
        response.headers["HX-Reswap"] = "innerHTML"
        return response
    return _page(
        request,
        db,
        user,
        view,
        status=_status(exc),
        error=_error_key(exc),
        file_number=exc.file_number,
        image_code=exc.image_code,
        typed=typed,
        typed_address=typed_address,
    )


After = Annotated[int | None, Form(ge=0, le=2_147_483_647)]  # the last message on the page


def _sent(
    request: Request, db: Session, user: User, view: ThreadView, message_id: int, after: int | None
) -> Response:
    """The page again; for HTMX only what is new. Without `after` (no polling script) that is
    this message alone: never the first page, which would append the whole history again."""
    if _is_htmx(request):
        return _fragment(request, db, user, view, after if after is not None else message_id - 1)
    return see_other(chat_url(view.request_id, view.master_id, "#chat-end"))


def _text(raw: str) -> str:
    """Browsers send CRLF; the service counts LF. NULs are dropped."""
    return raw.replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n")


@router.post(
    "/requests/{request_id}/chat/{master_id}/send",
    name="chat_send",
    dependencies=[CSRFProtected],
)
def chat_send(
    request: Request,
    db: DbSession,
    user: CurrentUser,
    request_id: RequestId,
    master_id: MasterId,
    text: Annotated[str, Form()] = "",
    after: After = None,
) -> Response:
    if user is None:
        return signin_redirect(chat_url(request_id, master_id))
    view = _thread_or_none(db, user, request_id, master_id)
    if view is None:
        return not_found_page(request, user)
    typed = _text(text)
    try:
        message = chat.send_text(db, user, view.id, typed)
    except ChatError as exc:
        return _refused(request, db, user, view, exc, typed=typed)
    return _sent(request, db, user, view, message.id, after)


@router.post(
    "/requests/{request_id}/chat/{master_id}/address",
    name="chat_address",
    dependencies=[CSRFProtected],
)
def chat_address(
    request: Request,
    db: DbSession,
    user: CurrentUser,
    request_id: RequestId,
    master_id: MasterId,
    address: Annotated[str, Form()] = "",
    after: After = None,
) -> Response:
    if user is None:
        return signin_redirect(chat_url(request_id, master_id))
    view = _thread_or_none(db, user, request_id, master_id)
    if view is None:
        return not_found_page(request, user)
    try:
        message = chat.send_address(db, user, view.id, address)
    except ChatError as exc:
        return _refused(request, db, user, view, exc, typed_address=_text(address))
    return _sent(request, db, user, view, message.id, after)


# --- photos -----------------------------------------------------------------------------------


def _delete_files(keys: list[str]) -> None:
    storage = get_storage()
    for key in keys:
        try:
            storage.delete(key)
        except Exception:
            log.warning("could not delete a chat photo file")


@router.post(
    "/requests/{request_id}/chat/{master_id}/photos",
    name="chat_photos",
    dependencies=[CSRFProtected],
)
def chat_photos(
    request: Request,
    db: DbSession,
    user: CurrentUser,
    request_id: RequestId,
    master_id: MasterId,
    photos: Uploads = None,
    after: After = None,
) -> Response:
    if not get_settings().uploads_enabled:
        return not_found_page(request, user)
    if user is None:
        return signin_redirect(chat_url(request_id, master_id))
    view = _thread_or_none(db, user, request_id, master_id)
    if view is None:
        return not_found_page(request, user)
    files = [u for u in photos or [] if u.filename]
    if not 1 <= len(files) <= MAX_PHOTOS:
        return _refused(request, db, user, view, ChatError("photos"))
    data: list[bytes] = []
    for number, upload in enumerate(files, start=1):
        try:
            data.append(read_limited(upload.file))
        except ImageError as exc:
            refusal = ChatError("image", image_code=exc.code, file_number=number)
            return _refused(request, db, user, view, refusal)
    try:
        message = chat.send_photos(db, get_storage(), user, view.id, data)
    except ChatError as exc:
        return _refused(request, db, user, view, exc)
    except (StorageError, OSError, SQLAlchemyError):  # the service already removed its files
        db.rollback()
        log.warning("could not store chat photos")
        return _refused(request, db, user, view, ChatError("save"))
    keys = chat.photo_files(message)
    try:
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        _delete_files(keys)  # the message is gone: so must be its files
        log.warning("could not save chat photos")
        return _refused(request, db, user, view, ChatError("save"))
    return _sent(request, db, user, view, message.id, after)


@router.get("/requests/{request_id}/chat/{master_id}/photo/{message_id}/{index}", name="chat_photo")
def chat_photo(
    db: DbSession,
    user: CurrentUser,
    request_id: RequestId,
    master_id: MasterId,
    message_id: MessageId,
    index: PhotoIndex,
    thumb: Annotated[bool, Query()] = False,
) -> Response:
    """The photo's file, for the thread's two sides only: a redirect that is never cached."""
    if user is None:
        return Response(status_code=404, headers=PHOTO_HEADERS)
    try:
        view = chat.existing_thread(db, user, request_id, master_id)
        url = chat.photo_url(db, get_storage(), user, view.id, message_id, index, thumb=thumb)
    except ChatError:
        return Response(status_code=404, headers=PHOTO_HEADERS)
    return RedirectResponse(url, status_code=302, headers=PHOTO_HEADERS)
