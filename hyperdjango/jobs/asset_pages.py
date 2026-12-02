"""The asset catalog on the jobs front: pages, fragments and the ``/api/assets`` routes.

:func:`install_asset_routes` is called by
:func:`hyperdjango.jobs.web_admin.install_web_admin` with its page and fragment
renderers, so the catalog is behind the same sign-in and RBAC as every other
admin route (:mod:`hyperdjango.jobs.access`):

    GET  /assets                         the catalog (jobs.view)
    GET  /assets/{key}                   one asset: lineage, history, checks,
                                         partition grid, why it ran (jobs.view);
                                         materialize / backfill forms (jobs.operate)
    GET  /api/assets                     the catalog (JSON, or ?format=html)
    GET  /api/assets/{key}               one asset (JSON, or ?format=html)
    GET  /api/assets/{key}/lineage       up and down the graph
    GET  /api/assets/{key}/events        its materializations and observations
    GET  /api/assets/{key}/events/{id}/value
                                         one event's value whole, a stored one
                                         read back through the event (404
                                         missing, 409 changed)
    GET  /api/assets/{key}/partitions    one page of partitions with statuses
    GET  /api/assets/{key}/checks        its check answers
    GET  /api/asset-freshness-misses     freshness misses
    POST /api/assets/materialize         one run materializing a selection (jobs.operate)
    POST /api/assets/backfills           a backfill over partitions (jobs.operate)
    POST /api/assets/{key}/observations  an observation of an asset (jobs.operate)
    POST /api/asset-partitions/{name}    keys added to a dynamic set (jobs.operate)

Every acting route is an unsafe method on the session cookie, so the web
stack's CSRF check applies; an API key's owner acts with its scopes. A
refused selection, key or partition is the unified 400 naming why, an unknown
asset the 404.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from datetime import datetime
from typing import Final

from hyperdjango import HyperApp, Response
from hyperdjango.audit import actor_of
from hyperdjango.body import QueryParams
from hyperdjango.enums import StrEnum
from hyperdjango.exceptions import HTTPException
from hyperdjango.guard import GuardRequirement, guard
from hyperdjango.keyset import CURSOR_MAX_LENGTH
from hyperdjango.limits import PageLimit, PageOffset, bounded_row_id
from hyperdjango.models import row_id_ceiling
from hyperdjango.request import Request
from hyperdjango.types import JSONValue
from hyperdjango.validation.core import BaseModel
from hyperdjango.validation.core.fields import Field as VField

from .admin_api import AdminAPI
from .asset_catalog import AssetEventNotFound
from .asset_partitions import DIMENSION_NAME, PartitionKeyRefused
from .asset_runs import MAX_BACKFILL_PARTITIONS, MaterializationRefused
from .asset_store import MAX_DYNAMIC_KEYS_PER_ADD, AssetNotDeclared
from .enqueue_rules import ASSET_KEY
from .models import AssetEvent
from .stored_results import StoredResultCorrupt, StoredResultMissing

#: The largest event id a route may name: the key column's own range.
EVENT_ID_CEILING: Final = row_id_ceiling(AssetEvent)
#: The longest partition key (``asset_partitions.PARTITION_KEY``, a multi
#: key's parts joined).
MAX_PARTITION_KEY_LENGTH: Final = 1024
#: The most assets one materialization or backfill selects.
MAX_SELECTION: Final = 256


class Answer(StrEnum):
    """What a catalog read answers with: JSON, or the htmx fragment for it."""

    JSON = "json"
    HTML = "html"


class AssetsQuery(QueryParams):
    """``GET /api/assets``: a group, only the stale or unfresh, the format."""

    group: str | None = VField(default=None, max_length=255)
    stale: bool = False
    unfresh: bool = False
    format: Answer = VField(default=Answer.JSON)


class AssetQuery(QueryParams):
    """``GET /api/assets/{key}``: the format, and how many newest events,
    decisions and misses it carries."""

    format: Answer = VField(default=Answer.JSON)
    limit: PageLimit = 20


class LineageQuery(QueryParams):
    upstream: bool = True
    downstream: bool = True


class EventsQuery(QueryParams):
    """``GET /api/assets/{key}/events``: one partition's, continued by
    ``cursor`` (the previous page's ``next_cursor``), at most ``limit``."""

    partition: str | None = VField(default=None, max_length=MAX_PARTITION_KEY_LENGTH)
    cursor: str | None = VField(default=None, max_length=CURSOR_MAX_LENGTH)
    limit: PageLimit = 50


class PartitionsQuery(QueryParams):
    """``GET /api/assets/{key}/partitions``: a page, newest first."""

    offset: PageOffset = 0
    limit: PageLimit = 100
    format: Answer = VField(default=Answer.JSON)


class ChecksQuery(QueryParams):
    check: str | None = VField(default=None, max_length=128)
    limit: PageLimit = 50


class MissesQuery(QueryParams):
    """``GET /api/asset-freshness-misses``: one asset's, at most ``limit``;
    JSON whatever ``format`` asks (no fragment renders them)."""

    key: str | None = VField(default=None, max_length=128)
    limit: PageLimit = 50
    format: Answer = VField(default=Answer.JSON)


class MaterializeIn(BaseModel):
    """``POST /api/assets/materialize``: the selection and its partition."""

    model_config = {"extra": "forbid"}

    keys: list[str] = VField(min_length=1, max_length=MAX_SELECTION)
    partition: str | None = VField(default=None, max_length=MAX_PARTITION_KEY_LENGTH)


class AssetBackfillIn(BaseModel):
    """``POST /api/assets/backfills``: the selection, its partitions -- a
    range (ISO 8601 instants with offsets), a list, or neither (every one)
    -- how many runs may be live, and which partitions it materializes."""

    model_config = {"extra": "forbid"}

    keys: list[str] = VField(min_length=1, max_length=MAX_SELECTION)
    start: str | None = VField(default=None, max_length=64)
    end: str | None = VField(default=None, max_length=64)
    partitions: list[str] | None = VField(
        default=None, max_length=MAX_BACKFILL_PARTITIONS
    )
    max_active_runs: int = VField(default=1, ge=1, le=10_000)
    missing_only: bool = False
    stale_only: bool = False


class ObserveIn(BaseModel):
    """``POST /api/assets/{key}/observations``: the partition seen, its data
    version, what was seen."""

    model_config = {"extra": "forbid"}

    partition: str | None = VField(default=None, max_length=MAX_PARTITION_KEY_LENGTH)
    data_version: str | None = VField(default=None, max_length=1024)
    metadata: dict[str, JSONValue] = VField(default_factory=dict)


class DynamicPartitionsIn(BaseModel):
    """``POST /api/asset-partitions/{name}``: the keys to add."""

    model_config = {"extra": "forbid"}

    keys: list[str] = VField(min_length=1, max_length=MAX_DYNAMIC_KEYS_PER_ADD)


def _key_in_range(key: str) -> str:
    """The ``{key}`` segment, or the unified 400 when it is no asset key."""
    if ASSET_KEY.match(key) is None:
        raise HTTPException(
            400,
            f"{key[:64]!r} is no asset key",
            errors={"key": ["an asset key is 1-128 letters, digits, '_' or '-'"]},
        )
    return key


#: What a refused asset verb answers with: 404 for an unknown asset, 400 for
#: everything refused by name.
_REFUSED: Final = (MaterializationRefused, PartitionKeyRefused, ValueError)


#: One request's AdminAPI, in its transaction (web_admin.admin_api, bound).
type ApiOpener = Callable[[], AbstractAsyncContextManager[AdminAPI]]
#: A page rendered in the admin shell: (request, template, title, **context).
type PageRenderer = Callable[..., Response]
#: A packaged fragment: (template, **context).
type FragmentRenderer = Callable[..., Response]


def install_asset_routes(
    app: HyperApp,
    *,
    admin_api: ApiOpener,
    page: PageRenderer,
    fragment: FragmentRenderer,
    can_operate: Callable[[Request], bool],
    instant_field: Callable[[str, str], datetime],
    read: tuple[GuardRequirement, ...],
    act: tuple[GuardRequirement, ...],
    page_guard: tuple[GuardRequirement, ...],
) -> None:
    """Put the catalog's pages and ``/api/assets`` routes on ``app`` (see the
    module docstring); ``admin_api()`` opens one request's AdminAPI (its
    transaction and statement bound), ``page``/``fragment`` render, and the
    three guards are web_admin's READ, ACT and PAGE."""

    async def refused[T](act_on: Callable[[AdminAPI], Awaitable[T]]) -> Response | T:
        """``act_on`` in one request's AdminAPI, or the answer to its refusal:
        404 for an unknown asset, 400 for what it refuses by name."""
        try:
            async with admin_api() as api:
                return await act_on(api)
        except AssetNotDeclared as missing:
            return Response.error(404, str(missing))
        except LookupError as missing:
            return Response.error(404, str(missing))
        except _REFUSED as refusal:
            return Response.error(400, str(refusal))

    @app.get("/api/assets")
    @guard(*read)
    async def assets_list(request: Request, q: AssetsQuery) -> Response:
        """The catalog (JSON, or the catalog page's fragment)."""
        async with admin_api() as api:
            summaries = await api.list_assets(
                group=q.group, stale_only=q.stale, unfresh_only=q.unfresh
            )
        if q.format is Answer.HTML:
            return fragment("fragments/assets_table.html", assets=summaries)
        return Response.json([s.to_json() for s in summaries])

    @app.get("/api/assets/{key}")
    @guard(*read)
    async def asset_get(request: Request, key: str, q: AssetQuery) -> Response:
        """One asset whole (JSON, or the asset page's detail fragment)."""
        key = _key_in_range(key)
        try:
            async with admin_api() as api:
                detail = await api.asset_detail(key, limit=q.limit)
        except AssetNotDeclared as missing:
            raise HTTPException(404, str(missing)) from missing
        if q.format is Answer.HTML:
            return fragment(
                "fragments/asset_detail.html",
                detail=detail,
                can_operate=can_operate(request),
            )
        return Response.json(detail.to_json())

    @app.get("/api/assets/{key}/lineage")
    @guard(*read)
    async def asset_lineage(request: Request, key: str, q: LineageQuery) -> Response:
        key = _key_in_range(key)
        try:
            async with admin_api() as api:
                found = await api.asset_lineage(
                    key, upstream=q.upstream, downstream=q.downstream
                )
        except AssetNotDeclared as missing:
            raise HTTPException(404, str(missing)) from missing
        return Response.json(found.to_json())

    @app.get("/api/assets/{key}/events")
    @guard(*read)
    async def asset_events(request: Request, key: str, q: EventsQuery) -> Response:
        """One keyset page of the asset's events, newest first:
        ``{"results": [...], "next_cursor"}``, ``?cursor=`` the previous
        page's ``next_cursor`` (signed for this asset and partition)."""
        key = _key_in_range(key)
        async with admin_api() as api:
            page = await api.asset_events(
                key, partition=q.partition, cursor=q.cursor, limit=q.limit
            )
        return Response.json(page.to_json())

    @app.get("/api/assets/{key}/events/{event_id:int}/value")
    @guard(*read)
    async def asset_event_value(request: Request, key: str, event_id: int) -> Response:
        """The event's value as its materializer built it: a stored value
        read from its store and checked against its size and SHA-256 (a
        missing object 404, a changed one 409), an inline one as it is.
        Read through the EVENT, which holds its stored value after job
        retention deleted the job that wrote it. An event that is not the
        asset's is the 404."""
        key = _key_in_range(key)
        event_id = bounded_row_id(event_id, name="event_id", hi=EVENT_ID_CEILING, lo=0)
        try:
            async with admin_api() as api:
                value = await api.asset_event_value(key, event_id)
        except (AssetEventNotFound, StoredResultMissing) as missing:
            return Response.error(404, str(missing))
        except StoredResultCorrupt as corrupt:
            return Response.error(409, str(corrupt))
        return Response.json(value)

    @app.get("/api/assets/{key}/partitions")
    @guard(*read)
    async def asset_partitions(
        request: Request, key: str, q: PartitionsQuery
    ) -> Response:
        """One page of partitions, newest first, each with its status (JSON,
        or the asset page's partition grid)."""
        key = _key_in_range(key)
        try:
            async with admin_api() as api:
                found = await api.asset_partitions(key, offset=q.offset, limit=q.limit)
        except AssetNotDeclared as missing:
            raise HTTPException(404, str(missing)) from missing
        if q.format is Answer.HTML:
            return fragment(
                "fragments/asset_partitions.html",
                page=found,
                can_operate=can_operate(request),
            )
        return Response.json(found.to_json())

    @app.get("/api/assets/{key}/checks")
    @guard(*read)
    async def asset_checks(request: Request, key: str, q: ChecksQuery) -> Response:
        key = _key_in_range(key)
        async with admin_api() as api:
            results = await api.asset_check_results(key, check=q.check, limit=q.limit)
        return Response.json([r.to_json() for r in results])

    @app.get("/api/asset-freshness-misses")
    @guard(*read)
    async def asset_freshness_misses(request: Request, q: MissesQuery) -> Response:
        async with admin_api() as api:
            misses = await api.freshness_misses(q.key, limit=q.limit)
        return Response.json([m.to_json() for m in misses])

    @app.post("/api/assets/materialize")
    @guard(*act)
    async def assets_materialize(request: Request, body: MaterializeIn) -> Response:
        """One run materializing the selection (``assets materialize``): 201
        with ``{dag_id, keys, partition}``, 404 for an undeclared asset, 400
        for a selection or partition it refuses."""
        keys = [_key_in_range(key) for key in body.keys]
        outcome = await refused(
            lambda api: api.materialize_assets(keys, partition=body.partition)
        )
        if isinstance(outcome, Response):
            return outcome
        return Response.json(outcome, status=201)

    @app.post("/api/assets/backfills")
    @guard(*act)
    async def assets_backfill(request: Request, body: AssetBackfillIn) -> Response:
        """A backfill over the selection's partitions (``assets backfill``):
        201 with the backfill and its progress."""
        keys = [_key_in_range(key) for key in body.keys]
        start = None if body.start is None else instant_field("start", body.start)
        end = None if body.end is None else instant_field("end", body.end)
        outcome = await refused(
            lambda api: api.backfill_assets(
                keys,
                max_active_runs=body.max_active_runs,
                start=start,
                end=end,
                partitions=body.partitions,
                missing_only=body.missing_only,
                stale_only=body.stale_only,
                created_by=actor_of(request),
            )
        )
        if isinstance(outcome, Response):
            return outcome
        return Response.json(outcome, status=201)

    @app.post("/api/assets/{key}/observations")
    @guard(*act)
    async def asset_observe(request: Request, key: str, body: ObserveIn) -> Response:
        """An observation of an asset produced elsewhere (``assets observe``):
        201 with ``{event_id}``."""
        key = _key_in_range(key)
        outcome = await refused(
            lambda api: api.observe_asset(
                key,
                partition=body.partition,
                data_version=body.data_version,
                metadata=dict(body.metadata),
            )
        )
        if isinstance(outcome, Response):
            return outcome
        return Response.json({"asset": key, "event_id": outcome}, status=201)

    @app.post("/api/asset-partitions/{name}")
    @guard(*act)
    async def asset_partitions_add(
        request: Request, name: str, body: DynamicPartitionsIn
    ) -> Response:
        """Keys added to a dynamic partitions set (``assets add-partitions``):
        ``{name, added}`` (the keys that were not there)."""
        if DIMENSION_NAME.match(name) is None:
            raise HTTPException(
                400,
                f"{name[:64]!r} is no dynamic partitions name",
                errors={"name": ["1-63 letters, digits, '_' or '-'"]},
            )
        outcome = await refused(lambda api: api.add_dynamic_partitions(name, body.keys))
        if isinstance(outcome, Response):
            return outcome
        return Response.json({"name": name, "added": outcome})

    @app.get("/assets")
    @guard(*page_guard)
    async def assets_page(request: Request) -> Response:
        """The catalog."""
        return page(request, "assets.html", "Assets")

    @app.get("/assets/{key}")
    @guard(*page_guard)
    async def asset_page(request: Request, key: str) -> Response:
        """One asset: its detail, its partition grid, and (an operator) the
        materialize and backfill forms."""
        key = _key_in_range(key)
        try:
            async with admin_api() as api:
                detail = await api.asset_detail(key, limit=1)
        except AssetNotDeclared as missing:
            raise HTTPException(404, str(missing)) from missing
        return page(
            request,
            "asset.html",
            f"Asset {key}",
            asset=detail.summary,
            can_operate=can_operate(request),
        )


__all__ = [
    "AssetBackfillIn",
    "AssetsQuery",
    "DynamicPartitionsIn",
    "MaterializeIn",
    "ObserveIn",
    "install_asset_routes",
]
