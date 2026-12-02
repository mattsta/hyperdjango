#!/usr/bin/env python3
# hyper-test: e2e
"""Marketplace bids and price locks, end to end (SP1-3, SP1-4).

One fresh database (``hyper setup --drop --seed``), one native server
(``AppRunner``). Both llama-3.1-70b realtime offers are put on spot asks so
their prices are known whatever the New York clock says: acme's at 0.50 /
2.00 per million input / output tokens (its policy honours a price lock for
one second), globex's at 0.70 / 1.00 (a minute). The operator signs globex's
llama listing a contract that honours capped bids; acme's terms do not.

  - **per-unit bid**: ``X-Max-Price: tokens_out=1.5/M_tokens`` routes every
    accept to globex (acme's 2.00 is above it); explain lists acme excluded
    at the price stage, ``above_max_price``, naming ``max_price.tokens_out``
    and the source (the request); a malformed bid header is 400 by name;
  - **budget**: no ``max_tokens_out`` and ``X-Max-Price-Request: 0.0017`` on
    globex — 1,000 input tokens cost 0.0007, so the accept answers
    ``max_tokens_out`` 1,000 (derived), the bid frozen as ``route``;
  - **capped bid**: ``X-Max-Price-Enforcement: cap`` with a bid of 0.0010 —
    acme is excluded ``cap_not_honoured`` (only acme: 409 naming it); usage of
    2,000 output tokens (0.0027) bills the customer 0.0010 and a 0.0017
    ``bid_cap`` line debits globex's payable; the statement shows the bid,
    not over it;
  - **routing-only bid**: the same usage under ``route`` bills 0.0027 and the
    statement flags ``over_bid``;
  - **spend ceiling (RBAC)**: initech's owner (``billing_admin``) caps the
    ``buyer`` role at 0.01 a request and 1.5 per million output tokens; a
    member without the permission is 403; a request bid above the ceiling is
    403 ``bid_above_ceiling`` naming ``ceiling:role:buyer``, one below it
    narrows, none takes the ceiling's; explain names the ceiling as the
    source excluding acme; the organization's ``max_price`` not mandatory is
    a default (a request stating none bids it, a request raises it up to the
    ceiling and is 403 past it), mandatory a cap (raising it is 403 naming
    ``org``); a stored ``max_price`` names its currency (400
    ``max_price.currency`` without one), the organization's USD cap refuses
    a GBP request ``bid_above_ceiling: currency:org`` and a request's own
    bid in a currency it is not billed in is 400;
  - **price lock**: a quote with ``lock: true`` answers a lock beside globex's
    line; after globex posts a higher ask, an accept with the lock is priced
    at the locked tick (its seq, its prices, ``price_lock_id`` frozen) and
    one without it at the new tick; a tampered lock, another organization's
    lock and an expired one (acme's, one second) are 409
    ``price_lock_invalid`` by reason;
  - every request's ledger lines balance at the end.

Peak RSS from the run JSON: about 450 MB (this process, the setup subprocess
and the native server).

Usage:
    uv run hyper-test e2e_marketplace_bids
"""

import asyncio
import os
import sys
import time as time_mod
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _marketplace_e2e import (  # noqa: E402
    bearer,
    detail,
    is_unified,
    mint_key,
    sign_in,
    with_db,
)
from e2e_helper import (  # noqa: E402
    ADMIN_PASSWORD,
    TEST_PORTS,
    AppRunner,
    E2EResponse,
    HyperSetupError,
    Session,
    hyper_setup,
    service_app,
    service_seed,
)

from hyperdjango.database import Database  # noqa: E402
from hyperdjango.journal import unbalanced_groups  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.reads import (  # noqa: E402
    JSONObject,
    arr,
    field,
    nullable_obj,
    obj,
    objs,
    strs,
)
from services.marketplace.models import (  # noqa: E402
    CatalogModel,
    FulfillmentMode,
    InferenceRequest,
    LedgerAccount,
    LedgerEntry,
    LineRole,
    Listing,
    Offer,
    Provider,
)
from services.marketplace.spot_ask import SPOT_RECHECK_SECONDS  # noqa: E402

