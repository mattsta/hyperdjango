"""The customer's analytics: its own traffic, what it cost, how it performed.

Organization-scoped: every route is the acting organization's alone
(``Require.org_member()`` and the ``analytics.view`` organization permission,
:data:`PERM_VIEW_ANALYTICS` — carried by the ``buyer`` role and by the
``analyst`` role, which carries nothing else), and every read is filtered by
its organization id before anything else. Reads hit the rollups only
(:mod:`services.marketplace.analytics_read`); the one exception is a single
request's attempts, an indexed read of that request's fact rows.

    GET /api/v1/analytics/usage?from&to&bucket=hour|day&group_by=model,provider,app,key,mode&currency=&series=&cursor&limit
        tokens, requests, amounts and every normalized price per group, per
        currency (money is never mixed); ``series=1`` splits each group per
        bucket. ``key`` reads the per-key grain (day buckets, with ``model``
        only).
    GET /api/v1/analytics/performance?model=&group_by=provider,deployment,app,mode,model,streamed&window=24h|72h|7d&cursor&limit
        latency percentiles and rates of the organization's own traffic
        ("yours") beside the market's numbers for the listings it used
        ("market"); ``app`` groups have no market side, ``deployment`` groups
        no side of the organization's own (its cells do not key one).
    GET /api/v1/analytics/requests/{uid}
        the attempts of one of the organization's requests, as the router
        timed them (the facts live 35 days).
    GET /api/v1/analytics/export?…
        the usage groups as CSV (the platform's CSV renderer), every group.
    GET /portal/analytics
        the same numbers as a page: usage by model, provider and app, the
        cost stack, latency and cache panels, and the unattributed share.

Analytics is not a closed book: a late re-rating moves the bucket of its
request, so a past bucket can change — every answer says so (``note``).
"""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from hyperdjango.clock import utc_now
from hyperdjango.conf import parse_bool
from hyperdjango.currency import UnknownCurrencyError, currency_of
from hyperdjango.database import Database, get_db
from hyperdjango.guard import Require, guard
from hyperdjango.immortal import pin_class
from hyperdjango.orgs import request_has_org_perm, require_org_id
from hyperdjango.request import Request
from hyperdjango.response import Response, content_disposition_attachment
from hyperdjango.rest import CSVRenderer
from hyperdjango.types import JSONValue
from services.marketplace.analytics_disclosure import KAnonymity, market_side_json
from services.marketplace.analytics_read import (
    GRAIN_DIMS,
    NEED_LATENCY,
    NEED_USAGE,
    AnalyticsQueryRefused,
    GroupDim,
    GroupKey,
    RowFilter,
    Window,
    covering,
    dim_names,
    distinct_ids,
    fold_rows,
    group_json,
    latency_json,
    ordered,
    page_groups,
    page_limit,
    parse_bucket,
    parse_group_by,
    prices_json,
    quantiles_json,
    rates_json,
    ratio_text,
    requests_in,
    trailing_window,
    usage_json,
    usage_window,
    window_json,
)
from services.marketplace.market import MarketNotFound
from services.marketplace.models import (
    AttemptTiming,
    CatalogModel,
    Grain,
    InferenceRequest,
    RollupBucket,
)
from services.marketplace.rollups import Measures

PERM_VIEW_ANALYTICS = "analytics.view"
"""The organization permission every customer analytics route requires."""

ANALYST_ROLE = "analyst"
"""The organization role that reads the organization's analytics and does
nothing else."""

MAX_ATTEMPTS_SHOWN = 16
"""The most attempts one request has (the first dispatch and its fallbacks)."""

NOT_CLOSED = (
    "Analytics is not a closed book: a late re-rating moves the bucket of its "
    "request, so a past bucket's amounts can change."
)

_USAGE_BUCKETS = (RollupBucket.HOUR, RollupBucket.DAY)
_PERFORMANCE_DIMS = frozenset(
    {
        GroupDim.MODEL,
        GroupDim.PROVIDER,
        GroupDim.DEPLOYMENT,
        GroupDim.MODE,
        GroupDim.STREAMED,
        GroupDim.APP,
    }
)
# Not streamed: money is the request's, streamed an attempt's, so a usage group
# split by it would hold the tokens in one group and the money in another.
_USAGE_DIMS = (GRAIN_DIMS[Grain.CUSTOMER] | GRAIN_DIMS[Grain.CUSTOMER_KEY]) - {
    GroupDim.STREAMED
}


