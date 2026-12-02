"""Status pages (plan row C19): what the public is told, derived, never typed.

* A component's status is its service's open incidents:
  :data:`ComponentStatus.MAJOR_OUTAGE` while one of high urgency is open,
  :data:`ComponentStatus.DEGRADED` while one of low urgency is, otherwise
  :data:`ComponentStatus.OPERATIONAL` — and, answered only, ``maintenance``
  while operational inside a maintenance window of the service (row C11).
* Every change is a :class:`StatusChange`, appended in the transaction of the
  incident move that caused it (a bus sink, :func:`install`): the history the
  page's feeds are, at the instant of the move.
* The public reading (:func:`public_page`) is by slug, across organizations,
  of an enabled page: the page's title and description, each component's
  public name, status and since when, and the recent changes. It names no
  incident — not a title, an id, a count or a summary.
* Every write raises the organization's configuration generation: a service's
  view carries the components that show it, so a move on a service no page
  shows costs nothing.
"""

import re
import sys
from dataclasses import dataclass, field
from datetime import datetime

from hyperdjango.audit import EntityRef
from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.deadlines import DeadlineKind, Due, register_deadline_kind, schedule
from hyperdjango.exceptions import register_exception_status
from hyperdjango.immortal import immortal, pin_class
from hyperdjango.locks import locked_key
from hyperdjango.orgs import org_context, require_org_id
from hyperdjango.syndication import Feed
from hyperdjango.types import JSONObject
from hyperdjango.validation.core.coercion import format_datetime
from hyperdjango.write_authority import authority_objects
from services.hyperpager.bus import Sink, Subject, Transition, register_sink
from services.hyperpager.config_watch import CONFIG_WATCH
from services.hyperpager.decide import service_view
from services.hyperpager.models.catalog import PagerService
from services.hyperpager.models.incidents import Incident, IncidentState, Urgency
from services.hyperpager.models.status import (
    COMPONENT_NAME_MAX,
    DESCRIPTION_MAX,
    SLUG_MAX,
    TITLE_MAX,
    ComponentStatus,
    StatusChange,
    StatusComponent,
    StatusPage,
)

COMPONENTS_MAX = 50
PAGES_PER_ORG_MAX = 20
HISTORY_SHOWN = 20
"""The changes the JSON answer lists."""
REFRESH_KIND = "pager.status_refresh"
"""A new component's status read again after its page commits (row C29)."""
FEED_ITEMS = 50
"""The changes a feed carries."""

