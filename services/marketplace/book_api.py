"""HTTP surface of the order book (OB1 asks, OB2 resting bids).

    GET    /api/public/book                  → Every instrument (public)
    GET    /api/public/book/{id}             → One book as anyone may see it (cached per second)
    GET    /api/v1/book                      → Every instrument (an organization member)
    GET    /api/v1/book/{id}                 → One book as the member's organization may see it
    GET    /api/v1/book/{id}/mine            → The organization's own resting bids there, exact (L3)
    POST   /api/v1/book/bids                 → Place a resting bid (inference.accept)
    GET    /api/v1/book/bids                 → The organization's bids, newest first
    GET    /api/v1/book/bids/{uid}           → One of them
    DELETE /api/v1/book/bids/{uid}           → Cancel it (inference.accept)
    GET    /api/provider/book/{id}           → One book as the acting provider sees it (publisher)
    GET    /api/internal/book/{id}           → One book exactly (operator)
    POST   /api/v1/market-watches            → Place a market watch (an organization member)
    GET    /api/v1/market-watches            → The organization's watches, newest first
    GET    /api/v1/market-watches/stream     → Its sse watches' notices, as server-sent events (resumable)
    GET    /api/v1/market-watches/{uid}      → One of them, with its state
    DELETE /api/v1/market-watches/{uid}      → End it

A bid (:mod:`services.marketplace.book_bids`) is a standing request that is
never sent: its body is ``{"instrument", "valid_until", "kind"
("indicative"), "max_price" (the routing language's object, per-unit caps on
the instrument's grid), "tokens_in", "max_tokens_out", "attributes",
"used_parameters", "provider"}`` on a RATE book, ``{"instrument",
"valid_until", "seats", "min_fill", "seat_hour_limit"}`` on a CAPACITY book,
and ``"replaces": <uid>`` to amend one (a cancel and a new bid — its time
priority lost). Placed by the same authority as a request (``inference.accept``)
and folded as one: above a cap in force is 403 ``bid_above_ceiling``. Its
lifecycle reaches the organization's webhook endpoints as ``book.own_order``
state snapshots.

Every book's ``bids`` is its bid depth as others may see it: price bands of
``band_ticks``, each quantity a decade band, a band only where ``k``
organizations other than the reader's rest, as of the last completed minute
(``as_of``) — never a bid, never per event.

A book (:mod:`services.marketplace.book_read`): the instrument, the event
``seq`` it stands at, per metric every price level ascending (``ticks`` on
the instrument's grid and the ``price`` they display, rounded UP from the
exact ask) with the offers at it and each one's exact ask as its card or spot
tick states it (``amount`` per ``per`` ``unit``), and ``best`` — the lowest
level of each metric. A CAPACITY book adds, per level, the seats free for the
whole term: a decade band of the OTHER providers' seats where at least ``k``
of them are there (else withheld), the viewer's own seats exactly, every
number to the operator.

What a viewer sees is decided per viewer: the public, only offers with no
allow rule; an organization, the offers the one disclosure rule shows it
(its own as a provider, and every offer some request of it could buy). An
instrument never computed, or one that does not exist, is 404.
"""

from datetime import datetime

from hyperdjango.civil import utc_instant
from hyperdjango.database import Database, get_db
from hyperdjango.guard import Require, guard
from hyperdjango.models import row_id_ceiling
from hyperdjango.orgs import OrgPrincipal, request_org_roles, require_org_id
from hyperdjango.request import Request
from hyperdjango.response import Response
from hyperdjango.types import JSONValue
from hyperdjango.validation.core import BaseModel
from hyperdjango.validation.core import Field as VField
from services.marketplace.analytics_disclosure import KAnonymity
from services.marketplace.analytics_internal import PERM_INSPECT_ANALYTICS
from services.marketplace.bids import strict_amount
from services.marketplace.book_bids import (
    BidPrincipal,
    BidRefused,
    BidSpec,
    bid_json,
    bid_of,
    bids_of,
    cancel_bid,
    open_bid,
)
from services.marketplace.book_read import (
    HeldBook,
    held_book,
    operator_depth,
    org_depth,
    public_body,
)
from services.marketplace.book_stream import (
    admit_stream_open,
    last_event_id,
    open_stream,
)
from services.marketplace.book_terms import Principal
from services.marketplace.book_watch import (
    DEFAULT_INTERVAL_SECONDS,
    MAX_INTERVAL_SECONDS,
    MIN_INTERVAL_SECONDS,
    WatchSpec,
    admit_watch_verb,
    channel_of,
    end_watch,
    open_watch,
    parse_what,
    watch_of,
    watches_json,
    watches_of,
)
from services.marketplace.capacity import MAX_SEATS
from services.marketplace.market import (
    MarketNotFound,
    provider_for_org,
    viewer_provider_id,
)
from services.marketplace.models import (
    BidKind,
    CatalogModel,
    FulfillmentMode,
    Instrument,
    ServiceTier,
    WatchChannel,
)
from services.marketplace.routing import (
    USED_PARAMETERS_MAX,
    parse_max_price,
    parse_policy,
)

