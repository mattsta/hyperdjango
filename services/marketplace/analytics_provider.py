"""The provider's analytics: how its own listings performed and sold.

Guarded like the rest of the provider's pages (the publisher permission
of the acting organization, :func:`install_provider_analytics`'s
``publish_permission``), and scoped to the provider the organization is:
every read is the market grain filtered by its own provider id, so another
provider's cells are never read.

    GET /api/provider/analytics?window=24h|72h|7d&group_by=model,listing,deployment,mode,tier&cursor&limit
        per group (per currency, since sales show): latency percentiles with
        their counts, rates, tokens and the amount customers paid; the
        customers behind it as a COUNT (distinct organizations, "at least
        32" past the saturated set) — never an organization, an application
        or a key; and its rank among the providers of each model it served
        (position and how many, by p50 end-to-end latency) — peers never
        named, and only peers whose listing the public page would show (a
        publicly disclosed offer), so a listing sold only to named
        customers is neither ranked against nor counted.
    GET /portal/provider/analytics
        the same as a page.

Reads hit the rollups only (:mod:`services.marketplace.analytics_read`), at
the coarsest buckets that tile the window, the columns each part prints;
the ranks read one sketch of the public listings of the models served —
never the whole market.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from fractions import Fraction

from hyperdjango.clock import utc_now
from hyperdjango.database import Database, get_db
from hyperdjango.guard import Require, guard
from hyperdjango.immortal import pin_class
from hyperdjango.orgs import require_org_id
from hyperdjango.request import Request
from hyperdjango.response import Response
from hyperdjango.types import JSONValue
from services.marketplace.analytics_public import public_offers
from services.marketplace.analytics_read import (
    GRAIN_DIMS,
    NEED_PROVIDER,
    GroupDim,
    GroupKey,
    Need,
    RowFilter,
    Sketch,
    Window,
    covering,
    dim_names,
    distinct_ids,
    fold_rows,
    group_json,
    latency_json,
    page_groups,
    page_limit,
    parse_group_by,
    rates_json,
    trailing_window,
    usage_json,
    window_json,
)
from services.marketplace.market import provider_for_org
from services.marketplace.models import ORGS_SATURATE, Grain
from services.marketplace.rollups import Measures

_DEFAULT_DIMS = (GroupDim.MODEL, GroupDim.DEPLOYMENT)
_HALF = Fraction(1, 2)


@dataclass(frozen=True, slots=True)
class ProviderQuery:
    """A provider analytics read, validated."""

    window: Window
    dims: tuple[GroupDim, ...]

    def scope(self, provider_id: int) -> str:
        dims = ",".join(d.value for d in self.dims)
        return f"analytics.provider:{provider_id}:{dims}"


def provider_query(params: Mapping[str, str], now: datetime) -> ProviderQuery:
    """The read's parameters, validated (400 by name)."""
    dims = parse_group_by(
        params.get("group_by", ""),
        # Not streamed: the page shows money, which is the request's, and
        # streamed is an attempt's — a group split by it would part them.
        GRAIN_DIMS[Grain.MARKET] - {GroupDim.PROVIDER, GroupDim.STREAMED},
        _DEFAULT_DIMS,
    )
    return ProviderQuery(trailing_window(params.get("window", ""), now), dims)


def customers_json(m: Measures) -> dict[str, JSONValue]:
    """How many customers a group's traffic came from — a count, never who;
    past the saturated set it says only "at least"."""
    count = len(m.orgs)
    return {"count": count, "at_least": count >= ORGS_SATURATE}


@dataclass(frozen=True, slots=True)
class Rank:
    """Where a provider stands among the providers of one model: its
    position (1 = fastest p50 end-to-end) and how many were ranked."""

    model_id: int
    position: int
    of: int


def ranks(
    own_provider_id: int,
    own_by_model: Mapping[GroupKey, Measures],
    peers_by_model_provider: Mapping[GroupKey, Measures],
) -> list[Rank]:
    """Per model the provider served, its position (ties share the better
    one) by p50 end-to-end latency — its OWN traffic of the model
    (``own_by_model``, keyed ``(model,)``) — among the OTHER providers of
    the model whose traffic is public: their listings with a publicly
    disclosed offer (``peers_by_model_provider``, keyed ``(model,
    provider)``). A listing sold only through allow-rule offers is never
    counted, so a provider learns nothing of a competitor the public page
    would not show — not even that it exists."""
    peers: dict[int, list[int]] = {}
    for key, m in peers_by_model_provider.items():
        model_id, provider_id = key.values
        if (
            not isinstance(model_id, int)
            or not isinstance(provider_id, int)
            or provider_id == own_provider_id
        ):
            continue
        p50 = m.h_e2e.quantile(_HALF)
        if p50 is not None:
            peers.setdefault(model_id, []).append(p50)
    out: list[Rank] = []
    for key, m in sorted(own_by_model.items(), key=lambda kv: str(kv[0].values)):
        model_id = key.values[0]
        own = m.h_e2e.quantile(_HALF)
        if not isinstance(model_id, int) or own is None:
            continue
        others = peers.get(model_id, [])
        position = 1 + sum(1 for p50 in others if p50 < own)
        out.append(Rank(model_id, position, len(others) + 1))
    return sorted(out, key=lambda r: r.model_id)


