"""Pending «Это я» claims (spec Part 1, builder answers 2 and 8): both phones side by side, the
source URL and the account's age. Approve hands the profile over (the phones need not match);
"approve as duplicate" keeps the person's own profile and deletes the imported one, adding its
call count; reject keeps everything as it is. The user is told in every case. Full-page forms:
the page comes back with a banner, or the error with its status."""

from typing import Annotated

from fastapi import Form, Request
from fastapi.responses import HTMLResponse, Response

from app.core.db import DbSession
from app.services import claims
from app.services.claims import ClaimError
from app.web.admin.common import Page, RowId, done_code, see_other
from app.web.admin.deps import Admin, panel_router
from app.web.claims import STATUS, delete_files
from app.web.csrf import CSRFProtected
from app.web.render import render

router = panel_router()

Note = Annotated[str, Form()]
FormPage = Annotated[int, Form(ge=1, le=10_000)]


def _url(page: int, done: str | None = None) -> str:
    query = [f"page={page}"] if page > 1 else []
    if done:
        query.append(f"done={done}")
    return "/admin/claims" + ("?" + "&".join(query) if query else "")


def _page(
    request: Request,
    db: DbSession,
    page: int,
    *,
    done: str | None = None,
    error: str | None = None,
    status: int = 200,
) -> HTMLResponse:
    return render(
        request,
        "admin/claims.html",
        status=status,
        section="admin_claims",
        view=claims.pending_claims(db, page),
        pager_url=_url,
        done=done,
        error=error,
    )


@router.get("/claims", name="admin_claims")
def claims_page(
    request: Request, db: DbSession, page: Page = 1, done: str | None = None
) -> HTMLResponse:
    return _page(request, db, page, done=done_code(done))


def _decide(
    request: Request,
    db: DbSession,
    admin: Admin,
    claim_id: int,
    note: str,
    page: int,
    decision: str,
) -> Response:
    orphans: tuple[str, ...] = ()
    try:
        if decision == "rejected":
            claims.reject(db, admin, claim_id, note)
        else:
            outcome = claims.approve(db, admin, claim_id, duplicate=decision == "merged", note=note)
            orphans = outcome.orphan_keys
        db.commit()
    except ClaimError as exc:
        db.rollback()
        if exc.code == "not_found":
            # The claim is gone (its claimant deleted the account, or the profile was removed)
            # while the admin had the list open: the list again, "no longer pending".
            return _page(request, db, page, error="admin.claim.err.stale", status=409)
        return _page(
            request, db, page, error=f"admin.claim.err.{exc.code}", status=STATUS[exc.code]
        )
    delete_files(orphans)
    return see_other(_url(page, f"claim_{decision}"))


@router.post("/claims/{claim_id}/approve", name="admin_claim_approve", dependencies=[CSRFProtected])
def approve(
    request: Request,
    db: DbSession,
    admin: Admin,
    claim_id: RowId,
    note: Note = "",
    page: FormPage = 1,
) -> Response:
    return _decide(request, db, admin, claim_id, note, page, "approved")


@router.post(
    "/claims/{claim_id}/approve-duplicate",
    name="admin_claim_approve_duplicate",
    dependencies=[CSRFProtected],
)
def approve_duplicate(
    request: Request,
    db: DbSession,
    admin: Admin,
    claim_id: RowId,
    note: Note = "",
    page: FormPage = 1,
) -> Response:
    return _decide(request, db, admin, claim_id, note, page, "merged")


@router.post("/claims/{claim_id}/reject", name="admin_claim_reject", dependencies=[CSRFProtected])
def reject(
    request: Request,
    db: DbSession,
    admin: Admin,
    claim_id: RowId,
    note: Note = "",
    page: FormPage = 1,
) -> Response:
    return _decide(request, db, admin, claim_id, note, page, "rejected")
