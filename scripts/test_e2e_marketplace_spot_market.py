#!/usr/bin/env python3
# hyper-test: e2e
"""The spot market over HTTP, end to end on the native server (SP1-5, SP1-6).

One fresh database (``hyper setup --drop --seed``), one native server
(``AppRunner``):

  - **schedule**: globex's publisher creates a UTC window open now and puts
    a schedule policy on its llama-405b offer (open 0.0010, closed 0.0009
    per second): 201, the policy answers its window and prices, and the
    offer's spot view shows the open price in force at once (the policy's
    own first tick); a schedule policy naming no schedule is 400 by name;
  - **formula**: acme's publisher puts a formula policy on its llama offer:
    201, the base (1.00 per million output tokens) in force at once; a gain
    past 10 is 400 naming ``formula.k``;
  - **subscriptions**: initech's owner subscribes to llama-405b
    request_duration below 0.00095 per second (201, stored per canonical
    unit); the list shows it; an unknown threshold is 400; a member without
    ``analytics.view`` is 403; removing it twice is 200 then 404;
  - **demand**: after one accept refused on price (a bid of a millionth)
    and two routed ones, the rollup folds the route decisions into the
    demand grain: the operator's spot view (``/api/internal/spot``, the
    superuser) counts three more decisions, two more routed, one more
    refused on price, the unfilled demand grew, and the fill rate is stated;
    a customer reading it is 403;
  - **public page** (``/api/public/models/{slug}/spot``): llama-405b's ask
    in force is shown (per second and per canonical unit) with the best
    ask; the demand side is withheld (fewer than k organizations); globex's
    PRIVATE umbrella-only mistral offer, priced by a pushed ask, is never on
    mistral's page;
  - **suspension**: a publisher asking to suspend is 403; the operator
    suspends the llama-405b offer's spot price (the policy ended, a
    suspended copy in force, falling back to ``base``), the provider's new
    policy is then 409, no ask of it is in force; lifted (200),
    lifted again (404).

Peak RSS from the run JSON: about 500 MB (this process, the setup subprocess
and the native server).

Usage:
    uv run hyper-test e2e_marketplace_spot_market
"""

import asyncio
import os
import sys
import time as time_mod
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _marketplace_e2e import (  # noqa: E402
    bearer,
    caught_up,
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
    HyperSetupError,
    Session,
    hyper_setup,
    service_app,
    service_seed,
)

from hyperdjango.database import Database  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.reads import (  # noqa: E402
    JSONObject,
    field,
    obj,
    objs,
)
from services.marketplace.models import (  # noqa: E402
    CatalogModel,
    FulfillmentMode,
    Listing,
    Offer,
    Provider,
    RouteDecision,
    ServiceTier,
)
from services.marketplace.rollups import run_rollup  # noqa: E402

PORT = TEST_PORTS["marketplace_spot_market"]
APP = service_app("marketplace")
SEED = service_seed("marketplace")

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

HEAVY = "meta-llama/llama-3.1-405b"
LLAMA = "meta-llama/llama-3.1-70b"
MISTRAL = "mistralai/mistral-large"
DURATION = "request_duration"
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

# timing-window: the longest the route decision writer (a background flush
# every 0.25 s) may take to write the accepts' decisions; the wait ends as
# soon as they are there.
DECISION_WAIT_SECONDS = 15.0


async def _offer_id(
    db: Database, slug: str, provider: str, tier: str = "standard"
) -> int:
    model = await CatalogModel.objects.using(db).filter(slug=slug).first()
    owner = await Provider.objects.using(db).filter(slug=provider).first()
    mode = await FulfillmentMode.objects.using(db).filter(code="realtime").first()
    level = await ServiceTier.objects.using(db).filter(code=tier).first()
    listing = (
        await Listing.objects.using(db)
        .filter(model_id=model.id, provider_id=owner.id)
        .first()
    )
    offer = (
        await Offer.objects.using(db)
        .filter(
            listing_id=listing.id,
            mode_id=mode.id,
            tier_id=level.id,
            valid_until__isnull=True,
        )
        .order_by("id")
        .first()
    )
    return offer.id


