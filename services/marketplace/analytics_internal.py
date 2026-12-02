"""The operator's analytics: how the analytics themselves are doing.

A platform permission (:data:`PERM_INSPECT_ANALYTICS`, ``analytics.inspect``
— the superuser holds every one; no organization role carries it), because
it reads every organization's attribution and every provider's claims.

    GET /api/internal/analytics?window=24h|72h|7d&limit=
        lag          per source (attempt facts, ledger lines): how far the
                     rollup job has folded, how old the oldest unfolded row
                     is, how many ids it passed as permanent holes, whether
                     it waits on a hole now;
        refusals     attempts by error class over the window, at the market
                     grain (the refusal classes — refused_policy,
                     refused_price — among them), and the router's own
                     decisions by outcome (``route_decisions``: routed, or
                     which refusal — the customer's policy, its price caps,
                     nothing on sale, access, quota …) from the append-only
                     route decisions, summed in the database;
        attribution  per organization, the share of its requests no
                     application was named for, worst first (the
                     ``limit`` worst);
        ttft_claims  per provider, the time to first token it claimed beside
                     the one the router measured (p50 of each, their
                     counts, and claimed / measured);
        peer_hops    per peer router, what forwarding through it added: this
                     router's own end to end of each answered attempt less
                     the time the peer's receipt states it took (holding the
                     request to its last byte) — the network and the peer's
                     routing, as a distribution, over the latest
                     :data:`PEER_HOP_ROWS` receipts of the window.

**One authority for attribution quality.** :func:`org_attribution` is what
this view shows AND what the doctor's ``attribution_quality`` check judges:
the requests of each organization's customer-grain cells over a window,
summed in the database per (organization, attributed, other) at the
coarsest buckets that tile the window — never the customer grain loaded
row by row, and never two readings of one number.

Reads hit the rollups and the watermark cursors only: the attribution as
database sums, the refusals and claims folded per provider from the market
grain (counts and the two time-to-first-token sketches only).
"""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from fractions import Fraction

from hyperdjango.clock import utc_now
from hyperdjango.database import Database, get_db
from hyperdjango.expressions import Count, Sum
from hyperdjango.guard import Require, guard
from hyperdjango.immortal import pin_class
from hyperdjango.sketch import LATENCY_US, ExpHistogram
from hyperdjango.types import JSONValue
from services.marketplace.analytics_read import (
    GroupDim,
    Need,
    RowFilter,
    Sketch,
    Window,
    covering,
    dim_names,
    fold_rows,
    page_limit,
    quantiles_json,
    ratio_text,
    trailing_window,
    window_json,
)
from services.marketplace.models import (
    AttemptOutcome,
    AttemptTiming,
    Grain,
    InferenceRequest,
    PeerRouter,
    PerfRollup,
    ReceiptStatus,
    RouteDecision,
    RouteOutcome,
    UsageReceipt,
)
from services.marketplace.rollups import SourceLag, source_lags

PERM_INSPECT_ANALYTICS = "analytics.inspect"
"""The platform permission the operator's analytics view requires."""

_HALF = Fraction(1, 2)

NEED_OPERATOR = Need(sketches=frozenset({Sketch.TTFT, Sketch.CLAIMED_TTFT}))
"""What the operator's view prints of the market: counts, and measured and
claimed time to first token."""


@dataclass(slots=True)
class OrgAttribution:
    """One organization's requests over a window, and how many were
    attributed to no application (``other`` cells counted apart: they are
    attributed, past the cell cap)."""

    org_id: int
    requests: int = 0
    unattributed: int = 0
    collapsed: int = 0

    @property
    def share(self) -> Fraction | None:
        """The unattributed share, ``None`` over no requests."""
        return (
            None if self.requests == 0 else Fraction(self.unattributed, self.requests)
        )


@dataclass(frozen=True, slots=True)
class AttributionPart:
    """Some of one organization's requests: whether an application was named
    for them, whether they are its ``other`` cell's, and how many."""

    org_id: int
    attributed: bool
    collapsed: bool
    requests: int