_SLUG = immortal(re.compile(r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?\Z"))
_THIS = sys.modules[__name__]
_pages = authority_objects(StatusPage, _THIS)
_components = authority_objects(StatusComponent, _THIS)
_changes = authority_objects(StatusChange, _THIS)
_OPEN = (IncidentState.TRIGGERED, IncidentState.ACKNOWLEDGED)
_SEVERITY = frozendict(
    {
        ComponentStatus.OPERATIONAL: 0,
        ComponentStatus.MAINTENANCE: 1,
        ComponentStatus.DEGRADED: 2,
        ComponentStatus.MAJOR_OUTAGE: 3,
    }
)
_LABELS = frozendict(
    {
        ComponentStatus.OPERATIONAL: "Operational",
        ComponentStatus.MAINTENANCE: "Under maintenance",
        ComponentStatus.DEGRADED: "Degraded performance",
        ComponentStatus.MAJOR_OUTAGE: "Major outage",
    }
)


class StatusRefused(ValueError):
    """A page that cannot be saved as stated (400)."""


class StatusNotFound(LookupError):
    """No such page (404 — a disabled page is one too, to the public)."""


register_exception_status(StatusRefused, 400, safe_detail=True)
register_exception_status(StatusNotFound, 404, safe_detail=True)


@dataclass(frozen=True, slots=True)
class ComponentSpec:
    """A service on a page, under its public name."""

    service_id: int
    name: str


@dataclass(frozen=True, slots=True)
class ComponentView:
    name: str
    status: ComponentStatus
    since: datetime | None


@dataclass(frozen=True, slots=True)
class ChangeView:
    id: int
    component: str
    status: ComponentStatus
    at: datetime


@dataclass(frozen=True, slots=True)
class PublicPage:
    """What the public is told: nothing of any incident."""

    slug: str
    title: str
    description: str
    components: tuple[ComponentView, ...]
    history: tuple[ChangeView, ...]

    @property
    def status(self) -> ComponentStatus:
        """The page's worst component (operational with none)."""
        return max(
            (c.status for c in self.components),
            key=_SEVERITY.__getitem__,
            default=ComponentStatus.OPERATIONAL,
        )


for _cls in (ComponentSpec, ComponentView, ChangeView, PublicPage):
    pin_class(_cls)
del _cls


# ── The derived status ───────────────────────────────────────────────────────


async def service_status(service_id: int, db: Database) -> ComponentStatus:
    """The stored status of a component of ``service_id``: its open incidents'."""
    open_ = Incident.objects.using(db).filter(service_id=service_id, state__in=_OPEN)
    if await open_.filter(urgency=Urgency.HIGH).exists():
        return ComponentStatus.MAJOR_OUTAGE
    if await open_.exists():
        return ComponentStatus.DEGRADED
    return ComponentStatus.OPERATIONAL


async def _record(
    component_ids: list[int], status: ComponentStatus, at: datetime, db: Database
) -> None:
    """Each component's change to ``status`` at ``at``, when it is one: the
    change appended and the component's own status moved — one read and two
    writes for all of them, under the service's status lock."""
    current = (
        await StatusComponent.objects.using(db)
        .filter(id__in=component_ids)
        .only("id", "status", "since")
        .all()
    )
    moved = [c.id for c in current if c.since is None or c.status is not status]
    if not moved:
        return
    await _changes.using(db).bulk_create(
        [StatusChange(component_id=c, status=status, at=at) for c in moved]
    )
    await _components.using(db).filter(id__in=moved).update(status=status, since=at)


async def _on_move(transition: Transition, db: Database) -> None:
    """An incident moved: the components showing its service, again."""
    view = await service_view(transition.service_id, db)
    if view is None or not view.status_components:
        return
    # One status reading of a service at a time, to its commit: a move in
    # another transaction waits here, then (read committed) sees this one's
    # incident — never two readings that each miss the other's. Always the
    # last lock a move takes, so it waits on nothing it could hold up.
    await locked_key(db, StatusChange._meta.table, transition.service_id)
    status = await service_status(transition.service_id, db)
    await _record(list(view.status_components), status, transition.at, db)


async def _on_refresh(due: Due, db: Database) -> None:
    """A new component's status, read again after its page committed, under
    its service's status lock: what a move that missed it would have
    recorded."""
    component = (
        await StatusComponent.objects.using(db).filter(id=due.subject.id).first()
    )
    if component is None:
        return
    await locked_key(db, StatusChange._meta.table, component.service_id)
    status = await service_status(component.service_id, db)
    await _record([component.id], status, due.at, db)


register_deadline_kind(DeadlineKind(REFRESH_KIND, _on_refresh))


def install() -> None:
    """Append status changes from every incident transition."""
    register_sink(Sink("status", _on_move, subjects=frozenset({Subject.INCIDENT})))


# ── The configuration ────────────────────────────────────────────────────────


def _checked(slug: str | None, title: str | None, description: str | None) -> None:
    if slug is not None and not _SLUG.match(slug):
        raise StatusRefused(
            f"a slug is 1 to {SLUG_MAX} lowercase letters, digits and inner hyphens"
        )
    if title is not None and not 1 <= len(title) <= TITLE_MAX:
        raise StatusRefused(f"a title is 1 to {TITLE_MAX} characters")
    if description is not None and len(description) > DESCRIPTION_MAX:
        raise StatusRefused(f"a description is at most {DESCRIPTION_MAX} characters")


async def _checked_components(
    components: list[ComponentSpec], db: Database
) -> list[ComponentSpec]:
    if len(components) > COMPONENTS_MAX:
        raise StatusRefused(f"a page shows at most {COMPONENTS_MAX} services")
    names = [c.name for c in components]
    services = [c.service_id for c in components]
    if len(set(names)) != len(names) or len(set(services)) != len(services):
        raise StatusRefused("a page names each service once, under one name each")
    for spec in components:
        if not 1 <= len(spec.name) <= COMPONENT_NAME_MAX:
            raise StatusRefused(
                f"a component's name is 1 to {COMPONENT_NAME_MAX} characters"
            )
    known = (
        set(
            await PagerService.objects.using(db)
            .filter(id__in=services)
            .values_list("id", flat=True)
            .all()
        )
        if services
        else set()
    )
    missing = [s for s in services if s not in known]
    if missing:
        raise StatusNotFound(f"no service {missing[0]}")
    return components


async def _set_components(
    page_id: int, components: list[ComponentSpec], at: datetime, db: Database
) -> None:
    """The page's components, as stated: a service kept keeps its history; a
    new one starts at its status now."""
    existing = {
        c.service_id: c
        for c in await StatusComponent.objects.using(db).filter(page_id=page_id).all()
    }
    wanted = {c.service_id for c in components}
    gone = [c.id for s, c in existing.items() if s not in wanted]
    if gone:
        await _components.using(db).filter(id__in=gone).delete()
    for position, spec in enumerate(components):
        kept = existing.get(spec.service_id)
        if kept is not None:
            await (
                _components.using(db)
                .filter(id=kept.id)
                .update(name=spec.name, position=position)
            )
    fresh = [
        StatusComponent(
            page_id=page_id, service_id=spec.service_id, name=spec.name, position=n
        )
        for n, spec in enumerate(components)
        if spec.service_id not in existing
    ]
    if fresh:
        await _components.using(db).bulk_create(fresh)
        for component in (
            await StatusComponent.objects.using(db)
            .filter(page_id=page_id, service_id__in=[c.service_id for c in fresh])
            .all()
        ):
            status = await service_status(component.service_id, db)
            await _record([component.id], status, at, db)
            # Read again once this page commits (row C29): a move committing
            # meanwhile was decided from a view without this component.
            await schedule(
                REFRESH_KIND, EntityRef("status_component", component.id), at, db=db
            )


async def create_page(
    slug: str,
    *,
    title: str,
    description: str = "",
    components: list[ComponentSpec],
    at: datetime | None = None,
    db: Database,
) -> StatusPage:
    """A public page of some of the organization's services."""
    org_id = require_org_id()
    _checked(slug, title, description)
    now = at if at is not None else utc_now()
    async with db.transaction():
        await _checked_components(components, db)
        if await StatusPage.objects.using(db).count() >= PAGES_PER_ORG_MAX:
            raise StatusRefused(
                f"an organization has at most {PAGES_PER_ORG_MAX} pages"
            )
        if await StatusPage.objects.unscoped().using(db).filter(slug=slug).exists():
            raise StatusRefused(f"the slug {slug!r} is taken")
        page = StatusPage(slug=slug, title=title, description=description)
        await page.save(db=db)
        await _set_components(page.id, components, now, db)
        await CONFIG_WATCH.raise_in(db, org_id)
    return page


async def get_page(page_id: int, db: Database) -> StatusPage:
    found = await StatusPage.objects.using(db).filter(id=page_id).first()
    if found is None:
        raise StatusNotFound(f"no status page {page_id}")
    return found


async def update_page(
    page_id: int,
    *,
    title: str | None = None,
    description: str | None = None,
    enabled: bool | None = None,
    components: list[ComponentSpec] | None = None,
    at: datetime | None = None,
    db: Database,
) -> StatusPage:
    """Change a page's words, whether it is public, and what it shows."""
    org_id = require_org_id()
    _checked(None, title, description)
    changes: dict[str, str | bool] = {}
    if title is not None:
        changes["title"] = title
    if description is not None:
        changes["description"] = description
    if enabled is not None:
        changes["enabled"] = enabled
    async with db.transaction():
        # One writer of a page's components at a time (their names are
        # distinct by the set stated, not by a constraint).
        await locked_key(db, StatusPage._meta.table, page_id)
        await get_page(page_id, db)
        if changes:
            await _pages.using(db).filter(id=page_id).update(**changes)
        if components is not None:
            await _checked_components(components, db)
            await _set_components(
                page_id, components, at if at is not None else utc_now(), db
            )
        await CONFIG_WATCH.raise_in(db, org_id)
    return await get_page(page_id, db)


async def delete_page(page_id: int, db: Database) -> None:
    org_id = require_org_id()
    async with db.transaction():
        await get_page(page_id, db)
        await _pages.using(db).filter(id=page_id).delete()
        await CONFIG_WATCH.raise_in(db, org_id)


async def delete_all(*, db: Database) -> int:
    """Every page of the acting organization (the purge)."""
    return await _pages.using(db).delete()


async def pages_of(db: Database) -> list[StatusPage]:
    return await StatusPage.objects.using(db).order_by("slug").all()


async def components_of(page_id: int, db: Database) -> list[StatusComponent]:
    return (
        await StatusComponent.objects.using(db)
        .filter(page_id=page_id)
        .order_by("position", "id")
        .all()
    )


# ── The public reading ───────────────────────────────────────────────────────


async def public_page(
    slug: str, *, at: datetime | None = None, history: int = HISTORY_SHOWN, db: Database
) -> PublicPage:
    """The enabled page ``slug`` as the public reads it (404 otherwise)."""
    if len(slug) > SLUG_MAX:
        raise StatusNotFound(f"no status page {slug[:SLUG_MAX]!r}")
    page = (
        await StatusPage.objects.unscoped()
        .using(db)
        .filter(slug=slug, enabled=True)
        .first()
    )
    if page is None or page.tenant_id is None:
        raise StatusNotFound(f"no status page {slug!r}")
    now = at if at is not None else utc_now()
    with org_context(page.tenant_id):
        components = await components_of(page.id, db)
        views: list[ComponentView] = []
        for component in components:
            status = component.status
            if status is ComponentStatus.OPERATIONAL:
                service = await service_view(component.service_id, db)
                if service is not None and service.window_at(now) is not None:
                    status = ComponentStatus.MAINTENANCE
            views.append(ComponentView(component.name, status, component.since))
        names = {c.id: c.name for c in components}
        changes = (
            await StatusChange.objects.using(db)
            .filter(component_id__in=list(names))
            .order_by("-at", "-id")
            .limit(history)
            .all()
            if names
            else []
        )
    return PublicPage(
        page.slug,
        page.title,
        page.description,
        tuple(views),
        tuple(ChangeView(c.id, names[c.component_id], c.status, c.at) for c in changes),
    )


def label(status: ComponentStatus) -> str:
    return _LABELS[status]


def public_json(found: PublicPage) -> JSONObject:
    """The public answer: statuses and public names, no incident."""
    return {
        "page": {
            "slug": found.slug,
            "title": found.title,
            "description": found.description,
        },
        "status": found.status.value,
        "components": [
            {
                "name": c.name,
                "status": c.status.value,
                "since": None if c.since is None else format_datetime(c.since),
            }
            for c in found.components
        ],
        "history": [
            {
                "component": h.component,
                "status": h.status.value,
                "at": format_datetime(h.at),
            }
            for h in found.history
        ],
    }


@dataclass(slots=True, kw_only=True)
class StatusFeed(Feed):
    """A page's status changes as RSS 2.0 or Atom 1.0."""

    page: PublicPage
    url: str
    feed_type: str = "rss"
    changes: list[ChangeView] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.changes = list(self.page.history)

    def title(self) -> str:
        return f"{self.page.title} — status"

    def link(self) -> str:
        return self.url

    def description(self) -> str:
        return self.page.description or f"The status of {self.page.title}"

    def feed_url(self) -> str:
        return f"{self.url}/{self.feed_type}"

    def items(self) -> list[ChangeView]:
        return self.changes

    def item_title(self, item: ChangeView) -> str:
        return f"{item.component}: {label(item.status)}"

    def item_description(self, item: ChangeView) -> str:
        return f"{item.component} is {label(item.status).lower()} since {format_datetime(item.at)}."

    def item_link(self, item: ChangeView) -> str:
        return self.url

    def item_pubdate(self, item: ChangeView) -> datetime | None:
        return item.at

    def item_guid(self, item: ChangeView) -> str | None:
        return f"{self.url}#change-{item.id}"

    def item_guid_is_permalink(self, item: ChangeView) -> bool:
        return False


pin_class(StatusFeed)


__all__ = [
    "COMPONENTS_MAX",
    "FEED_ITEMS",
    "ComponentSpec",
    "PublicPage",
    "StatusFeed",
    "StatusNotFound",
    "StatusRefused",
    "components_of",
    "create_page",
    "delete_all",
    "delete_page",
    "get_page",
    "install",
    "label",
    "pages_of",
    "public_json",
    "public_page",
    "service_status",
    "update_page",
]
