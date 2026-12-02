#!/usr/bin/env python3
# hyper-test: e2e
"""The Marketplace's funded discounts end to end (step 8): promotions, riders, who pays.

One fresh database (``hyper setup --drop --seed``), one native server
(``AppRunner``), and the claims of step 8 on the architecture's worked
example — globex's mistral listing (3.00 / 15.00 per million, provider list
2.70 / 13.50, a 550 bps listing take), 10,000 prompt tokens and 2,800
completion tokens, list 0.072:

  - who may fund what: a customer publishes no platform promotion (403), a
    provider funds none on another provider's listing (403) nor one scoped to
    a customer alone (400 — it names its own offer or listing), a promotion
    starts now or later (400), and one code is in force once per owner (409);
  - fixture 6 (platform-funded −20 % vs provider-funded −20 %: provider
    payable differs, customer charge same): the operator's 20 % for umbrella
    on the listing, a request accepted under it, the promotion ended; then
    globex's own 20 %, a request under it, ended — both requests rated AFTER
    their promotions ended, each at what it froze: customer 0.0576 twice; the
    platform's promotion posts 0.0144 to ``promo_expense`` and globex is owed
    0.068832, globex's own leaves it owed 0.054432 (take 0.003168 on the
    discounted amount in both); a request accepted before either promotion
    existed is rated at list (0.072 / 0.06804 / 0.00396). The discount lines
    name their promotion; the statements show the customer 0.0576 and the
    provider its two different payables;
  - a customer rider funds the same numbers as a promotion: 550 bps on the
    LIST amount with the platform funding 20 % — customer 0.0576, provider
    still owed 0.06804 (the doc's sentence), promo 0.0144, platform 0.00396;
    its next version with the provider funding the 20 % — provider 0.05364.
    A rider whose funding passes 100 % or names an unknown take base is 400;
  - stacking: a platform 10 % and a provider 5 % both in scope stack on the
    list (customer 0.0612; provider owed 0.065034; promo 0.0072; take 0.003366);
  - balance on every path: a provider report that supersedes a discounted
    request's trailer re-rates it (reversal bundle, the promotion's lines
    reversed and written again: customer 0.048), and every request's ledger
    balances at the end (the database's journal check);
  - the server counts discount lines by funder.

Peak RSS from the run JSON: about 400 MB (this process, the setup subprocess
and the native server; every body is a few hundred bytes).

Usage:
    uv run hyper-test e2e_marketplace_promos
"""

import asyncio
import os
import sys
import time as time_mod
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _marketplace_e2e import (  # noqa: E402
    bearer,
    detail,
    is_unified,
    mint_key,
    sign_in,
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
    excerpt_of,
    field,
    ints,
    nullable,
    objs,
)
from hyperdjango.types import JSONValue  # noqa: E402
from services.marketplace.models import (  # noqa: E402
    InferenceRequest,
    LedgerAccount,
    LedgerEntry,
    LedgerSide,
    Rating,
    ReservationEntry,
)
from services.marketplace.rating import account_net, balance  # noqa: E402

PORT = TEST_PORTS["marketplace_promos"]
APP = service_app("marketplace")
SEED = service_seed("marketplace")

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

MISTRAL = "mistralai/mistral-large"
LLAMA = "meta-llama/llama-3.1-70b"
WORKED = {"tokens_in": 10_000, "tokens_out": 2_800}

# timing-window: the longest the durable rating queue may take to pick up a
# task and write its rating; the wait ends as soon as the row is there.
RATING_WAIT_SECONDS = 30.0

# timing-window: the longest the telemetry drain thread may take to publish a
# counter the server bumped to /metrics; the wait ends at the first tick that
# shows it.
METRICS_WAIT_SECONDS = 10.0


# ── Helpers ──────────────────────────────────────────────────────────────────


@dataclass(slots=True)
class World:
    """What the tours share: sessions, keys, and the ids the seed made."""

    base: str
    admin: Session
    gil: Session
    rudy: Session
    umbrella: int
    initech: int
    uma_key: str
    cara_key: str
    gil_key: str
    listing: int = 0
    acme_listing: int = 0
    acme_org: int = 0
    accepted: dict[str, str] = dataclass_field(default_factory=dict)


