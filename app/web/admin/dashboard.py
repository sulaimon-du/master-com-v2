"""Admin dashboard: open complaints, pending removal requests, the last admin actions."""

from fastapi import Request
from fastapi.responses import HTMLResponse

from app.core.db import DbSession
from app.services import moderation
from app.web.admin.deps import Admin, panel_router
from app.web.render import render

router = panel_router()


@router.get("", name="admin_dashboard")
def dashboard(request: Request, db: DbSession, admin: Admin) -> HTMLResponse:
    return render(
        request,
        "admin/dashboard.html",
        section="admin_dashboard",
        admin_name=admin.name or admin.email or "",
        view=moderation.dashboard(db),
    )
