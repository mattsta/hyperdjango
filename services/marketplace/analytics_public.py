"""The public leaderboard: the market's models, providers, prices and speed.

Unauthenticated reads, cached per minute:

    GET /api/public/models?cursor&limit
        the catalog, a page of models by slug; per model the providers
        serving it on a publicly disclosed offer, each offer's list prices
        (per display unit, the card in force now) and its blended 3:1 list
        price, the provider's 72-hour latency percentiles and rates and its
        7-day uptime (when its traffic is published — below), and the
        throughput-vs-price scatter points.
    GET /api/public/models/{slug}/providers
        one model, a row per provider and deployment.

**What is public.** Only offers of ACTIVE listings of ACTIVE providers on
sale now (the routing index) that an anonymous viewer may see: an offer
with an allow rule is sold to the customers it lists and shown to them alone
(:func:`~services.marketplace.policy.may_disclose_anonymously`) — a private
offer never appears, its price or its existence. Performance is read from
the market grain of the rollups for the listings with a public offer only.

**What is disclosed** is decided by
:mod:`services.marketplace.analytics_disclosure`, the one authority: a row's
numbers only past k-anonymity; a provider's row built from its published
deployments (complementary suppression), so the models page less the
providers page never describes a deployment the threshold hid; counts as
decade bands and rates to three places; performance over the 72 hours
ending at the last COMPLETED hour and uptime over the 7 completed days
(day buckets), so an answer does not change inside the hour and two
answers cannot be subtracted to describe the minutes between them. No
organization, application or key is ever named here.

**Caching.** Each answer is built at most once per minute per process, per
path, per PARSED query (a page cursor is decoded before it keys anything;
one that does not decode is a 400, never a cache entry) and per disclosure
thresholds in force (:meth:`KAnonymity.cache_token` — raising ``k`` takes
effect on the next request). Builds are single-flight
(:class:`~hyperdjango.ttlcache.TTLCache`): a burst of misses of one key,
the minute boundary included, runs one build. Answers carry an ``ETag`` (a
repeat with ``If-None-Match`` is a 304) and ``Cache-Control: public,
max-age=N`` where N is what is left of the minute the answer belongs to,
so a shared cache never keeps it past the process's own entry; the answer
carries no cookie, so a shared cache may keep it (the platform's cache
rules).
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from fractions import Fraction

from hyperdjango.civil import TruncUnit, utc_truncate
from hyperdjango.clock import utc_now
from hyperdjango.database import Database, get_db
from hyperdjango.digits import ascii_digits
from hyperdjango.immortal import pin_class
from hyperdjango.keyset import decode_boundary, encode_cursor
from hyperdjango.request import Request
from hyperdjango.response import Response
from hyperdjango.ttlcache import TTLCache
from hyperdjango.types import JSONValue
from services.marketplace.analytics_disclosure import (
    Family,
    KAnonymity,
    disclose_family,
    performance_json,
    probe_json,
    uptime_json,
)
from services.marketplace.analytics_read import (
    AnalyticsQueryRefused,
    GroupDim,
    GroupKey,
    Need,
    RowFilter,
    Sketch,
    complete_days,
    covering,
    dim_names,
    fold_rows,
    trailing_span,
    trailing_window,
)
from services.marketplace.market import (
    OFFER_SPAN,
    MarketNotFound,
    card_points,
    load_offer_cards,
    rules_in_force,
)
from services.marketplace.models import (
    CatalogModel,
    FulfillmentMode,
    Grain,
    OfferIndex,
    PriceParty,
    Provider,
    ServiceTier,
)
from services.marketplace.policy import may_disclose_anonymously
from services.marketplace.price_metrics import (
    THREE_TO_ONE,
    as_decimal,
    blended_list,
    list_components,
    per_display_unit,
)
from services.marketplace.rollups import Measures
from services.marketplace.spot_market import public_spot

PUBLIC_PAGE_DEFAULT = 20
PUBLIC_PAGE_MAX = 25
"""Models per page: each model's traffic is read with it."""