def world(base: str) -> World:
    print("\n── accounts, keys and the seeded listing ──")
    admin = sign_in(base, "admin", ADMIN_PASSWORD)
    uma = sign_in(base, "uma")
    cara = sign_in(base, "cara")
    gil = sign_in(base, "gil")
    w = World(
        base=base,
        admin=admin,
        gil=gil,
        rudy=sign_in(base, "rudy"),
        umbrella=field(uma.get("/api/me").expect(200), "org_id", int),
        initech=field(cara.get("/api/me").expect(200), "org_id", int),
        uma_key=mint_key(uma, "umbrella", "promo-buyer"),
        cara_key=mint_key(cara, "initech", "promo-buyer"),
        gil_key=mint_key(gil, "globex-gpu", "promo-reporter"),
    )
    offers = objs(
        uma.get(f"/api/offers?model={MISTRAL}&mode=realtime&tier=standard").expect(200),
        "offers",
    )
    llama = objs(
        uma.get(f"/api/offers?model={LLAMA}&mode=realtime&tier=standard").expect(200),
        "offers",
    )
    globex = [o for o in offers if field(o, "provider", str) == "globex"]
    acme = [o for o in llama if field(o, "provider", str) == "acme"]
    w.listing = field(globex[0], "listing_id", int) if len(globex) == 1 else 0
    w.acme_listing = field(acme[0], "listing_id", int) if acme else 0
    w.acme_org = field(sign_in(base, "pat").get("/api/me").expect(200), "org_id", int)
    check(
        "the index lists globex's one mistral realtime offer and acme's llama",
        bool(w.listing and w.acme_listing),
        f"mistral {offers} llama {llama}",
    )
    return w


def _accept(w: World, key: str, name: str) -> JSONObject:
    r = Session(w.base).post(
        "/api/v1/requests",
        {
            "model": MISTRAL,
            "mode": "realtime",
            "tier": "standard",
            "tokens_in": WORKED["tokens_in"],
            "max_tokens_out": WORKED["tokens_out"],
            "allow_providers": ["globex"],
        },
        headers=bearer(key),
    )
    check(f"request {name} is accepted (201)", r.status == 201, r.body[:300])
    body = r.expect(201)
    w.accepted[name] = field(body, "id", str)
    return body


def _promote(
    s: Session, path: str, body: dict[str, JSONValue], what: str
) -> JSONObject:
    r = s.post(path, body)
    check(f"{what} is published (201)", r.status == 201, f"{r.status} {r.body[:300]}")
    return r.expect(201)


def _end(s: Session, path: str, what: str) -> None:
    r = s.post(path, {})
    check(f"{what} is ended (200)", r.status == 200, f"{r.status} {r.body[:300]}")


def _sign(w: World, body: dict[str, JSONValue], what: str) -> JSONObject:
    r = w.admin.post("/api/contracts", body)
    check(f"the operator signs {what} (201)", r.status == 201, r.body[:300])
    return r.expect(201)


def _trailer(w: World, uid: str, tokens_out: int = WORKED["tokens_out"]) -> None:
    r = w.rudy.post(
        f"/api/v1/requests/{uid}/usage",
        {
            "source": "stream_trailer",
            "metrics": {"tokens_in": WORKED["tokens_in"], "tokens_out": tokens_out},
            "facts": {"finish_reason": "stop"},
        },
    )
    check(
        f"the router's trailer for {uid[:12]}… is taken (201)",
        r.status == 201,
        r.body[:300],
    )


@dataclass(frozen=True, slots=True)
class Books:
    """One request's ledger: each account's net on its normal side, whether
    it balances, its ratings, and its lines."""

    customer: Decimal
    provider: Decimal
    revenue: Decimal
    promo: Decimal
    balanced: bool
    ratings: int
    lines: tuple[LedgerEntry, ...]

    @property
    def four(self) -> tuple[Decimal, Decimal, Decimal, Decimal]:
        return (self.customer, self.provider, self.revenue, self.promo)


