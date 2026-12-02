"""Whether an organization is in service — read from its status timeline.

An organization is not "active" by a column. Each thing that takes it out of
service is an event on its status timeline (``Organization.TimelineConfig``):
the owner's deactivation and scheduled deletion (category ``lifecycle``), the
operator's suspension (category ``suspension``). It is in service exactly when
no event of either category holds, and the events carry when, who and why.

These are the reads. They run where the fact is materialized — a login building
a session, a key verified on a cache miss, a write taking the organization's
lock — never per request: every change to an organization's lifecycle raises
the policy generation in the same transaction, so a live session rebuilds its
membership set (and the verified-key cache is dropped) the moment the change
commits.

Usage:
    from hyperdjango.orgs.lifecycle import out_of_service

    held = await out_of_service(db, [org.id for org in orgs])
    serving = [org for org in orgs if org.id not in held]
"""

from collections.abc import Iterable

from hyperdjango._hyperdjango_native import _time_utc_datetime as utc_now
from hyperdjango.expressions import Q
from hyperdjango.orgs.models import LIFECYCLE, ORG_ENTITY, SUSPENSION, Organization
from hyperdjango.query import QuerySet
from hyperdjango.tenancy import TenantKind, TenantSource, register_tenant_source
from hyperdjango.timeline import StatusEvent

__all__ = [
    "in_service",
    "in_service_sql",
    "lifecycle_statuses",
    "out_of_service",
]

#: The status-timeline categories whose holding event takes an organization
#: out of service.
_OUT_OF_SERVICE_CATEGORIES: tuple[str, ...] = (LIFECYCLE, SUSPENSION)


def _holding(db):
    """Events that hold now: not ended, not expired."""
    qs = StatusEvent.objects if db is None else StatusEvent.objects.using(db)
    return qs.filter(ended_at__isnull=True).filter(
        Q(expires_at__isnull=True) | Q(expires_at__gt=utc_now())
    )


async def out_of_service(db, org_ids: Iterable[int]) -> dict[int, str]:
    """The organizations of ``org_ids`` that are out of service, and why.

    Maps each such organization's id to the status holding it out (with two
    holding, the owner's ``lifecycle`` status wins — it is the one the owner
    can see and undo). One statement, answered by the timeline's
    ``(entity_type, entity_id, category, started_at)`` index, whatever the
    number of organizations.
    """
    ids = sorted(set(org_ids))
    if not ids:
        return {}
    rows = (
        await _holding(db)
        .filter(
            entity_type=ORG_ENTITY,
            entity_id__in=ids,
            category__in=list(_OUT_OF_SERVICE_CATEGORIES),
        )
        .values("entity_id", "category", "status")
        .all()
    )
    held: dict[int, str] = {}
    for row in rows:
        org_id = int(row["entity_id"])
        if org_id not in held or row["category"] == LIFECYCLE:
            held[org_id] = str(row["status"])
    return held


async def in_service(db, org_id: int) -> bool:
    """Whether one organization is in service now."""
    return org_id not in await out_of_service(db, (org_id,))


async def lifecycle_statuses(db, org_id: int) -> dict[str, str]:
    """The organization's holding status per category (``lifecycle``,
    ``suspension``); a category with nothing holding is absent."""
    rows = (
        await _holding(db)
        .filter(
            entity_type=ORG_ENTITY,
            entity_id=org_id,
            category__in=list(_OUT_OF_SERVICE_CATEGORIES),
        )
        .values("category", "status")
        .all()
    )
    return {str(row["category"]): str(row["status"]) for row in rows}


def in_service_sql(org_id_column: str, at: str) -> str:
    """SQL: the organization ``org_id_column`` names is in service at ``at``.

    For the reads written as SQL (the session's and the switcher's membership
    reads, an invitation's preview, the doctor) — the same condition
    :func:`out_of_service` asks, over the same index. ``org_id_column`` is a
    column reference the caller writes (``o.id``), never input.

    ``at`` is the SQL for the instant judged, and it is the PLATFORM's clock
    (``hyperdjango.clock.utc_now``), never the database's ``now()``: an
    event's ``expires_at`` is written on the platform clock (the timeline's
    ``expires_in``), so a suspension that has expired for :func:`out_of_service`
    must have expired here too -- on a host whose clock is skewed from the
    database's, and in a test that moved the clock. Pass a bound placeholder
    (``{idx}`` in ``where_raw``, ``$n``) bound to ``utc_now()``, or the
    literal of one instant.
    """
    categories = ", ".join(f"'{category}'" for category in _OUT_OF_SERVICE_CATEGORIES)
    return (
        f"NOT EXISTS (SELECT 1 FROM {StatusEvent._meta.table} hyper_lc "
        f"WHERE hyper_lc.entity_type = '{ORG_ENTITY}' "
        f"AND hyper_lc.entity_id = {org_id_column} "
        f"AND hyper_lc.category IN ({categories}) "
        f"AND hyper_lc.ended_at IS NULL "
        f"AND (hyper_lc.expires_at IS NULL OR hyper_lc.expires_at > {at}))"
    )


def _organization_rows() -> QuerySet:
    """Every organization row (:data:`hyperdjango.tenancy.TenantRows`)."""
    return Organization.objects


async def _organizations_held(ids: list[int]) -> set[int]:
    """The organizations of ``ids`` that are out of service."""
    return set(await out_of_service(None, ids))


# Per-organization background work (``for_each_tenant(kind=ORGANIZATION)``)
# enumerates organizations here and passes over the ones out of service — the
# same reading of the lifecycle timeline every other reader makes.
register_tenant_source(
    TenantKind.ORGANIZATION,
    TenantSource(rows=_organization_rows, held=_organizations_held),
)