MAX_PUBLIC_OFFERS = 5_000
"""The most live offers one answer reads; the index is bounded by the
per-provider caps, so a larger one is refused rather than truncated."""

CACHE_SECONDS = 60
CACHE_ENTRIES = 512

PERFORMANCE_WINDOW = "72h"
UPTIME_DAYS = 7
UPTIME_WINDOW = "7d"

NEED_PUBLIC_PERFORMANCE = Need(
    sketches=frozenset({Sketch.TTFT, Sketch.E2E, Sketch.TPS})
)
"""What the public performance block prints: counts and three sketches."""

NEED_PUBLIC_UPTIME = Need()
"""What the uptime block prints: counts."""

_SLUG_MAX = 200
_MODELS_SCOPE = "public.models"


# ── Public offers ────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class PublicPrice:
    """One public offer's card in force now: its list prices per display
    unit by metric, and its blended 3:1 list price per million tokens."""

    listing_id: int
    provider_id: int
    deployment_id: int | None
    model_id: int
    mode_id: int
    tier_id: int
    currency: str
    per_unit: dict[str, Fraction]
    blended_3_1: Fraction | None


async def public_offers(
    model_ids: Sequence[int], now: datetime, db: Database
) -> list[OfferIndex]:
    """The offers of ``model_ids`` on sale at ``now`` that the anonymous
    viewer may see (no allow rule) — the one rule of what is public, which
    the provider's ranks read too."""
    if not model_ids:
        return []
    rows = (
        await OfferIndex.objects.using(db)
        .filter(model_id__in=sorted(model_ids))
        .filter(OFFER_SPAN.contains(now))
        .order_by("offer_id")
        .limit(MAX_PUBLIC_OFFERS + 1)
        .all()
    )
    if len(rows) > MAX_PUBLIC_OFFERS:
        raise AnalyticsQueryRefused("too many live offers for one page: ask fewer")
    rules = await rules_in_force([row.offer_id for row in rows], now, db)
    return [
        row for row in rows if may_disclose_anonymously(rules.get(row.offer_id, []))
    ]


async def public_prices(
    model_ids: Sequence[int], now: datetime, db: Database
) -> list[PublicPrice]:
    """The public offers of ``model_ids`` on sale at ``now`` and their cards
    in force, priced for the anonymous viewer."""
    public = await public_offers(model_ids, now, db)
    cards = await load_offer_cards([row.offer_id for row in public], db)
    out: list[PublicPrice] = []
    for row in public:
        offer_cards = cards.get(row.offer_id)
        card = None if offer_cards is None else offer_cards.card_at(now)
        if card is None:
            continue
        per_canonical: dict[str, Fraction] = {}
        for point in card_points(card):
            if point.party is PriceParty.CUSTOMER and point.predicate is None:
                per_canonical[point.dimension] = Fraction(point.amount) / Fraction(
                    point.per
                )
        out.append(
            PublicPrice(
                row.listing_id,
                row.provider_id,
                row.deployment_id,
                row.model_id,
                row.mode_id,
                row.tier_id,
                card.card.currency,
                {
                    code: price * per_display_unit(code)
                    for code, price in sorted(per_canonical.items())
                },
                blended_list(list_components(per_canonical), THREE_TO_ONE),
            )
        )
    return out


# ── Performance ──────────────────────────────────────────────────────────────


type DeploymentId = int | None


@dataclass(frozen=True, slots=True)
class ProviderTraffic:
    """What the market grain says of one provider of one model, per
    deployment, over the performance window and the uptime window — and the
    provider's rows as they may be published beside them
    (:func:`~services.marketplace.analytics_disclosure.disclose_family`)."""

    recent: dict[DeploymentId, Measures]
    week: dict[DeploymentId, Measures]
    recent_family: Family[DeploymentId]
    week_family: Family[DeploymentId]