async def _books(uid: str, ratings: int = 1) -> Books:
    """``uid``'s ledger once it carries ``ratings`` ratings (the durable rater
    runs off the ingest path)."""
    db = Database(DB_URL, max_size=1)
    await db.connect()
    try:
        request = await InferenceRequest.objects.using(db).filter(uid=uid).first()
        if request is None:
            return Books(Decimal(0), Decimal(0), Decimal(0), Decimal(0), False, 0, ())
        deadline = time_mod.monotonic() + RATING_WAIT_SECONDS
        rated = await Rating.objects.using(db).filter(request_id=request.id).count()
        while rated < ratings and time_mod.monotonic() < deadline:
            await asyncio.sleep(0.1)
            rated = await Rating.objects.using(db).filter(request_id=request.id).count()
        lines = tuple(
            await LedgerEntry.objects.using(db)
            .filter(request_id=request.id)
            .order_by("id")
            .all()
        )
    finally:
        await db.disconnect()
    return Books(
        account_net(list(lines), LedgerAccount.CUSTOMER_RECEIVABLE),
        account_net(list(lines), LedgerAccount.PROVIDER_PAYABLE),
        account_net(list(lines), LedgerAccount.PLATFORM_REVENUE),
        account_net(list(lines), LedgerAccount.PROMO_EXPENSE),
        balance(list(lines)).balanced,
        rated,
        lines,
    )


def _d(*values: str) -> tuple[Decimal, ...]:
    return tuple(Decimal(v) for v in values)


# ── Who may fund what ────────────────────────────────────────────────────────


def refusals_tour(w: World) -> None:
    print("\n── who may fund what ──")
    uma = sign_in(w.base, "uma")
    body: dict[str, JSONValue] = {
        "code": "nope",
        "kind": "percent",
        "percent_bps": 1000,
        "listing_id": w.listing,
    }
    r = uma.post("/api/promotions", body)
    check(
        "a customer publishes no platform promotion (403)",
        is_unified(r, 403),
        r.body[:200],
    )
    r = w.gil.post("/api/provider/promotions", {**body, "listing_id": w.acme_listing})
    check(
        "a provider funds no promotion on another provider's listing: the 404 "
        "of a listing that does not exist",
        is_unified(r, 404) and "does not exist" in detail(r),
        r.body[:200],
    )
    stranger = {**body, "listing_id": w.listing, "code": "stranger"}
    probes = {
        org_id: w.gil.post(
            "/api/provider/promotions", {**stranger, "customer_org_id": org_id}
        )
        for org_id in (w.acme_org, 999_999)
    }
    check(
        "globex names a customer only among its own (an organization that "
        "bought from it or holds a rider): acme — which exists — and an id "
        "no organization has are the same 400 in the same words",
        all(is_unified(a, 400) for a in probes.values())
        and len({detail(a) for a in probes.values()}) == 1,
        str({k: (a.status, a.body[:160]) for k, a in probes.items()}),
    )
    r = w.gil.post(
        "/api/provider/promotions",
        {
            "code": "nope",
            "kind": "percent",
            "percent_bps": 1000,
            "customer_org_id": w.umbrella,
        },
    )
    check(
        "a provider's promotion names its own offer or listing (400)",
        is_unified(r, 400),
        r.body[:200],
    )
    r = w.admin.post(
        "/api/promotions", {**body, "valid_from": "2020-01-01T00:00:00+00:00"}
    )
    check("a promotion starts now or later (400)", is_unified(r, 400), r.body[:200])
    r = w.admin.post("/api/promotions", {**body, "kind": "fixed"})
    check(
        "a fixed promotion states an amount and its dimension (400)",
        is_unified(r, 400),
        r.body[:200],
    )


# ── Fixture 6 ────────────────────────────────────────────────────────────────


