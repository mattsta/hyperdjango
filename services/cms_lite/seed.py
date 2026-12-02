"""Seed data for cms_lite service: the admin and the flat pages.

Idempotent: ``page_registry.add`` writes a page by its URL, so a second launch
leaves the pages as they are. The redirects are configuration
(``app.REDIRECTS``), loaded into the registry at boot — there is nothing of
theirs to seed.
"""

from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.database import get_db
from hyperdjango.logging import logger

from .app import page_registry


async def run(db=None) -> None:
    if db is None:
        db = get_db()
    # Admin user for HyperAdmin
    checker = PermissionChecker(db)
    await checker.ensure_admin_user()

    # ── Flat Pages (their table is hyper setup's; add writes by URL) ───────
    pages = [
        (
            "/",
            "Welcome to CMS Lite",
            "<h1>CMS Lite</h1><p>A lightweight content management system built with HyperDjango.</p>"
            "<p>Features: flat pages, URL redirects, admin panel.</p>",
            False,
        ),
        (
            "/about/",
            "About Us",
            "<h1>About CMS Lite</h1><p>This service demonstrates HyperDjango's "
            "flatpages and redirects modules.</p>",
            False,
        ),
        (
            "/terms/",
            "Terms of Service",
            "<h1>Terms of Service</h1><p>By using this service you agree to our terms.</p>"
            "<p>This page requires authentication to view.</p>",
            True,
        ),
        (
            "/help/",
            "Help Center",
            "<h1>Help</h1><p>Need help? Check our documentation at /docs/.</p>",
            False,
        ),
        (
            "/privacy/",
            "Privacy Policy",
            "<h1>Privacy Policy</h1><p>We respect your privacy. No tracking, no ads.</p>",
            False,
        ),
    ]
    for url, title, content, auth_required in pages:
        await page_registry.add(
            url, title, content, registration_required=auth_required
        )

    logger.success("  CMS Lite seeded: {n} pages", n=len(pages))
