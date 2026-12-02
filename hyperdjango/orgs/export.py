"""Exporting an organization: everything the platform holds for it, in chunks.

Before an organization is deleted its owner is owed a copy of what it held, and
a data-portability request asks for the same thing at any time. The platform
knows its own tables — the organization, its memberships and the members'
accounts, invitations, subscription periods, API-key metadata, its service
history and its activity trail (every event recorded inside it, the
platform's and the applications') — and an application knows its own, so the export
is the platform's rows followed by every registered exporter's:

    from hyperdjango.orgs.export import ExportChunk, register_org_exporter

    async def export_projects(org_id: int, db):
        after = 0
        while True:
            page = await (
                Project.objects.using(db).unscoped()
                .filter(org_id=org_id, id__gt=after).order_by("id")
                .limit(EXPORT_PAGE_ROWS).all()
            )
            if not page:
                return
            yield ExportChunk("project", tuple(jsonable_row(p.to_dict()) for p in page))
            after = page[-1].id

    register_org_exporter("projects", export_projects)

Every read is a keyset page of at most :data:`EXPORT_PAGE_ROWS` rows, so an
export of any size holds one page in memory at a time, and a consumer (the
``GET /org-exports/{slug}`` route, ``hyper orgs export``) streams each chunk
out as it arrives. Credentials never leave: token and key hashes are excluded
by their models, and a member's account contributes only who they are.
"""

import enum
import inspect
from collections.abc import AsyncIterator, Callable
from contextlib import aclosing
from dataclasses import dataclass
from datetime import date, datetime

from hyperdjango.audit import ActivityEvent
from hyperdjango.auth.user import User
from hyperdjango.database import Database
from hyperdjango.extensions import Registry
from hyperdjango.models import Model
from hyperdjango.orgs.api_keys import OrgAPIKeyMixin
from hyperdjango.orgs.models import (
    MEMBERSHIP_ENTITY,
    ORG_ENTITY,
    Membership,
    Organization,
    OrgInvite,
    OrgSlugAlias,
    SubscriptionPeriod,
)
from hyperdjango.tenantref import TenantKind
from hyperdjango.timeline import StatusEvent
from hyperdjango.types import JSONValue
from hyperdjango.validation.core.coercion import format_datetime

__all__ = [
    "EXPORT_PAGE_ROWS",
    "ExportChunk",
    "OrgExporter",
    "export_rows",
    "jsonable_row",
    "org_exporters",
    "register_org_exporter",
]

#: The most rows one chunk carries — and so the most one export holds in memory.
EXPORT_PAGE_ROWS = 500

#: The member account fields an export carries: who a member is, never their
#: credentials or their platform-wide flags.
_MEMBER_FIELDS = frozenset({"id", "username", "email", "first_name", "last_name"})


@dataclass(slots=True, frozen=True)
class ExportChunk:
    """One page of one kind of row: ``model`` names it, ``rows`` are JSON."""

    model: str
    rows: tuple[dict[str, JSONValue], ...]


#: An application's exporter: an ``async def`` generator taking the
#: organization id and a database, yielding :class:`ExportChunk`.
OrgExporter = Callable[[int, Database], AsyncIterator[ExportChunk]]

_EXPORTERS: Registry[str, OrgExporter] = Registry(
    subject="organization exporter", call="register_org_exporter"
)


def register_org_exporter(
    name: str, exporter: OrgExporter, *, replace: bool = False
) -> None:
    """Add an application's rows to every organization export, under ``name``.

    ``exporter`` must be an ``async def`` generator function — it is iterated
    with ``async for`` — and is refused at registration otherwise, rather than
    failing the first export that reaches it. The platform's duplicate policy
    applies: the same exporter twice is a no-op, a different one under a bound
    name raises unless ``replace=True``.
    """
    if not inspect.isasyncgenfunction(exporter):
        raise TypeError(
            f"register_org_exporter({name!r}, ...) iterates its exporter with "
            f"`async for`; it must be an `async def` generator function that "
            f"yields ExportChunk, got {exporter!r}"
        )
    _EXPORTERS.register(name, exporter, replace=replace)


def org_exporters() -> dict[str, OrgExporter]:
    """The registered application exporters, by name. Read-only."""
    return _EXPORTERS.snapshot()