PUBLIC_BOOK_MAX_AGE = 1
"""Seconds a shared cache may keep a public book answer."""

MAX_TOKENS = 10_000_000


class BidBody(BaseModel):
    """A bid as the organization states it (module docstring)."""

    instrument: int = VField(ge=1, le=row_id_ceiling(Instrument))
    valid_until: datetime
    kind: str = VField(default=BidKind.INDICATIVE.value, max_length=16)
    tokens_in: int = VField(default=0, ge=0, le=MAX_TOKENS)
    max_tokens_out: int | None = VField(default=None, ge=0, le=MAX_TOKENS)
    attributes: dict[str, str] = VField(default_factory=dict, max_length=32)
    used_parameters: list[str] = VField(
        default_factory=list, max_length=USED_PARAMETERS_MAX
    )
    seats: int | None = VField(default=None, ge=1, le=MAX_SEATS)
    min_fill: int | None = VField(default=None, ge=1, le=MAX_SEATS)
    max_price: dict[str, JSONValue] | None = None
    seat_hour_limit: str | None = VField(default=None, max_length=64)
    provider: dict[str, JSONValue] | None = None
    replaces: str | None = VField(default=None, max_length=40)


class WatchBody(BaseModel):
    """A market watch as the organization states it
    (:mod:`services.marketplace.book_watch`)."""

    instrument: int = VField(ge=1, le=row_id_ceiling(Instrument))
    metric: str = VField(min_length=1, max_length=100)
    when: dict[str, JSONValue]
    what: dict[str, JSONValue] | None = None
    min_interval_seconds: int = VField(
        default=DEFAULT_INTERVAL_SECONDS,
        ge=MIN_INTERVAL_SECONDS,
        le=MAX_INTERVAL_SECONDS,
    )
    channel: str = VField(default=WatchChannel.WEBHOOK.value, max_length=16)


def spec_of(body: BidBody) -> BidSpec:
    """A bid body read strictly: the routing language's readers for its
    price and policy, a plain decimal for the seat-hour limit, an aware
    instant for its end — each refused by name."""
    try:
        kind = BidKind(body.kind)
    except ValueError:
        raise BidRefused(
            f"kind: one of {', '.join(k.value for k in BidKind)}", {"bid": ["kind"]}
        ) from None
    try:
        until = utc_instant(body.valid_until, "valid_until")
    except ValueError as exc:
        raise BidRefused(str(exc), {"bid": ["valid_until"]}) from None
    return BidSpec(
        instrument_id=body.instrument,
        valid_until=until,
        kind=kind,
        tokens_in=body.tokens_in,
        max_tokens_out=body.max_tokens_out,
        attributes=dict(body.attributes),
        used_parameters=tuple(body.used_parameters),
        seats=body.seats,
        min_fill=body.min_fill,
        max_price=None if body.max_price is None else parse_max_price(body.max_price),
        seat_hour_limit=None
        if body.seat_hour_limit is None
        else strict_amount("seat_hour_limit", body.seat_hour_limit),
        policy=None if body.provider is None else parse_policy(body.provider),
        replaces=body.replaces,
    )


def request_principal(request) -> BidPrincipal:
    """Who acts: the organization, the member (a key's creator), the key,
    and the member's roles there — the same the accept reads."""
    user = request.user
    key_id = user.key_id if isinstance(user, OrgPrincipal) else None
    return BidPrincipal(require_org_id(), user.id, key_id, request_org_roles(request))


def principal_actor(principal: BidPrincipal) -> str:
    if principal.key_id is not None:
        return f"key:{principal.key_id}"
    return f"user:{principal.user_id}"


async def _held(instrument_id: int, db: Database) -> HeldBook:
    if not 0 < instrument_id <= row_id_ceiling(Instrument):
        raise MarketNotFound(f"instrument {instrument_id} does not exist")
    held = await held_book(instrument_id, db)
    if held is None:
        raise MarketNotFound(f"instrument {instrument_id} has no book")
    return held