async def attribution_parts(window: Window, db: Database) -> list[AttributionPart]:
    """Every organization's customer-grain requests in ``window``, summed in
    the database per (organization, application, other) at the coarsest
    buckets that tile the window, then per (organization, attributed,
    other) — one part each, at most three per organization."""
    parts: dict[tuple[int, bool, bool], int] = {}
    for part in covering(window):
        for row in (
            await PerfRollup.objects.using(db)
            .filter(
                grain=Grain.CUSTOMER,
                bucket=part.bucket,
                bucket_start__gte=part.start,
                bucket_start__lt=part.end,
            )
            .values("org_id", "client_app_id", "collapsed")
            .annotate(n=Sum("requests"))
            .all()
        ):
            org_id = row["org_id"]
            if org_id is None:
                continue
            key = (org_id, row["client_app_id"] is not None, row["collapsed"])
            parts[key] = parts.get(key, 0) + int(row["n"])
    return [
        AttributionPart(org_id, attributed, collapsed, n)
        for (org_id, attributed, collapsed), n in sorted(parts.items())
    ]


def attribution_by_org(parts: Iterable[AttributionPart]) -> list[OrgAttribution]:
    """Per organization: its requests, the unattributed ones and those in
    its ``other`` cell — worst share first, then by organization id."""
    found: dict[int, OrgAttribution] = {}
    for part in parts:
        entry = found.get(part.org_id)
        if entry is None:
            entry = found[part.org_id] = OrgAttribution(part.org_id)
        entry.requests += part.requests
        if part.collapsed:
            entry.collapsed += part.requests
        elif not part.attributed:
            entry.unattributed += part.requests
    return sorted(
        found.values(),
        key=lambda a: (-(a.share if a.share is not None else Fraction(-1)), a.org_id),
    )


async def org_attribution(window: Window, db: Database) -> list[OrgAttribution]:
    """Attribution quality per organization over ``window``, worst first —
    the one reading the operator's view shows and the doctor judges."""
    return attribution_by_org(await attribution_parts(window, db))


PEER_HOP_ROWS = 10_000
"""The most receipts one read of the per-peer hop overhead folds (the
latest of the window)."""


async def peer_hops(window: Window, db: Database) -> list[JSONValue]:
    """Per peer router, the overhead its hop added (module docstring)."""
    receipts = (
        await UsageReceipt.objects.using(db)
        .filter(
            status=ReceiptStatus.TAKEN,
            finality="provisional",
            served_us__isnull=False,
            created_at__gte=window.start,
            created_at__lt=window.end,
        )
        .order_by("-id")
        .limit(PEER_HOP_ROWS)
        .all()
    )
    if not receipts:
        return []
    ids = {
        r.uid: r.id
        for r in await InferenceRequest.objects.using(db)
        .filter(uid__in=sorted({r.request_uid for r in receipts}))
        .all()
    }
    e2e = {
        t.request_id: t.e2e_us
        for t in await AttemptTiming.objects.using(db)
        .filter(request_id__in=sorted(ids.values()), outcome=AttemptOutcome.SUCCEEDED)
        .all()
        if t.e2e_us is not None
    }
    per_peer: dict[int, ExpHistogram] = {}
    for receipt in receipts:
        ours = e2e.get(ids.get(receipt.request_uid, 0))
        if ours is None or receipt.served_us is None:
            continue
        per_peer.setdefault(receipt.peer_id, ExpHistogram(LATENCY_US)).add(
            max(1, ours - receipt.served_us)
        )
    names = {
        p.id: p.router_id
        for p in await PeerRouter.objects.using(db)
        .filter(id__in=sorted(per_peer))
        .all()
    }
    return [
        {
            "peer": names.get(peer_id, str(peer_id)),
            "answers": h.count,
            "overhead_us": quantiles_json(h),
        }
        for peer_id, h in sorted(per_peer.items(), key=lambda kv: names.get(kv[0], ""))
    ]