PORT = TEST_PORTS["marketplace_bids"]
APP = service_app("marketplace")
SEED = service_seed("marketplace")

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

LLAMA = "meta-llama/llama-3.1-70b"

# timing-window: how long a request thread of the server answers asks from
# its own board before it rechecks what moved (spot_ask.SPOT_RECHECK_SECONDS)
# — a push made on one thread is seen by every other once this has passed.
BOARD_WAIT_SECONDS = SPOT_RECHECK_SECONDS + 0.5

# timing-window: acme's lock TTL is one second; a lock quoted this long ago
# has expired by the database's clock (the negative the expiry refusal needs).
LOCK_EXPIRED_WAIT_SECONDS = 2.5

# timing-window: the longest the durable rating queue may take to pick up a
# rating task and write its rows; each wait ends as soon as they are there.
QUEUE_WAIT_SECONDS = 30.0


# ── Helpers ──────────────────────────────────────────────────────────────────


async def _llama_offers(db: Database) -> tuple[int, int, int]:
    """Acme's and globex's llama realtime offers, and globex's llama listing."""
    model = await CatalogModel.objects.using(db).filter(slug=LLAMA).first()
    realtime = await FulfillmentMode.objects.using(db).filter(code="realtime").first()
    found: dict[str, tuple[int, int]] = {}
    for slug in ("acme", "globex"):
        provider = await Provider.objects.using(db).filter(slug=slug).first()
        listing = (
            await Listing.objects.using(db)
            .filter(provider_id=provider.id, model_id=model.id)
            .first()
        )
        offer = (
            await Offer.objects.using(db)
            .filter(
                listing_id=listing.id, mode_id=realtime.id, valid_until__isnull=True
            )
            .first()
        )
        found[slug] = (offer.id, listing.id)
    return found["acme"][0], found["globex"][0], found["globex"][1]


async def _backdate_last_post(db: Database, offer_id: int) -> int:
    """Move the offer's last post past ``min_interval`` without waiting it
    out (the post verb reads it from the last post's instant)."""
    return await db.execute(
        "UPDATE mkt_spot_current SET published_at = published_at - "
        "interval '90 seconds' WHERE offer_id = $1",
        offer_id,
    )


async def _bid_cap_lines(db: Database, uid: str) -> list[tuple[str, str, Decimal]]:
    request = await InferenceRequest.objects.using(db).filter(uid=uid).first()
    rows = (
        await LedgerEntry.objects.using(db)
        .filter(request_id=request.id, role=LineRole.BID_CAP)
        .all()
    )
    return [(r.account.value, r.side.value, r.amount) for r in rows]


async def _balanced(db: Database) -> list[str]:
    return [str(g) for g in await unbalanced_groups(LedgerEntry, db)]


def _policy(lock_ttl: int) -> JSONObject:
    metrics = ["tokens_in", "tokens_out"]
    return {
        "metrics": metrics,
        "floor": dict.fromkeys(metrics, "0.10"),
        "ceiling": dict.fromkeys(metrics, "5.00"),
        "max_step_bps": 5000,
        "min_interval_seconds": 60,
        "default_ttl_seconds": 3600,
        "lock_ttl_seconds": lock_ttl,
    }


def _push(s: Session, offer_id: int, tin: str, tout: str, key: str) -> JSONObject:
    return s.post(
        f"/api/provider/offers/{offer_id}/spot",
        {"prices": {"tokens_in": tin, "tokens_out": tout}, "idempotency_key": key},
    ).expect(201)


def _body(**extra: JSONObject | str | int | list[str]) -> JSONObject:
    body: JSONObject = {"model": LLAMA, "tokens_in": 1_000}
    body.update(extra)
    return body


