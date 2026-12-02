"""
CMS Lite — Redirects and Flat Pages Example.

Showcases 2 platform features not covered by other services:

  - **URL Redirects** (redirects.py): RedirectRegistry, RedirectMiddleware,
    O(1) exact match, prefix matching, open-redirect protection
  - **Flat Pages** (flatpages.py): the FlatPage model and its registry,
    auth-gated pages, one catch-all route serving every page

Models:
  - The platform's FlatPage (``hyper setup`` creates its table); the redirects
    are configuration (``REDIRECTS``), loaded into the registry at boot

Run:
    uv run hyper setup --app services.cms_lite.app:app --seed services.cms_lite.seed:run
    uv run hyper run --app services.cms_lite.app:app --port 8760

Endpoints:
    GET  /                       → Homepage (flat page)
    GET  /about/                 → About page (flat page)
    GET  /terms/                 → Terms page (flat page, auth-gated)
    GET  /old-about              → Redirects to /about/ (301)
    GET  /blog/*                 → Prefix redirect to /api/pages (301)
    GET  /api/pages              → List all flat pages (JSON)
    GET  /api/redirects          → List all redirects (JSON)
    GET  /health                 → Liveness (mount_health)
    GET  /ready                  → Readiness: the database and registered checks
    GET  /admin/                 → HyperAdmin panel
    GET  /docs/                  → Swagger UI
"""

from hyperdjango import HyperApp, Response
from hyperdjango.admin import HyperAdmin
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.auth.signin import mount_account_routes
from hyperdjango.conf import DEFAULTS, get_setting
from hyperdjango.flatpages import FlatPageRegistry
from hyperdjango.openapi import mount_docs
from hyperdjango.redirects import Redirect, RedirectMiddleware, RedirectRegistry
from hyperdjango.services_runner import app_database_url
from hyperdjango.web_stack import WebProfile, use_web_stack

# ─── App Setup ────────────────────────────────────────────────────────────────

# Set per-app defaults (DEFAULTS tier — env vars still override)
DEFAULTS["DATABASE_URL"] = app_database_url("cms_lite")

app = HyperApp(
    title="CMS Lite",
    database=get_setting("DATABASE_URL"),
)

auth = SessionAuth.from_settings()
# A browser signed in to the admin carries the session cookie on every
# request, so a cross-site form could ride it: CSRF is on. HyperAdmin checks
# its own token under /admin/, and nothing here is a machine-only endpoint.
use_web_stack(app, WebProfile.BROWSER, session=auth)
# The pages that require sign-in are read by a signed-in account: the
# platform's account routes (no self-registration) sign one in.
mount_account_routes(app, auth=auth, allow_register=False)

# Registries
page_registry = FlatPageRegistry()
redirect_registry = RedirectRegistry()

#: The service's redirects — configuration, loaded into the registry at boot.
REDIRECTS: tuple[Redirect, ...] = (
    Redirect(old_path="/old-about", new_path="/about/", status_code=301),
    Redirect(old_path="/old-terms", new_path="/terms/", status_code=301),
    Redirect(old_path="/info", new_path="/about/", status_code=302),
    Redirect(old_path="/blog/*", new_path="/api/pages", status_code=301),
)


@app.on_startup
async def _load_registries():
    """Load the flat pages from the database and the redirects, once, at boot
    (the database is connected before startup hooks run). Loading them on the
    first request instead marked them loaded before the load finished, so a
    concurrent first request read an empty registry."""
    await page_registry.load_all()
    await redirect_registry.load_all(list(REDIRECTS))


# Redirects from the registry loaded at startup.
app.use(RedirectMiddleware(registry=redirect_registry))

admin = HyperAdmin(app, prefix="/admin", title="CMS Admin")


# ─── Flat Page Views ──────────────────────────────────────────────────────────


@app.get("/")
async def homepage(request):
    """Serve homepage flat page."""
    page = page_registry.servable("/", request)
    if page is None:
        return Response.json(
            {"title": "CMS Lite", "message": "Welcome! Run seed to populate pages."}
        )
    return Response.json(page.to_context())


# ─── API ──────────────────────────────────────────────────────────────────────


@app.get("/api/pages")
async def list_pages(request):
    """The flat pages the caller may read (sign-in-only ones for a signed-in
    caller only)."""
    pages = page_registry.servable_pages(request)
    return Response.json(
        {
            "count": len(pages),
            "pages": [p.to_context() for p in pages],
        }
    )


@app.get("/api/redirects")
async def list_redirects(request):
    """List all active redirects."""
    redirects = redirect_registry.all_redirects()
    return Response.json(
        {
            "count": len(redirects),
            "redirects": [
                {
                    "old_path": r.old_path,
                    "new_path": r.new_path,
                    "status_code": r.status_code,
                }
                for r in redirects
            ],
        }
    )


# ─── Pages ────────────────────────────────────────────────────────────────────


@app.get("/{url:path}")
async def page(request, url: str):
    """Every other path is a flat page or nothing.

    One route for all of them: the native router answers an unrouted path
    itself, before any middleware runs, so routing every path here is what
    lets RedirectMiddleware see the 404 a redirected path gets and answer it
    (the /blog/* prefix redirect included).
    """
    # The registry's one rule decides what the caller may read; a page that
    # requires sign-in is a 404 to anyone else, as an absent page is — the
    # answer does not say it exists.
    found = page_registry.servable("/" + url, request)
    if found is None:
        return Response.error(404, "Page not found")
    return Response.json(found.to_context())


app.mount_health()


mount_docs(app)
