"""Fallback after dispatch: the next candidate of a request's frozen route, as a new request.

The router dispatched a request and the attempt failed (a connect error, an
upstream 5xx, a timeout of its own). :func:`fall_back` — ``POST
/api/v1/requests/{uid}/fallback``, the router's alone like usage and cancel
— routes it again:

1. **The frozen route.** The request's snapshot holds, written in the
   accept's own transaction, the candidates it was ranked against (the
   first :data:`~services.marketplace.candidates.ROUTE_TOP_K`, in order),
   the request's own ``provider`` object and the parameters it declared
   (:attr:`~services.marketplace.models.RequestSnapshot.route_candidates`)
   — so every accepted request can fall back, whatever became of its
   :class:`~services.marketplace.models.RouteDecision` (telemetry, written
   in the background, never read here). The next candidates are those after
   the failed request's offer — never a re-ranking: the order the
   customer's sort produced at accept is the order it falls back in.
2. **Still live, still within the policy.** The pipeline runs again at the
   new instant (:func:`~services.marketplace.accept.route_order` — the view,
   the policy of the organization, app and key as they are NOW folded with
   the request's own, the reservations held now); a frozen candidate that
   ended, or that the policy now excludes, is skipped. A policy with
   ``allow_fallbacks: false`` is a 409 (:class:`FallbackNotAllowed`); no
   candidate left a 409 (:class:`NoFallbackCandidate`).
3. **One transaction.** Under the failed request's lock: it must still be
   in flight (a request that succeeded, was cancelled, timed out, or is a
   batch item is a 409 — :class:`~services.marketplace.traffic.RequestClosed`);
   it is closed ``failed`` with ``error_code = "fallback"`` through the
   state writer (:func:`~services.marketplace.traffic.fail_for_fallback`:
   nothing charged for the failure, its hold released, its place in flight
   freed), and the next candidates are admitted as accept admits them
   (:func:`~services.marketplace.accept.admit_first` — a contract, every
   quota bucket, reservations — the offer- or listing-scoped buckets moving
   on to the next) into a NEW request (:func:`~services.marketplace.accept.
   open_request`) whose ``parent_request_id`` is the failed one, with its
   own snapshot priced now. A refusal rolls the whole transaction back: the
   failed request stays in flight, and the router reports it as it would
   have.

**Idempotent.** ``parent_request_id`` is unique: a request falls back once.
Asking again answers the request it fell back to (``duplicate: true``) and
writes nothing; the next fallback is the new request's.

The new request freezes its own route on its snapshot (the remaining
candidates, in the frozen order, the request's policy copied), so it can fall
back in turn, and leaves its own route decision, which explain reads like any
other. A fallback that is refused leaves no route decision — it admitted
nothing and no request carries its uid; the router has the refusal's 409 /
429 body, and ``hyperdjango_marketplace_route_fallbacks_total{result}``
counts every ask by result.

Usage:
    fell = await fall_back(uid, db=db)
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.enums import Enum
from hyperdjango.exceptions import register_exception_status
from hyperdjango.immortal import immortal, pin_class
from hyperdjango.telemetry.metrics import CounterVec
from hyperdjango.types import JSONValue
from services.marketplace.accept import (
    ROUTE_QUOTA_RETRIES,
    Placement,
    Refusal,
    RequestOrder,
    SpotAskMoved,
    SpotRecheck,
    admit_first,
    open_request,
    route_order,
    trail_for,
)
from services.marketplace.candidates import Ranked
from services.marketplace.contracts import NoContract
from services.marketplace.market import MarketNotFound
from services.marketplace.models import (
    PENDING_STATES,
    CatalogModel,
    FulfillmentMode,
    InferenceRequest,
    Provider,
    RequestSnapshot,
    RouteOutcome,
    ServiceTier,
)
from services.marketplace.policy import TOKENS_IN
from services.marketplace.quotas import QuotaExhausted, pool_of
from services.marketplace.routing import RoutingPolicyRefused, parse_policy
from services.marketplace.traffic import (
    MAX_TOKENS_OUT,
    RequestClosed,
    UnratableSale,
    fail_for_fallback,
    locked_request,
    new_request_uid,
    refuse_closed,
)


class FallbackResult(Enum):
    """What one fallback ask did — a bounded label."""

    ROUTED = "routed"
    DUPLICATE = "duplicate"
    NOT_ALLOWED = "not_allowed"
    NO_CANDIDATE = "no_candidate"
    CLOSED = "closed"
    REFUSED = "refused"


ROUTE_FALLBACKS = CounterVec(
    "hyperdjango_marketplace_route_fallbacks_total",
    "Fallbacks the router asked for after a failed attempt, by result.",
    ("result",),
)


class FallbackRefused(ValueError):
    """A fallback that cannot be made (409)."""


class FallbackNotAllowed(FallbackRefused):
    """The request's routing policy says ``allow_fallbacks: false``."""


