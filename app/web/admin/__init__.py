"""The admin panel at /admin (week 10, R-029): own pages in our stack, strict CSP, services only.

Every route but the sign-in screens depends on `require_admin` (404 otherwise). The catch-all at
the end answers 404 for any other /admin path, whatever the method, so the SEO catch-all never
sees /admin/... and an unknown admin path looks like any unknown site path.
"""

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from app.web.admin import auth
from app.web.admin.deps import Admin, not_found
from app.web.render import render

router = APIRouter(prefix="/admin", include_in_schema=False)
router.include_router(auth.router)


@router.get("", name="admin_dashboard")
def dashboard(request: Request, admin: Admin) -> HTMLResponse:
    # A placeholder until the moderation screens (Task 3) replace it.
    return render(request, "admin/dashboard.html", admin_name=admin.name or admin.email or "")


ANY_METHOD = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]


# Keep last: admin routes (and routers included) above take precedence over these. A method a
# route does not take is 404 too, never 405.
@router.api_route("", methods=ANY_METHOD, name="admin_root_not_found")
@router.api_route("/{rest:path}", methods=ANY_METHOD, name="admin_not_found")
def not_found_anywhere() -> None:
    raise not_found()
