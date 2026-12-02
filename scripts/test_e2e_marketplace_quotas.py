#!/usr/bin/env python3
# hyper-test: e2e
"""The Marketplace's quota plans, scoped grants and reserved concurrency (step 7).

One fresh database (``hyper setup --drop --seed``), one native server
(``AppRunner``), and the claims of step 7:

  - plans: the operator makes named limit sets (in flight, requests and
    tokens per minute, requests per day); a taken name is 409, a plan with no
    limit 400, and a customer can neither make a plan nor grant one (403);
  - fixture 7 (sub-key 429 while the workspace has budget — the reason code
    is the sub-key): initech holds ten in flight in the realtime pool and its
    key A one; A's second request is refused 429 naming
    ``key.realtime.max_in_flight`` with the IETF ``RateLimit-Policy`` /
    ``RateLimit`` pair and ``Retry-After``, while ``/api/quotas`` shows the
    organization at 1 of 10 and its key B is accepted;
  - every scope and limit: a listing's requests per minute
    (``org.listing.realtime.requests_per_minute``, a 60-second window in the
    headers, another listing unaffected), an offer's tokens per minute
    (``org.offer.realtime.tokens_per_minute``, exactly at the limit is
    taken), a key's requests per day in the batch pool
    (``key.batch.requests_per_day``), and a reservation's seats
    (``reservation.reserved.max_in_flight``); a grant naming another
    organization's key is 400, an unknown plan 404; the minute window frees
    with the clock (moved, never slept on);
  - realtime requests that never report: at their mode's deadline (accept +
    10 minutes) the timeout job fails them — nothing a microsecond before —
    billed nothing, and the sub-key's place is free again (an accept over
    HTTP is taken); the router's trailer after is refused 409, before the job
    ran too;
  - the race for the last place: with the pool's lock held until both are
    seen waiting on it, two accepts over HTTP for key A's one place end one
    201 and one 429;
  - reserved concurrency as inventory: globex's mistral deployment declares 4
    seats (it only grows); a reserved-mode request with no reservation is
    403; two reservations racing for 5 of the 4 seats (the capacity lock held
    until both wait) end one 201 and one 409; the reservation is billed at
    purchase on the card's seat-hour line (3 seats × 24 h × 0.50 = 36.00,
    550 bps listing take 1.98, provider 34.02), balanced; the database refuses
    a seat held twice at one instant and a seat that does not exist, whoever
    writes; the doctor's ``capacity_inventory`` passes and
    ``quota_pressure`` names the full sub-key;
  - the server's counters for refusals, reservations and accepts, and every
    request's and reservation's lines balanced at the end.

Peak RSS from the run JSON: about 400 MB (this process, the setup subprocess
and the native server; every body is a few hundred bytes).

Usage:
    uv run hyper-test e2e_marketplace_quotas
"""