def fixture_6_tour(w: World) -> None:
    print("\n── fixture 6: platform-funded vs provider-funded −20 % ──")
    before = _accept(w, w.uma_key, "list")
    check(
        "a request accepted with no promotion in force freezes none",
        arr(before, "promotions") == [],
        excerpt_of(before),
    )
    scope = {
        "kind": "percent",
        "percent_bps": 2000,
        "listing_id": w.listing,
        "customer_org_id": w.umbrella,
    }
    platform = _promote(
        w.admin, "/api/promotions", {"code": "launch20", **scope}, "the platform's 20 %"
    )
    check(
        "the platform's promotion is platform-funded",
        field(platform, "funded_by", str) == "platform",
        str(platform),
    )
    r = w.admin.post("/api/promotions", {"code": "launch20", **scope})
    check(
        "one code is in force once per owner: a second launch20 is 409",
        is_unified(r, 409),
        r.body[:200],
    )
    under_platform = _accept(w, w.uma_key, "platform")
    check(
        "the request accepted under it freezes the promotion",
        ints(under_platform, "promotions") == [field(platform, "id", int)],
        excerpt_of(under_platform),
    )
    _end(w.admin, "/api/promotions/launch20/end", "the platform's 20 %")
    provider = _promote(
        w.gil,
        "/api/provider/promotions",
        {"code": "globex20", **scope},
        "globex's own 20 %",
    )
    check(
        "globex's promotion is provider-funded",
        field(provider, "funded_by", str) == "provider",
        str(provider),
    )
    under_provider = _accept(w, w.uma_key, "provider")
    check(
        "the request accepted under it freezes globex's promotion, not the "
        "platform's (ended before this accept)",
        ints(under_provider, "promotions") == [field(provider, "id", int)],
        excerpt_of(under_provider),
    )
    _end(w.gil, "/api/provider/promotions/globex20/end", "globex's 20 %")
    listed = objs(w.gil.get("/api/provider/promotions").expect(200), "promotions")
    check(
        "globex reads its promotion, ended",
        len(listed) == 1 and nullable(listed[0], "valid_until", str) is not None,
        str(listed),
    )
    for name in ("list", "platform", "provider"):
        _trailer(w, w.accepted[name])
    asyncio.run(
        _fixture_6_checks(w, field(platform, "id", int), field(provider, "id", int))
    )
    statements(w)


async def _fixture_6_checks(w: World, platform_id: int, provider_id: int) -> None:
    listed = await _books(w.accepted["list"])
    platform = await _books(w.accepted["platform"])
    provider = await _books(w.accepted["provider"])
    check(
        "the request accepted before any promotion is rated at list — a "
        "promotion published after accept never reaches it: 0.072 / provider "
        "0.06804 / platform 0.00396 / no promo",
        listed.four == _d("0.072", "0.06804", "0.00396", "0") and listed.balanced,
        str(listed.four),
    )
    check(
        "fixture 6, platform-funded (rated after the promotion ended — frozen "
        "at accept): customer 0.0576, provider 0.068832, take 0.003168, "
        "promo_expense 0.0144, balanced",
        platform.four == _d("0.0576", "0.068832", "0.003168", "0.0144")
        and platform.balanced,
        str(platform.four),
    )
    check(
        "fixture 6, provider-funded: the SAME customer charge 0.0576, the "
        "provider owed 0.054432 — different — take 0.003168, no promo_expense",
        provider.four == _d("0.0576", "0.054432", "0.003168", "0")
        and provider.balanced,
        str(provider.four),
    )
    promo_lines = [
        x for x in platform.lines if x.account is LedgerAccount.PROMO_EXPENSE
    ]
    funded = [
        x
        for x in provider.lines
        if x.account is LedgerAccount.PROVIDER_PAYABLE and x.side is LedgerSide.DEBIT
    ]
    check(
        "every discount line names its promotion: the platform's on "
        "promo_expense with no party, globex's as a debit on its payable",
        len(promo_lines) == 2
        and all(
            x.modifier_id == platform_id and x.party_org_id is None for x in promo_lines
        )
        and len(funded) == 2
        and all(x.modifier_id == provider_id for x in funded),
        f"{promo_lines} {funded}",
    )


def _statement_net(body: JSONObject, uid: str) -> str:
    for request in objs(body, "results"):
        if field(request, "request_id", str) == uid:
            return field(request, "net", str)
    return ""


def statements(w: World) -> None:
    uma = sign_in(w.base, "uma")
    customer = uma.get("/api/statement?limit=500").expect(200)
    owed = w.gil.get("/api/provider/statement?limit=500").expect(200)
    check(
        "umbrella's statement shows 0.0576 for both discounted requests",
        _statement_net(customer, w.accepted["platform"]) == "0.0576"
        and _statement_net(customer, w.accepted["provider"]) == "0.0576",
        str(customer)[:400],
    )
    check(
        "globex's statement shows the two different payables, the funded "
        "discount netted on its own account (0.068832 and 0.054432)",
        _statement_net(owed, w.accepted["platform"]) == "0.068832"
        and _statement_net(owed, w.accepted["provider"]) == "0.054432",
        str(owed)[:400],
    )


# ── Riders ───────────────────────────────────────────────────────────────────


