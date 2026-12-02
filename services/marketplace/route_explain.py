"""Explain: why a request is — or would be, or was — routed where it went.

Three readings of one pipeline, each disclosure-filtered for the customer
reading it:

* **A prospective request** (:func:`explain_route` — ``POST
  /api/v1/route/explain``, the body of an accept). The same
  :func:`~services.marketplace.accept.route_order` accept runs — the view,
  the policy, every stage, the sort — and nothing is admitted or recorded.
  The sort's seed is the body's ``seed`` when given (a past accept's, which
  reproduces its draw exactly), else none: the default sort's weighted draw
  is then shown as the price order, as a quote shows it.
* **The accept itself** (``X-Route-Explain: 1`` on ``POST
  /api/v1/requests``): the route the accept admitted from, with the
  candidate chosen — :func:`explanation_of` over
  :attr:`~services.marketplace.accept.Accepted.routed`.
* **A past request** (:func:`explain_decision` — ``GET
  /api/v1/requests/{uid}/route``): its frozen
  :class:`~services.marketplace.models.RouteDecision` — the candidates, the
  first :data:`~services.marketplace.models.ROUTE_EXCLUDED_KEEP` exclusions
  by offer, the policy key, the sort and its seed. A policy changed since
  changes nothing here: the decision is what was decided — and it is
  disclosed by the access rules in force when it was decided, so a rule
  ended since never names an offer the customer could not know of then.

**Disclosure** (the one rule, :func:`~services.marketplace.market.
disclosed_to`, applied when read, never when written): an excluded offer the
customer may not know of is absent — never named and never counted (a count
would measure other customers' private deals and tells the reader nothing it
can act on: such an offer refuses every request of its). ``detail`` names
attribute codes of the public registry only. A candidate's latency and
throughput percentiles are shown when the disclosure authority publishes
them to this customer (:meth:`~services.marketplace.analytics_disclosure.
KAnonymity.percentile_audience`: at least ``k`` OTHER organizations in the
deployment's traffic, decided with the perf board build); otherwise ``null``
with ``performance: "withheld"`` — and the route was ranked as if the
deployment were unmeasured (:func:`~services.marketplace.candidates.rank`),
so neither ``demoted`` nor the order reads the withheld numbers. Health (the
circuit, a coarse state no threshold of the reader's moves) is always
shown.

Usage:
    explanation = await explain_route(order, org_id=org, key_id=key, seed=None, db=db)
    body = explanation.to_json()
"""

import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import datetime

from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.exceptions import refusal_of
from hyperdjango.immortal import pin_class
from hyperdjango.immortal_compat import immortal
from hyperdjango.types import JSONValue
from services.marketplace.accept import (
    Refusal,
    RequestOrder,
    Routed,
    disclosed_exclusions,
    route_order,
)
from services.marketplace.attribute_bits import registry_covering
from services.marketplace.candidates import Candidate, Ranked, exclusion_detail
from services.marketplace.client_app_attribution import app_table, resolve_client_app
from services.marketplace.market import (
    NO_LOCKS,
    MarketNotFound,
    catalog_model,
    disclosed_to,
    fulfillment_mode,
    rules_in_force,
    service_tier,
    viewer_provider_id,
)
from services.marketplace.models import (
    InferenceRequest,
    Listing,
    Offer,
    Provider,
    RouteDecision,
    RouteOutcome,
)
from services.marketplace.policy import check_declared, check_declared_quantities
from services.marketplace.price_locks import PriceLock, locked_ask
from services.marketplace.spot_ask import SpotAsk

MICROS_PER_MS = 1_000
MILLI = 1_000

SEED_TEXT = immortal(re.compile(r"[0-9a-f]{16}\Z"))
"""A sort seed as a caller may state it: exactly what :func:`seed_text`
writes — 16 lowercase hex digits, no sign, prefix, separator or space."""


def seed_text(seed: int | None) -> str | None:
    """A sort seed as a route decision stores it (16 hex digits)."""
    return None if seed is None else f"{seed:016x}"