def _only(provider: str) -> JSONObject:
    return {"only": [provider]}


def _accept(
    base: str, key: str, body: JSONObject, headers: dict[str, str] | None = None
) -> E2EResponse:
    return Session(base).post(
        "/api/v1/requests", body, headers={**bearer(key), **(headers or {})}
    )


def _trailer(router: Session, uid: str, tokens_out: int) -> int:
    return router.post(
        f"/api/v1/requests/{uid}/usage",
        {
            "source": "stream_trailer",
            "metrics": {"tokens_in": 1_000, "tokens_out": tokens_out},
            "facts": {"finish_reason": "stop"},
        },
    ).status


def _rated_net(base: str, key: str, uid: str) -> Decimal:
    deadline = time_mod.monotonic() + QUEUE_WAIT_SECONDS
    view = Session(base).get(f"/api/v1/requests/{uid}", headers=bearer(key)).expect(200)
    while not arr(view, "ratings") and time_mod.monotonic() < deadline:
        time_mod.sleep(0.1)
        view = (
            Session(base)
            .get(f"/api/v1/requests/{uid}", headers=bearer(key))
            .expect(200)
        )
    check(f"request {uid[:12]}… is rated", len(arr(view, "ratings")) == 1)
    return Decimal(field(view, "net", str))


def _excluded(explained: JSONObject, offer_id: int) -> JSONObject | None:
    for entry in objs(explained, "excluded"):
        if field(entry, "offer_id", int) == offer_id:
            return entry
    return None


def _statement_bids(cara: Session) -> dict[str, JSONObject | None]:
    statement = cara.get("/api/statement").expect(200)
    return {
        field(r, "request_id", str): nullable_obj(r, "bid")
        for r in objs(statement, "results")
    }


# ── Tours ────────────────────────────────────────────────────────────────────


def setup_tour(
    admin: Session, gil: Session, pat: Session, acme: int, globex: int, listing: int
) -> None:
    print("\n── both llama offers on spot asks; globex honours capped bids ──")
    gil.post(f"/api/provider/offers/{globex}/spot-policy", _policy(60)).expect(201)
    pat.post(f"/api/provider/offers/{acme}/spot-policy", _policy(1)).expect(201)
    _push(gil, globex, "0.70", "1.00", "g1")
    _push(pat, acme, "0.50", "2.00", "a1")
    contract = admin.post(
        "/api/contracts",
        {
            "kind": "listing",
            "listing_id": listing,
            "take_bps": 550,
            "honours_bid_cap": True,
        },
    ).expect(201)
    check(
        "the operator signs globex's llama listing terms honouring capped bids",
        field(contract, "honours_bid_cap", bool),
    )
    time_mod.sleep(BOARD_WAIT_SECONDS)


def unit_bid_tour(base: str, key: str, cara: Session, acme: int) -> None:
    print("\n── a per-unit bid ──")
    header = {"X-Max-Price": "tokens_out=1.5/M_tokens"}
    providers = {
        field(
            _accept(base, key, _body(max_tokens_out=100), header).expect(201),
            "provider",
            str,
        )
        for _ in range(3)
    }
    check(
        "1.5 per million output tokens routes every accept to globex (acme asks 2.00)",
        providers == {"globex"},
        str(providers),
    )
    explained = cara.post(
        "/api/v1/route/explain", _body(max_tokens_out=100), headers=header
    ).expect(200)
    entry = _excluded(explained, acme)
    check(
        "explain lists acme excluded at the price stage, naming the cap and the "
        "request as its source",
        entry is not None
        and field(entry, "stage", str) == "price"
        and field(entry, "reason", str) == "above_max_price"
        and strs(entry, "detail") == ["max_price.tokens_out:request"],
        str(entry),
    )
    for name, value in (
        ("X-Max-Price", "tokens_out=1e-6"),
        ("X-Max-Price-Request", "-0.5"),
        ("X-Max-Price-Enforcement", "maybe"),
    ):
        r = _accept(base, key, _body(max_tokens_out=100), {name: value})
        check(
            f"a malformed {name} is 400 naming it",
            is_unified(r, 400) and name.lower() in detail(r),
            f"{r.status} {r.body[:200]}",
        )


