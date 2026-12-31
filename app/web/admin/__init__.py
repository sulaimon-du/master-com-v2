"""The admin panel at /admin (week 10, R-029): own pages in our stack, strict CSP, services only.

How routes are added (Task 3 and later):
- public: only the sign-in screens in `auth.py` (`PUBLIC_ROUTES`);
- everything else lives on a router made by `deps.panel_router()`, which runs `require_admin`
  before any route dependency (CSRF included), so a guest's POST is 404, never a CSRF 403;
- include each such router in the "panel" block below, above the catch-alls. Tests check both
  rules for every route under /admin.

The catch-alls at the end answer 404 for any other /admin path, whatever the method, so the SEO
catch-all never sees /admin/... and no method is ever 405.
"""

from fastapi import APIRouter

from app.web.admin import (
    auth,
    claims,
    complaints,
    content,
    dashboard,
    imports,
    reference,
    removals,
    support,
    users,
)
from app.web.admin.deps import not_found

# Each included router carries the /admin prefix itself (FastAPI refuses an empty path under an
# empty prefix, which the dashboard at /admin would need).
router = APIRouter(include_in_schema=False)
router.include_router(auth.router)

# --- panel: admin session required (each router from deps.panel_router()) ---------------------
router.include_router(dashboard.router)
router.include_router(complaints.router)
router.include_router(users.router)
router.include_router(content.router)
router.include_router(reference.router)
router.include_router(imports.router)
router.include_router(removals.router)
router.include_router(claims.router)
router.include_router(support.router)

# The only /admin routes open without an admin session (plus the 404 catch-alls).
PUBLIC_ROUTES = frozenset(
    {"admin_signin_page", "admin_signin_submit", "admin_code_page", "admin_code_submit"}
    | {"admin_signout", "admin_enter"}
)
CATCH_ALLS = frozenset({"admin_root_not_found", "admin_not_found"})
ANY_METHOD = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "CONNECT"]


# Keep last: routes included above take precedence over these.
@router.api_route("/admin", methods=ANY_METHOD, name="admin_root_not_found")
@router.api_route("/admin/{rest:path}", methods=ANY_METHOD, name="admin_not_found")
def not_found_anywhere() -> None:
    raise not_found()