def _children(
    groups: Mapping[GroupKey, Measures],
) -> dict[tuple[int, int], dict[DeploymentId, Measures]]:
    """``(model, provider, deployment)`` groups as each provider's
    deployments."""
    out: dict[tuple[int, int], dict[DeploymentId, Measures]] = {}
    for key, m in groups.items():
        model_id, provider_id, deployment_id = key.values
        if not isinstance(model_id, int) or not isinstance(provider_id, int):
            continue
        deployment = deployment_id if isinstance(deployment_id, int) else None
        out.setdefault((model_id, provider_id), {})[deployment] = m
    return out


async def market_traffic(
    listing_ids: Sequence[int], now: datetime, k: KAnonymity, db: Database
) -> dict[tuple[int, int], ProviderTraffic]:
    """The market cells of the public listings, per model, provider and
    deployment: over the 72 hours ending at the last completed hour (the
    coarsest buckets that tile them) and over the 7 completed days (day
    buckets); and each provider's rows as they may be published."""
    recent_window = trailing_window(PERFORMANCE_WINDOW, now, complete=True)
    week_window = complete_days(UPTIME_DAYS, now)
    where = RowFilter(listing_ids=tuple(sorted(set(listing_ids))))
    dims = (GroupDim.MODEL, GroupDim.PROVIDER, GroupDim.DEPLOYMENT)
    recent = _children(
        await fold_rows(
            Grain.MARKET,
            covering(recent_window),
            where,
            dims,
            NEED_PUBLIC_PERFORMANCE,
            db,
            by_currency=False,
        )
    )
    week = _children(
        await fold_rows(
            Grain.MARKET,
            (week_window,),
            where,
            dims,
            NEED_PUBLIC_UPTIME,
            db,
            by_currency=False,
        )
    )
    out: dict[tuple[int, int], ProviderTraffic] = {}
    for key in sorted({*recent, *week}):
        near = recent.get(key, {})
        far = week.get(key, {})
        out[key] = ProviderTraffic(
            near, far, disclose_family(near, k), disclose_family(far, k)
        )
    return out


async def probe_traffic(
    listing_ids: Sequence[int], now: datetime, db: Database
) -> dict[tuple[int, int], dict[DeploymentId, Measures]]:
    """The synthetic probes' own market cells of the public listings, per
    model, provider and deployment, over the same 72 hours as the organic
    numbers."""
    return _children(
        await fold_rows(
            Grain.MARKET,
            covering(trailing_window(PERFORMANCE_WINDOW, now, complete=True)),
            RowFilter(listing_ids=tuple(sorted(set(listing_ids))), probe=True),
            (GroupDim.MODEL, GroupDim.PROVIDER, GroupDim.DEPLOYMENT),
            NEED_PUBLIC_PERFORMANCE,
            db,
            by_currency=False,
        )
    )


# ── Documents ────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Catalog:
    """The names the public documents print."""

    providers: dict[int, str]
    modes: dict[int, str]
    tiers: dict[int, str]


async def _catalog(prices: Sequence[PublicPrice], db: Database) -> Catalog:
    provider_ids = sorted({p.provider_id for p in prices})
    mode_ids = sorted({p.mode_id for p in prices})
    tier_ids = sorted({p.tier_id for p in prices})
    providers = (
        {
            p.id: p.slug
            for p in await Provider.objects.using(db).filter(id__in=provider_ids).all()
        }
        if provider_ids
        else {}
    )
    modes = (
        {
            m.id: m.code
            for m in await FulfillmentMode.objects.using(db)
            .filter(id__in=mode_ids)
            .all()
        }
        if mode_ids
        else {}
    )
    tiers = (
        {
            t.id: t.code
            for t in await ServiceTier.objects.using(db).filter(id__in=tier_ids).all()
        }
        if tier_ids
        else {}
    )
    return Catalog(providers, modes, tiers)


