"""HTTP surface of spot prices — a provider's policy and its pushed asks.

    POST /api/provider/offers/{id}/spot-policy      → Put a spot policy in force on an offer (publisher)
    POST /api/provider/offers/{id}/spot-policy/end  → End it now: the offer sells at its cards
    GET  /api/provider/offers/{id}/spot             → The policy in force, the current tick, announced increases
    POST /api/provider/offers/{id}/spot             → Push one ask (201; a retry of the key answers 200)
    POST /api/provider/spot                         → Push up to 500 offers' asks, answered per offer

An offer that is not the acting provider's answers 404, as one that does not
exist (the disclosure rule). Prices are exact decimal strings (metric →
amount per the unit and ``per`` of the card's price of that metric); a
malformed amount is a 400 naming it, never rounded. Pushes are rate limited
per provider organization (``SPOT_PUSH_RPM``) and per offer by the policy's
``min_interval``, both 429 with ``Retry-After``; policy changes (a set or an
end) per offer by ``MARKETPLACE_SPOT_POLICY_MIN_INTERVAL`` (429). A change
that could sell above the ask in force begins only after the increase notice
in force (its ``valid_from`` / ``valid_until`` say when). The verbs are
:mod:`services.marketplace.spot`.
"""

from datetime import timedelta
from decimal import Decimal, InvalidOperation

from hyperdjango.database import get_db
from hyperdjango.guard import Require, guard
from hyperdjango.models import row_id_ceiling
from hyperdjango.orgs import require_org_id
from hyperdjango.response import Response
from hyperdjango.validation.core import BaseModel
from hyperdjango.validation.core import Field as VField
from services.marketplace.market import MarketNotFound, provider_for_org
from services.marketplace.models import (
    SPOT_MAX_METRICS,
    Offer,
    OnStale,
    PricingWindow,
    Provider,
    SpotMode,
)
from services.marketplace.spot import (
    SPOT_BATCH_MAX,
    SPOT_KEY_MAX,
    PushSpec,
    SpotPolicySpec,
    SpotRefused,
    admit_push,
    end_spot_policy,
    policy_json,
    push_tick,
    push_ticks,
    set_spot_policy,
    spot_view,
)
from services.marketplace.spot_modes import FormulaSpec, ScheduleSpec, formula_of

_DAY_SECONDS = 86_400


class ScheduleBody(BaseModel):
    """A schedule: one of the provider's windows and the prices while it is
    open and while it is closed (metric → exact decimal string)."""

    window_id: int = VField(ge=1, le=row_id_ceiling(PricingWindow))
    open: dict[str, str]
    closed: dict[str, str]


class FormulaBody(BaseModel):
    """A demand formula (:mod:`services.marketplace.spot_modes`): decimals
    as exact strings."""

    base: dict[str, str]
    target: str = VField(max_length=40)
    k: str = VField(max_length=40)
    smoothing: str = VField(max_length=40)
    period_seconds: int = VField(ge=1, le=_DAY_SECONDS)
    declared_rps: str = VField(max_length=40)
    index: str = VField(default="utilization", max_length=32)


class SpotPolicyBody(BaseModel):
    """A spot policy as a provider states it; durations in whole seconds.
    ``schedule`` with mode ``schedule``, ``formula`` with mode ``formula``."""

    metrics: list[str] = VField(min_length=1, max_length=SPOT_MAX_METRICS)
    floor: dict[str, str]
    ceiling: dict[str, str]
    max_step_bps: int = VField(ge=1, le=10_000)
    min_interval_seconds: int = VField(ge=1, le=_DAY_SECONDS)
    default_ttl_seconds: int = VField(ge=1, le=_DAY_SECONDS)
    lock_ttl_seconds: int = VField(ge=1, le=_DAY_SECONDS)
    increase_notice_seconds: int = VField(default=0, ge=0, le=_DAY_SECONDS)
    on_stale: str = VField(default=OnStale.BASE.value, max_length=16)
    mode: str = VField(default=SpotMode.PUSH.value, max_length=16)
    schedule: ScheduleBody | None = None
    formula: FormulaBody | None = None


def _schedule(body: ScheduleBody | None) -> ScheduleSpec | None:
    if body is None:
        return None
    return ScheduleSpec(
        body.window_id,
        _amounts("schedule.open price of", body.open),
        _amounts("schedule.closed price of", body.closed),
    )


def _formula(body: FormulaBody | None) -> FormulaSpec | None:
    """The body through the formula's one strict reader."""
    if body is None:
        return None
    if len(body.base) > SPOT_MAX_METRICS:
        raise SpotRefused(f"formula.base names at most {SPOT_MAX_METRICS} metrics")
    return formula_of(
        {
            "base": dict(body.base),
            "index": body.index,
            "target": body.target,
            "k": body.k,
            "smoothing": body.smoothing,
            "period_seconds": body.period_seconds,
            "declared_rps": body.declared_rps,
        }
    )


class SpotEndBody(BaseModel):
    reason: str = VField(default="", max_length=500)


class SpotPushBody(BaseModel):
    """One ask: every metric of the policy priced; ``provider_prices`` under
    a spread contract; ``ttl_seconds`` 0 for the policy's default."""

    prices: dict[str, str]
    provider_prices: dict[str, str] = VField(default_factory=dict)
    ttl_seconds: int = VField(default=0, ge=0, le=_DAY_SECONDS)
    idempotency_key: str = VField(min_length=1, max_length=SPOT_KEY_MAX)