async def _offers(db: Database) -> tuple[int, int, int]:
    return (
        await _offer_id(db, HEAVY, "globex"),
        await _offer_id(db, LLAMA, "acme"),
        await _offer_id(db, MISTRAL, "globex", "priority"),
    )


async def _decisions(db: Database) -> int:
    return await RouteDecision.objects.using(db).count()


async def _fold(db: Database) -> bool:
    for _ in range(20):
        await run_rollup(db)
        if await caught_up(db):
            return True
    return False


def _policy(
    metrics: list[str], floor: str, ceiling: str, **extra: JSONObject | str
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


def _span(start: datetime, end: datetime) -> JSONObject:
    return {
        "start_day": DAYS[start.weekday()],
        "start": start.strftime("%H:%M"),
        "end_day": DAYS[end.weekday()],
        "end": end.strftime("%H:%M"),
    }


# ── Tours ────────────────────────────────────────────────────────────────────


def schedule_tour(gil: Session, heavy: int) -> None:
    print("\n── a schedule policy over HTTP ──")
    now = datetime.now(UTC).replace(second=0, microsecond=0)
    window = gil.post(
        "/api/provider/windows",
        {
            "name": "spot-open",
            "zone": "UTC",
            "spans": [_span(now - timedelta(hours=1), now + timedelta(hours=6))],
        },
    ).expect(201)
    window_id = field(window, "id", int)
    r = gil.post(
        f"/api/provider/offers/{heavy}/spot-policy",
        _policy([DURATION], "0.0005", "0.0030", mode="schedule"),
    )
    check(
        "a schedule policy naming no schedule is 400 by name",
        is_unified(r, 400) and "schedule" in detail(r),
        f"{r.status} {r.body[:200]}",
    )
    policy = gil.post(
        f"/api/provider/offers/{heavy}/spot-policy",
        _policy(
            [DURATION],
            "0.0005",
            "0.0030",
            mode="schedule",
            schedule={
                "window_id": window_id,
                "open": {DURATION: "0.0010"},
                "closed": {DURATION: "0.0009"},
            },
        ),
    ).expect(201)
    check(
        "the policy answers its window and both prices",
        obj(policy, "schedule")
        == {
            "window_id": window_id,
            "prices": {"open": {DURATION: "0.0010"}, "closed": {DURATION: "0.0009"}},
        }
        and field(policy, "mode", str) == "schedule",
        str(policy)[:400],
    )
    view = gil.get(f"/api/provider/offers/{heavy}/spot").expect(200)
    check(
        "the open price is in force at once",
        obj(obj(view, "current"), "prices") == {DURATION: "0.0010"},
        str(view)[:400],
    )


def formula_tour(pat: Session, llama: int) -> None:
    print("\n── a formula policy over HTTP ──")
    formula: JSONObject = {
        "base": {"tokens_out": "1.00"},
        "target": "0.70",
        "k": "11",
        "smoothing": "0.5",
        "period_seconds": 300,
        "declared_rps": "1",
    }
    r = pat.post(
        f"/api/provider/offers/{llama}/spot-policy",
        _policy(["tokens_out"], "0.20", "5.00", mode="formula", formula=formula),
    )
    check(
        "a gain past 10 is 400 naming formula.k",
        is_unified(r, 400) and "formula.k" in detail(r),
        f"{r.status} {r.body[:200]}",
    )
    formula["k"] = "1.5"
    policy = pat.post(
        f"/api/provider/offers/{llama}/spot-policy",
        _policy(["tokens_out"], "0.20", "5.00", mode="formula", formula=formula),
    ).expect(201)
    view = pat.get(f"/api/provider/offers/{llama}/spot").expect(200)
    check(
        "the formula policy is in force with its base price at once",
        field(policy, "mode", str) == "formula"
        and obj(obj(view, "current"), "prices") == {"tokens_out": "1"},
        str(view)[:400],
    )


def subscription_tour(cara: Session, rex: Session) -> None:
    print("\n── price subscriptions ──")
    body: JSONObject = {
        "model": HEAVY,
        "metric": DURATION,
        "threshold": "below",
        "value": "0.00095",
        "unit": "s",
    }
    r = rex.post("/api/v1/spot/subscriptions", body)
    check(
        "a member without analytics.view (globex's usage reporter) is 403",
        is_unified(r, 403),
        f"{r.status} {r.body[:200]}",
    )
    r = cara.post("/api/v1/spot/subscriptions", {**body, "threshold": "sideways"})
    check(
        "an unknown threshold is 400", is_unified(r, 400), f"{r.status} {r.body[:200]}"
    )
    made = cara.post("/api/v1/spot/subscriptions", body).expect(201)
    listed = cara.get("/api/v1/spot/subscriptions").expect(200)
    check(
        "the subscription is stored and listed (its model by slug)",
        field(made, "threshold", str) == "below"
        and field(made, "model", str) == HEAVY
        and [field(s, "id", int) for s in objs(listed, "subscriptions")]
        == [field(made, "id", int)],
        str(listed)[:300],
    )
    sid = field(made, "id", int)
    cara.delete(f"/api/v1/spot/subscriptions/{sid}").expect(200)
    r = cara.delete(f"/api/v1/spot/subscriptions/{sid}")
    check("removed twice: 404", is_unified(r, 404), f"{r.status} {r.body[:200]}")


def _market(admin: Session) -> JSONObject:
    doc = admin.get(f"/api/internal/spot?model={LLAMA}&window=24h").expect(200)
    return obj(doc, "market")


def demand_tour(base: str, key: str, admin: Session, cara: Session) -> None:
    print("\n── the demand grain ──")
    check(
        "the rollup is caught up before",
        asyncio.run(with_db(DB_URL, _fold)),
    )
    before = _market(admin)
    count = asyncio.run(with_db(DB_URL, _decisions))
    body: JSONObject = {"model": LLAMA, "tokens_in": 1_000, "max_tokens_out": 100}
    refused = Session(base).post(
        "/api/v1/requests",
        body,
        headers={**bearer(key), "X-Max-Price-Request": "0.000001"},
    )
    check(
        "a bid of a millionth is refused on price (409)",
        is_unified(refused, 409),
        f"{refused.status} {refused.body[:200]}",
    )
    for _ in range(2):
        Session(base).post(
            "/api/v1/requests",
            body,
            headers={**bearer(key), "X-Max-Price-Request": "1.00"},
        ).expect(201)
    deadline = time_mod.monotonic() + DECISION_WAIT_SECONDS
    while (
        asyncio.run(with_db(DB_URL, _decisions)) < count + 3
        and time_mod.monotonic() < deadline
    ):
        time_mod.sleep(0.1)
    check(
        "the three decisions are written",
        asyncio.run(with_db(DB_URL, _decisions)) >= count + 3,
    )
    check("the rollup folds them", asyncio.run(with_db(DB_URL, _fold)))
    after = _market(admin)
    grew = {
        name: field(after, name, int) - field(before, name, int)
        for name in ("decisions", "routed")
    }
    refused_more = field(obj(after, "unfilled"), "refused_on_price", int) - field(
        obj(before, "unfilled"), "refused_on_price", int
    )
    check(
        "three more decisions, two more routed, one more refused on price; "
        "the unfilled demand grew and the fill rate is stated",
        grew == {"decisions": 3, "routed": 2}
        and refused_more == 1
        and field(obj(after, "unfilled"), "amount", str)
        != field(obj(before, "unfilled"), "amount", str)
        and field(after, "fill_rate", str) != "",
        f"{grew} {refused_more} {after}"[:500],
    )
    check(
        "per-request bids are in the bid distribution",
        field(obj(obj(after, "bids"), "per_request"), "count", int)
        >= field(obj(obj(before, "bids"), "per_request"), "count", int) + 3,
    )
    r = cara.get(f"/api/internal/spot?model={LLAMA}")
    check(
        "a customer may not read the operator's spot view (403)",
        is_unified(r, 403),
        f"{r.status} {r.body[:200]}",
    )


def public_tour(base: str, gil: Session, heavy: int, private: int) -> None:
    print("\n── the public spot page ──")
    page = Session(base).get(f"/api/public/models/{HEAVY}/spot").expect(200)
    asks = objs(page, "asks")
    ours = [a for a in asks if field(a, "offer_id", int) == heavy]
    check(
        "llama-405b's ask in force is shown, per second and per canonical unit, "
        "with the best ask",
        len(ours) == 1
        and field(obj(obj(ours[0], "metrics"), DURATION), "ask", str) == "0.001"
        and obj(obj(page, "best_ask"), DURATION) != {},
        str(page)[:500],
    )
    check(
        "the demand side is withheld (fewer than k organizations)",
        not field(obj(page, "demand"), "published", bool),
        str(obj(page, "demand"))[:200],
    )
    gil.post(
        f"/api/provider/offers/{private}/spot-policy",
        _policy(["tokens_in", "tokens_out"], "0.10", "30.00"),
    ).expect(201)
    gil.post(
        f"/api/provider/offers/{private}/spot",
        {
            "prices": {"tokens_in": "2.50", "tokens_out": "12.00"},
            "idempotency_key": "private-1",
        },
    ).expect(201)
    mistral = Session(base).get(f"/api/public/models/{MISTRAL}/spot").expect(200)
    check(
        "the private umbrella-only offer is never on mistral's public page",
        all(field(a, "offer_id", int) != private for a in objs(mistral, "asks")),
        str(mistral)[:300],
    )


def suspension_tour(base: str, admin: Session, gil: Session, heavy: int) -> None:
    print("\n── the operator's suspension ──")
    reason = {"reason": "bait signals under review"}
    r = gil.post(f"/api/operator/offers/{heavy}/spot/suspend", reason)
    check("a publisher may not suspend (403)", is_unified(r, 403), r.body[:200])
    done = admin.post(f"/api/operator/offers/{heavy}/spot/suspend", reason).expect(200)
    check(
        "the operator suspends it: the policy ended, a suspended copy in force, "
        "the offer unroutable (whatever on_stale said: base here)",
        field(obj(done, "suspended"), "suspended", bool)
        and field(done, "falls_back_to", str) == "unroutable"
        and field(obj(done, "ended"), "on_stale", str) == "base",
        str(done)[:300],
    )
    r = gil.post(
        f"/api/provider/offers/{heavy}/spot-policy",
        _policy([DURATION], "0.0005", "0.0030"),
    )
    check(
        "the provider's new policy is refused while suspended (409)",
        is_unified(r, 409),
        f"{r.status} {r.body[:200]}",
    )
    # The public page is cached to the minute; the operator's view reads the
    # asks in force now.
    view = admin.get(f"/api/internal/spot?model={HEAVY}").expect(200)
    check(
        "no ask of it is in force (the operator's view: no best ask left)",
        obj(obj(view, "market"), "best_ask") == {},
        str(view)[:300],
    )
    admin.post(f"/api/operator/offers/{heavy}/spot/lift", {}).expect(200)
    r = admin.post(f"/api/operator/offers/{heavy}/spot/lift", {})
    check("lifted again: 404", is_unified(r, 404), f"{r.status} {r.body[:200]}")


def main() -> bool:
    print("=" * 64)
    print("marketplace — the spot market over HTTP")
    print("=" * 64)
    env = {"HYPER_DATABASE_URL": DB_URL}
    try:
        hyper_setup(APP, seed=SEED, drop=True, env={**os.environ, **env})
    except HyperSetupError as exc:
        check("database set up and seeded", False, str(exc)[:500])
        return finish()
    check("database set up and seeded", True)
    heavy, llama, private = asyncio.run(with_db(DB_URL, _offers))
    with AppRunner(APP, port=PORT, readiness_path="/health", env=env) as runner:
        base = runner.url()
        admin = sign_in(base, "admin", ADMIN_PASSWORD)
        gil = sign_in(base, "gil")
        pat = sign_in(base, "pat")
        cara = sign_in(base, "cara")
        rex = sign_in(base, "rex")
        key = mint_key(cara, "initech", "spot-market")
        schedule_tour(gil, heavy)
        formula_tour(pat, llama)
        subscription_tour(cara, rex)
        demand_tour(base, key, admin, cara)
        public_tour(base, gil, heavy, private)
        suspension_tour(base, admin, gil, heavy)
    return finish()


if __name__ == "__main__":
    run_main(main)