NEED_RANK = Need(counts=False, sketches=frozenset({Sketch.E2E}))
"""What a rank reads: the end-to-end sketch only."""


async def provider_ranks(
    provider_id: int, window: Window, now: datetime, db: Database
) -> list[Rank]:
    """The provider's rank per model it served in ``window``, among the
    public listings of those models (:func:`ranks`) — read at the coarsest
    buckets, the end-to-end sketch only, grouped as it arrives."""
    windows = covering(window)
    own_filter = RowFilter(provider_id=provider_id)
    models = await distinct_ids(Grain.MARKET, window, own_filter, GroupDim.MODEL, db)
    if not models:
        return []
    own = await fold_rows(
        Grain.MARKET,
        windows,
        own_filter,
        (GroupDim.MODEL,),
        NEED_RANK,
        db,
        by_currency=False,
    )
    public = tuple(sorted({o.listing_id for o in await public_offers(models, now, db)}))
    peers = await fold_rows(
        Grain.MARKET,
        windows,
        RowFilter(listing_ids=public),
        (GroupDim.MODEL, GroupDim.PROVIDER),
        NEED_RANK,
        db,
        by_currency=False,
    )
    return ranks(provider_id, own, peers)


async def provider_page(
    provider_id: int,
    q: ProviderQuery,
    cursor: str,
    limit: int,
    now: datetime,
    db: Database,
) -> dict[str, JSONValue]:
    """One page of the provider's own groups, and its ranks."""
    groups = await fold_rows(
        Grain.MARKET,
        covering(q.window),
        RowFilter(provider_id=provider_id),
        q.dims,
        NEED_PROVIDER,
        db,
        by_currency=True,
    )
    page = page_groups(groups, scope=q.scope(provider_id), cursor=cursor, limit=limit)
    names = await dim_names([k for k, _ in page.items], q.dims, db)
    rank_dims = (GroupDim.MODEL, GroupDim.PROVIDER)
    standing = await provider_ranks(provider_id, q.window, now, db)
    rank_names = await dim_names(
        [GroupKey(None, None, False, (r.model_id, None)) for r in standing],
        rank_dims,
        db,
    )
    return {
        "window": window_json(q.window),
        "group_by": [d.value for d in q.dims],
        "results": [
            {
                "group": group_json(key, q.dims, names),
                "latency": latency_json(m),
                "rates": rates_json(m),
                "usage": usage_json(m),
                "customers": customers_json(m),
            }
            for key, m in page.items
        ],
        "next_cursor": page.next_cursor,
        "ranks": [
            {
                "model": rank_names.models.get(r.model_id, str(r.model_id)),
                "by": "p50_e2e_us",
                "position": r.position,
                "of": r.of,
            }
            for r in standing
        ],
    }


type PageRenderer = Callable[[Request, str, dict[str, JSONValue]], Response]


def install_provider_analytics(
    app, render_page: PageRenderer, login_path: str, publish_permission: str
) -> None:
    """Register the provider analytics route and page on ``app``."""
    api = (Require.org_member(), Require.org_permission(publish_permission))
    page = (
        Require.authenticated(redirect_url=login_path),
        Require.org_member(),
        Require.org_permission(publish_permission),
    )

    async def answer(request) -> dict[str, JSONValue]:
        db = get_db()
        provider = await provider_for_org(require_org_id(), db, selling=False)
        now = utc_now()
        q = provider_query(
            {
                "window": request.query("window", ""),
                "group_by": request.query("group_by", ""),
            },
            now,
        )
        return await provider_page(
            provider.id,
            q,
            request.query("cursor", ""),
            page_limit(request.query("limit", "")),
            now,
            db,
        )

    @app.get("/api/provider/analytics")
    @guard(*api)
    async def api_provider_analytics(request):
        """The provider's own listings: latency, rates, sales and customers
        counted, and its rank per model — keyset-paged."""
        return await answer(request)

    @app.get("/portal/provider/analytics")
    @guard(*page)
    async def portal_provider_analytics(request):
        """The provider's analytics page."""
        return render_page(
            request, "portal/provider_analytics.html", await answer(request)
        )


for _cls in (ProviderQuery, Rank):
    pin_class(_cls)
