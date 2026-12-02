"""HTTP surface of status pages (plan row C19).

Public — no sign-in, no organization, cached for :data:`PUBLIC_MAX_AGE`:

    GET  /status/{slug}         → The page: its components' statuses and recent changes (JSON)
    GET  /status/{slug}/rss     → Its changes as RSS 2.0
    GET  /status/{slug}/atom    → Its changes as Atom 1.0

An organization's owners and admins (a key needs ``pager.status.write``, or
``.read`` to list):

    GET    /api/status-pages            → The organization's pages
    POST   /api/status-pages            → Make one (201)
    GET    /api/status-pages/{id}       → One, with its components
    PUT    /api/status-pages/{id}       → Change its words, components, on/off
    DELETE /api/status-pages/{id}       → Remove it

A public answer names no incident; an unknown or disabled page is the 404 a
missing one is.
"""

from hyperdjango.app import HyperApp
from hyperdjango.database import get_db
from hyperdjango.guard import Require, guard
from hyperdjango.models import row_id_ceiling
from hyperdjango.response import Response
from hyperdjango.syndication import feed_view
from hyperdjango.types import JSONObject
from hyperdjango.validation.core import BaseModel
from hyperdjango.validation.core import Field as VField
from services.hyperpager import status
from services.hyperpager.models.catalog import PagerService
from services.hyperpager.models.status import (
    COMPONENT_NAME_MAX,
    DESCRIPTION_MAX,
    SLUG_MAX,
    TITLE_MAX,
    StatusComponent,
    StatusPage,
)
from services.hyperpager.paging import PUBLIC_URL
from services.hyperpager.status import (
    COMPONENTS_MAX,
    FEED_ITEMS,
    ComponentSpec,
    StatusFeed,
    StatusNotFound,
)

SCOPE_STATUS_READ = "pager.status.read"
SCOPE_STATUS_WRITE = "pager.status.write"
ADMIN_ROLES = ("owner", "admin")
PUBLIC_MAX_AGE = 30
"""Seconds a public answer may be cached (a status is a minute's truth)."""

_PAGE_ID_MAX = row_id_ceiling(StatusPage)
_SERVICE_ID_MAX = row_id_ceiling(PagerService)


class ComponentIn(BaseModel):
    service_id: int = VField(ge=1, le=_SERVICE_ID_MAX)
    name: str = VField(min_length=1, max_length=COMPONENT_NAME_MAX)


class PageIn(BaseModel):
    slug: str = VField(min_length=1, max_length=SLUG_MAX)
    title: str = VField(min_length=1, max_length=TITLE_MAX)
    description: str = VField(default="", max_length=DESCRIPTION_MAX)
    components: list[ComponentIn] = VField(
        default_factory=list, max_length=COMPONENTS_MAX
    )


class PageChange(BaseModel):
    title: str | None = VField(default=None, min_length=1, max_length=TITLE_MAX)
    description: str | None = VField(default=None, max_length=DESCRIPTION_MAX)
    enabled: bool | None = None
    components: list[ComponentIn] | None = VField(
        default=None, max_length=COMPONENTS_MAX
    )


def _specs(components: list[ComponentIn]) -> list[ComponentSpec]:
    return [ComponentSpec(c.service_id, c.name) for c in components]


def page_json(page: StatusPage, components: list[StatusComponent]) -> JSONObject:
    return {
        "id": page.id,
        "slug": page.slug,
        "title": page.title,
        "description": page.description,
        "enabled": page.enabled,
        "components": [
            {"service_id": c.service_id, "name": c.name, "position": c.position}
            for c in components
        ],
    }


def _bounded(page_id: int) -> int:
    if not 1 <= page_id <= _PAGE_ID_MAX:
        raise StatusNotFound(f"no status page {page_id}")
    return page_id


def _public(response: Response) -> Response:
    response.headers["Cache-Control"] = f"public, max-age={PUBLIC_MAX_AGE}"
    return response


def install_status_routes(app: HyperApp) -> None:
    """Register the status-page routes on ``app``."""
    admin = Require.any_of(*(Require.org_role(role) for role in ADMIN_ROLES))
    readers = (Require.org_member(), admin, Require.org_scope(SCOPE_STATUS_READ))
    writers = (Require.org_member(), admin, Require.org_scope(SCOPE_STATUS_WRITE))

    @app.get("/api/status-pages")
    @guard(*readers)
    async def api_pages(request):
        db = get_db()
        return Response.json(
            {
                "results": [
                    page_json(p, await status.components_of(p.id, db))
                    for p in await status.pages_of(db)
                ]
            }
        )

    @app.post("/api/status-pages")
    @guard(*writers)
    async def api_page_create(request, body: PageIn):
        """Make a page; 400 for a slug that is not one or is taken, a name or
        a service twice."""
        db = get_db()
        page = await status.create_page(
            body.slug,
            title=body.title,
            description=body.description,
            components=_specs(body.components),
            db=db,
        )
        return Response.json(
            page_json(page, await status.components_of(page.id, db)), status=201
        )

    @app.get("/api/status-pages/{page_id:int}")
    @guard(*readers)
    async def api_page(request, page_id: int):
        db = get_db()
        page = await status.get_page(_bounded(page_id), db)
        return Response.json(page_json(page, await status.components_of(page.id, db)))

    @app.put("/api/status-pages/{page_id:int}")
    @guard(*writers)
    async def api_page_change(request, page_id: int, body: PageChange):
        db = get_db()
        page = await status.update_page(
            _bounded(page_id),
            title=body.title,
            description=body.description,
            enabled=body.enabled,
            components=None if body.components is None else _specs(body.components),
            db=db,
        )
        return Response.json(page_json(page, await status.components_of(page.id, db)))

    @app.delete("/api/status-pages/{page_id:int}")
    @guard(*writers)
    async def api_page_delete(request, page_id: int):
        await status.delete_page(_bounded(page_id), get_db())
        return Response.json({"id": page_id, "deleted": True})

    @app.get("/status/{slug}")
    async def public_status(request, slug: str):
        found = await status.public_page(slug, db=get_db())
        return _public(Response.json(status.public_json(found)))

    async def feed(request, slug: str, kind: str):
        found = await status.public_page(slug, history=FEED_ITEMS, db=get_db())
        url = f"{PUBLIC_URL}/status/{slug}" if PUBLIC_URL else f"/status/{slug}"
        return _public(
            feed_view(request, StatusFeed(page=found, url=url, feed_type=kind))
        )

    @app.get("/status/{slug}/rss")
    async def public_rss(request, slug: str):
        return await feed(request, slug, "rss")

    @app.get("/status/{slug}/atom")
    async def public_atom(request, slug: str):
        return await feed(request, slug, "atom")


__all__ = [
    "PUBLIC_MAX_AGE",
    "SCOPE_STATUS_READ",
    "SCOPE_STATUS_WRITE",
    "install_status_routes",
    "page_json",
]
