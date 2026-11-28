"""Reference data, read-only (spec Part 1): the seed files stay the source of truth in v1."""

from fastapi import Request
from fastapi.responses import HTMLResponse

from app.core.db import DbSession
from app.services import moderation
from app.web.admin.deps import panel_router
from app.web.deps import current_lang
from app.web.render import render

router = panel_router()


@router.get("/reference", name="admin_reference")
def reference(request: Request, db: DbSession) -> HTMLResponse:
    view = moderation.reference_counts(db, lang=current_lang(request))
    return render(request, "admin/reference.html", section="admin_reference", view=view)