def budget_tour(base: str, key: str) -> None:
    print("\n── a per-request bid with no max_tokens ──")
    accepted = _accept(
        base,
        key,
        _body(provider=_only("globex")),
        {"X-Max-Price-Request": "0.0017"},
    ).expect(201)
    check(
        "1,000 input tokens cost 0.0007 at globex's ask, so a bid of 0.0017 "
        "pays for 1,000 output tokens: answered as max_tokens_out, derived",
        field(accepted, "max_tokens_out", int) == 1_000
        and field(accepted, "max_tokens_derived", bool)
        and obj(accepted, "bid") == {"request": "0.0017", "enforcement": "route"},
        str(accepted)[:600],
    )


def cap_tour(
    base: str, key: str, cara: Session, router: Session, acme: int
) -> tuple[str, str]:
    print("\n── a capped bid ──")
    capped = {"X-Max-Price-Request": "0.0010", "X-Max-Price-Enforcement": "cap"}
    explained = cara.post(
        "/api/v1/route/explain", _body(max_tokens_out=100), headers=capped
    ).expect(200)
    entry = _excluded(explained, acme)
    check(
        "explain: acme's terms do not honour a capped bid (cap_not_honoured)",
        entry is not None and field(entry, "reason", str) == "cap_not_honoured",
        str(entry),
    )
    r = _accept(base, key, _body(max_tokens_out=100, provider=_only("acme")), capped)
    check(
        "a capped bid only acme could serve is 409 naming max_price",
        is_unified(r, 409)
        and strs(obj(r.object(), "errors"), "no_offer_matches_policy") == ["max_price"]
        and strs(obj(r.object(), "errors"), "excluded") == ["cap_not_honoured"],
        f"{r.status} {r.body[:300]}",
    )
    accepted = _accept(base, key, _body(max_tokens_out=100), capped).expect(201)
    uid = field(accepted, "id", str)
    check(
        "the accept goes to globex, the bid frozen as cap",
        field(accepted, "provider", str) == "globex"
        and obj(accepted, "bid") == {"request": "0.001", "enforcement": "cap"},
        str(accepted)[:500],
    )
    routed = _accept(
        base,
        key,
        _body(max_tokens_out=100, provider=_only("globex")),
        {"X-Max-Price-Request": "0.0010"},
    ).expect(201)
    route_uid = field(routed, "id", str)
    check(
        "2,000 output tokens reported on both (the router's trailers are 201)",
        _trailer(router, uid, 2_000) == 201
        and _trailer(router, route_uid, 2_000) == 201,
    )
    capped_net = _rated_net(base, key, uid)
    route_net = _rated_net(base, key, route_uid)
    check(
        "usage costing 0.0027 bills the capped request its bid, 0.0010, and the "
        "routing-only one 0.0027",
        capped_net == Decimal("0.0010") and route_net == Decimal("0.0027"),
        f"{capped_net} {route_net}",
    )
    lines = asyncio.run(with_db(DB_URL, lambda db: _bid_cap_lines(db, uid)))
    check(
        "the excess, 0.0017, is one bid_cap line debiting globex's payable",
        lines == [(LedgerAccount.PROVIDER_PAYABLE.value, "debit", Decimal("0.0017"))],
        str(lines),
    )
    bids = _statement_bids(cara)
    check(
        "the statement shows each request's bid; only the routing-only one is over it",
        bids.get(uid) == {"request": "0.001", "enforcement": "cap", "over_bid": False}
        and bids.get(route_uid)
        == {"request": "0.001", "enforcement": "route", "over_bid": True},
        str({k: v for k, v in bids.items() if k in (uid, route_uid)}),
    )
    return uid, route_uid


