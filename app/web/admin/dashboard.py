"""Admin dashboard. A placeholder until the moderation screens (Task 3) replace it."""

from fastapi import Request
from fastapi.responses import HTMLResponse

from app.web.admin.deps import Admin, panel_router
from app.web.render import render

router = panel_router()


@router.get("", name="admin_dashboard")
def dashboard(request: Request, admin: Admin) -> HTMLResponse:
    return render(request, "admin/dashboard.html", admin_name=admin.name or admin.email or "")