def _price_json(p: PublicPrice, names: Catalog) -> dict[str, JSONValue]:
    return {
        "mode": names.modes.get(p.mode_id, ""),
        "tier": names.tiers.get(p.tier_id, ""),
        "currency": p.currency,
        "list_per_unit": {
            code: str(as_decimal(v, p.currency, 4)) for code, v in p.per_unit.items()
        },
        "blended_3_1": None
        if p.blended_3_1 is None
        else str(as_decimal(p.blended_3_1, p.currency, 4)),
    }


@dataclass(frozen=True, slots=True)
class RowTraffic:
    """What one published row is built from: the performance window's
    measures and the uptime window's."""

    recent: Measures
    week: Measures


def _provider_rows(
    model_prices: Sequence[PublicPrice],
    traffic: Mapping[tuple[int, DeploymentId], RowTraffic],
    names: Catalog,
    k: KAnonymity,
    *,
    by_deployment: bool,
    deployments: Mapping[int, str],
    probes: Mapping[tuple[int, DeploymentId], Measures] | None = None,
) -> tuple[list[JSONValue], list[JSONValue]]:
    """Per provider (and deployment), its public prices and disclosed
    numbers — and, given ``probes``, the synthetic probes' own numbers
    beside them; and the scatter points (blended list price vs p50 output
    speed) of the published ones."""
    keyed: dict[tuple[int, DeploymentId], list[PublicPrice]] = {}
    for p in model_prices:
        keyed.setdefault(
            (p.provider_id, p.deployment_id if by_deployment else None), []
        ).append(p)
    rows: list[JSONValue] = []
    scatter: list[JSONValue] = []
    empty = RowTraffic(Measures(), Measures())
    for (provider_id, deployment_id), prices in sorted(
        keyed.items(), key=lambda kv: (names.providers.get(kv[0][0], ""), kv[0][1] or 0)
    ):
        found = traffic.get((provider_id, deployment_id), empty)
        performance = performance_json(found.recent, k, PERFORMANCE_WINDOW)
        row: dict[str, JSONValue] = {
            "provider": names.providers.get(provider_id, ""),
            "offers": [_price_json(p, names) for p in prices],
            "performance": performance,
            "uptime": uptime_json(found.week, k, UPTIME_WINDOW),
        }
        if by_deployment:
            row["deployment"] = (
                None if deployment_id is None else deployments.get(deployment_id, "")
            )
        if probes is not None:
            row["probe"] = probe_json(
                probes.get((provider_id, deployment_id), Measures()),
                PERFORMANCE_WINDOW,
            )
        rows.append(row)
        if performance["published"] is True:
            tps = found.recent.h_tps.quantile(Fraction(1, 2))
            for p in prices:
                if p.blended_3_1 is not None and tps is not None:
                    scatter.append(
                        {
                            "provider": names.providers.get(provider_id, ""),
                            "currency": p.currency,
                            "blended_3_1": str(
                                as_decimal(p.blended_3_1, p.currency, 4)
                            ),
                            "p50_output_tps_milli": tps,
                        }
                    )
    return rows, scatter


def _model_json(model: CatalogModel) -> dict[str, JSONValue]:
    return {
        "model": model.slug,
        "family": model.family,
        "modality": model.modality.value,
        "context_window": model.context_window,
    }


def models_cursor_after(cursor: str) -> str:
    """The slug a models-page cursor names (``""`` for none: the first
    page). One that does not decode — too long, tampered, from another
    listing, signed with a key since rotated — is refused
    (:class:`hyperdjango.keyset.CursorRefused`, 400) by name, never read as
    the first page and never used as a cache key."""
    if not cursor:
        return ""
    return decode_boundary(cursor, _MODELS_SCOPE, str)