class NoFallbackCandidate(FallbackRefused):
    """No candidate of the request's frozen route after its offer is still
    live and within its policy now."""


register_exception_status(FallbackRefused, 409, safe_detail=True)


@dataclass(frozen=True, slots=True)
class FellBack:
    """A fallback: the request that failed, the new request it fell back to
    (its snapshot and provider slug), and whether this ask made it or found
    it made (``duplicate``)."""

    parent: InferenceRequest
    request: InferenceRequest
    snapshot: RequestSnapshot
    provider: str
    duplicate: bool

    def to_json(self) -> dict[str, JSONValue]:
        snap = self.snapshot
        return {
            "id": self.request.uid,
            "parent": self.parent.uid,
            "parent_state": self.parent.state.value,
            "state": self.request.state.value,
            "provider": self.provider,
            "offer_id": snap.offer_id,
            "listing_id": snap.listing_id,
            "deployment_id": snap.deployment_id,
            "deployment_policy_id": snap.deployment_policy_id,
            "currency": snap.currency,
            "priced_at": snap.priced_at.isoformat(),
            "duplicate": self.duplicate,
        }


def _refused[E: "Exception"](result: FallbackResult, exc: E) -> E:
    """Count ``exc``'s refusal; the caller raises it."""
    ROUTE_FALLBACKS.inc_tuple((result.value,))
    return exc


async def _child_of(request_id: int, db: Database) -> InferenceRequest | None:
    return (
        await InferenceRequest.objects.using(db)
        .filter(parent_request_id=request_id)
        .first()
    )


async def _fell_back(
    parent: InferenceRequest, child: InferenceRequest, duplicate: bool, db: Database
) -> FellBack:
    snapshot = (
        await RequestSnapshot.objects.using(db).filter(request_id=child.id).first()
    )
    if snapshot is None:
        raise MarketNotFound(f"request {child.uid} has no snapshot")
    provider = await Provider.objects.using(db).filter(id=snapshot.provider_id).first()
    return FellBack(
        parent,
        child,
        snapshot,
        "" if provider is None else provider.slug,
        duplicate,
    )


def order_of(
    snapshot: RequestSnapshot,
    model: CatalogModel,
    mode: FulfillmentMode,
    tier: ServiceTier,
) -> RequestOrder:
    """The order a request was accepted on, as its snapshot froze it — its
    declared input, facts and currency, its own policy and parameters —
    what its fallback routes again. ``allow_providers`` is not needed: the
    fallback only admits the frozen candidates, which were within it."""
    declared = dict(snapshot.declared)
    tokens_in = declared.pop(TOKENS_IN, 0)
    max_tokens_out = declared.pop(MAX_TOKENS_OUT, 0)
    return RequestOrder(
        model=model.slug,
        mode=mode.code,
        tier=tier.code,
        tokens_in=tokens_in,
        max_tokens_out=max_tokens_out,
        attributes=dict(snapshot.attributes),
        currency=snapshot.currency,
        quantities=declared,
        provider=parse_policy(snapshot.request_policy)
        if snapshot.request_policy
        else None,
        used_parameters=tuple(snapshot.used_parameters),
    )


def next_candidates(
    decided: Ranked | Refusal, frozen: Sequence[int], failed_offer_id: int
) -> Ranked:
    """The frozen candidates after ``failed_offer_id`` that the pipeline
    kept at the new instant (``decided``), in the FROZEN order (never
    re-ranked); none when the pipeline refused."""
    if isinstance(decided, Refusal):
        return Ranked([], "default", None, False)
    by_offer = {c.line.offer_id: c for c in decided.candidates}
    ordered = [
        by_offer[offer_id]
        for offer_id in frozen
        if offer_id != failed_offer_id and offer_id in by_offer
    ]
    return Ranked(ordered, decided.sort, decided.seed, decided.stale)