async def instruments_json(db: Database) -> dict[str, JSONValue]:
    """Every instrument, with what it is a book of."""
    rows = await Instrument.objects.using(db).order_by("id").all()
    models = {
        m.id: m.slug
        for m in await CatalogModel.objects.using(db)
        .filter(id__in=sorted({r.model_id for r in rows}))
        .all()
    }
    modes = {
        m.id: m.code
        for m in await FulfillmentMode.objects.using(db)
        .filter(id__in=sorted({r.mode_id for r in rows}))
        .all()
    }
    tiers = {
        t.id: t.code
        for t in await ServiceTier.objects.using(db)
        .filter(id__in=sorted({r.tier_id for r in rows}))
        .all()
    }
    return {
        "instruments": [
            {
                "id": r.id,
                "model": models.get(r.model_id, ""),
                "mode": modes.get(r.mode_id, ""),
                "tier": tiers.get(r.tier_id, ""),
                "currency": r.currency,
                "class": r.kind.value,
                "term_hours": r.term_hours,
                "tick": format(r.tick, "f"),
            }
            for r in rows
        ]
    }


def _public(request: Request, body: bytes) -> Response:
    response = Response(body=body, content_type="application/json")
    response.set_etag()
    response.cache_control(public=True, max_age=PUBLIC_BOOK_MAX_AGE)
    response.check_not_modified(request)
    return response