# ── A route, explained ───────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class ExplainedCandidate:
    """One routable offer as explain shows it."""

    rank: int
    provider: str
    offer_id: int
    listing_id: int
    deployment_id: int | None
    region: str | None
    price_at_mix: str
    ttft_p50_ms: float | None
    tps_p50: float | None
    performance: str
    health: str
    demoted: bool
    chosen: bool

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "rank": self.rank,
            "provider": self.provider,
            "offer_id": self.offer_id,
            "listing_id": self.listing_id,
            "deployment": {"id": self.deployment_id, "region": self.region},
            "price_at_mix": self.price_at_mix,
            "ttft_p50_ms": self.ttft_p50_ms,
            "tps_p50": self.tps_p50,
            "performance": self.performance,
            "health": self.health,
            "demoted": self.demoted,
            "chosen": self.chosen,
        }


@dataclass(frozen=True, slots=True)
class ExplainedExclusion:
    """One excluded offer the customer may know of."""

    provider: str
    offer_id: int
    stage: str
    reason: str
    detail: tuple[str, ...]

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "provider": self.provider,
            "offer_id": self.offer_id,
            "stage": self.stage,
            "reason": self.reason,
            "detail": list(self.detail),
        }


@dataclass(frozen=True, slots=True)
class RouteExplanation:
    """A route explained: the effective policy and where each field came
    from, the candidates in routing order, the exclusions the customer may
    know of, the sort and its seed, and the outcome — ``routed`` (admission
    — the contract and the quota — is not tried by a prospective explain)
    or the refusal an accept would answer, with its status, detail and
    ``errors``."""

    policy: dict[str, JSONValue]
    sources: dict[str, str]
    policy_key: str
    candidates: tuple[ExplainedCandidate, ...]
    excluded: tuple[ExplainedExclusion, ...]
    sort: str
    seed: int | None
    board_stale: bool
    outcome: RouteOutcome
    refusal: dict[str, JSONValue] | None
    chosen_offer_id: int | None

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "policy": {
                "effective": self.policy,
                "sources": dict(self.sources),
                "key": self.policy_key,
            },
            "candidates": [c.to_json() for c in self.candidates],
            "excluded": [e.to_json() for e in self.excluded],
            "sort": {"by": self.sort, "seed": seed_text(self.seed)},
            "board_stale": self.board_stale,
            "outcome": self.outcome.value,
            "refusal": self.refusal,
            "chosen_offer_id": self.chosen_offer_id,
        }


async def _provider_slugs(ids: Collection[int], db: Database) -> dict[int, str]:
    if not ids:
        return {}
    rows = await Provider.objects.using(db).filter(id__in=sorted(set(ids))).all()
    return {row.id: row.slug for row in rows}


def performance_of(c: Candidate) -> tuple[float | None, float | None, str]:
    """A candidate's percentiles as its customer may read them — what the
    route was ranked on for it (:func:`~services.marketplace.candidates.rank`
    decided the audience) — and whether they were shown."""
    if c.withheld:
        return None, None, "withheld"
    if c.ttft_p50_us is None and c.tps_p50_milli is None:
        return None, None, "unmeasured"
    return (
        None if c.ttft_p50_us is None else c.ttft_p50_us / MICROS_PER_MS,
        None if c.tps_p50_milli is None else c.tps_p50_milli / MILLI,
        "published",
    )


def _refusal_json(refusal: Refusal) -> dict[str, JSONValue]:
    shown = refusal_of(refusal.error)
    if shown is None:
        return {"status": 500, "detail": "", "errors": None}
    return {"status": shown.status, "detail": shown.detail, "errors": shown.errors}


