"""HTTP surface of the spot market as a market (SP1-6).

    GET    /api/v1/spot/subscriptions              → The organization's price subscriptions
    POST   /api/v1/spot/subscriptions              → Subscribe to a model's asks (201)
    DELETE /api/v1/spot/subscriptions/{id}         → Remove one
    GET    /api/internal/spot?model=&window=       → The operator's spot market: exact numbers + manipulation signals
    POST   /api/operator/offers/{id}/spot/suspend  → Suspend an offer's spot price (``spot.suspend``)
    POST   /api/operator/offers/{id}/spot/lift     → Lift the suspension

The public page (``/api/public/models/{slug}/spot``) is served beside the
leaderboard's pages (:mod:`services.marketplace.analytics_public`).

Subscriptions (organization permission ``analytics.view``): ``{"model":
slug, "metric": code, "threshold": "below"|"above"|"change_bps", "value":
"0.000002"}`` — a price per the metric's canonical unit, or ``{"amount",
"unit"}`` in any registered unit of its dimension (converted exactly, U1),
or whole basis points for ``change_bps``. Each fires ``spot.price_moved``
(:mod:`services.marketplace.spot_notify`) to the organization's webhook
endpoints subscribed to that event.

The operator's view is a platform permission (``analytics.inspect``); the
suspension verbs another (``spot.suspend``) — both held by the superuser,
by no organization role.
"""

from decimal import Decimal, InvalidOperation

from hyperdjango.clock import utc_now
from hyperdjango.database import get_db
from hyperdjango.guard import Require, guard
from hyperdjango.models import row_id_ceiling
from hyperdjango.orgs import require_org_id
from hyperdjango.response import Response
from hyperdjango.types import JSONValue
from hyperdjango.validation.core import BaseModel
from hyperdjango.validation.core import Field as VField
from services.marketplace.analytics_customer import PERM_VIEW_ANALYTICS
from services.marketplace.analytics_internal import PERM_INSPECT_ANALYTICS
from services.marketplace.analytics_read import trailing_window
from services.marketplace.market import MarketNotFound
from services.marketplace.models import CatalogModel, Offer, ThresholdKind
from services.marketplace.routing import per_unit_price
from services.marketplace.spot import (
    SUSPEND_REASON_MAX,
    lift_spot_suspension,
    policy_json,
    suspend_spot,
)
from services.marketplace.spot_market import (
    SignalsTooLarge,
    best_asks,
    current_asks,
    market_fold,
    market_json_exact,
    model_of,
    read_signals,
)
from services.marketplace.spot_notify import (
    SubscriptionRefused,
    subscribe,
    subscription_json,
    subscriptions_of,
    unsubscribe,
)

PERM_SPOT_SUSPEND = "spot.suspend"
"""The platform permission the operator's suspension verbs require."""

_SLUG_MAX = 200


class SubscriptionBody(BaseModel):
    """A price subscription as a customer states it."""

    model: str = VField(min_length=1, max_length=_SLUG_MAX)
    metric: str = VField(min_length=1, max_length=100)
    threshold: str = VField(max_length=16)
    value: str = VField(min_length=1, max_length=60)
    unit: str = VField(default="", max_length=32)


class SuspendBody(BaseModel):
    reason: str = VField(min_length=1, max_length=SUSPEND_REASON_MAX)


def _kind(raw: str) -> ThresholdKind:
    try:
        return ThresholdKind(raw)
    except ValueError:
        valid = ", ".join(k.value for k in ThresholdKind)
        raise SubscriptionRefused(f"threshold is one of {valid}") from None


def _value(body: SubscriptionBody, kind: ThresholdKind) -> Decimal:
    """The body's value as the subscription stores it: basis points, or a
    price per the metric's canonical unit (``unit`` converted exactly)."""
    try:
        amount = Decimal(body.value.strip())
    except InvalidOperation:
        raise SubscriptionRefused(f"value {body.value!r} is not a decimal") from None
    if not amount.is_finite() or amount < 0:
        raise SubscriptionRefused("value is a finite amount, not negative")
    if kind is ThresholdKind.CHANGE_BPS:
        if body.unit:
            raise SubscriptionRefused("a change_bps value names no unit")
        return amount
    return per_unit_price("value", body.metric, amount, body.unit)


def _offer_id(value: int) -> int:
    if not 0 < value <= row_id_ceiling(Offer):
        raise MarketNotFound(f"offer {value} does not exist")
    return value