async def fall_back(uid: str, *, db: Database) -> FellBack:
    """Fall request ``uid`` back to the next candidate of its frozen route,
    as a new request (module docstring). 404 for a request that does not
    exist; 409 when it may not fall back, or nothing is left to fall back
    to."""
    found = await InferenceRequest.objects.using(db).filter(uid=uid).first()
    snapshot = (
        None
        if found is None
        else await RequestSnapshot.objects.using(db).filter(request_id=found.id).first()
    )
    if found is None or snapshot is None:
        raise MarketNotFound(f"request {uid} does not exist")
    made = await _child_of(found.id, db)
    if made is not None:
        ROUTE_FALLBACKS.inc_tuple((FallbackResult.DUPLICATE.value,))
        return await _fell_back(found, made, True, db)
    model = await CatalogModel.objects.using(db).filter(id=snapshot.model_id).first()
    mode = await FulfillmentMode.objects.using(db).filter(id=snapshot.mode_id).first()
    tier = await ServiceTier.objects.using(db).filter(id=snapshot.tier_id).first()
    if model is None or mode is None or tier is None:
        raise MarketNotFound(f"request {uid}: its catalog rows are gone")
    order = order_of(snapshot, model, mode, tier)
    pool = await pool_of(mode, db)
    at = utc_now()
    new_uid = new_request_uid()
    what = f"{model.slug} {mode.code}/{tier.code} in {order.currency}"
    trail = trail_for(
        new_uid,
        at,
        order,
        org_id=snapshot.org_id,
        key_id=snapshot.key_id,
        app_id=snapshot.client_app_id,
        model=model,
        mode=mode,
        tier=tier,
    )
    try:
        routed = await route_order(
            order,
            model,
            mode,
            tier,
            at,
            trail.seed,
            org_id=snapshot.org_id,
            app_id=snapshot.client_app_id,
            key_id=snapshot.key_id,
            what=what,
            db=db,
        )
    except RoutingPolicyRefused as exc:
        raise _refused(FallbackResult.REFUSED, exc) from None
    compiled = routed.screened.resolved.compiled
    if not compiled.allow_fallbacks:
        raise _refused(
            FallbackResult.NOT_ALLOWED,
            FallbackNotAllowed(
                f"request {uid} is routed under allow_fallbacks: false — it does "
                "not fall back"
            ),
        )
    route = next_candidates(
        routed.decided, snapshot.route_candidates, snapshot.offer_id
    )
    if not route.candidates:
        raise _refused(
            FallbackResult.NO_CANDIDATE,
            NoFallbackCandidate(
                f"no candidate of request {uid}'s route after offer "
                f"{snapshot.offer_id} is still on sale within its policy"
            ),
        )
    frozen = frozenset(snapshot.route_candidates)
    trail.policy_key = compiled.generation_key
    # What the new instant excluded of the frozen route (the rest of the
    # market was never a candidate of this request).
    trail.excluded = [e for e in routed.excluded if e.offer_id in frozen]
    trail.bids(compiled)
    trail.route = route
    placement = Placement(
        new_uid,
        at,
        order,
        model,
        mode,
        tier,
        pool,
        snapshot.org_id,
        snapshot.user_id,
        snapshot.key_id,
        snapshot.client_app_id,
        parent_request_id=found.id,
        route_candidates=tuple(route.top()),
        policy=routed.screened.resolved.compiled,
    )
    raced: InferenceRequest | None = None
    try:
        async with db.transaction():
            parent = await locked_request(found.id, db)
            raced = await _child_of(found.id, db)
            if raced is None:
                _check_in_flight(parent, uid, at)
                await fail_for_fallback(parent, at, db)
                admitted = await admit_first(
                    [c.line for c in route.candidates[: 1 + ROUTE_QUOTA_RETRIES]],
                    org_id=snapshot.org_id,
                    key_id=snapshot.key_id,
                    pool=pool,
                    held=routed.held,
                    tokens_in=order.tokens_in,
                    max_tokens_out=order.max_tokens_out,
                    at=at,
                    what=what,
                    db=db,
                    recheck=SpotRecheck(routed.screened, order),
                )
                provider = routed.screened.buyer.providers[admitted.line.provider_id]
                request, new_snapshot = await open_request(
                    placement, admitted, provider, db
                )
    except RequestClosed as exc:
        raise _refused(FallbackResult.CLOSED, exc) from None
    except (NoContract, UnratableSale, QuotaExhausted, SpotAskMoved) as exc:
        raise _refused(FallbackResult.REFUSED, exc) from None
    if raced is not None:
        ROUTE_FALLBACKS.inc_tuple((FallbackResult.DUPLICATE.value,))
        return await _fell_back(found, raced, True, db)
    ROUTE_FALLBACKS.inc_tuple((FallbackResult.ROUTED.value,))
    await trail.record(
        RouteOutcome.ROUTED,
        request_id=request.id,
        chosen_offer_id=admitted.line.offer_id,
        fallbacks=admitted.fallbacks,
    )
    return FellBack(parent, request, new_snapshot, provider.slug, False)


def _check_in_flight(parent: InferenceRequest, uid: str, at: datetime) -> None:
    """Refuse (409) a request that is not a call in flight: a batch item, one
    past its answer deadline, or one that ended."""
    if parent.due_by is not None:
        raise RequestClosed(
            f"request {uid} is a batch item: the router falls back a call it "
            "answers, not an item of a customer's job"
        )
    refuse_closed(parent, at)
    if parent.state not in PENDING_STATES:
        raise RequestClosed(
            f"request {uid} already {parent.state.value}: only a request in "
            "flight falls back"
        )


pin_class(FellBack)
pin_class(FallbackResult)
for _member in FallbackResult:
    immortal(_member)
    immortal(_member.value)