async def explanation_of(
    routed: Routed,
    seed: int | None,
    *,
    org_id: int,
    chosen_offer_id: int | None,
    db: Database,
) -> RouteExplanation:
    """``routed`` (drawn from ``seed``) explained to ``org_id``, the candidate
    admitted named when there was one."""
    screened = routed.screened
    resolved = screened.resolved
    decided = routed.decided
    route = decided if isinstance(decided, Ranked) else None
    disclosed = await disclosed_exclusions(screened, routed.excluded, org_id, db)
    rows = {row.offer_id: row for row in screened.view.rows}
    candidates = [] if route is None else route.candidates
    registry = await registry_covering(
        (), db, {row.region_id for row in rows.values() if row.region_id is not None}
    )
    slugs = await _provider_slugs(
        {c.line.provider_id for c in candidates} | {e.provider_id for e in disclosed},
        db,
    )
    explained: list[ExplainedCandidate] = []
    for index, c in enumerate(candidates):
        line = c.line
        row = rows.get(line.offer_id)
        region_id = None if row is None else row.region_id
        info = None if region_id is None else registry.regions.get(region_id)
        ttft, tps, performance = performance_of(c)
        explained.append(
            ExplainedCandidate(
                index + 1,
                slugs.get(line.provider_id, ""),
                line.offer_id,
                line.listing_id,
                line.deployment_id,
                None if info is None else info.code,
                str(line.price),
                ttft,
                tps,
                performance,
                c.health.value,
                c.demoted,
                line.offer_id == chosen_offer_id,
            )
        )
    compiled = resolved.compiled
    sort = (
        route.sort
        if route is not None
        else "default"
        if compiled.sort is None
        else compiled.sort.by.value
    )
    effective = resolved.effective.to_json()
    effective.pop("sources", None)
    return RouteExplanation(
        effective,
        dict(resolved.effective.sources),
        compiled.generation_key,
        tuple(explained),
        tuple(
            ExplainedExclusion(
                slugs.get(e.provider_id, ""),
                e.offer_id,
                e.stage.value,
                e.reason.value,
                tuple(exclusion_detail(e, screened.view.masks, compiled, registry)),
            )
            for e in disclosed
        ),
        sort,
        seed,
        False if route is None else route.stale,
        RouteOutcome.ROUTED if isinstance(decided, Ranked) else decided.outcome,
        None if isinstance(decided, Ranked) else _refusal_json(decided),
        chosen_offer_id,
    )


async def explain_route(
    order: RequestOrder,
    *,
    org_id: int,
    key_id: int | None,
    seed: int | None,
    db: Database,
) -> RouteExplanation:
    """Explain ``order`` as accept would route it now — refused the same way
    for a body or a policy it would refuse, else explained whatever the
    outcome. Nothing is admitted or recorded."""
    await check_declared(order.attributes, db)
    await check_declared_quantities(order.quantities, db)
    model = await catalog_model(order.model, db)
    mode = await fulfillment_mode(order.mode, db)
    tier = await service_tier(order.tier, db)
    apps = await app_table(org_id, db)
    attribution = resolve_client_app(apps, key_id, order.client_app, order.referer)
    lock: PriceLock | None = None
    locked: Mapping[int, SpotAsk] = NO_LOCKS
    if order.price_lock:
        # Explained as the accept would route it: at the locked tick, to the
        # locked offer — refused as the accept would refuse the lock.
        lock, ask = await locked_ask(
            order.price_lock, org_id=org_id, key_id=key_id, db=db
        )
        locked = {lock.offer_id: ask}
    routed = await route_order(
        order,
        model,
        mode,
        tier,
        utc_now(),
        seed,
        org_id=org_id,
        app_id=attribution.app_id,
        key_id=key_id,
        what=f"{model.slug} {mode.code}/{tier.code} in {order.currency}",
        db=db,
        lock=lock,
        locked=locked,
    )
    return await explanation_of(
        routed, seed, org_id=org_id, chosen_offer_id=None, db=db
    )


# ── A past request ───────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class PastExclusion:
    """One excluded offer of a past route the customer could know of when
    it was decided."""

    provider: str
    offer_id: int
    reason: str

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "provider": self.provider,
            "offer_id": self.offer_id,
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class PastRoute:
    """A past request's route decision as its customer reads it: the
    candidates and the exclusions it could know of when the route was
    decided (by offer and provider), and the rest of the decision as it was
    written."""

    uid: str
    decided_at: datetime
    outcome: RouteOutcome
    policy_key: str
    request_policy: dict[str, JSONValue]
    sort: str
    seed: str
    candidates: tuple[tuple[int, str], ...]
    chosen_offer_id: int | None
    excluded: tuple[PastExclusion, ...]
    demoted: int
    fallbacks: int
    board_stale: bool
    fallback_of: str | None
    fell_back_to: str | None

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "id": self.uid,
            "decided_at": self.decided_at.isoformat(),
            "outcome": self.outcome.value,
            "policy": {"key": self.policy_key, "request": self.request_policy},
            "sort": {"by": self.sort, "seed": self.seed},
            "candidates": [
                {"rank": index + 1, "offer_id": offer_id, "provider": provider}
                for index, (offer_id, provider) in enumerate(self.candidates)
            ],
            "chosen_offer_id": self.chosen_offer_id,
            "excluded": [e.to_json() for e in self.excluded],
            "demoted": self.demoted,
            "fallbacks": self.fallbacks,
            "board_stale": self.board_stale,
            "fallback_of": self.fallback_of,
            "fell_back_to": self.fell_back_to,
        }