def install_book_routes(app, perm_publish: str, perm_accept: str) -> None:
    """Register the order book's routes on ``app``; ``perm_publish`` is the
    organization permission a provider's publisher holds, ``perm_accept``
    the one a buyer holds (a bid is a standing request)."""

    @app.get("/api/public/book")
    async def public_instruments(request):
        """Every instrument — anyone."""
        return _public(request, Response.json(await instruments_json(get_db())).body)

    @app.get("/api/public/book/{instrument_id:int}")
    async def public_book(request, instrument_id: int):
        """One book as anyone may see it: the asks of publicly offered
        offers, sizes banded where enough providers are there."""
        held = await _held(instrument_id, get_db())
        return _public(request, public_body(held, KAnonymity.from_settings()))

    member = (Require.org_member(),)

    @app.get("/api/v1/book")
    @guard(*member)
    async def member_instruments(request):
        """Every instrument."""
        return await instruments_json(get_db())

    @app.get("/api/v1/book/{instrument_id:int}")
    @guard(*member)
    async def member_book(request, instrument_id: int):
        """One book as the member's organization may see it."""
        db = get_db()
        org_id = require_org_id()
        held = await _held(instrument_id, db)
        return await org_depth(
            held,
            org_id,
            await viewer_provider_id(org_id, db),
            db,
            KAnonymity.from_settings(),
        )

    buyer = (Require.org_member(), Require.org_permission(perm_accept))

    @app.post("/api/v1/book/bids")
    @guard(*buyer)
    async def place_bid(request, body: BidBody):
        """Place a resting bid: 201 with it as the organization reads it —
        its state (``open``; the job judges it at its next pass) and its own
        event count (``events``; the book-wide seq and priority are never
        shown — they count other organizations' bid events). Refused
        by name: 400 (terms off the instrument's class, grid or currency;
        ``firm_on_rate``), 403 (``bid_above_ceiling``, as a request),
        404 (no such instrument, or no book yet), 409 (``bid_limit``; a
        ``replaces`` that no longer rests), 429 (the organization's rate)."""
        db = get_db()
        bid, state = await open_bid(spec_of(body), request_principal(request), db)
        at = await db.query_val("SELECT clock_timestamp()")
        return Response.json(bid_json(bid, state, None, at), status=201)

    @app.get("/api/v1/book/bids")
    @guard(*member)
    async def my_bids(request):
        """The organization's bids, newest first — every one, exact."""
        return {"bids": await bids_of(require_org_id(), get_db())}

    @app.get("/api/v1/book/bids/{uid}")
    @guard(*member)
    async def my_bid(request, uid: str):
        """One of the organization's bids (another's: 404)."""
        return await bid_of(require_org_id(), uid, get_db())

    @app.delete("/api/v1/book/bids/{uid}")
    @guard(*buyer)
    async def withdraw_bid(request, uid: str):
        """Cancel one of the organization's resting bids — answered once
        the cancellation is the book's event, so no cross the book finds
        after it can see the bid. 404 another organization's, 409 one that
        no longer rests."""
        db = get_db()
        principal = request_principal(request)
        await cancel_bid(principal.org_id, uid, db, actor=principal_actor(principal))
        return await bid_of(principal.org_id, uid, db)

    @app.post("/api/v1/market-watches")
    @guard(*member)
    async def place_watch(request, body: WatchBody):
        """Place a market watch: 201 with it and its baseline (the best ask
        it watches now — a watch never fires for the state it was placed
        in). Refused by name: 400 (a clause off the grammar or the grid, a
        ``what`` stating a request field, a metric the book does not
        price), 404 (no such instrument), 409 (``watches_per_org``,
        ``watches_per_instrument``), 429 (the organization's rate)."""
        db = get_db()
        principal = request_principal(request)
        await admit_watch_verb(principal.org_id)
        watch, _ = await open_watch(
            WatchSpec(
                instrument_id=body.instrument,
                metric=body.metric,
                when=body.when,
                what=parse_what(body.what),
                min_interval_seconds=body.min_interval_seconds,
                channel=channel_of(body.channel),
            ),
            Principal(principal.org_id, principal.user_id, principal.key_id),
            db,
        )
        (placed,) = await watches_json([watch], db)
        return Response.json(placed, status=201)

    @app.get("/api/v1/market-watches")
    @guard(*member)
    async def my_watches(request):
        """The organization's watches, newest first — live and ended."""
        db = get_db()
        return {
            "watches": await watches_json(await watches_of(require_org_id(), db), db)
        }

    @app.get("/api/v1/market-watches/stream")
    @guard(*member)
    async def watch_stream(request):
        """The organization's watch stream (server-sent events,
        :mod:`services.marketplace.book_stream`): every notice of its
        ``sse`` watches, resumable with ``Last-Event-ID``.

        ONE stream per member or key of the organization per server
        process: a newer stream of the same member or key on the same
        process supersedes this one (sent ``superseded``); behind a load
        balancer two processes may each hold one, and each carries every
        notice. Opening one counts against that member's or key's own rate
        (429 past it — a reconnect loop spends only its own budget, never
        the organization's watch verbs or another member's stream); 503 with
        ``Retry-After`` when this process serves as many streams as it may. ``HEAD`` answers what a
        ``GET`` would, opening nothing: no slot taken, no stream
        superseded."""
        if request.method == "HEAD":
            return Response(status=200, content_type="text/event-stream")
        principal = request_principal(request)
        who = principal_actor(principal)
        await admit_stream_open(principal.org_id, who)
        stream = open_stream(
            principal.org_id,
            who,
            last_event_id(request.headers.get("last-event-id", "")),
            get_db(),
        )
        return Response.sse(stream)

    @app.get("/api/v1/market-watches/{uid}")
    @guard(*member)
    async def my_watch(request, uid: str):
        """One of the organization's watches (another's: 404)."""
        db = get_db()
        watch = await watch_of(require_org_id(), uid, db)
        (shown,) = await watches_json([watch], db)
        return shown

    @app.delete("/api/v1/market-watches/{uid}")
    @guard(*member)
    async def stop_watch(request, uid: str):
        """End one of the organization's watches: no notice after this
        answers (a held one is dropped). 404 another organization's, 409 one
        already ended."""
        db = get_db()
        principal = request_principal(request)
        await admit_watch_verb(principal.org_id)
        watch = await end_watch(
            principal.org_id, uid, db, actor=principal_actor(principal)
        )
        (ended,) = await watches_json([watch], db)
        return ended

    @app.get("/api/v1/book/{instrument_id:int}/mine")
    @guard(*member)
    async def my_orders(request, instrument_id: int):
        """L3 of the organization's own orders on one book: its resting bids
        there in time priority, exact."""
        db = get_db()
        await _held(instrument_id, db)
        return {
            "instrument": instrument_id,
            "bids": await bids_of(
                require_org_id(), db, instrument_id=instrument_id, resting_only=True
            ),
        }

    publisher = (Require.org_member(), Require.org_permission(perm_publish))

    @app.get("/api/provider/book/{instrument_id:int}")
    @guard(*publisher)
    async def provider_book(request, instrument_id: int):
        """One book as the acting provider sees it: its own offers and its
        own deployments' seats exactly, the others as disclosure allows."""
        db = get_db()
        org_id = require_org_id()
        provider = await provider_for_org(org_id, db, selling=False)
        held = await _held(instrument_id, db)
        return await org_depth(
            held, org_id, provider.id, db, KAnonymity.from_settings()
        )

    operator = (Require.authenticated(), Require.permission(PERM_INSPECT_ANALYTICS))

    @app.get("/api/internal/book/{instrument_id:int}")
    @guard(*operator)
    async def internal_book(request, instrument_id: int):
        """One book exactly — every offer, every size. (Replaying a book
        from its log is the operator's audited verb:
        ``POST /api/operator/book/{id}/verify``, permission ``book.replay``.)"""
        db = get_db()
        held = await _held(instrument_id, db)
        # A copy: the rendering is this thread's cached answer, never
        # written into.
        return dict(operator_depth(held, KAnonymity.from_settings()))