def ceiling_tour(base: str, key: str, cara: Session, bea: Session, acme: int) -> None:
    print("\n── a spend ceiling for the buyer role ──")
    body = {
        "currency": "USD",
        "max_price": {
            "request": "0.01",
            "per_metric": {"tokens_out": {"amount": "1.5", "unit": "M_tokens"}},
        },
    }
    r = bea.put("/api/v1/spend-ceilings/roles/buyer", body)
    check(
        "a member without billing.ceilings.set is 403",
        is_unified(r, 403),
        f"{r.status} {r.body[:200]}",
    )
    r = cara.put("/api/v1/spend-ceilings/roles/nobody", body)
    check(
        "a role the organization cannot grant is 400", is_unified(r, 400), r.body[:200]
    )
    set_ = cara.put("/api/v1/spend-ceilings/roles/buyer", body).expect(201)
    check(
        "initech's owner caps the buyer role (201, canonical per token)",
        field(set_, "role", str) == "buyer"
        and field(set_, "currency", str) == "USD"
        and obj(set_, "max_price")
        == {"per_metric": {"tokens_out": "0.0000015"}, "request": "0.01"},
        str(set_),
    )
    listed = cara.get("/api/v1/spend-ceilings").expect(200)
    check("the ceiling is listed in force", len(objs(listed, "ceilings")) == 1)
    r = cara.put("/api/v1/spend-ceilings/roles/buyer", {"max_price": body["max_price"]})
    check(
        "a ceiling states the currency its amounts are in (400 naming it)",
        is_unified(r, 400) and "currency" in r.body,
        f"{r.status} {r.body[:200]}",
    )
    r = _accept(base, key, _body(max_tokens_out=100, currency="GBP"))
    check(
        "a request in a currency the ceiling does not name is 403, fail closed "
        "(bid_above_ceiling: currency:<the ceiling>) — never unbounded",
        is_unified(r, 403)
        and strs(obj(r.object(), "errors"), "bid_above_ceiling")
        == ["currency:ceiling:role:buyer"],
        f"{r.status} {r.body[:300]}",
    )
    r = _accept(base, key, _body(max_tokens_out=100), {"X-Max-Price-Request": "0.05"})
    check(
        "a request bid above the ceiling is 403 bid_above_ceiling naming it",
        is_unified(r, 403)
        and strs(obj(r.object(), "errors"), "bid_above_ceiling")
        == ["request:ceiling:role:buyer"],
        f"{r.status} {r.body[:300]}",
    )
    below = _accept(
        base, key, _body(max_tokens_out=100), {"X-Max-Price-Request": "0.005"}
    ).expect(201)
    check(
        "one below it narrows: the request's bid is frozen",
        obj(below, "bid") == {"request": "0.005", "enforcement": "route"},
        str(below)[:400],
    )
    plain = _accept(base, key, _body(max_tokens_out=100)).expect(201)
    check(
        "a request stating none is under the ceiling's bid, and globex's (acme "
        "asks 2.00 per million output tokens, above 1.5)",
        obj(plain, "bid") == {"request": "0.01", "enforcement": "route"}
        and field(plain, "provider", str) == "globex",
        str(plain)[:400],
    )
    explained = cara.post("/api/v1/route/explain", _body(max_tokens_out=100)).expect(
        200
    )
    entry = _excluded(explained, acme)
    check(
        "explain names the ceiling as the source excluding acme",
        entry is not None
        and strs(entry, "detail") == ["max_price.tokens_out:ceiling:role:buyer"],
        str(entry),
    )
    print("\n── the organization's max_price: a default, or (mandatory) a cap ──")
    r = cara.put(
        "/api/v1/routing-policy", {"policy": {"max_price": {"request": "0.005"}}}
    )
    check(
        "a stored max_price names its currency (400 naming max_price.currency)",
        is_unified(r, 400)
        and strs(obj(r.object(), "errors"), "policy") == ["max_price.currency"],
        f"{r.status} {r.body[:200]}",
    )
    usd_default = {"max_price": {"request": "0.005", "currency": "USD"}}
    cara.put("/api/v1/routing-policy", {"policy": usd_default}).expect(201)
    plain = _accept(base, key, _body(max_tokens_out=100)).expect(201)
    check(
        "a request stating none bids the organization's default",
        obj(plain, "bid") == {"request": "0.005", "enforcement": "route"},
        str(plain)[:400],
    )
    raised = _accept(
        base, key, _body(max_tokens_out=100), {"X-Max-Price-Request": "0.008"}
    ).expect(201)
    check(
        "a request raises the default (not mandatory) up to the ceiling",
        obj(raised, "bid") == {"request": "0.008", "enforcement": "route"},
        str(raised)[:400],
    )
    r = _accept(base, key, _body(max_tokens_out=100), {"X-Max-Price-Request": "0.05"})
    check(
        "and no further: above the ceiling is 403 naming the ceiling",
        is_unified(r, 403)
        and strs(obj(r.object(), "errors"), "bid_above_ceiling")
        == ["request:ceiling:role:buyer"],
        f"{r.status} {r.body[:300]}",
    )
    cara.put(
        "/api/v1/routing-policy",
        {"policy": usd_default, "mandatory": ["max_price"]},
    ).expect(201)
    r = _accept(base, key, _body(max_tokens_out=100), {"X-Max-Price-Request": "0.008"})
    check(
        "a mandatory max_price is a cap: raising it is 403 naming the organization",
        is_unified(r, 403)
        and strs(obj(r.object(), "errors"), "bid_above_ceiling") == ["request:org"],
        f"{r.status} {r.body[:300]}",
    )
    cleared = cara.delete("/api/v1/spend-ceilings/roles/buyer?currency=USD").expect(200)
    check("the ceiling is ended", field(cleared, "cleared", bool))
    r = _accept(
        base,
        key,
        _body(max_tokens_out=100, currency="GBP"),
        {"X-Max-Price-Request": "0.008"},
    )
    check(
        "the organization's USD cap refuses a GBP request by name (403 "
        "bid_above_ceiling: currency:org) — a bid in another currency never "
        "slips past it",
        is_unified(r, 403)
        and strs(obj(r.object(), "errors"), "bid_above_ceiling") == ["currency:org"],
        f"{r.status} {r.body[:300]}",
    )
    r = _accept(
        base,
        key,
        _body(
            max_tokens_out=100,
            provider={"max_price": {"request": "0.004", "currency": "EUR"}},
        ),
    )
    check(
        "a request's own bid in a currency it is not billed in is 400 by name",
        is_unified(r, 400)
        and strs(obj(r.object(), "errors"), "policy") == ["max_price.currency"],
        f"{r.status} {r.body[:300]}",
    )
    cara.delete("/api/v1/routing-policy").expect(200)