async def _offer_providers(offer_ids: Collection[int], db: Database) -> dict[int, int]:
    """Each offer's provider, by offer id."""
    if not offer_ids:
        return {}
    offers = await Offer.objects.using(db).filter(id__in=sorted(set(offer_ids))).all()
    listings = (
        await Listing.objects.using(db)
        .filter(id__in=sorted({o.listing_id for o in offers}))
        .all()
    )
    provider_of = {listing.id: listing.provider_id for listing in listings}
    return {
        o.id: provider_of[o.listing_id] for o in offers if o.listing_id in provider_of
    }


async def explain_decision(uid: str, *, org_id: int, db: Database) -> PastRoute:
    """The route decision of request ``uid`` of ``org_id`` — 404 for a
    request that is not this organization's (another's is, for it, absent)
    or whose decision is not recorded yet (the writer flushes in the
    background)."""
    request = await InferenceRequest.objects.using(db).filter(uid=uid).first()
    if request is None or request.org_id != org_id:
        raise MarketNotFound(f"request {uid} does not exist")
    decision = await RouteDecision.objects.using(db).filter(uid=uid).first()
    if decision is None:
        raise MarketNotFound(f"the route of request {uid} is not recorded yet")
    excluded_ids = [int(key) for key in decision.excluded_offers]
    offer_ids = {*decision.candidates, *excluded_ids}
    if decision.chosen_offer_id is not None:
        offer_ids.add(decision.chosen_offer_id)
    providers = await _offer_providers(offer_ids, db)
    # Disclosed by the rules in force WHEN it was decided: an allow rule
    # ended since would otherwise make a then-private offer nameable now.
    rules = await rules_in_force(sorted(offer_ids), decision.decided_at, db)
    viewer = await viewer_provider_id(org_id, db)
    slugs = await _provider_slugs(set(providers.values()), db)

    def shown(offer_id: int) -> bool:
        provider_id = providers.get(offer_id)
        return provider_id is not None and disclosed_to(
            rules.get(offer_id, ()), org_id, provider_id, viewer
        )

    candidates = tuple(
        (offer_id, slugs.get(providers[offer_id], ""))
        for offer_id in decision.candidates
        if shown(offer_id)
    )
    excluded = tuple(
        PastExclusion(slugs.get(providers[offer_id], ""), offer_id, reason)
        for offer_id, reason in (
            (int(key), value) for key, value in decision.excluded_offers.items()
        )
        if shown(offer_id)
    )
    chosen = decision.chosen_offer_id
    if chosen is not None and not shown(chosen):
        chosen = None
    parent = (
        None
        if request.parent_request_id is None
        else await InferenceRequest.objects.using(db)
        .filter(id=request.parent_request_id)
        .first()
    )
    child = (
        await InferenceRequest.objects.using(db)
        .filter(parent_request_id=request.id)
        .first()
    )
    return PastRoute(
        uid,
        decision.decided_at,
        decision.outcome,
        decision.policy_key,
        dict(decision.request_policy),
        decision.sort,
        decision.seed,
        candidates,
        chosen,
        excluded,
        decision.demoted,
        decision.fallbacks,
        decision.board_stale,
        None if parent is None else parent.uid,
        None if child is None else child.uid,
    )


for _cls in (
    ExplainedCandidate,
    ExplainedExclusion,
    RouteExplanation,
    PastExclusion,
    PastRoute,
):
    pin_class(_cls)