# ── Queries ──────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class UsageQuery:
    """A usage read, validated: the grain its dimensions need, the window,
    the dimensions, an optional currency, per bucket or not."""

    grain: Grain
    window: Window
    dims: tuple[GroupDim, ...]
    currency: str | None
    series: bool

    def scope(self, org_id: int) -> str:
        """What a page cursor of this read is bound to."""
        dims = ",".join(d.value for d in self.dims)
        return (
            f"analytics.usage:{org_id}:{self.grain.value}:"
            f"{self.window.bucket.value}:{dims}:{self.currency}:{self.series}"
        )


def _currency(raw: str) -> str | None:
    """The ``currency`` filter as the currency authority names it: a code
    :func:`~hyperdjango.currency.currency_of` does not know (``XAU``, a
    withdrawn ``BGN``, ``ZZZ``) is refused by name (400), never read as a
    filter that matches nothing."""
    if not raw:
        return None
    try:
        return currency_of(raw).code
    except UnknownCurrencyError as exc:
        raise AnalyticsQueryRefused(f"currency: {exc}") from None


def usage_query(params: Mapping[str, str], now: datetime) -> UsageQuery:
    """A usage read's parameters, validated (400 by name)."""
    bucket = parse_bucket(params.get("bucket", "day") or "day", _USAGE_BUCKETS)
    dims = parse_group_by(params.get("group_by", ""), _USAGE_DIMS, (GroupDim.MODEL,))
    grain = Grain.CUSTOMER_KEY if GroupDim.KEY in dims else Grain.CUSTOMER
    allowed = GRAIN_DIMS[grain]
    if not set(dims) <= allowed:
        raise AnalyticsQueryRefused(
            "group_by key reads the per-key grain, which keys only: "
            + ", ".join(sorted(d.value for d in allowed))
        )
    if grain is Grain.CUSTOMER_KEY and bucket is not RollupBucket.DAY:
        raise AnalyticsQueryRefused("group_by key is kept at day buckets only")
    window = usage_window(params.get("from", ""), params.get("to", ""), bucket, now)
    try:
        series = parse_bool(params.get("series", ""))
    except ValueError as exc:
        raise AnalyticsQueryRefused(f"series: {exc}") from None
    return UsageQuery(
        grain, window, dims, _currency(params.get("currency", "")), series
    )


async def usage_groups(
    org_id: int, q: UsageQuery, db: Database
) -> dict[GroupKey, Measures]:
    """The organization's rows of the read, folded per group and currency
    (the usage columns only)."""
    return await fold_rows(
        q.grain,
        (q.window,),
        RowFilter(org_id=org_id, currency=q.currency),
        q.dims,
        NEED_USAGE,
        db,
        by_bucket=q.series,
        by_currency=True,
    )


def usage_item(
    key: GroupKey, m: Measures, group: dict[str, JSONValue]
) -> dict[str, JSONValue]:
    """One usage group as the API answers it (``group``: its key, named)."""
    currency = key.currency if key.currency is not None else ""
    return {
        "group": group,
        "usage": usage_json(m),
        "prices": prices_json(m, currency),
        "rates": rates_json(m),
    }


async def usage_page(
    org_id: int, q: UsageQuery, cursor: str, limit: int, db: Database
) -> dict[str, JSONValue]:
    """One page of the organization's usage groups."""
    groups = await usage_groups(org_id, q, db)
    page = page_groups(groups, scope=q.scope(org_id), cursor=cursor, limit=limit)
    names = await dim_names([k for k, _ in page.items], q.dims, db)
    return {
        "window": window_json(q.window),
        "group_by": [d.value for d in q.dims],
        "results": [
            usage_item(k, m, group_json(k, q.dims, names)) for k, m in page.items
        ],
        "next_cursor": page.next_cursor,
        "note": NOT_CLOSED,
    }


def _csv_value(value: JSONValue) -> str | int | None:
    if value is None or isinstance(value, (str, int)):
        return value if not isinstance(value, bool) else int(value)
    return str(value)