def lock_tour(
    base: str, key: str, uma_key: str, gil: Session, globex: int, acme: int
) -> None:
    print("\n── price locks ──")
    quoted = (
        Session(base)
        .post(
            "/api/quote",
            _body(tokens_out=100, provider=_only("globex"), lock=True),
            headers=bearer(key),
        )
        .expect(200)
    )
    line = objs(quoted, "lines")[0]
    lock = obj(line, "price_lock")
    token = field(lock, "token", str)
    locked_seq = field(line, "spot.tick_id", int)
    check(
        "a quote with lock answers a lock beside globex's line, on its tick",
        field(lock, "offer_id", int) == globex
        and field(lock, "tick_id", int) == locked_seq,
        str(line)[:400],
    )
    asyncio.run(with_db(DB_URL, lambda db: _backdate_last_post(db, globex)))
    _push(gil, globex, "0.80", "1.20", "g2")
    time_mod.sleep(BOARD_WAIT_SECONDS)
    held = _accept(
        base,
        key,
        _body(max_tokens_out=100, price_lock=token),
    ).expect(201)
    fresh = _accept(
        base, key, _body(max_tokens_out=100, provider=_only("globex"))
    ).expect(201)
    check(
        "an accept with the lock is priced at the locked tick though a newer "
        "one is in force; one without it at the new tick",
        field(held, "spot.tick_id", int) == locked_seq
        and obj(held, "spot.prices") == {"tokens_in": "0.70", "tokens_out": "1.00"}
        and field(held, "price_lock_id", str) != ""
        and obj(fresh, "spot.prices") == {"tokens_in": "0.80", "tokens_out": "1.20"},
        f"{str(held)[:300]} / {str(fresh)[:300]}",
    )
    tampered = token[:-3] + ("a" if token[-3] != "a" else "b") + token[-2:]
    foreign = _accept(base, uma_key, _body(max_tokens_out=100, price_lock=token))
    altered = _accept(base, key, _body(max_tokens_out=100, price_lock=tampered))
    acme_quote = (
        Session(base)
        .post(
            "/api/quote",
            _body(tokens_out=100, provider=_only("acme"), lock=True),
            headers=bearer(key),
        )
        .expect(200)
    )
    acme_token = field(objs(acme_quote, "lines")[0], "price_lock.token", str)
    time_mod.sleep(LOCK_EXPIRED_WAIT_SECONDS)
    expired = _accept(base, key, _body(max_tokens_out=100, price_lock=acme_token))
    for name, r, reason in (
        ("another organization's lock", foreign, "foreign"),
        ("a tampered lock", altered, "malformed"),
        ("an expired lock (acme honours one second)", expired, "expired"),
    ):
        check(
            f"{name} is 409 price_lock_invalid: {reason}",
            is_unified(r, 409)
            and strs(obj(r.object(), "errors"), "price_lock_invalid") == [reason],
            f"{r.status} {r.body[:300]}",
        )
    check(
        "acme's lock names acme's offer",
        field(objs(acme_quote, "lines")[0], "price_lock.offer_id", int) == acme,
        str(objs(acme_quote, "lines")[0])[:300],
    )