async def models_page(
    after: str, limit: int, now: datetime, k: KAnonymity, db: Database
) -> dict[str, JSONValue]:
    """A page of the catalog by slug after the slug ``after`` (``""``: the
    first page), each model with its public providers."""
    qs = CatalogModel.objects.using(db)
    if after:
        qs = qs.filter(slug__gt=after)
    models = await qs.order_by("slug").limit(limit + 1).all()
    more = len(models) > limit
    models = models[:limit]
    prices = await public_prices([m.id for m in models], now, db)
    names = await _catalog(prices, db)
    traffic = await market_traffic([p.listing_id for p in prices], now, k, db)
    items: list[JSONValue] = []
    for model in models:
        per_provider: dict[tuple[int, DeploymentId], RowTraffic] = {
            (provider_id, None): RowTraffic(
                t.recent_family.parent, t.week_family.parent
            )
            for (model_id, provider_id), t in traffic.items()
            if model_id == model.id
        }
        rows, scatter = _provider_rows(
            [p for p in prices if p.model_id == model.id],
            per_provider,
            names,
            k,
            by_deployment=False,
            deployments={},
        )
        items.append({**_model_json(model), "providers": rows, "scatter": scatter})
    return {
        "results": items,
        "next_cursor": encode_cursor("next", (models[-1].slug,), _MODELS_SCOPE)
        if more and models
        else None,
        "disclosure": k.disclosure(),
    }


async def model_providers(
    slug: str, now: datetime, k: KAnonymity, db: Database
) -> dict[str, JSONValue]:
    """One model's public providers, a row per provider and deployment."""
    if not slug or len(slug) > _SLUG_MAX:
        raise MarketNotFound("no such model")
    model = await CatalogModel.objects.using(db).filter(slug=slug).first()
    if model is None:
        raise MarketNotFound(f"model {slug} is not in the catalog")
    prices = await public_prices([model.id], now, db)
    names = await _catalog(prices, db)
    traffic = await market_traffic([p.listing_id for p in prices], now, k, db)
    probed = await probe_traffic([p.listing_id for p in prices], now, db)
    probes = {
        (provider_id, deployment): m
        for (model_id, provider_id), cells in probed.items()
        if model_id == model.id
        for deployment, m in cells.items()
    }
    per_deployment: dict[tuple[int, DeploymentId], RowTraffic] = {}
    for (model_id, provider_id), t in traffic.items():
        if model_id != model.id:
            continue
        for deployment in {*t.recent, *t.week}:
            per_deployment[(provider_id, deployment)] = RowTraffic(
                t.recent.get(deployment, Measures()), t.week.get(deployment, Measures())
            )
    dims = (GroupDim.PROVIDER, GroupDim.DEPLOYMENT)
    deployment_keys = [
        GroupKey(None, None, False, (None, p.deployment_id)) for p in prices
    ]
    deployments = (await dim_names(deployment_keys, dims, db)).deployments
    rows, scatter = _provider_rows(
        prices,
        per_deployment,
        names,
        k,
        by_deployment=True,
        deployments=deployments,
        probes=probes,
    )
    return {
        **_model_json(model),
        "providers": rows,
        "scatter": scatter,
        "disclosure": k.disclosure(),
    }


# ── Serving ──────────────────────────────────────────────────────────────────


type CacheKey = tuple[str, str, int, int, tuple[int, int]]
"""(page, its parsed argument, limit, minute, disclosure thresholds)."""

_CACHE: TTLCache[CacheKey, bytes] = TTLCache(
    CACHE_SECONDS, max_entries=CACHE_ENTRIES, single_flight=True
)

_MINUTE = timedelta(minutes=1)


def _minute(now: datetime) -> int:
    return int(now.timestamp()) // 60


def seconds_left_in_minute(now: datetime) -> int:
    """Whole seconds from ``now`` to the end of its minute — how long a
    shared cache may keep an answer that belongs to that minute."""
    end = utc_truncate(now, TruncUnit.MINUTE) + _MINUTE
    return int((end - now).total_seconds())