def install_spot_market_routes(app) -> None:
    """Register the spot market's routes on ``app``."""
    member = (Require.org_member(), Require.org_permission(PERM_VIEW_ANALYTICS))

    @app.get("/api/v1/spot/subscriptions")
    @guard(*member)
    async def api_spot_subscriptions(request):
        """The organization's price subscriptions."""
        db = get_db()
        rows = await subscriptions_of(require_org_id(), db)
        slugs = {
            m.id: m.slug
            for m in await CatalogModel.objects.using(db)
            .filter(id__in=sorted({r.model_id for r in rows}))
            .all()
        }
        return {
            "subscriptions": [subscription_json(r, slugs.get(r.model_id)) for r in rows]
        }

    @app.post("/api/v1/spot/subscriptions")
    @guard(*member)
    async def api_spot_subscribe(request, body: SubscriptionBody):
        """Subscribe to a model's asks: 201 with the subscription; 400 for an
        unknown model, metric, threshold or a malformed value; 409 past the
        organization's limit."""
        db = get_db()
        model = await model_of(body.model, db)
        kind = _kind(body.threshold)
        row = await subscribe(
            require_org_id(),
            model.id,
            body.metric,
            kind,
            _value(body, kind),
            by=request.user.id,
            db=db,
        )
        return Response.json(subscription_json(row, model.slug), status=201)

    @app.delete("/api/v1/spot/subscriptions/{subscription_id:int}")
    @guard(*member)
    async def api_spot_unsubscribe(request, subscription_id: int):
        """Remove one of the organization's subscriptions (404 otherwise)."""
        await unsubscribe(require_org_id(), subscription_id, get_db())
        return {"removed": subscription_id}

    @app.get("/api/internal/spot")
    @guard(Require.authenticated(), Require.permission(PERM_INSPECT_ANALYTICS))
    async def api_internal_spot(request):
        """The operator's spot market: a model's exact numbers over a
        trailing window (``model``: its slug; ``window``: 24h, 72h or 7d)
        and the manipulation signals of the last hour, market-wide
        (``{"withheld": why}`` when they are past what one read loads)."""
        db = get_db()
        now = utc_now()
        answer: dict[str, JSONValue] = {}
        slug = request.query("model", "")
        if slug:
            model = await model_of(slug, db)
            window = trailing_window(request.query("window", ""), now)
            asks = await current_asks(model.id, now, db, public=False)
            fold = await market_fold(model.id, window, db)
            answer["model"] = model.slug
            answer["market"] = market_json_exact(fold, best_asks(asks), window)
        try:
            answer["signals"] = (await read_signals(db)).to_json()
        except SignalsTooLarge as exc:
            # The model's numbers answer whatever the signals' volume; the
            # signals are withheld by name, never cut.
            answer["signals"] = {"withheld": str(exc)}
        return answer

    operator = (Require.authenticated(), Require.permission(PERM_SPOT_SUSPEND))

    @app.post("/api/operator/offers/{offer_id:int}/spot/suspend")
    @guard(*operator)
    async def api_spot_suspend(request, offer_id: int, body: SuspendBody):
        """Suspend an offer's spot price now (audited): the offer is not
        routed at all until the suspension is lifted (``falls_back_to``:
        ``unroutable``, whatever its policy's ``on_stale`` said)."""
        done = await suspend_spot(
            _offer_id(offer_id), body.reason, by=request.user.id, db=get_db()
        )
        if done.ended is None:
            if done.suspended is not None:
                return {"offer_id": offer_id, "already_suspended": True}
            return Response.error(404, f"offer {offer_id} has no spot policy in force")
        return {
            "offer_id": offer_id,
            "ended": policy_json(done.ended),
            "suspended": None
            if done.suspended is None
            else policy_json(done.suspended),
            "falls_back_to": None
            if done.falls_back_to is None
            else done.falls_back_to.value,
        }

    @app.post("/api/operator/offers/{offer_id:int}/spot/lift")
    @guard(*operator)
    async def api_spot_lift(request, offer_id: int):
        """Lift an offer's suspension: it has no spot policy from now (its
        cards) until its provider sets one. 404 when it was not suspended."""
        ended = await lift_spot_suspension(
            _offer_id(offer_id), by=request.user.id, db=get_db()
        )
        if ended is None:
            return Response.error(404, f"offer {offer_id} is not suspended")
        return {"offer_id": offer_id, "lifted": policy_json(ended)}