def rider_tour(w: World) -> None:
    print("\n── a customer rider funds the discount ──")
    rider: dict[str, JSONValue] = {
        "kind": "customer_rider",
        "customer_org_id": w.umbrella,
        "listing_id": w.listing,
        "take_bps": 550,
    }
    r = w.admin.post(
        "/api/contracts",
        {**rider, "provider_funding_bps": 6000, "platform_funding_bps": 6000},
    )
    check(
        "a rider funding more than the whole amount is 400",
        is_unified(r, 400),
        r.body[:200],
    )
    r = w.admin.post("/api/contracts", {**rider, "take_base": "gross"})
    check("an unknown take base is 400", is_unified(r, 400), r.body[:200])
    first = _sign(
        w,
        {**rider, "take_base": "list", "platform_funding_bps": 2000},
        "a rider: take on list, the platform funding 20 %",
    )
    check(
        "the rider states its terms",
        field(first, "take_base", str) == "list"
        and field(first, "platform_funding_bps", int) == 2000,
        str(first),
    )
    _accept(w, w.uma_key, "rider-platform")
    _sign(
        w,
        {**rider, "take_base": "list", "provider_funding_bps": 2000},
        "the rider's next version: the provider funding 20 %",
    )
    _accept(w, w.uma_key, "rider-provider")
    _sign(w, rider, "the rider's plain version (no funding)")
    for name in ("rider-platform", "rider-provider"):
        _trailer(w, w.accepted[name])
    asyncio.run(_rider_checks(w))


async def _rider_checks(w: World) -> None:
    by_platform = await _books(w.accepted["rider-platform"])
    by_provider = await _books(w.accepted["rider-provider"])
    check(
        "take on list, platform-funded rider: customer 0.0576, the provider "
        "STILL owed 0.06804, platform 0.00396, promo_expense 0.0144",
        by_platform.four == _d("0.0576", "0.06804", "0.00396", "0.0144")
        and by_platform.balanced,
        str(by_platform.four),
    )
    check(
        "take on list, provider-funded rider: customer 0.0576, provider 0.05364",
        by_provider.four == _d("0.0576", "0.05364", "0.00396", "0")
        and by_provider.balanced,
        str(by_provider.four),
    )
    check(
        "a rider's funded discount names no promotion",
        all(x.modifier_id is None for x in by_platform.lines + by_provider.lines),
    )


# ── Stacking ─────────────────────────────────────────────────────────────────


def stacking_tour(w: World) -> None:
    print("\n── stacking: a platform 10 % and a provider 5 % ──")
    # A provider names only a customer it already has: initech buys from
    # globex once (at list) before globex promotes to it.
    first = _accept(w, w.cara_key, "initech-first")
    check(
        "initech's first purchase from globex freezes no promotion",
        arr(first, "promotions") == [],
        excerpt_of(first),
    )
    scope: dict[str, JSONValue] = {
        "kind": "percent",
        "listing_id": w.listing,
        "customer_org_id": w.initech,
    }
    _promote(
        w.admin,
        "/api/promotions",
        {"code": "stack-platform", "percent_bps": 1000, **scope},
        "the platform's 10 % for initech",
    )
    _promote(
        w.gil,
        "/api/provider/promotions",
        {"code": "stack-globex", "percent_bps": 500, **scope},
        "globex's 5 % for initech",
    )
    stacked = _accept(w, w.cara_key, "stacked")
    check(
        "the request freezes both promotions",
        len(ints(stacked, "promotions")) == 2,
        excerpt_of(stacked),
    )
    _end(w.admin, "/api/promotions/stack-platform/end", "the platform's 10 %")
    _end(w.gil, "/api/provider/promotions/stack-globex/end", "globex's 5 %")
    _trailer(w, w.accepted["stacked"])
    books = asyncio.run(_books(w.accepted["stacked"]))
    check(
        "stackable promotions add on the list: customer 0.0612, provider "
        "0.065034, platform 0.003366, promo_expense 0.0072, balanced",
        books.four == _d("0.0612", "0.065034", "0.003366", "0.0072") and books.balanced,
        str(books.four),
    )


# ── Re-rating ────────────────────────────────────────────────────────────────