async def usage_csv(org_id: int, q: UsageQuery, db: Database) -> bytes:
    """Every usage group of the read as CSV rows: the group, the counts, the
    tokens, the money and the blended prices, one currency per row."""
    groups = await usage_groups(org_id, q, db)
    listed = ordered(groups)
    names = await dim_names([k for k, _ in listed], q.dims, db)
    rows: list[dict[str, str | int | None]] = []
    for key, m in listed:
        currency = key.currency if key.currency is not None else ""
        group = group_json(key, q.dims, names)
        usage = usage_json(m)
        prices = prices_json(m, currency)
        row: dict[str, str | int | None] = {
            "bucket_start": "" if key.start is None else key.start.isoformat(),
            "currency": currency,
            "other": int(key.other),
        }
        for dim in q.dims:
            row[dim.value] = _csv_value(group.get(dim.value))
        row["requests"] = m.requests
        row["attempts"] = m.attempts
        row["failed"] = m.failed
        row["timed_out"] = m.timed_out
        row["input_tokens"] = m.input_total
        row["cache_read_tokens"] = m.cache_read
        row["cache_write_tokens"] = m.cache_write
        row["output_tokens"] = m.out_gen
        row["reasoning_tokens"] = m.reasoning
        row["amount"] = _csv_value(usage["amount"])
        row["list_amount"] = _csv_value(usage["list_amount"])
        row["all_in_per_million"] = _csv_value(prices["all_in_per_million"])
        row["average_request_cost"] = _csv_value(prices["average_request_cost"])
        rows.append(row)
    return CSVRenderer().render(rows)


@dataclass(frozen=True, slots=True)
class PerformanceQuery:
    """A performance read, validated."""

    window: Window
    dims: tuple[GroupDim, ...]
    model_id: int | None

    def scope(self, org_id: int) -> str:
        dims = ",".join(d.value for d in self.dims)
        return f"analytics.performance:{org_id}:{dims}:{self.model_id}"


async def performance_query(
    params: Mapping[str, str], now: datetime, db: Database
) -> PerformanceQuery:
    """A performance read's parameters, validated (400 by name; 404 for a
    model the catalog does not have)."""
    dims = parse_group_by(
        params.get("group_by", ""),
        _PERFORMANCE_DIMS,
        (GroupDim.PROVIDER,),
    )
    if GroupDim.APP in dims and GroupDim.DEPLOYMENT in dims:
        raise AnalyticsQueryRefused(
            "group_by app and deployment together: the organization's own cells "
            "do not key a deployment and the market's do not key an app"
        )
    window = trailing_window(params.get("window", ""), now)
    slug = params.get("model", "")
    model_id: int | None = None
    if slug:
        model = await CatalogModel.objects.using(db).filter(slug=slug).first()
        if model is None:
            raise MarketNotFound(f"model {slug} is not in the catalog")
        model_id = model.id
    return PerformanceQuery(window, dims, model_id)


def _own_side(m: Measures | None) -> JSONValue:
    if m is None:
        return None
    return {"latency": latency_json(m), "rates": rates_json(m)}


def _market_side(
    key: GroupKey,
    market: Mapping[GroupKey, Measures],
    yours: Mapping[GroupKey, Measures],
    own_total: int,
    org_id: int,
    k: KAnonymity,
) -> JSONValue:
    """The market's side of one group, as this organization may read it:
    measured on the OTHER customers (the market less the most this
    organization can have put in it — its own group where its cells key
    one, else all its requests in the window), and disclosed as the
    disclosure authority writes it."""
    m = market.get(key)
    if m is None:
        return None
    own = yours.get(key)
    own_requests = own.requests if own is not None else own_total
    return market_side_json(m, own_requests, org_id, k)