def _json_value(value: object, where: str) -> JSONValue:
    """One stored value as JSON, or a refusal naming it."""
    if value is None or isinstance(value, bool | int | float | str):
        return value
    if isinstance(value, datetime):
        return format_datetime(value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, enum.Enum):
        return _json_value(value.value, where)
    if isinstance(value, list | tuple):
        return [_json_value(item, where) for item in value]
    if isinstance(value, dict):
        return {str(key): _json_value(item, where) for key, item in value.items()}
    raise TypeError(
        f"export: {where} holds a {type(value).__name__}, which has no JSON form"
    )


def jsonable_row(row: dict[str, object]) -> dict[str, JSONValue]:
    """A ``Model.to_dict()`` as JSON: instants as ISO-8601 with their offset,
    enums as their values. Anything else JSON cannot hold is refused by name."""
    return {key: _json_value(value, key) for key, value in row.items()}


async def _pages(
    qs, model_name: str, exclude: frozenset[str] = frozenset()
) -> AsyncIterator[ExportChunk]:
    """Keyset pages of a queryset, one chunk per page."""
    after = 0
    while True:
        page: list[Model] = (
            await qs.filter(id__gt=after).order_by("id").limit(EXPORT_PAGE_ROWS).all()
        )
        if not page:
            return
        yield ExportChunk(
            model_name,
            tuple(jsonable_row(row.to_dict(exclude=set(exclude))) for row in page),
        )
        if len(page) < EXPORT_PAGE_ROWS:
            return
        after = page[-1].id


async def export_rows(
    org_id: int, db, *, api_key_model: type[OrgAPIKeyMixin] | None = None
) -> AsyncIterator[ExportChunk]:
    """Every row the platform and the application hold for ``org_id``.

    The platform's own, in dependency order, then each registered exporter's.
    Authorization is the caller's: :meth:`OrgService.export_organization` asks
    for an owner before handing this out.
    """
    org = await Organization.objects.using(db).filter(id=org_id).first()
    if org is None:
        return
    yield ExportChunk("organization", (jsonable_row(org.to_dict()),))
    memberships = Membership.objects.using(db).filter(org_id=org_id)
    async for chunk in _pages(memberships, "membership"):
        yield chunk
        # The accounts of the members on this page: who they are.
        ids = [int(row["user_id"]) for row in chunk.rows]
        users = await User.objects.using(db).filter(id__in=ids).order_by("id").all()
        yield ExportChunk(
            "member_account",
            tuple(
                jsonable_row(user.to_dict(include=set(_MEMBER_FIELDS)))
                for user in users
            ),
        )
        membership_ids = [int(row["id"]) for row in chunk.rows]
        async for events in _pages(
            StatusEvent.objects.using(db).filter(
                entity_type=MEMBERSHIP_ENTITY, entity_id__in=membership_ids
            ),
            "membership_status_event",
        ):
            yield events
    async for chunk in _pages(
        OrgInvite.objects.using(db).filter(org_id=org_id), "invitation"
    ):
        yield chunk
    async for chunk in _pages(
        SubscriptionPeriod.objects.using(db).filter(org_id=org_id),
        "subscription_period",
    ):
        yield chunk
    async for chunk in _pages(
        OrgSlugAlias.objects.using(db).filter(org_id=org_id), "slug_alias"
    ):
        yield chunk
    if api_key_model is not None:
        async for chunk in _pages(
            api_key_model.objects.using(db).filter(org_id=org_id),
            "api_key",
            exclude=frozenset({"key_hash"}),
        ):
            yield chunk
    async for chunk in _pages(
        StatusEvent.objects.using(db).filter(entity_type=ORG_ENTITY, entity_id=org_id),
        "organization_status_event",
    ):
        yield chunk
    async for chunk in _pages(
        ActivityEvent.objects.using(db).filter(
            tenant_kind=TenantKind.ORGANIZATION, tenant_id=org_id
        ),
        "activity_event",
    ):
        yield chunk
    for name, exporter in sorted(org_exporters().items()):
        # An application's exporter may hold what it reads from (a cursor, a
        # connection): closing this export mid-way closes it too, now — an
        # ``async for`` alone would leave it to the collector.
        async with aclosing(exporter(org_id, db)) as rows:
            async for chunk in rows:
                if not isinstance(chunk, ExportChunk):
                    raise TypeError(
                        f"organization exporter {name!r} yielded "
                        f"{type(chunk).__name__}; exporters yield ExportChunk"
                    )
                yield chunk