def main() -> bool:
    print("=" * 64)
    print("marketplace — bids and price locks")
    print("=" * 64)
    env = {"HYPER_DATABASE_URL": DB_URL}
    try:
        hyper_setup(APP, seed=SEED, drop=True, env={**os.environ, **env})
    except HyperSetupError as exc:
        check("database set up and seeded", False, str(exc)[:500])
        return finish()
    check("database set up and seeded", True)
    acme, globex, listing = asyncio.run(with_db(DB_URL, _llama_offers))
    with AppRunner(APP, port=PORT, readiness_path="/health", env=env) as runner:
        base = runner.url()
        admin = sign_in(base, "admin", ADMIN_PASSWORD)
        cara = sign_in(base, "cara")
        bea = sign_in(base, "bea")
        gil = sign_in(base, "gil")
        pat = sign_in(base, "pat")
        uma = sign_in(base, "uma")
        router = sign_in(base, "rudy")
        key = mint_key(cara, "initech", "bids")
        uma_key = mint_key(uma, "umbrella", "bids")
        setup_tour(admin, gil, pat, acme, globex, listing)
        unit_bid_tour(base, key, cara, acme)
        budget_tour(base, key)
        cap_tour(base, key, cara, router, acme)
        ceiling_tour(base, key, cara, bea, acme)
        lock_tour(base, key, uma_key, gil, globex, acme)
    check(
        "every request's lines balance at the end",
        asyncio.run(with_db(DB_URL, _balanced)) == [],
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