async def performance_page(
    org_id: int,
    q: PerformanceQuery,
    cursor: str,
    limit: int,
    k: KAnonymity,
    db: Database,
) -> dict[str, JSONValue]:
    """The organization's own latency and rates per group ("yours"), beside
    the market's for the listings it used in the window ("market") — the
    market side only as :mod:`~services.marketplace.analytics_disclosure`
    lets another customer's traffic be read: withheld unless the other
    customers in it pass k-anonymity, and then as bands and rounded rates,
    so "market − yours" never describes a competitor."""
    windows = covering(q.window)
    own_filter = RowFilter(org_id=org_id, model_id=q.model_id)
    yours: dict[GroupKey, Measures] = {}
    if GroupDim.DEPLOYMENT not in q.dims:
        yours = await fold_rows(
            Grain.CUSTOMER,
            windows,
            own_filter,
            q.dims,
            NEED_LATENCY,
            db,
            by_currency=False,
        )
    market: dict[GroupKey, Measures] = {}
    own_total = 0
    if GroupDim.APP not in q.dims:
        used = await distinct_ids(
            Grain.CUSTOMER, q.window, own_filter, GroupDim.LISTING, db
        )
        market = await fold_rows(
            Grain.MARKET,
            windows,
            RowFilter(model_id=q.model_id, listing_ids=used),
            q.dims,
            NEED_LATENCY,
            db,
            by_currency=False,
        )
        own_total = await requests_in(Grain.CUSTOMER, q.window, own_filter, db)
    union: dict[GroupKey, Measures] = {key: Measures() for key in (*yours, *market)}
    page = page_groups(union, scope=q.scope(org_id), cursor=cursor, limit=limit)
    names = await dim_names([key for key, _ in page.items], q.dims, db)
    return {
        "window": window_json(q.window),
        "group_by": [d.value for d in q.dims],
        "results": [
            {
                "group": group_json(key, q.dims, names),
                "yours": _own_side(yours.get(key)),
                "market": _market_side(key, market, yours, own_total, org_id, k),
            }
            for key, _ in page.items
        ],
        "next_cursor": page.next_cursor,
        "disclosure": k.disclosure(),
    }


def _attempt_json(row: AttemptTiming) -> dict[str, JSONValue]:
    return {
        "attempt_no": row.attempt_no,
        "observed_at": row.observed_at.isoformat(),
        "outcome": row.outcome.value,
        "error_class": row.error_class.value,
        "upstream_status": row.upstream_status,
        "streamed": row.streamed,
        "client_cancelled": row.client_cancelled,
        "queue_us": row.queue_us,
        "route_us": row.route_us,
        "ttfb_us": row.ttfb_us,
        "ttft_us": row.ttft_us,
        "ttft_content_us": row.ttft_content_us,
        "e2e_us": row.e2e_us,
        "client_e2e_us": row.client_e2e_us,
        "input_tokens": row.input_total,
        "cache_read_tokens": row.cache_read,
        "cache_write_tokens": row.cache_write,
        "output_tokens": row.out_gen,
        "content_output_tokens": row.content_out,
        "reasoning_tokens": row.reasoning,
        "characters": row.characters,
        "itl_us": None if row.itl is None else quantiles_json(row.itl),
    }


async def request_attempts(org_id: int, uid: str, db: Database) -> dict[str, JSONValue]:
    """The attempts of one of the organization's requests. Another
    organization's request is the 404 of one that does not exist."""
    request = (
        await InferenceRequest.objects.using(db).filter(uid=uid, org_id=org_id).first()
    )
    if request is None:
        raise MarketNotFound(f"request {uid} does not exist")
    rows = (
        await AttemptTiming.objects.using(db)
        .filter(request_id=request.id)
        .order_by("attempt_no")
        .limit(MAX_ATTEMPTS_SHOWN)
        .all()
    )
    return {
        "request_id": uid,
        "attempts": [_attempt_json(row) for row in rows],
    }


# ── The page ─────────────────────────────────────────────────────────────────


PORTAL_TOP = 50
"""How many groups each portal panel shows."""


def _unattributed_share(groups: Mapping[GroupKey, Measures]) -> str | None:
    """The share of the organization's requests no application was named
    for (the app dimension first in each key; ``other`` cells excluded)."""
    total = 0
    unattributed = 0
    for key, m in groups.items():
        total += m.requests
        if not key.other and key.values[0] is None:
            unattributed += m.requests
    return ratio_text(unattributed, total)