async def route_outcomes(window: Window, db: Database) -> dict[str, int]:
    """The router's decisions in ``window`` by outcome — one grouped count
    in the database (the ``decided_at, outcome`` index)."""
    rows = (
        await RouteDecision.objects.using(db)
        .filter(decided_at__gte=window.start, decided_at__lt=window.end)
        .values("outcome")
        .annotate(n=Count("id"))
        .all()
    )
    return dict(sorted((RouteOutcome(row["outcome"]).value, row["n"]) for row in rows))


def lag_json(lag: SourceLag, now: datetime) -> dict[str, JSONValue]:
    """One source's lag as the view shows it."""
    return {
        "source": lag.source.value,
        "watermark": lag.watermark,
        "last_id": lag.last_id,
        "folded": lag.folded,
        "skipped": lag.skipped,
        "waiting_on_gap": lag.waiting_on_gap,
        "oldest_unfolded": None
        if lag.oldest_unfolded is None
        else lag.oldest_unfolded.isoformat(),
        "lag_seconds": 0
        if lag.oldest_unfolded is None
        else max(0, int((now - lag.oldest_unfolded).total_seconds())),
    }


async def internal_view(
    window_raw: str, limit: int, now: datetime, db: Database
) -> dict[str, JSONValue]:
    """Everything the operator's view shows (module docstring)."""
    window = trailing_window(window_raw, now)
    by_provider = await fold_rows(
        Grain.MARKET,
        covering(window),
        RowFilter(),
        (GroupDim.PROVIDER,),
        NEED_OPERATOR,
        db,
        by_currency=False,
    )

    errors: dict[str, int] = {}
    attempts = 0
    for m in by_provider.values():
        attempts += m.attempts
        for code, n in m.errors_by_class.items():
            errors[code] = errors.get(code, 0) + n

    attribution = (await org_attribution(window, db))[:limit]

    names = await dim_names(list(by_provider), (GroupDim.PROVIDER,), db)
    claims: list[JSONValue] = []
    for key, m in sorted(by_provider.items(), key=lambda kv: str(kv[0].values)):
        if m.h_claimed_ttft.count == 0:
            continue
        provider_id = key.values[0]
        measured = m.h_ttft.quantile(_HALF)
        claimed = m.h_claimed_ttft.quantile(_HALF)
        claims.append(
            {
                "provider": names.providers.get(provider_id, str(provider_id))
                if isinstance(provider_id, int)
                else None,
                "measured_ttft_us": quantiles_json(m.h_ttft),
                "claimed_ttft_us": quantiles_json(m.h_claimed_ttft),
                "claimed_over_measured": None
                if measured is None or claimed is None
                else ratio_text(claimed, measured),
            }
        )

    return {
        "window": window_json(window),
        "lag": [lag_json(lag, now) for lag in await source_lags(db)],
        "refusals": {
            "attempts": attempts,
            "errors_by_class": dict(sorted(errors.items())),
            "route_decisions": await route_outcomes(window, db),
        },
        "attribution": [
            {
                "org_id": a.org_id,
                "requests": a.requests,
                "unattributed": a.unattributed,
                "collapsed": a.collapsed,
                "unattributed_share": ratio_text(a.unattributed, a.requests),
            }
            for a in attribution
        ],
        "ttft_claims": claims,
        "peer_hops": await peer_hops(window, db),
    }


def install_internal_analytics(app) -> None:
    """Register the operator's analytics view on ``app``."""

    @app.get("/api/internal/analytics")
    @guard(Require.authenticated(), Require.permission(PERM_INSPECT_ANALYTICS))
    async def api_internal_analytics(request):
        """The analytics' own health: lag, refusals, attribution quality,
        claimed vs measured time to first token (the operator's)."""
        return await internal_view(
            request.query("window", ""),
            page_limit(request.query("limit", "")),
            utc_now(),
            get_db(),
        )


for _cls in (OrgAttribution, AttributionPart):
    pin_class(_cls)