import asyncio
import os
import sys
import threading
import time as time_mod
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _marketplace_e2e import (  # noqa: E402
    MintedKey,
    bearer,
    detail,
    is_unified,
    mint,
    sign_in,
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

from hyperdjango.clock import utc_now  # noqa: E402
from hyperdjango.database import Database  # noqa: E402
from hyperdjango.db.pgzig_connection import (  # noqa: E402
    IntegrityError,
    is_row_constraint_violation,
)
from hyperdjango.doctor import CheckResult, CheckStatus, DoctorContext  # noqa: E402
from hyperdjango.journal import unbalanced_groups  # noqa: E402
from hyperdjango.locks import locked_key  # noqa: E402
from hyperdjango.telemetry import metrics as telemetry_metrics  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.clock import shifted_wall_clock  # noqa: E402
from hyperdjango.testkit.reads import (  # noqa: E402
    E2EContractError,
    JSONObject,
    excerpt_of,
    field,
    nullable,
    obj,
    objs,
    strs,
)
from hyperdjango.types import JSONValue  # noqa: E402
from services.marketplace import traffic as traffic_module  # noqa: E402
from services.marketplace.accept import RequestOrder, accept_request  # noqa: E402
from services.marketplace.capacity import (  # noqa: E402
    CAPACITY_LOCK,
    ReservationOrder,
    cancel_reservation,
    reserve,
)
from services.marketplace.checks import (  # noqa: E402
    capacity_inventory,
    ledger_balance,
    quota_pressure,
)
from services.marketplace.models import (  # noqa: E402
    CapacitySeat,
    FulfillmentMode,
    InferenceRequest,
    LedgerAccount,
    LedgerEntry,
    RequestSnapshot,
    RequestState,
    Reservation,
    ReservationEntry,
    ReservedSeat,
    UsageSource,
)
from services.marketplace.observability import (  # noqa: E402
    TIMEOUT_FAILURES,
    QuotaLimit,
)
from services.marketplace.periods import period_of  # noqa: E402
from services.marketplace.quotas import (  # noqa: E402
    COUNT_NAMESPACE,
    LOCK_NAMESPACE,
    GrantSpec,
    QuotaExhausted,
    grant_plan,
    grant_views,
)
from services.marketplace.traffic import (  # noqa: E402
    RequestTimedOut,
    TimeoutRun,
    UsageReport,
    fail_timed_out,
    ingest_usage,
)

PORT = TEST_PORTS["marketplace_quotas"]
APP = service_app("marketplace")
SEED = service_seed("marketplace")

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

MISTRAL = "mistralai/mistral-large"
LLAMA = "meta-llama/llama-3.1-70b"
REASONER = "deepseek/deepseek-r1"

ANSWER_DEADLINE = timedelta(minutes=10)
"""The seeded realtime mode's ``default_sla``: a request's answer deadline."""

ONE_MICROSECOND = timedelta(microseconds=1)

SEATS = 4
"""The seats globex's mistral deployment declares in the seed."""

SEAT_DAY = Decimal(12)
"""One seat for 24 hours at 0.50 per seat-hour."""

LISTING_TAKE = Decimal("0.055")
"""Globex's mistral listing take: 550 bps."""

# timing-window: the longest two racing HTTP accepts (or reservations) may take
# to be seen waiting on the lock the test holds; the wait ends as soon as
# PostgreSQL's lock manager shows both, and the bound exists only so a
# harness defect fails instead of hanging.
LOCK_WAIT_SECONDS = 10.0

# timing-window: the longest the telemetry drain thread may take to publish a
# counter the server bumped to /metrics; the wait ends at the first tick that
# shows it.
METRICS_WAIT_SECONDS = 10.0


# ── Helpers ──────────────────────────────────────────────────────────────────


def _quota_errors(r: E2EResponse) -> list[str]:
    """The quota reason codes a 429 names (``errors.quota``), required."""
    return strs(r.object(), "errors.quota")


def _headers(key: MintedKey) -> dict[str, str]:
    return bearer(key.raw)


def _accept(
    base: str,
    key: MintedKey,
    *,
    model: str = MISTRAL,
    mode: str = "realtime",
    tokens_in: int = 1_000,
    max_tokens_out: int = 0,
    providers: tuple[str, ...] = (),
) -> E2EResponse:
    return Session(base).post(
        "/api/v1/requests",
        {
            "model": model,
            "mode": mode,
            "tier": "standard",
            "tokens_in": tokens_in,
            "max_tokens_out": max_tokens_out,
            "allow_providers": list(providers),
        },
        headers=_headers(key),
    )


def _grant(admin: Session, body: dict[str, JSONValue]) -> E2EResponse:
    return admin.post("/api/quotas", body)


def _granted(admin: Session, body: dict[str, JSONValue], what: str) -> JSONObject:
    r = _grant(admin, body)
    check(f"the operator grants {what} (201)", r.status == 201, r.body[:300])
    return r.expect(201)


def _reading(view: JSONObject, pool: str, scope: str, limit: str) -> JSONObject:
    """The ``limit`` reading of the grant in force for ``pool`` and
    ``scope``; a view with no such grant or reading raises naming it."""
    for grant in objs(view, "grants"):
        if field(grant, "pool", str) == pool and field(grant, "scope", str) == scope:
            for reading in objs(grant, "limits"):
                if field(reading, "limit", str) == limit:
                    return reading
            break
    raise E2EContractError(
        f"grants[pool={pool}, scope={scope}].limits[{limit}]",
        "a reading",
        "missing",
        excerpt_of(view),
    )


def _one(results: list[CheckResult]) -> CheckResult:
    return results[0]


@dataclass(slots=True)
class World:
    """What the tours share: sessions, keys, the organizations and the ids
    the seed made."""

    admin: Session
    cara: Session
    uma: Session
    gil: Session
    rudy: Session
    initech: int
    umbrella: int
    key_a: MintedKey
    key_b: MintedKey
    key_u: MintedKey
    key_d: MintedKey
    realtime_offer: int = 0
    reserved_offer: int = 0
    acme_llama_listing: int = 0
    deployment: int = 0
    accepted: dict[str, str] = dataclass_field(default_factory=dict)


def world(base: str) -> World:
    print("\n── accounts, keys and the seeded offers ──")
    admin = sign_in(base, "admin", ADMIN_PASSWORD)
    cara = sign_in(base, "cara")
    uma = sign_in(base, "uma")
    gil = sign_in(base, "gil")
    rudy = sign_in(base, "rudy")
    w = World(
        admin=admin,
        cara=cara,
        uma=uma,
        gil=gil,
        rudy=rudy,
        initech=field(cara.get("/api/me").expect(200), "org_id", int),
        umbrella=field(uma.get("/api/me").expect(200), "org_id", int),
        key_a=mint(cara, "initech", "sub-a"),
        key_b=mint(cara, "initech", "sub-b"),
        key_u=mint(uma, "umbrella", "umbrella-1"),
        key_d=mint(uma, "umbrella", "umbrella-day"),
    )
    realtime = objs(
        cara.get(f"/api/offers?model={MISTRAL}&mode=realtime&tier=standard").expect(
            200
        ),
        "offers",
    )
    reserved = objs(
        cara.get(f"/api/offers?model={MISTRAL}&mode=reserved&tier=standard").expect(
            200
        ),
        "offers",
    )
    llama = objs(
        cara.get(f"/api/offers?model={LLAMA}&mode=realtime&tier=standard").expect(200),
        "offers",
    )
    acme = [o for o in llama if field(o, "provider", str) == "acme"]
    w.realtime_offer = field(realtime[0], "id", int) if len(realtime) == 1 else 0
    w.reserved_offer = field(reserved[0], "id", int) if len(reserved) == 1 else 0
    w.deployment = field(reserved[0], "deployment_id", int) if len(reserved) == 1 else 0
    w.acme_llama_listing = field(acme[0], "listing_id", int) if len(acme) == 1 else 0
    check(
        "the index lists one mistral realtime offer, one mistral reserved offer "
        "on a deployment, and acme's llama offer",
        bool(w.realtime_offer and w.reserved_offer and w.deployment)
        and bool(w.acme_llama_listing),
        f"realtime {realtime} reserved {reserved} llama {llama}",
    )
    return w


# ── Plans ────────────────────────────────────────────────────────────────────

PLANS: tuple[dict, ...] = (
    {"name": "org-ten", "max_in_flight": 10},
    {"name": "sub-one", "max_in_flight": 1},
    {"name": "two-a-minute", "requests_per_minute": 2},
    {"name": "tokens-5000", "tokens_per_minute": 5_000},
    {"name": "one-a-day", "requests_per_day": 1},
    {"name": "three-a-day", "requests_per_day": 3},
)


def plans_tour(w: World) -> None:
    print("\n── quota plans ──")
    for plan in PLANS:
        r = w.admin.post("/api/quota-plans", plan)
        check(f"the operator makes plan {plan['name']} (201)", r.status == 201)
    r = w.admin.post("/api/quota-plans", {"name": "org-ten", "max_in_flight": 11})
    check(
        "a plan name is taken for good: a second org-ten is 409 (a plan never "
        "changes; a new set of limits is a new name)",
        is_unified(r, 409),
        f"{r.status} {r.body[:200]}",
    )
    r = w.admin.post("/api/quota-plans", {"name": "nothing"})
    check("a plan that sets no limit is 400", is_unified(r, 400), r.body[:200])
    r = w.cara.post("/api/quota-plans", {"name": "mine", "max_in_flight": 1000})
    check("a customer cannot make a plan (403)", is_unified(r, 403), r.body[:200])
    r = _grant(w.cara, {"org_id": w.initech, "plan": "org-ten", "mode": "realtime"})
    check("a customer cannot grant itself one (403)", is_unified(r, 403), r.body[:200])
    r = _grant(w.admin, {"org_id": w.initech, "plan": "no-such", "mode": "realtime"})
    check("a grant of an unknown plan is 404", is_unified(r, 404), r.body[:200])
    r = _grant(
        w.admin,
        {
            "org_id": w.initech,
            "plan": "sub-one",
            "mode": "realtime",
            "key_id": w.key_u.id,
        },
    )
    check(
        "a grant naming another organization's key is 400",
        is_unified(r, 400),
        r.body[:200],
    )


# ── Fixture 7: a sub-key is full while its organization has budget ───────────


def fixture_7(base: str, w: World) -> None:
    print("\n── fixture 7: the sub-key's 429 while the organization has budget ──")
    _granted(
        w.admin,
        {"org_id": w.initech, "plan": "org-ten", "mode": "realtime"},
        "initech ten in flight in the realtime pool",
    )
    _granted(
        w.admin,
        {
            "org_id": w.initech,
            "plan": "sub-one",
            "mode": "realtime",
            "key_id": w.key_a.id,
        },
        "initech's key A one in flight",
    )
    first = _accept(base, w.key_a)
    check(
        "key A's first request is accepted (201)", first.status == 201, first.body[:300]
    )
    w.accepted["a1"] = field(first.expect(201), "id", str)
    r = _accept(base, w.key_a)
    policy = r.headers.get("ratelimit-policy", "")
    limit = r.headers.get("ratelimit", "")
    check(
        "key A's second is refused 429 and the reason code names the sub-key: "
        "key.realtime.max_in_flight",
        is_unified(r, 429) and _quota_errors(r) == ["key.realtime.max_in_flight"],
        f"{r.status} {r.body[:300]}",
    )
    check(
        "the refusal carries the IETF pair for that bucket — RateLimit-Policy "
        "q=1 and RateLimit r=0 — and Retry-After",
        policy == '"key.realtime.max_in_flight";q=1'
        and limit == '"key.realtime.max_in_flight";r=0'
        and r.headers.get("retry-after") == "1",
        f"policy {policy!r} limit {limit!r} retry {r.headers.get('retry-after')!r}",
    )
    view = w.cara.get("/api/quotas").expect(200)
    org = _reading(view, "realtime", "org", "max_in_flight")
    sub = _reading(view, "realtime", "key", "max_in_flight")
    check(
        "the organization still has budget: 1 of 10 in flight, 9 left; the "
        "sub-key 1 of 1",
        field(org, "used", int) == 1
        and field(org, "remaining", int) == 9
        and field(sub, "used", int) == 1
        and field(sub, "remaining", int) == 0,
        excerpt_of(view),
    )
    r = _accept(base, w.key_b)
    check(
        "the organization's other key B is accepted (201) — only A's bucket is full",
        r.status == 201,
        r.body[:300],
    )
    w.accepted["b1"] = field(r.expect(201), "id", str)


# ── Every other scope and limit ──────────────────────────────────────────────


def scopes_tour(base: str, w: World) -> None:
    print("\n── a listing's, an offer's and a key's limits ──")
    _granted(
        w.admin,
        {
            "org_id": w.umbrella,
            "plan": "two-a-minute",
            "mode": "realtime",
            "listing_id": w.acme_llama_listing,
        },
        "umbrella two a minute on acme's llama listing",
    )
    for n in (1, 2):
        r = _accept(base, w.key_u, model=LLAMA, providers=("acme",))
        check(f"acme llama request {n} of the minute is accepted", r.status == 201)
    r = _accept(base, w.key_u, model=LLAMA, providers=("acme",))
    policy = r.headers.get("ratelimit-policy", "")
    rate = r.headers.get("ratelimit", "")
    reset = rate.rpartition(";t=")[2]
    check(
        "the third in the minute is 429 org.listing.realtime.requests_per_minute, "
        "the policy's window 60 s and the reset within it",
        is_unified(r, 429)
        and _quota_errors(r) == ["org.listing.realtime.requests_per_minute"]
        and policy == '"org.listing.realtime.requests_per_minute";q=2;w=60'
        and rate.startswith('"org.listing.realtime.requests_per_minute";r=0;t=')
        and reset.isdigit()
        and 1 <= int(reset) <= 60
        and r.headers.get("retry-after") == reset,
        f"{r.status} {r.body[:300]} policy {policy!r} rate {rate!r}",
    )
    r = _accept(base, w.key_u)
    check(
        "another listing (globex's mistral) is not in that scope: accepted",
        r.status == 201,
        r.body[:300],
    )

    _granted(
        w.admin,
        {
            "org_id": w.umbrella,
            "plan": "tokens-5000",
            "mode": "realtime",
            "offer_id": w.realtime_offer,
        },
        "umbrella 5,000 tokens a minute on globex's mistral offer",
    )
    r = _accept(base, w.key_u, tokens_in=3_000, max_tokens_out=1_000)
    check(
        "4,000 more declared tokens bring the offer to exactly 5,000 in the "
        "minute (the 1,000 just sent included): accepted",
        r.status == 201,
        r.body[:300],
    )
    r = _accept(base, w.key_u, tokens_in=1)
    check(
        "one token more is 429 org.offer.realtime.tokens_per_minute, counted in tokens",
        is_unified(r, 429)
        and _quota_errors(r) == ["org.offer.realtime.tokens_per_minute"]
        and r.headers.get("ratelimit-policy", "").endswith(';qu="tokens"'),
        f"{r.status} {r.body[:300]} {r.headers.get('ratelimit-policy')!r}",
    )

    _granted(
        w.admin,
        {
            "org_id": w.umbrella,
            "plan": "one-a-day",
            "mode": "batch",
            "key_id": w.key_u.id,
        },
        "umbrella's key one batch request a day",
    )
    items = [
        {"custom_id": f"d{i}", "tokens_in": 100, "max_tokens_out": 10} for i in range(2)
    ]
    r = Session(base).post(
        "/api/v1/batches",
        {"model": MISTRAL, "items": items},
        headers=_headers(w.key_u),
    )
    check(
        "a batch of two is refused 429 key.batch.requests_per_day",
        is_unified(r, 429) and _quota_errors(r) == ["key.batch.requests_per_day"],
        f"{r.status} {r.body[:300]}",
    )
    r = Session(base).post(
        "/api/v1/batches",
        {"model": MISTRAL, "items": items[:1]},
        headers=_headers(w.key_u),
    )
    check("a batch of one is taken (201)", r.status == 201, r.body[:300])
    r = Session(base).post(
        "/api/v1/batches",
        {"model": MISTRAL, "items": [{"custom_id": "d9", "tokens_in": 1}]},
        headers=_headers(w.key_u),
    )
    check(
        "the next one that day is 429 key.batch.requests_per_day",
        is_unified(r, 429) and _quota_errors(r) == ["key.batch.requests_per_day"],
        f"{r.status} {r.body[:300]}",
    )


async def _minute_frees(w: World) -> tuple[str, str]:
    """An acme llama accept in process, a minute after the listing's two:
    refused before the window moves, taken after."""
    db = Database(DB_URL, max_size=2)
    await db.connect()
    order = RequestOrder(LLAMA, "realtime", "standard", 100, 0, ("acme",))
    try:
        try:
            await accept_request(
                order, org_id=w.umbrella, user_id=None, key_id=w.key_u.id, db=db
            )
            before = "accepted"
        except QuotaExhausted as exc:
            before = exc.reasons[0]
        with shifted_wall_clock() as clock:
            clock.advance(timedelta(minutes=1, seconds=1))
            try:
                await accept_request(
                    order, org_id=w.umbrella, user_id=None, key_id=w.key_u.id, db=db
                )
                after = "accepted"
            except QuotaExhausted as exc:
                after = exc.reasons[0]
    finally:
        await db.disconnect()
    return before, after


def minute_window(w: World) -> None:
    print("\n── the minute window frees with the clock ──")
    before, after = asyncio.run(_minute_frees(w))
    check(
        "the listing's minute is still full (in process, same instant), and "
        "with the clock moved 61 s the same request is taken",
        before == "org.listing.realtime.requests_per_minute" and after == "accepted",
        f"before {before} after {after}",
    )


# ── A realtime request that never reports ────────────────────────────────────


@dataclass(frozen=True, slots=True)
class _TimedOut:
    early: TimeoutRun
    run: TimeoutRun
    request: InferenceRequest
    lines: int
    late_trailer: str


async def _time_out(uid_a: str, uid_b: str) -> _TimedOut:
    db = Database(DB_URL, max_size=2)
    await db.connect()
    try:
        a = await InferenceRequest.objects.using(db).filter(uid=uid_a).first()
        b = await InferenceRequest.objects.using(db).filter(uid=uid_b).first()
        early = await fail_timed_out(db=db, at=a.timeout_at - ONE_MICROSECOND)
        run = await fail_timed_out(db=db, at=a.timeout_at)
        after = await InferenceRequest.objects.using(db).filter(id=a.id).first()
        lines = await LedgerEntry.objects.using(db).filter(request_id=a.id).count()

        async def _no_enqueue(_request_id: int) -> None:
            return None

        # Key B's request is still pending: past its deadline, before the job
        # ran for it, the router's trailer is refused all the same.
        with shifted_wall_clock() as clock:
            clock.advance_past(b.timeout_at)
            try:
                await ingest_usage(
                    uid_b,
                    UsageReport(
                        UsageSource.STREAM_TRAILER,
                        {"tokens_in": 1_000, "tokens_out": 10},
                        {"finish_reason": "stop"},
                    ),
                    enqueue_rating=_no_enqueue,
                    db=db,
                )
                late = "taken"
            except RequestTimedOut:
                late = "refused"
    finally:
        await db.disconnect()
    return _TimedOut(early, run, after, lines, late)


def timeout_tour(base: str, w: World) -> None:
    print("\n── a realtime request that never reports ──")
    view = (
        Session(base)
        .get(f"/api/v1/requests/{w.accepted['a1']}", headers=_headers(w.key_a))
        .expect(200)
    )
    check(
        "an accepted realtime request carries its answer deadline (accept + 10 min)",
        nullable(view, "timeout_at", str) is not None
        and field(view, "state", str) == "running",
        excerpt_of(view),
    )
    out = asyncio.run(_time_out(w.accepted["a1"], w.accepted["b1"]))
    check(
        "a microsecond before its deadline the timeout job fails nothing of it",
        out.request.id not in out.early.failed,
        str(out.early),
    )
    check(
        "at its deadline the request is failed as timed out — no usage, no "
        "ledger line — by the job",
        out.request.id in out.run.failed
        and out.request.state is RequestState.FAILED
        and out.request.error_code == "timeout"
        and out.lines == 0,
        f"{out.run} {out.request.state} {out.request.error_code} {out.lines}",
    )
    check(
        "a pending request past its deadline has the router's trailer refused "
        "before the job ran (in process, the clock moved)",
        out.late_trailer == "refused",
        out.late_trailer,
    )
    r = w.rudy.post(
        f"/api/v1/requests/{w.accepted['a1']}/usage",
        {
            "source": "stream_trailer",
            "metrics": {"tokens_in": 1_000, "tokens_out": 10},
            "facts": {"finish_reason": "stop"},
        },
    )
    check(
        "the router's trailer for the timed-out request is refused 409",
        is_unified(r, 409) and "timed out" in detail(r),
        f"{r.status} {r.body[:300]}",
    )
    r = _accept(base, w.key_a)
    check(
        "the timed-out request no longer holds key A's one place: a new "
        "request is accepted (201)",
        r.status == 201,
        r.body[:300],
    )
    uid = field(r.expect(201), "id", str)
    r = w.rudy.post(
        f"/api/v1/requests/{uid}/usage",
        {
            "source": "stream_trailer",
            "metrics": {"tokens_in": 1_000, "tokens_out": 10},
            "facts": {"finish_reason": "stop"},
        },
    )
    check(
        "its trailer completes it (201), freeing the place again",
        r.status == 201,
        r.body[:300],
    )


# ── Races for the last place ─────────────────────────────────────────────────

_RACERS = ThreadPoolExecutor(max_workers=2, thread_name_prefix="quota-racer")
"""The two threads the racing HTTP calls run on."""

_WAITERS_SQL = (
    "SELECT count(*) FROM pg_locks l "
    "WHERE l.locktype = 'advisory' AND NOT l.granted "
    "AND pg_backend_pid() = ANY(pg_blocking_pids(l.pid))"
)
"""How many advisory-lock waiters the holder's connection blocks — read from
the lock manager as it stands (``pg_locks``), never from ``pg_stat_activity``,
whose rows a transaction reads as a snapshot taken at its first read."""


async def _waiting(holder: Database, want: int, calls: list[Future]) -> bool:
    deadline = time_mod.monotonic() + LOCK_WAIT_SECONDS
    while time_mod.monotonic() < deadline:
        if any(c.done() for c in calls):
            return False
        if await holder.query_val(_WAITERS_SQL) >= want:
            return not any(c.done() for c in calls)
        await asyncio.sleep(0.005)
    return False


async def _held(
    namespace: str,
    ids: tuple[int, ...],
    *calls: tuple[str, str, dict[str, JSONValue], MintedKey],
) -> tuple[list[E2EResponse], bool]:
    """Hold the lock ``(namespace, *ids)`` while the ``calls`` (path, base,
    body, key) are sent at once over HTTP, until the lock manager shows every
    one waiting on it; then let them go and collect the answers."""
    holder = Database(DB_URL, max_size=1)
    await holder.connect()
    gate = threading.Event()

    def send(
        base: str, path: str, body: dict[str, JSONValue], key: MintedKey
    ) -> E2EResponse:
        gate.wait()
        return Session(base).post(path, body, headers=_headers(key))

    try:
        async with holder.transaction():
            await locked_key(holder, namespace, *ids)
            futures = [
                _RACERS.submit(send, base, path, body, key)
                for path, base, body, key in calls
            ]
            gate.set()
            overlapped = await _waiting(holder, len(calls), futures)
    finally:
        await holder.disconnect()
    answers = [await asyncio.wrap_future(f) for f in futures]
    return answers, overlapped


async def _realtime_pool(db_url: str) -> int:
    db = Database(db_url, max_size=1)
    await db.connect()
    try:
        mode = await FulfillmentMode.objects.using(db).filter(code="realtime").first()
        return mode.id
    finally:
        await db.disconnect()


@dataclass(frozen=True, slots=True)
class _Beside:
    """An accept sent while another admission of the same pool is in flight:
    its answer, and whether the lock manager ever showed it waiting on the
    in-flight one."""

    answer: E2EResponse | None
    waited: bool


async def _beside_an_admission(org_id: int, pool: int, call: tuple) -> _Beside:
    """Hold what an admission no grant covers holds until it commits — the
    pool's lock, SHARED — and send ``call`` (path, base, body, key) over
    HTTP. Decided by condition: the accept either comes back while the lock
    is still held, or the lock manager shows it waiting on the holder."""
    holder = Database(DB_URL, max_size=1)
    await holder.connect()
    path, base, body, key = call
    try:
        async with holder.transaction():
            await locked_key(holder, LOCK_NAMESPACE, org_id, pool, shared=True)
            future = _RACERS.submit(
                lambda: Session(base).post(path, body, headers=_headers(key))
            )
            deadline = time_mod.monotonic() + LOCK_WAIT_SECONDS
            waited = False
            while not future.done() and time_mod.monotonic() < deadline:
                if await holder.query_val(_WAITERS_SQL) >= 1:
                    waited = True
                    break
                await asyncio.sleep(0.005)
            came_back_while_held = future.done()
    finally:
        await holder.disconnect()
    answer = await asyncio.wrap_future(future)
    return _Beside(answer if came_back_while_held else None, waited)


def uncovered_tour(base: str, w: World) -> None:
    """A sale no grant covers never waits for another admission of its pool:
    it holds the pool's lock shared and takes no counting lock."""
    print("\n── a sale no grant covers does not queue behind another ──")
    pool = asyncio.run(_realtime_pool(DB_URL))
    # The reasoner: no later tour's minute window on umbrella's listing or
    # offer grants counts it.
    body = {"model": REASONER, "mode": "realtime", "tier": "standard", "tokens_in": 10}
    beside = asyncio.run(
        _beside_an_admission(
            w.umbrella, pool, ("/api/v1/requests", base, body, w.key_d)
        )
    )
    check(
        "umbrella (no grant in the realtime pool yet) is accepted (201) while "
        "another of its admissions holds the pool's lock — it never waits on it",
        beside.answer is not None and beside.answer.status == 201 and not beside.waited,
        f"waited={beside.waited} "
        f"{None if beside.answer is None else (beside.answer.status, beside.answer.body[:200])}",
    )
    if beside.answer is not None and beside.answer.status == 201:
        w.accepted["uncovered"] = field(beside.answer.expect(201), "id", str)


@dataclass(frozen=True, slots=True)
class _DayWindow:
    counted_first: list[str]
    after_a_day: list[str]
    used: int
    pressure: CheckResult


async def _accept_or_reason(order: RequestOrder, w: World, db: Database) -> str:
    try:
        await accept_request(
            order, org_id=w.umbrella, user_id=None, key_id=w.key_d.id, db=db
        )
    except QuotaExhausted as exc:
        return exc.reasons[0]
    return "accepted"


async def _day_window(w: World) -> _DayWindow:
    """Umbrella's key under three a day in the realtime pool, granted AFTER
    one of its sales (the uncovered tour's): the grant counts it, two more
    are taken and the fourth refused; a day after the first sale, it alone
    has left the window — exactly — and one more is taken, then refused."""
    db = Database(DB_URL, max_size=2)
    await db.connect()
    order = RequestOrder(REASONER, "realtime", "standard", 10, 0, ())
    try:
        request = (
            await InferenceRequest.objects.using(db)
            .filter(uid=w.accepted.get("uncovered", ""))
            .first()
        )
        first = (
            None
            if request is None
            else await RequestSnapshot.objects.using(db)
            .filter(request_id=request.id)
            .first()
        )
        sold_at = first.priced_at if first is not None else utc_now()
        with shifted_wall_clock() as clock:
            # Ten minutes after the first sale: the grant, then two sales and
            # a refusal — all well inside the first sale's day.
            clock.advance(timedelta(minutes=10))
            await grant_plan(
                GrantSpec(w.umbrella, "three-a-day", "realtime", key_id=w.key_d.id),
                by=None,
                db=db,
            )
            counted_first = [await _accept_or_reason(order, w, db) for _ in range(3)]
            # A day after the first sale: it has left the window, the other
            # two (ten minutes younger) have not.
            clock.advance_past(sold_at + timedelta(days=1))
            after_a_day = [await _accept_or_reason(order, w, db) for _ in range(2)]
            views = await grant_views(utc_now(), db, org_id=w.umbrella)
            used = next(
                (
                    r.used
                    for v in views
                    for r in v.readings
                    if v.grant.key_id == w.key_d.id
                    and r.limit is QuotaLimit.REQUESTS_PER_DAY
                ),
                -1,
            )
            pressure = await asyncio.to_thread(
                lambda: _one(quota_pressure(DoctorContext(database_url=DB_URL)))
            )
    finally:
        await db.disconnect()
    return _DayWindow(counted_first, after_a_day, used, pressure)


def day_window_tour(w: World) -> None:
    print("\n── the day window, counted by the minute ──")
    out = asyncio.run(_day_window(w))
    refused = "key.realtime.requests_per_day"
    check(
        "a three-a-day grant made after one sale counts it: two more are taken "
        "and the third is 429 key.realtime.requests_per_day",
        out.counted_first == ["accepted", "accepted", refused],
        str(out.counted_first),
    )
    check(
        "a day after the first sale exactly that one has left the window: one "
        "more is taken, the next refused, and the grant reads 3 of 3",
        out.after_a_day == ["accepted", refused] and out.used == 3,
        f"{out.after_a_day} used {out.used}",
    )
    check(
        "the doctor's quota_pressure finds every day count equal to the sales "
        "it counts (no FAIL), and names the full key",
        out.pressure.status is CheckStatus.WARN
        and "requests_per_day 3 of 3" in out.pressure.detail,
        f"{out.pressure.status} {out.pressure.message} {out.pressure.detail}",
    )


async def _broken_timeout(
    request_id: int, when: datetime, db: Database
) -> RequestState | None:
    """A request the timeout job cannot settle (its transaction raises)."""
    raise RuntimeError(f"request {request_id} cannot be settled at {when.isoformat()}")


async def _failing_timeouts() -> tuple[TimeoutRun, int]:
    """One timeout run a day ahead in which every pending request fails to
    settle, and how far ``timeout_failures_total`` moved in this process."""
    telemetry_metrics.enable()
    before = TIMEOUT_FAILURES.value()
    db = Database(DB_URL, max_size=2)
    await db.connect()
    try:
        with patch.object(traffic_module, "_fail_one", _broken_timeout):
            run = await fail_timed_out(db=db, at=utc_now() + timedelta(days=1))
    finally:
        await db.disconnect()
    return run, TIMEOUT_FAILURES.value() - before


def timeout_failure_tour(w: World) -> None:
    print("\n── the timeout job's failures are counted ──")
    run, counted = asyncio.run(_failing_timeouts())
    check(
        "every request the timeout job could not settle stays pending and is "
        "counted timeout_failures_total, once each",
        len(run.unsettled) > 0 and counted == len(run.unsettled) and run.failed == (),
        f"unsettled {run.unsettled} counted {counted} failed {run.failed}",
    )


async def _long_term(w: World) -> tuple[list[date], Decimal, date]:
    """Umbrella reserves one seat for 40 days, in process, once the tour's
    24-hour reservations are cancelled (a term starts on the database's
    clock, which no wall-clock shift moves, so their seats are freed for
    real): the periods its lines are posted in, the customer's receivable,
    and the period it was bought in."""
    db = Database(DB_URL, max_size=2)
    await db.connect()
    try:
        for held in (
            await Reservation.objects.using(db)
            .filter(offer_id=w.reserved_offer, ended_at__isnull=True)
            .all()
        ):
            await cancel_reservation(
                held.uid, org_id=held.org_id, by=None, reason="tour over", db=db
            )
        bought = period_of(utc_now())
        view = await reserve(
            ReservationOrder(MISTRAL, "standard", w.reserved_offer, 1, LONG_TERM_HOURS),
            org_id=w.umbrella,
            user_id=None,
            db=db,
        )
        periods = sorted({e.period_start for e in view.lines})
        receivable = sum(
            (
                e.amount
                for e in view.lines
                if e.account is LedgerAccount.CUSTOMER_RECEIVABLE
            ),
            Decimal(0),
        )
        return periods, receivable, bought
    finally:
        await db.disconnect()


LONG_TERM_HOURS = 40 * 24
"""A term that runs past the end of any month it starts in."""


def long_term_tour(w: World) -> None:
    print("\n── a reservation whose term crosses periods ──")
    periods, receivable, bought = asyncio.run(_long_term(w))
    check(
        "a 40-day reservation is prepaid: every seat-hour of its term billed "
        "once, at purchase, in the period it was bought in (1 seat × 960 h × "
        "0.50 = 480.00), none left to later periods",
        periods == [bought] and receivable == Decimal("480.00"),
        f"periods {periods} receivable {receivable} bought {bought}",
    )


def race_tour(base: str, w: World) -> None:
    print("\n── two accepts for the last place ──")
    pool = asyncio.run(_realtime_pool(DB_URL))
    body = {"model": MISTRAL, "mode": "realtime", "tier": "standard", "tokens_in": 10}
    call = ("/api/v1/requests", base, body, w.key_a)
    answers, overlapped = asyncio.run(
        _held(COUNT_NAMESPACE, (w.initech, pool), call, call)
    )
    statuses = sorted(a.status for a in answers)
    refused = next((a for a in answers if a.status == 429), None)
    check(
        "both accepts wait on the pool's counting lock at once, then exactly "
        "one takes key A's one place (201) and the other is 429 "
        "key.realtime.max_in_flight",
        overlapped
        and statuses == [201, 429]
        and refused is not None
        and _quota_errors(refused) == ["key.realtime.max_in_flight"],
        f"overlapped={overlapped} {[(a.status, a.body[:160]) for a in answers]}",
    )


# ── Reserved concurrency ─────────────────────────────────────────────────────


def _reserve(
    base: str, key: MintedKey, offer_id: int, seats: int
) -> tuple[str, str, dict[str, JSONValue], MintedKey]:
    return (
        "/api/v1/reservations",
        base,
        {"model": MISTRAL, "offer_id": offer_id, "seats": seats, "hours": 24},
        key,
    )


def reservation_tour(base: str, w: World) -> None:
    print("\n── reserved concurrency: a deployment's seats as inventory ──")
    path = f"/api/provider/deployments/{w.deployment}/capacity"
    inventory = w.gil.get(path).expect(200)
    check(
        "globex's mistral deployment declares 4 seats, none reserved",
        field(inventory, "seats", int) == SEATS
        and field(inventory, "reserved", int) == 0,
        excerpt_of(inventory),
    )
    r = w.gil.post(path, {"seats": 2})
    check(
        "capacity only grows: declaring 2 of a 4-seat deployment is 400",
        is_unified(r, 400),
        r.body[:200],
    )
    r = w.cara.post(path, {"seats": 8})
    check("a customer cannot declare capacity (403)", is_unified(r, 403), r.body[:200])
    r = _accept(base, w.key_b, mode="reserved")
    check(
        "a reserved-mode request with no reservation is 403",
        is_unified(r, 403),
        f"{r.status} {r.body[:300]}",
    )
    answers, overlapped = asyncio.run(
        _held(
            CAPACITY_LOCK,
            (w.deployment,),
            _reserve(base, w.key_b, w.reserved_offer, 3),
            _reserve(base, w.key_u, w.reserved_offer, 2),
        )
    )
    statuses = sorted(a.status for a in answers)
    check(
        "initech (3 seats) and umbrella (2) race for the 4-seat deployment, both "
        "waiting on its lock: one reservation is taken (201), the other 409 — "
        "reservations never oversubscribe it",
        overlapped and statuses == [201, 409],
        f"overlapped={overlapped} {[(a.status, a.body[:200]) for a in answers]}",
    )
    initech_won = answers[0].status == 201
    if initech_won:
        r = Session(base).post(
            "/api/v1/reservations",
            {"model": MISTRAL, "offer_id": w.reserved_offer, "seats": 1, "hours": 24},
            headers=_headers(w.key_u),
        )
        check("umbrella then takes the one seat left (201)", r.status == 201)
    else:
        # Umbrella won 2 of the 4: re-run the race's winner-side facts below
        # with initech on the 2 seats left, then the bill is for 2 seats.
        r = Session(base).post(
            "/api/v1/reservations",
            {"model": MISTRAL, "offer_id": w.reserved_offer, "seats": 2, "hours": 24},
            headers=_headers(w.key_b),
        )
        check("initech then takes the 2 seats left (201)", r.status == 201)
    inventory = w.gil.get(path).expect(200)
    check(
        "the deployment reads 4 of 4 seats reserved, none free",
        field(inventory, "reserved", int) == SEATS
        and field(inventory, "free", int) == 0,
        excerpt_of(inventory),
    )
    r = Session(base).post(
        "/api/v1/reservations",
        {"model": MISTRAL, "offer_id": w.reserved_offer, "seats": 1, "hours": 1},
        headers=_headers(w.key_u),
    )
    check(
        "with every seat held, another reservation on the offer is refused 409",
        is_unified(r, 409),
        r.body[:200],
    )
    mine = (
        Session(base).get("/api/v1/reservations", headers=_headers(w.key_b)).expect(200)
    )
    held = obj(mine, "reservations.0")
    seats = field(held, "seats", int)
    lines = objs(held, "lines")
    bill = Decimal(field(held, "billed", str))
    per_seat = Decimal(12)  # 24 h × 0.50 per seat-hour
    check(
        "initech's reservation is billed at purchase on the card's seat-hour "
        f"line: {seats} seats × 24 h × 0.50 = {seats * SEAT_DAY}",
        seats in (2, 3)
        and bill == seats * SEAT_DAY
        and [field(line, "metric_code", str) for line in lines] == ["seat_hours"]
        and Decimal(field(lines[0], "quantity", str)) == seats * 24,
        excerpt_of(mine),
    )
    split = asyncio.run(_split(field(held, "id", str)))
    take = bill * LISTING_TAKE
    check(
        f"and split three ways by globex's 550 bps listing take: {bill} = "
        f"{bill - take} provider + {take} platform (3 seats: 34.02 + 1.98)",
        split.get("customer_receivable") == bill
        and split.get("platform_revenue") == take
        and split.get("provider_payable") == bill - take,
        str(split),
    )
    _reserved_traffic(base, w, seats)


async def _split(uid: str) -> dict[str, Decimal]:
    """A reservation's lines, net per account on its normal side."""
    db = Database(DB_URL, max_size=1)
    await db.connect()
    try:
        reservation = await Reservation.objects.using(db).filter(uid=uid).first()
        if reservation is None:
            return {}
        lines = (
            await ReservationEntry.objects.using(db)
            .filter(reservation_id=reservation.id)
            .all()
        )
    finally:
        await db.disconnect()
    net: dict[str, Decimal] = {}
    for line in lines:
        net[line.account.value] = net.get(line.account.value, Decimal(0)) + line.amount
    return net


def _reserved_traffic(base: str, w: World, seats: int) -> None:
    """Initech's reservation is its in-flight limit on the offer."""
    taken = [_accept(base, w.key_b, mode="reserved") for _ in range(seats)]
    check(
        f"initech sends {seats} reserved-mode requests, one per seat (201 each)",
        all(r.status == 201 for r in taken),
        str([(r.status, r.body[:120]) for r in taken]),
    )
    r = _accept(base, w.key_b, mode="reserved")
    check(
        "one more is 429 reservation.reserved.max_in_flight — the seats are the limit",
        is_unified(r, 429)
        and _quota_errors(r) == ["reservation.reserved.max_in_flight"],
        f"{r.status} {r.body[:300]}",
    )


@dataclass(frozen=True, slots=True)
class _DbRefusals:
    held_twice: str
    no_such_seat: str
    lines: list[ReservationEntry]


async def _database_refuses(w: World) -> _DbRefusals:
    """Write around the verb: a second reservation interval on a seat already
    held, and one on a seat that does not exist — the database refuses both."""
    db = Database(DB_URL, max_size=1)
    await db.connect()
    try:
        held = await ReservedSeat.objects.using(db).order_by("id").first()
        other = (
            await Reservation.objects.using(db)
            .filter(offer_id=w.reserved_offer)
            .order_by("-id")
            .first()
        )
        top = await CapacitySeat.objects.using(db).order_by("-id").first()
        insert = (
            "INSERT INTO mkt_reserved_seats (created_at, updated_at, valid_from, "
            "valid_until, reason, seat_id, deployment_id, reservation_id) "
            "VALUES (now(), now(), $1, $2, '', $3, $4, $5)"
        )

        async def attempt(seat_id: int) -> str:
            try:
                async with db.transaction():
                    await db.execute(
                        insert,
                        held.valid_from,
                        held.valid_until,
                        seat_id,
                        held.deployment_id,
                        other.id,
                    )
            except IntegrityError as exc:
                if is_row_constraint_violation(exc):
                    return "exclusion"
                return "foreign key" if "foreign key" in str(exc) else str(exc)[:160]
            return "written"

        twice = await attempt(held.seat_id)
        missing = await attempt(top.id + 1_000)
        lines = (
            await ReservationEntry.objects.using(db)
            .filter(reservation_id=other.id)
            .order_by("id")
            .all()
        )
    finally:
        await db.disconnect()
    return _DbRefusals(twice, missing, lines)


def inventory_tour(w: World) -> None:
    print("\n── the database holds the inventory ──")
    out = asyncio.run(_database_refuses(w))
    check(
        "a second reservation on a seat already held at those instants is "
        "refused by the database (the seat's exclusion constraint)",
        out.held_twice == "exclusion",
        out.held_twice,
    )
    check(
        "a reservation on a seat the deployment never declared is refused by "
        "the database (no such seat)",
        out.no_such_seat == "foreign key",
        out.no_such_seat,
    )
    debit = sum((e.amount for e in out.lines if e.side.value == "debit"), Decimal(0))
    credit = sum((e.amount for e in out.lines if e.side.value == "credit"), Decimal(0))
    check(
        "the last reservation's lines balance: debits equal credits",
        bool(out.lines) and debit == credit,
        f"{debit} vs {credit}",
    )
    ctx = DoctorContext(database_url=DB_URL)
    inventory = _one(capacity_inventory(ctx))
    check(
        "the doctor's capacity_inventory passes: no seat held twice, every "
        "reservation holds exactly the seats it bought",
        inventory.status is CheckStatus.PASS,
        f"{inventory.status} {inventory.message} {inventory.detail}",
    )
    pressure = _one(quota_pressure(ctx))
    check(
        "the doctor's quota_pressure names the grants at their limit (initech's "
        "sub-key at 1 of 1 in flight)",
        pressure.status is CheckStatus.WARN
        and "max_in_flight 1 of 1" in pressure.detail,
        f"{pressure.status} {pressure.message} {pressure.detail}",
    )
    balance = _one(ledger_balance(ctx))
    check(
        "the doctor's ledger_balance passes over requests and reservations",
        balance.status is CheckStatus.PASS,
        f"{balance.status} {balance.message}",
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
    r = Session(base).get("/metrics")
    check(
        "/metrics is the operator's read: an anonymous scrape is the 404",
        is_unified(r, 404),
        f"{r.status} {r.body[:120]}",
    )
    r = sign_in(base, "cara").get("/metrics")
    check(
        "and a customer's member reads no business counters (the 404)",
        is_unified(r, 404),
        f"{r.status} {r.body[:120]}",
    )
    scraper = sign_in(base, "admin", ADMIN_PASSWORD)
    wanted = (
        (
            "hyperdjango_marketplace_quota_refusals_total",
            {"scope": "key", "limit": "max_in_flight"},
        ),
        (
            "hyperdjango_marketplace_quota_refusals_total",
            {"scope": "org", "limit": "requests_per_minute"},
        ),
        (
            "hyperdjango_marketplace_quota_refusals_total",
            {"scope": "org", "limit": "tokens_per_minute"},
        ),
        (
            "hyperdjango_marketplace_quota_refusals_total",
            {"scope": "key", "limit": "requests_per_day"},
        ),
        (
            "hyperdjango_marketplace_quota_refusals_total",
            {"scope": "reservation", "limit": "max_in_flight"},
        ),
        ("hyperdjango_marketplace_reservations_total", {"result": "reserved"}),
        (
            "hyperdjango_marketplace_reservations_total",
            {"result": "capacity_exhausted"},
        ),
        ("hyperdjango_marketplace_accepts_total", {"result": "not_reserved"}),
    )
    deadline = time_mod.monotonic() + METRICS_WAIT_SECONDS
    text = scraper.get("/metrics").body
    while (
        any(_series(text, n, labels) is None for n, labels in wanted)
        and time_mod.monotonic() < deadline
    ):
        time_mod.sleep(0.05)
        text = scraper.get("/metrics").body
    for name, labels in wanted:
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
    print("marketplace — quota plans, scoped grants, reserved concurrency")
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
        # A token configured, so the run judges the route as production does
        # (with none, DEBUG would serve every scrape).
        "HYPER_TELEMETRY_SCRAPE_TOKEN": "marketplace-quotas-scrape-token-0123",
    }
    with AppRunner(APP, port=PORT, readiness_path="/health", env=server_env) as runner:
        base = runner.url()
        w = world(base)
        uncovered_tour(base, w)
        plans_tour(w)
        fixture_7(base, w)
        scopes_tour(base, w)
        minute_window(w)
        timeout_tour(base, w)
        race_tour(base, w)
        timeout_failure_tour(w)
        reservation_tour(base, w)
        inventory_tour(w)
        metrics_tour(base)
        # Last: its sales are a day ahead of the server's clock.
        day_window_tour(w)
        long_term_tour(w)
    requests, reservations = asyncio.run(_journals_balanced())
    check(
        "every request's and every reservation's lines balance at the end",
        requests == [] and reservations == [],
        f"{requests} {reservations}",
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