async def portal_context(
    org_id: int, now: datetime, db: Database
) -> dict[str, JSONValue]:
    """What ``/portal/analytics`` shows: the last 30 days by model and
    provider (the cost stack, the cache panel), by application (and the
    unattributed share), and the last 24 hours' latency by provider."""
    by_model = UsageQuery(
        Grain.CUSTOMER,
        usage_window("", "", RollupBucket.DAY, now),
        (GroupDim.MODEL, GroupDim.PROVIDER),
        None,
        False,
    )
    by_app = UsageQuery(Grain.CUSTOMER, by_model.window, (GroupDim.APP,), None, False)
    usage = await usage_page(org_id, by_model, "", PORTAL_TOP, db)
    apps = await usage_page(org_id, by_app, "", PORTAL_TOP, db)
    performance = await performance_page(
        org_id,
        PerformanceQuery(trailing_window("24h", now), (GroupDim.PROVIDER,), None),
        "",
        PORTAL_TOP,
        KAnonymity.from_settings(),
        db,
    )
    return {
        "usage": usage,
        "apps": apps,
        "performance": performance,
        "unattributed_share": _unattributed_share(
            await usage_groups(org_id, by_app, db)
        ),
        "note": NOT_CLOSED,
    }


# ── Routes ───────────────────────────────────────────────────────────────────


type PageRenderer = Callable[[Request, str, dict[str, JSONValue]], Response]


def _params(request: Request, names: Sequence[str]) -> dict[str, str]:
    return {name: request.query(name, "") for name in names}


_USAGE_PARAMS = ("from", "to", "bucket", "group_by", "currency", "series")
_PERFORMANCE_PARAMS = ("model", "group_by", "window")


def install_customer_analytics(app, render_page: PageRenderer, login_path: str) -> None:
    """Register the customer analytics routes and the portal page on
    ``app``."""
    api = (Require.org_member(), Require.org_permission(PERM_VIEW_ANALYTICS))
    page = (
        Require.authenticated(redirect_url=login_path),
        Require.org_member(),
        Require.org_permission(PERM_VIEW_ANALYTICS),
    )

    @app.context_processor
    def _analytics_nav(request) -> dict[str, bool]:
        """Whether the portal's navigation offers the analytics page (its
        guard decides again)."""
        user = request.user
        return {
            "can_view_analytics": user is not None
            and user.is_authenticated
            and request_has_org_perm(request, PERM_VIEW_ANALYTICS)
        }

    @app.get("/api/v1/analytics/usage")
    @guard(*api)
    async def api_analytics_usage(request):
        """The organization's usage and prices per group (per currency),
        keyset-paged."""
        q = usage_query(_params(request, _USAGE_PARAMS), utc_now())
        return await usage_page(
            require_org_id(),
            q,
            request.query("cursor", ""),
            page_limit(request.query("limit", "")),
            get_db(),
        )

    @app.get("/api/v1/analytics/performance")
    @guard(*api)
    async def api_analytics_performance(request):
        """The organization's latency and rates beside the market's,
        keyset-paged."""
        db = get_db()
        q = await performance_query(
            _params(request, _PERFORMANCE_PARAMS), utc_now(), db
        )
        return await performance_page(
            require_org_id(),
            q,
            request.query("cursor", ""),
            page_limit(request.query("limit", "")),
            KAnonymity.from_settings(),
            db,
        )

    @app.get("/api/v1/analytics/requests/{uid}")
    @guard(*api)
    async def api_analytics_request(request, uid: str):
        """The attempts of one of the organization's requests, as timed."""
        return await request_attempts(require_org_id(), uid, get_db())

    @app.get("/api/v1/analytics/export")
    @guard(*api)
    async def api_analytics_export(request):
        """Every usage group of the read as CSV."""
        q = usage_query(_params(request, _USAGE_PARAMS), utc_now())
        body = await usage_csv(require_org_id(), q, get_db())
        response = Response(body=body, content_type="text/csv; charset=utf-8")
        response.headers["content-disposition"] = content_disposition_attachment(
            "analytics-usage.csv"
        )
        response.headers["x-content-type-options"] = "nosniff"
        response.headers["cache-control"] = "no-store, private, max-age=0"
        return response

    @app.get("/portal/analytics")
    @guard(*page)
    async def portal_analytics(request):
        """The organization's analytics page."""
        return render_page(
            request,
            "portal/analytics.html",
            await portal_context(require_org_id(), utc_now(), get_db()),
        )


for _cls in (UsageQuery, PerformanceQuery):
    pin_class(_cls)