def _public_limit(raw: str) -> int:
    if not raw:
        return PUBLIC_PAGE_DEFAULT
    if not ascii_digits(raw) or not 1 <= int(raw) <= PUBLIC_PAGE_MAX:
        raise AnalyticsQueryRefused(f"limit is 1 to {PUBLIC_PAGE_MAX}")
    return int(raw)


def cached_answer(request: Request, body: bytes, now: datetime) -> Response:
    """``body`` as a public, cacheable JSON answer with its ETag — a 304
    when the caller already holds it — kept by a shared cache no longer than
    the minute it belongs to."""
    response = Response(body=body, content_type="application/json")
    response.set_etag()
    response.cache_control(public=True, max_age=seconds_left_in_minute(now))
    response.check_not_modified(request)
    return response


def install_public_analytics(app) -> None:
    """Register the public leaderboard's routes on ``app``."""

    @app.get("/api/public/models")
    async def public_models(request):
        """The public leaderboard: a page of the catalog, each model's public
        providers, their list prices and published numbers."""
        after = models_cursor_after(request.query("cursor", ""))
        limit = _public_limit(request.query("limit", ""))
        now = utc_now()
        k = KAnonymity.from_settings()
        key: CacheKey = ("models", after, limit, _minute(now), k.cache_token())

        async def build() -> bytes:
            doc = await models_page(after, limit, now, k, get_db())
            return Response.json(doc).body

        return cached_answer(request, await _CACHE.get(key, build), now)

    # A catalog slug holds "/" (``meta-llama/llama-3.1-70b``), and the router's
    # multi-segment parameter matches the rest of the path, so the route is
    # the rest and the handler reads the slug off its ``/providers`` tail.
    @app.get("/api/public/models/{rest:path}")
    async def public_model_page(request, rest: str):
        """One model's public page: its providers, per provider and
        deployment (``/api/public/models/{slug}/providers``), or its spot
        market — the asks in force of its public spot offers, their daily
        history and the demand side as disclosure allows
        (``/api/public/models/{slug}/spot``,
        :func:`~services.marketplace.spot_market.public_spot`)."""
        page, slug = public_page(rest)
        now = utc_now()
        k = KAnonymity.from_settings()
        key: CacheKey = (page, slug, 0, _minute(now), k.cache_token())

        async def build() -> bytes:
            if page == _SPOT_TAIL:
                window = trailing_span(SPOT_DEMAND_WINDOW, now, complete=True)
                doc = await public_spot(slug, now, k, window, get_db())
            else:
                doc = await model_providers(slug, now, k, get_db())
            return Response.json(doc).body

        return cached_answer(request, await _CACHE.get(key, build), now)


_PROVIDERS_TAIL = "/providers"
_SPOT_TAIL = "/spot"

SPOT_DEMAND_WINDOW = timedelta(hours=24)
"""The completed hours the public spot page's demand side covers."""


def public_page(rest: str) -> tuple[str, str]:
    """The page (``/providers`` or ``/spot``) and model slug of a public
    model path tail — the 404 of a path that names nothing else."""
    for tail in (_PROVIDERS_TAIL, _SPOT_TAIL):
        if rest.endswith(tail):
            slug = rest[: -len(tail)]
            if not slug or len(slug) > _SLUG_MAX:
                raise MarketNotFound("no such model")
            return tail, slug
    raise MarketNotFound("no such public page")


def providers_slug(rest: str) -> str:
    """The model slug of a ``{slug}/providers`` path tail — the 404 of a
    path that names nothing else."""
    page, slug = public_page(rest)
    if page != _PROVIDERS_TAIL:
        raise MarketNotFound("no such public page")
    return slug


for _cls in (PublicPrice, ProviderTraffic, Catalog, RowTraffic):
    pin_class(_cls)