class SpotBatchItemBody(SpotPushBody):
    offer_id: int = VField(ge=1, le=row_id_ceiling(Offer))


class SpotBatchBody(BaseModel):
    offers: list[SpotBatchItemBody] = VField(min_length=1, max_length=SPOT_BATCH_MAX)


def _amount(label: str, raw: str) -> Decimal:
    """``raw`` as the exact decimal it was written as — never through a
    float — or a 400 naming it."""
    try:
        amount = Decimal(raw.strip())
    except InvalidOperation:
        raise SpotRefused(f"{label} {raw!r} is not a decimal amount") from None
    if not amount.is_finite():
        raise SpotRefused(f"{label} {raw!r} is not a finite amount")
    return amount


def _amounts(label: str, raw: dict[str, str]) -> dict[str, Decimal]:
    if len(raw) > SPOT_MAX_METRICS:
        raise SpotRefused(f"{label} names at most {SPOT_MAX_METRICS} metrics")
    return {
        metric: _amount(f"{label} {metric}", value) for metric, value in raw.items()
    }


def _member[E: "OnStale | SpotMode"](kind: type[E], raw: str, what: str) -> E:
    try:
        return kind(raw)
    except ValueError:
        valid = ", ".join(str(m.value) for m in kind)
        raise SpotRefused(f"{what} must be one of {valid}") from None


def _push(offer_id: int, body: SpotPushBody) -> PushSpec:
    return PushSpec(
        offer_id,
        _amounts("price of", body.prices),
        _amounts("provider price of", body.provider_prices),
        None if body.ttl_seconds == 0 else timedelta(seconds=body.ttl_seconds),
        body.idempotency_key,
    )


def _offer_id(value: int) -> int:
    """A path's offer id, or the 404 of a row that cannot exist."""
    if not 0 < value <= row_id_ceiling(Offer):
        raise MarketNotFound(f"offer {value} does not exist")
    return value


async def _provider() -> Provider:
    return await provider_for_org(require_org_id())


def install_spot_routes(app, perm_publish: str) -> None:
    """Register the spot routes on ``app``; ``perm_publish`` is the
    organization permission a provider's publisher holds."""
    publisher = (Require.org_member(), Require.org_permission(perm_publish))

    @app.post("/api/provider/offers/{offer_id:int}/spot-policy")
    @guard(*publisher)
    async def api_spot_policy(request, offer_id: int, body: SpotPolicyBody):
        """Put a spot policy in force on one of the provider's offers from
        now — or, when it could sell above the ask in force, from the end of
        the increase notice in force (``valid_from`` says which); the
        previous one ends where it begins."""
        spec = SpotPolicySpec(
            metrics=tuple(body.metrics),
            floor=_amounts("floor of", body.floor),
            ceiling=_amounts("ceiling of", body.ceiling),
            max_step_bps=body.max_step_bps,
            min_interval=timedelta(seconds=body.min_interval_seconds),
            default_ttl=timedelta(seconds=body.default_ttl_seconds),
            lock_ttl=timedelta(seconds=body.lock_ttl_seconds),
            increase_notice=timedelta(seconds=body.increase_notice_seconds),
            on_stale=_member(OnStale, body.on_stale, "on_stale"),
            mode=_member(SpotMode, body.mode, "mode"),
            schedule=_schedule(body.schedule),
            formula=_formula(body.formula),
        )
        policy = await set_spot_policy(
            await _provider(),
            _offer_id(offer_id),
            spec,
            by=request.user.id,
            db=get_db(),
        )
        return Response.json(policy_json(policy), status=201)

    @app.post("/api/provider/offers/{offer_id:int}/spot-policy/end")
    @guard(*publisher)
    async def api_spot_policy_end(request, offer_id: int, body: SpotEndBody):
        """End the offer's spot policy now — or at the end of the increase
        notice in force when its cards could sell above its ask
        (``valid_until`` says which; 404 when none is in force)."""
        ended = await end_spot_policy(
            await _provider(),
            _offer_id(offer_id),
            by=request.user.id,
            reason=body.reason,
            db=get_db(),
        )
        if ended is None:
            return Response.error(404, f"offer {offer_id} has no spot policy in force")
        return Response.json(policy_json(ended))

    @app.get("/api/provider/offers/{offer_id:int}/spot")
    @guard(*publisher)
    async def api_spot_read(request, offer_id: int):
        """The offer's spot state as stored."""
        return Response.json(
            await spot_view(await _provider(), _offer_id(offer_id), get_db())
        )

    @app.post("/api/provider/offers/{offer_id:int}/spot")
    @guard(*publisher)
    async def api_spot_push(request, offer_id: int, body: SpotPushBody):
        """Push one ask: 201 with the tick, 200 for a retry of its key."""
        provider = await _provider()
        await admit_push(provider)
        posted = await push_tick(
            provider, _push(_offer_id(offer_id), body), by=request.user.id, db=get_db()
        )
        return Response.json(posted.to_json(), status=200 if posted.replayed else 201)

    @app.post("/api/provider/spot")
    @guard(*publisher)
    async def api_spot_push_batch(request, body: SpotBatchBody):
        """Push up to 500 offers' asks, each in its own transaction; one
        offer's refusal never stops another's. 200 with a result per offer
        (its own status, tick or detail)."""
        provider = await _provider()
        await admit_push(provider)
        results = await push_ticks(
            provider,
            [_push(item.offer_id, item) for item in body.offers],
            by=request.user.id,
            db=get_db(),
        )
        return Response.json({"results": [r.to_json() for r in results]})
