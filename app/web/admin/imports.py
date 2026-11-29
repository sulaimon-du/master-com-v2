"""CSV import of masters (spec Part 4, R-029): upload a file, read the preview table, then
confirm or discard. Full-page forms (no HTMX): each step is a new page anyway.

The upload is multipart; its body cap is raised on this one path (`app.core.body_limit`), so a
file just over 2 MB still reaches the service and gets the friendly `size` message.
"""

from typing import Annotated

from fastapi import File, Request, UploadFile
from fastapi.responses import HTMLResponse, Response

from app.core.db import DbSession
from app.services import imports
from app.services.imports import BlocklistSecretMissing, ImportBatchError, ImportFileError
from app.web.admin.common import RowId, done_code, see_other
from app.web.admin.deps import Admin, not_found, panel_router
from app.web.csrf import CSRFProtected
from app.web.render import render

router = panel_router()

# Every refusal of a whole file, in words; the status says what kind of refusal it was.
FILE_ERRORS = {
    "size": "admin.import.err.size",
    "encoding": "admin.import.err.encoding",
    "header": "admin.import.err.header",
    "rows": "admin.import.err.rows",
    "format": "admin.import.err.format",
    "missing": "admin.import.err.missing",
    "secret": "admin.import.err.secret",
    "stale": "admin.import.err.stale",
}
FILE_STATUS = {"size": 413, "secret": 503, "stale": 409}
# Row codes shown in the table (status → code → text key); unknown codes show the bare code.
ROW_CODES = frozenset(
    {
        "name",
        "specialty",
        "city",
        "district",
        "phone",
        "source_url",
        "columns",
        "blocklist",
        "in_file",
    }
)


# Duplicate rows say what is already on the site (their codes overlap the error codes).
DUP_CODES = frozenset({"phone", "source_url", "in_file"})


def _list(request: Request, db: DbSession, *, error: str | None = None) -> HTMLResponse:
    code = error or ""
    return render(
        request,
        "admin/imports.html",
        status=FILE_STATUS.get(code, 422) if error else 200,
        section="admin_imports",
        batches=imports.recent_batches(db),
        error=FILE_ERRORS[error] if error else None,
        max_rows=imports.MAX_ROWS,
    )


def _batch(
    request: Request,
    db: DbSession,
    batch_id: int,
    *,
    done: str | None = None,
    error: str | None = None,
) -> HTMLResponse:
    view = imports.batch_view(db, batch_id)
    if view is None:
        raise not_found()
    return render(
        request,
        "admin/import_batch.html",
        status=FILE_STATUS.get(error or "", 200) if error else 200,
        section="admin_imports",
        view=view,
        row_codes=ROW_CODES,
        dup_codes=DUP_CODES,
        done=done,
        error=FILE_ERRORS[error] if error else None,
    )


@router.get("/imports", name="admin_imports")
def imports_page(request: Request, db: DbSession) -> HTMLResponse:
    return _list(request, db)


@router.post("/imports", name="admin_import_upload", dependencies=[CSRFProtected])
def upload(
    request: Request,
    db: DbSession,
    admin: Admin,
    file: Annotated[UploadFile | None, File()] = None,
) -> Response:
    if file is None:
        return _list(request, db, error="missing")
    # One byte more than allowed is enough to know the file is too big.
    raw = file.file.read(imports.MAX_BYTES + 1)
    try:
        batch = imports.preview(db, admin, file.filename or "", raw)
    except ImportFileError as exc:
        db.rollback()
        return _list(request, db, error=exc.code)
    except BlocklistSecretMissing:
        db.rollback()
        return _list(request, db, error="secret")
    db.commit()
    return see_other(f"/admin/imports/{batch.id}")


@router.get("/imports/{batch_id}", name="admin_import")
def batch_page(
    request: Request, db: DbSession, batch_id: RowId, done: str | None = None
) -> HTMLResponse:
    return _batch(request, db, batch_id, done=done_code(done))


def _decide(
    request: Request, db: DbSession, admin: Admin, batch_id: int, confirm: bool
) -> Response:
    try:
        if confirm:
            imports.confirm(db, admin, batch_id)
        else:
            imports.discard(db, admin, batch_id)
    except ImportBatchError as exc:
        db.rollback()
        if exc.code == "not_found":
            raise not_found() from exc
        return _batch(request, db, batch_id, error="stale")
    except BlocklistSecretMissing:
        db.rollback()
        return _batch(request, db, batch_id, error="secret")
    db.commit()
    return see_other(f"/admin/imports/{batch_id}?done={'imported' if confirm else 'discarded'}")


@router.post(
    "/imports/{batch_id}/confirm", name="admin_import_confirm", dependencies=[CSRFProtected]
)
def confirm(request: Request, db: DbSession, admin: Admin, batch_id: RowId) -> Response:
    return _decide(request, db, admin, batch_id, True)


@router.post(
    "/imports/{batch_id}/discard", name="admin_import_discard", dependencies=[CSRFProtected]
)
def discard(request: Request, db: DbSession, admin: Admin, batch_id: RowId) -> Response:
    return _decide(request, db, admin, batch_id, False)