def rerating_tour(w: World) -> None:
    print("\n── a provider report re-rates a discounted request ──")
    uid = w.accepted["platform"]
    r = Session(w.base).post(
        "/api/provider/reports",
        {
            "request_id": uid,
            "generation_id": "promo-rerate-1",
            "metrics": {"tokens_in": 10_000, "tokens_out": 2_000},
            "facts": {},
        },
        headers=bearer(w.gil_key),
    )
    # The trailer rated the worked 10 000 / 2 800; the report's 2 000 out
    # differs, so it supersedes: a new record, 201 — never the 200 a
    # duplicate of the current record answers.
    check(
        "globex's report supersedes the trailer (201 superseded)",
        field(r.expect(201), "outcome", str) == "superseded",
        f"{r.status} {r.body[:300]}",
    )
    books = asyncio.run(_books(uid, ratings=2))
    reversed_promo = [
        x
        for x in books.lines
        if x.account is LedgerAccount.PROMO_EXPENSE and x.reverses_id is not None
    ]
    check(
        "the report's 2,000 completion tokens re-rate the frozen promotion: "
        "customer 0.048, provider 0.05736, take 0.00264, promo_expense 0.012 — "
        "the first rating's promo lines reversed, never edited, balanced",
        books.ratings == 2
        and books.four == _d("0.048", "0.05736", "0.00264", "0.012")
        and len(reversed_promo) == 2
        and books.balanced,
        f"ratings {books.ratings} {books.four} reversed {len(reversed_promo)}",
    )


# ── Counters and balance ─────────────────────────────────────────────────────


def _series(text: str, name: str, labels: dict[str, str]) -> float | None:
    for line in text.splitlines():
        if line.startswith("#") or not line.startswith(name):
            continue
        head, _, value = line.rpartition(" ")
        rest = head[len(name) :]
        found: dict[str, str] = {}
        if rest.startswith("{") and rest.endswith("}"):
            for pair in rest[1:-1].split(","):
                key, _, raw = pair.partition("=")
                found[key] = raw.strip('"')
        elif rest:
            continue
        if found == labels:
            return float(value)
    return None


def metrics_tour(base: str) -> None:
    print("\n── metrics ──")
    # /metrics is the operator's read.
    scraper = sign_in(base, "admin", ADMIN_PASSWORD)
    name = "hyperdjango_marketplace_discount_lines_total"
    wanted = ({"funded_by": "platform"}, {"funded_by": "provider"})
    deadline = time_mod.monotonic() + METRICS_WAIT_SECONDS
    text = scraper.get("/metrics").body
    while (
        any(_series(text, name, labels) is None for labels in wanted)
        and time_mod.monotonic() < deadline
    ):
        time_mod.sleep(0.05)
        text = scraper.get("/metrics").body
    for labels in wanted:
        got = _series(text, name, labels)
        check(f"{name}{labels} is counted", got is not None and got > 0, str(got))


async def _journals_balanced() -> tuple[list, list]:
    db = Database(DB_URL, max_size=1)
    await db.connect()
    try:
        return (
            await unbalanced_groups(LedgerEntry, db),
            await unbalanced_groups(ReservationEntry, db),
        )
    finally:
        await db.disconnect()


def main() -> bool:
    print("=" * 64)
    print("marketplace — promotions, riders, who funds a discount")
    print("=" * 64)
    env = {"HYPER_DATABASE_URL": DB_URL}
    try:
        hyper_setup(APP, seed=SEED, drop=True, env={**os.environ, **env})
    except HyperSetupError as exc:
        print(exc)
        check("database set up and seeded", False, str(exc)[:500])
        return finish()
    check("database set up and seeded", True)
    server_env = {
        **env,
        "HYPER_TELEMETRY_ENABLED": "1",
        "HYPER_TELEMETRY_DRAIN_INTERVAL_SECONDS": "0.05",
        # The scrape is 503 past STALE_INTERVALS drain intervals (default 5:
        # 0.25 s here, a busy runner's pause); 1000 is 50 s, as for hypermanager.
        "HYPER_TELEMETRY_DRAIN_STALE_INTERVALS": "1000",
    }
    with AppRunner(APP, port=PORT, readiness_path="/health", env=server_env) as runner:
        w = world(runner.url())
        refusals_tour(w)
        fixture_6_tour(w)
        rider_tour(w)
        stacking_tour(w)
        rerating_tour(w)
        metrics_tour(w.base)
    ledger, reservations = asyncio.run(_journals_balanced())
    check(
        "every request's and reservation's ledger balances at the end",
        ledger == [] and reservations == [],
        f"{ledger} {reservations}",
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
