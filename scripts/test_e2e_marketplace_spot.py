#!/usr/bin/env python3
# hyper-test: e2e
"""Marketplace spot prices, end to end: a provider pushes asks, a sale freezes
the one in force, the rater prices the frozen ask.

One fresh database (``hyper setup --drop --seed``), one native server
(``AppRunner``). Globex's llama-3.1-405b offer is priced by request time,
0.0012 per second on its card (billed in started 100 ms, 1 s minimum):

  - **policy**: globex's publisher puts a spot policy on the offer (201);
    acme's publisher asking for the same offer is told it does not exist
    (404, the disclosure rule); a metric the card does not price is 400 by
    name;
  - **push**: an ask of 0.0010 is 201 with seq 1, in force at once; the same
    key and prices is 200 (the stored tick, no new row); the same key with
    other prices is 409; another push inside ``min_interval`` is 429 with
    ``Retry-After``; a malformed amount is 400 naming it;
  - **accept freezes the tick**: a request accepted after the ask names
    tick seq 1 and its prices on its snapshot; a later tick (0.0009, after
    the offer's last post was moved a minute into the past) does not change
    it — the router's 1,234 ms rate at 1.3 s × 0.0010 = 0.0013 on the first
    request and 1.3 s × 0.0009 = 0.00117 on one accepted after the second
    tick; the statement shows each request's tick beside its lines;
  - **batch** (globex's mistral batch offer, 1.50 / 7.50 per million on its
    card): with an ask of 1.20 / 7.00 in force at submission every item
    freezes it — 1,000 input tokens quote 0.0012, and every item's snapshot
    names the tick;
  - **batch push**: one call pushes two offers — one posted (201), one
    another provider's (404) — each answered on its own;
  - **stale**: the policy replaced by one with ``on_stale = unroutable``
    (the tick was posted under the old one, so no ask is in force): an
    accept is refused as nothing on sale; a push under the new policy puts
    it back on sale at the ask;
  - every request's ledger lines balance at the end.

Peak RSS from the run JSON: about 450 MB (this process, the setup subprocess
and the native server).

Usage:
    uv run hyper-test e2e_marketplace_spot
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
)
from services.marketplace.models import (  # noqa: E402
    CatalogModel,
    FulfillmentMode,
    LedgerEntry,
    Listing,
    Offer,
    Provider,
    SpotCurrent,
)
from services.marketplace.spot_ask import SPOT_RECHECK_SECONDS  # noqa: E402

PORT = TEST_PORTS["marketplace_spot"]
APP = service_app("marketplace")
SEED = service_seed("marketplace")

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

HEAVY = "meta-llama/llama-3.1-405b"
MISTRAL = "mistralai/mistral-large"
DURATION = "request_duration"

# timing-window: how long a request thread of the server answers asks from
# its own board before it rechecks what moved (spot_ask.SPOT_RECHECK_SECONDS)
# — a push made on one thread is seen by every other thread once this has
# passed since its commit; the margin covers the commit's own round trip.
BOARD_WAIT_SECONDS = SPOT_RECHECK_SECONDS + 0.5

# timing-window: the longest the durable rating queue may take to pick up a
# rating task and write its rows; each wait ends as soon as they are there.
QUEUE_WAIT_SECONDS = 30.0


# ── Helpers ──────────────────────────────────────────────────────────────────


async def _offer_id(db: Database, slug: str, mode: str) -> int:
    model = await CatalogModel.objects.using(db).filter(slug=slug).first()
    listing = await Listing.objects.using(db).filter(model_id=model.id).first()
    fulfillment = await FulfillmentMode.objects.using(db).filter(code=mode).first()
    offer = (
        await Offer.objects.using(db)
        .filter(listing_id=listing.id, mode_id=fulfillment.id, valid_until__isnull=True)
        .first()
    )
    return offer.id


async def _backdate_last_post(db: Database, offer_id: int) -> int:
    """Move the offer's last post a minute and a half into the past — the
    clock passing ``min_interval`` for the next post, without waiting it out
    (the post verb reads ``min_interval`` from the last post's instant)."""
    return await db.execute(
        "UPDATE mkt_spot_current SET published_at = published_at - "
        "interval '90 seconds' WHERE offer_id = $1",
        offer_id,
    )


async def _snapshot_spot(db: Database, request_uids: list[str]) -> list[int | None]:
    rows = await db.query(
        "SELECT s.spot_seq FROM mkt_request_snapshots s JOIN mkt_requests r "
        "ON r.id = s.request_id WHERE r.uid = ANY($1::text[]) ORDER BY r.id",
        request_uids,
    )
    return [row["spot_seq"] for row in rows]


def _policy_body(
    metrics: list[str], floor: str, ceiling: str, **extra: str
) -> JSONObject:
    body: JSONObject = {
        "metrics": metrics,
        "floor": dict.fromkeys(metrics, floor),
        "ceiling": dict.fromkeys(metrics, ceiling),
        "max_step_bps": 5000,
        "min_interval_seconds": 60,
        "default_ttl_seconds": 3600,
        "lock_ttl_seconds": 60,
    }
    body.update(extra)
    return body


def _push(s: Session, offer_id: int, prices: dict[str, str], key: str) -> E2EResponse:
    return s.post(
        f"/api/provider/offers/{offer_id}/spot",
        {"prices": prices, "idempotency_key": key},
    )


def _accept(base: str, key: str, model: str, **extra: int) -> JSONObject:
    body: JSONObject = {"model": model, "tokens_in": 10, "max_tokens_out": 10}
    body.update(extra)
    return Session(base).post("/api/v1/requests", body, headers=bearer(key)).expect(201)


def _trailer(router: Session, uid: str, ms: int) -> int:
    return router.post(
        f"/api/v1/requests/{uid}/usage",
        {
            "source": "stream_trailer",
            "metrics": {DURATION: ms},
            "units": {},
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


def _retry_after(headers: dict[str, str]) -> str:
    return {k.lower(): v for k, v in headers.items()}.get("retry-after", "")


# ── Tours ────────────────────────────────────────────────────────────────────


def policy_tour(gil: Session, pat: Session, heavy: int) -> None:
    print("\n── a spot policy ──")
    r = pat.post(
        f"/api/provider/offers/{heavy}/spot-policy",
        _policy_body([DURATION], "0.0005", "0.0030"),
    )
    check(
        "acme asking for globex's offer is told it does not exist (404)",
        is_unified(r, 404),
        f"{r.status} {r.body[:200]}",
    )
    r = gil.post(
        f"/api/provider/offers/{heavy}/spot-policy",
        _policy_body(["tokens_in"], "0", "1"),
    )
    check(
        "a metric the offer's card does not price is 400 by name",
        is_unified(r, 400) and "tokens_in" in detail(r),
        f"{r.status} {r.body[:200]}",
    )
    policy = gil.post(
        f"/api/provider/offers/{heavy}/spot-policy",
        _policy_body([DURATION], "0.0005", "0.0030"),
    ).expect(201)
    check(
        "globex's policy is in force, priced in USD like its card",
        field(policy, "currency", str) == "USD"
        and field(policy, "on_stale", str) == "base",
        str(policy)[:300],
    )


def push_tour(gil: Session, heavy: int) -> None:
    print("\n── pushing asks ──")
    first = _push(gil, heavy, {DURATION: "0.0010"}, "a1").expect(201)
    check(
        "an ask of 0.0010 is 201: seq 1, in force at once",
        field(first, "seq", int) == 1
        and field(first, "effective_at", str) == field(first, "published_at", str),
        str(first)[:300],
    )
    replay = _push(gil, heavy, {DURATION: "0.00100"}, "a1").expect(200)
    check(
        "the same key and prices is 200: the stored tick, replayed",
        field(replay, "id", int) == field(first, "id", int)
        and field(replay, "replayed", bool),
    )
    r = _push(gil, heavy, {DURATION: "0.0011"}, "a1")
    check("the same key with other prices is 409", is_unified(r, 409), r.body[:200])
    r = _push(gil, heavy, {DURATION: "0.0011"}, "a2")
    check(
        "another push inside min_interval is 429 with Retry-After",
        is_unified(r, 429) and _retry_after(r.headers) not in ("", "0"),
        f"{r.status} {r.headers}",
    )
    r = _push(gil, heavy, {DURATION: "1e"}, "a3")
    check(
        "a malformed amount is 400 naming it",
        is_unified(r, 400) and DURATION in detail(r),
        r.body[:200],
    )
    state = gil.get(f"/api/provider/offers/{heavy}/spot").expect(200)
    check(
        "the offer's spot state reads back: the policy, tick seq 1, nothing announced",
        field(state, "current.seq", int) == 1
        and arr(state, "pending") == []
        and field(state, "last_seq", int) == 1,
        str(state)[:300],
    )


def freeze_tour(
    base: str, key: str, gil: Session, cara: Session, router: Session, heavy: int
) -> None:
    print("\n── accept freezes the tick; the rater prices the frozen ask ──")
    time_mod.sleep(BOARD_WAIT_SECONDS)
    first = _accept(base, key, HEAVY)
    spot = nullable_obj(first, "spot")
    check(
        "a request accepted after the ask names tick seq 1 and its price",
        spot is not None
        and field(spot, "seq", int) == 1
        and obj(spot, "prices") == {DURATION: "0.0010"},
        str(first)[:400],
    )
    asyncio.run(with_db(DB_URL, lambda db: _backdate_last_post(db, heavy)))
    second_tick = _push(gil, heavy, {DURATION: "0.0009"}, "a4").expect(201)
    check("a later ask of 0.0009 is seq 2", field(second_tick, "seq", int) == 2)
    time_mod.sleep(BOARD_WAIT_SECONDS)
    second = _accept(base, key, HEAVY)
    first_uid = field(first, "id", str)
    second_uid = field(second, "id", str)
    check(
        "a request accepted after it names seq 2",
        field(second, "spot.seq", int) == 2,
        str(second)[:400],
    )
    check(
        "the router's trailers are taken (201)",
        _trailer(router, first_uid, 1_234) == 201
        and _trailer(router, second_uid, 1_234) == 201,
    )
    first_net = _rated_net(base, key, first_uid)
    second_net = _rated_net(base, key, second_uid)
    check(
        "1,234 ms bill 1.3 s: at the frozen 0.0010 the first request owes "
        "0.0013, at 0.0009 the second 0.00117 — the later tick never reached "
        "the first",
        first_net == Decimal("0.0013") and second_net == Decimal("0.00117"),
        f"{first_net} {second_net}",
    )
    statement = cara.get("/api/statement").expect(200)
    marks = {
        field(r, "request_id", str): nullable_obj(r, "spot")
        for r in objs(statement, "results")
    }
    first_mark = marks.get(first_uid)
    second_mark = marks.get(second_uid)
    check(
        "the statement shows each request's tick beside its lines",
        first_mark is not None
        and second_mark is not None
        and field(first_mark, "seq", int) == 1
        and field(second_mark, "seq", int) == 2,
        str(marks)[:300],
    )


def batch_tour(base: str, key: str, gil: Session, batch_offer: int) -> None:
    print("\n── a batch freezes the ask at submission ──")
    gil.post(
        f"/api/provider/offers/{batch_offer}/spot-policy",
        _policy_body(["tokens_in", "tokens_out"], "0.50", "20.00"),
    ).expect(201)
    _push(gil, batch_offer, {"tokens_in": "1.20", "tokens_out": "7.00"}, "b1").expect(
        201
    )
    time_mod.sleep(BOARD_WAIT_SECONDS)
    job = (
        Session(base)
        .post(
            "/api/v1/batches",
            {
                "model": MISTRAL,
                "items": [
                    {"custom_id": f"s-{i}", "tokens_in": 1_000, "max_tokens_out": 200}
                    for i in range(3)
                ],
            },
            headers=bearer(key),
        )
        .expect(201)
    )
    items = objs(job, "items")
    quoted = {field(item, "quoted.tokens_in", str) for item in items}
    check(
        "every item's 1,000 input tokens quote at the ask: 0.0012 (the card "
        "says 0.0015)",
        quoted == {"0.0012"} or {Decimal(q) for q in quoted} == {Decimal("0.0012")},
        str(quoted),
    )
    seqs = asyncio.run(
        with_db(
            DB_URL,
            lambda db: _snapshot_spot(db, [field(i, "request_id", str) for i in items]),
        )
    )
    check(
        "every item's snapshot names the tick in force at submission",
        seqs == [1, 1, 1],
        str(seqs),
    )


def batch_push_tour(gil: Session, heavy: int, acme_offer: int) -> None:
    print("\n── one call pushes a fleet, answered per offer ──")
    asyncio.run(with_db(DB_URL, lambda db: _backdate_last_post(db, heavy)))
    answer = gil.post(
        "/api/provider/spot",
        {
            "offers": [
                {
                    "offer_id": heavy,
                    "prices": {DURATION: "0.0010"},
                    "idempotency_key": "fleet-1",
                },
                {
                    "offer_id": acme_offer,
                    "prices": {"tokens_in": "1"},
                    "idempotency_key": "fleet-1",
                },
            ]
        },
    ).expect(200)
    statuses = {
        field(r, "offer_id", int): field(r, "status", int)
        for r in objs(answer, "results")
    }
    check(
        "globex's offer is posted (201); acme's is 404 to globex — each on its own",
        statuses == {heavy: 201, acme_offer: 404},
        str(statuses),
    )


def stale_tour(base: str, key: str, gil: Session, heavy: int) -> None:
    print("\n── on_stale = unroutable ──")
    gil.post(
        f"/api/provider/offers/{heavy}/spot-policy",
        _policy_body([DURATION], "0.0005", "0.0030", on_stale="unroutable"),
    ).expect(201)
    time_mod.sleep(BOARD_WAIT_SECONDS)
    r = Session(base).post(
        "/api/v1/requests",
        {"model": HEAVY, "tokens_in": 10, "max_tokens_out": 10},
        headers=bearer(key),
    )
    check(
        "the tick was posted under the replaced policy, so none is in force: "
        "the offer is not sold (409, nothing on sale)",
        is_unified(r, 409),
        f"{r.status} {r.body[:300]}",
    )
    asyncio.run(with_db(DB_URL, lambda db: _backdate_last_post(db, heavy)))
    _push(gil, heavy, {DURATION: "0.0011"}, "u1").expect(201)
    time_mod.sleep(BOARD_WAIT_SECONDS)
    back = _accept(base, key, HEAVY)
    check(
        "a push under the new policy puts it back on sale at the ask",
        obj(back, "spot.prices") == {DURATION: "0.0011"},
        str(back)[:400],
    )


async def _balanced(db: Database) -> list[str]:
    return [str(g) for g in await unbalanced_groups(LedgerEntry, db)]


async def _offers(db: Database) -> tuple[int, int, int]:
    """Globex's heavy realtime offer, its mistral batch offer, and an offer
    of acme's (another provider's, for globex)."""
    heavy = await _offer_id(db, HEAVY, "realtime")
    batch = await _offer_id(db, MISTRAL, "batch")
    acme = await Provider.objects.using(db).filter(slug="acme").first()
    listing = await Listing.objects.using(db).filter(provider_id=acme.id).first()
    acme_offer = await Offer.objects.using(db).filter(listing_id=listing.id).first()
    check(
        "the seed holds no spot state: every offer sells at its cards",
        await SpotCurrent.objects.using(db).count() == 0,
    )
    return heavy, batch, acme_offer.id


def main() -> bool:
    print("=" * 64)
    print("marketplace — spot prices")
    print("=" * 64)
    # The tour replaces one offer's policy within minutes of setting it;
    # the per-offer policy rate limit is proved in test_marketplace_spot.
    env = {
        "HYPER_DATABASE_URL": DB_URL,
        "HYPER_MARKETPLACE_SPOT_POLICY_MIN_INTERVAL": "0",
    }
    try:
        hyper_setup(APP, seed=SEED, drop=True, env={**os.environ, **env})
    except HyperSetupError as exc:
        check("database set up and seeded", False, str(exc)[:500])
        return finish()
    check("database set up and seeded", True)
    heavy, batch_offer, acme_offer = asyncio.run(with_db(DB_URL, _offers))
    with AppRunner(APP, port=PORT, readiness_path="/health", env=env) as runner:
        base = runner.url()
        cara = sign_in(base, "cara")
        gil = sign_in(base, "gil")
        pat = sign_in(base, "pat")
        router = sign_in(base, "rudy")
        key = mint_key(cara, "initech", "spot")
        policy_tour(gil, pat, heavy)
        push_tour(gil, heavy)
        freeze_tour(base, key, gil, cara, router, heavy)
        batch_tour(base, key, gil, batch_offer)
        batch_push_tour(gil, heavy, acme_offer)
        stale_tour(base, key, gil, heavy)
    check(
        "every request's lines balance at the end",
        asyncio.run(with_db(DB_URL, _balanced)) == [],
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
