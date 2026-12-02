#!/usr/bin/env python3
# hyper-test: e2e
"""The Marketplace's batch jobs end to end (step 6): a second offer, a window, a pool.

One fresh database (``hyper setup --drop --seed``), one native server
(``AppRunner``), and the claims of step 6:

  - a batch is sold on a SECOND offer of a listing — globex's mistral listing
    in the ``batch`` mode, its own card at half the realtime prices — and no
    boolean discount anywhere: the index lists both offers, and a quote in
    each mode prices its own card (1M/1M tokens: 9.00 batch, 18.00 realtime);
  - a customer's key submits a batch (201): every item is a request frozen at
    submission on the one batch offer, with the window of the mode's
    ``default_sla`` and each item's input quoted on the batch card; a mode
    that is not a batch mode, a duplicate ``custom_id`` and a model not in
    the catalog are refused by name;
  - an item completes through the router's trailer like any request and is
    rated at the BATCH card exactly (1,000 in / 200 out = 0.003; realtime
    would be 0.006), and splits under globex's 550 bps listing take into
    provider payable 0.002835 + platform revenue 0.000165;
  - disclosure: another customer and the provider the job was sold on read
    the job as one that does not exist (404) and never list it;
  - fixture 4 (batch item expired — zero bill, job completed partial), in
    process with the jobs' window ends passed explicitly and the wall clock
    moved, never slept on: the expiry job expires nothing a microsecond
    before the windows end and exactly the pending items at the end — no
    usage record, rating or ledger line for them, an estimate's hold
    released — so a job with one item completed and one expired reads
    ``completed_partial`` and bills only the completed one; a job whose every
    item expired is ``failed``, one whose every item completed
    ``completed``; a second run expires nothing; the router's usage for an
    item past its window is refused 409 (before the job ran, in process, and
    after it, over HTTP) and a provider's report of an expired item opens an
    issue instead of billing;
  - quota pools: the operator grants umbrella two batch items and — through
    the priority mode, which draws from realtime — one realtime request in
    flight; a batch of three is refused 429 naming ``org.batch.max_in_flight``
    while a batch of two is taken, a realtime request still is (a batch never
    spends the realtime pool), a second realtime request is 429
    ``org.realtime.max_in_flight``, and once a batch item completes the batch
    pool takes one more; a customer cannot grant;
  - the usage page follows an accepted issue: a provider's report before
    the deadline meters a batch item at 1,000 / 200; its lower report after
    is late and opens an issue; the operator's acceptance corrects the final
    meter event by −80 output tokens in the same transaction (a signed
    correction, recorded once — a second acceptance is refused), so
    ``/api/usage`` drops by 80 on the organization's rollup and on the
    member's own line, and the rater bills 0.0024;
  - the doctor's ``stuck_batches`` WARNs once an item has sat past its window
    beyond the grace and passes after the expiry job ran;
  - the race of step 6: an item's completion (the router's trailer) and its
    expiry at the deadline, both transactions in flight at once (a third
    connection holds the request's lock until each racer has reported its
    locking statement sent and the lock manager shows it behind the holder),
    several rounds, each ending with exactly one of them —
    completed and rated at the batch card, never expired; or expired, the
    trailer refused, no usage and no line;
  - the server's counters for submissions, quota refusals and completions,
    and every request's ledger balanced at the end;
  - a batch is routed under the customer's routing policy as an accept is:
    the organization's ``only: [acme]`` excludes globex's batch offer (409
    ``no_offer_matches_policy`` naming ``only``), the batch's own
    ``provider`` object's per-request cap refuses every item's price (409
    naming ``max_price``), and a ``provider`` object that would widen the
    organization's ``data_collection: deny`` is 403 ``policy_widens``; a
    batch whose own ``only: [globex]`` still admits the batch offer is taken,
    and its item's snapshot freezes that policy and its parameters (no
    fallback candidates: a batch item never falls back);
  - every batch item leaves one route decision, as an accept does: a routed
    job's items ``routed`` on the job's offer under their request uids (sort
    ``batch``, read back by explain); a job refused because its large item
    is over the per-request cap records that item ``refused_price`` (with
    its unfilled demand) and the small one ``batch_refused``;
    ``route_decisions_total`` counts them, and after the rollup the demand
    grain's decisions, routed and refused-on-price for the model equal every
    decision the database holds for it.

Peak RSS from the run JSON: about 400 MB (this process, the setup subprocess
and the native server; every body is a few hundred bytes).

Usage:
    uv run hyper-test e2e_marketplace_batch
"""

import asyncio
import os
import sys
import time as time_mod
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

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
from _marketplace_race import Overlap, Writer, start_behind  # noqa: E402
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
from hyperdjango.doctor import CheckResult, CheckStatus, DoctorContext  # noqa: E402
from hyperdjango.jobs.queue import JobQueue  # noqa: E402
from hyperdjango.journal import unbalanced_groups  # noqa: E402
from hyperdjango.metering import MeterCorrection, MeterEngine  # noqa: E402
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
    arr,
    excerpt_of,
    field,
    nullable,
    obj,
    objs,
    strs,
)
from hyperdjango.types import JSONValue  # noqa: E402
from hyperdjango.webhooks import WebhookDelivery, install_webhooks  # noqa: E402
from services.marketplace import batch as batch_module  # noqa: E402
from services.marketplace.batch import (  # noqa: E402
    BATCH_SORT,
    ExpiryRun,
    ItemState,
    JobState,
    expire_due_items,
    job_state,
)
from services.marketplace.checks import FINALIZE_GRACE, stuck_batches  # noqa: E402
from services.marketplace.models import (  # noqa: E402
    PENDING_STATES,
    BatchJob,
    BatchJobItem,
    InferenceRequest,
    IssueKind,
    LedgerAccount,
    LedgerEntry,
    MeteredUsage,
    Provider,
    Rating,
    RequestSnapshot,
    RequestState,
    RouteDecision,
    RouteOutcome,
    UsageHold,
    UsageIssue,
    UsageRecord,
    UsageSource,
)
from services.marketplace.notifications import settled_event_id  # noqa: E402
from services.marketplace.observability import (  # noqa: E402
    BATCH_ITEMS,
    BatchItemOutcome,
)
from services.marketplace.rating import account_net, balance, rate_request  # noqa: E402
from services.marketplace.reports import (  # noqa: E402
    IssueClosed,
    ProviderReport,
    ReportOutcome,
    accept_issue,
    ingest_provider_report,
)
from services.marketplace.rollups import run_rollup  # noqa: E402
from services.marketplace.traffic import (  # noqa: E402
    BatchItemExpired,
    Ingested,
    UsageReport,
    ingest_usage,
)

PORT = TEST_PORTS["marketplace_batch"]
HOOK_PORT = TEST_PORTS["marketplace_batch_hook"]
APP = service_app("marketplace")
SEED = service_seed("marketplace")

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

# The settlement verbs this file runs in process (the expiry job, the race
# racers) announce a settled job through the webhook outbox, in their own
# transaction; its delivery jobs go on a queue of this file's that is never
# started (initech registers one loopback endpoint before the race; the race
# reads its outbox rows, nothing listens).
install_webhooks(JobQueue(Database(DB_URL), name="marketplace.webhooks.batch_e2e"))

MISTRAL = "mistralai/mistral-large"

BATCH_WINDOW = timedelta(hours=24)
"""The seeded batch mode's ``default_sla``: every item's window."""

ONE_MICROSECOND = timedelta(microseconds=1)

# What one item of 1,000 tokens in / 200 out costs on the batch card, and how
# globex's 550 bps listing take splits it (per dimension: 0.0015 → take
# 0.0000825, provider 0.0014175).
ITEM_BILL = Decimal("0.003")
ITEM_PAYABLE = Decimal("0.002835")
ITEM_REVENUE = Decimal("0.000165")

# timing-window: the longest the durable rating queue may take to pick up a
# task and write its rating; the wait ends as soon as the row is there.
RATING_WAIT_SECONDS = 30.0

# timing-window: the longest the telemetry drain thread may take to publish a
# counter the server bumped to /metrics; the wait ends at the first tick that
# shows it.
METRICS_WAIT_SECONDS = 10.0

# timing-window: the longest a racing writer may take to report its locking
# statement sent and show behind the lock the third connection holds; the
# wait ends as soon as both have (a few milliseconds), and the bound exists
# only so a harness defect fails with each racer's trail instead of hanging.
LOCK_WAIT_SECONDS = 10.0

RACE_ROUNDS = 4

# timing-window: the longest the route decision writer (a background flush
# every 0.25 s) may take to write a batch's item decisions; the wait ends as
# soon as they are there.
DECISION_WAIT_SECONDS = 15.0

# The decision tour's mixed batch: a per-request cap over one item under it
# and one over it — the small item's own routing leaves the batch offer
# (100 in / 10 out = 0.000225), the large one's none (1,000 / 200 = 0.003).
MIXED_CAP: dict[str, JSONValue] = {"max_price": {"request": "0.001"}}


# ── Helpers ──────────────────────────────────────────────────────────────────


def _headers(key: str) -> dict[str, str]:
    return bearer(key)


def _items(prefix: str, count: int) -> list[JSONValue]:
    return [
        {"custom_id": f"{prefix}-{i}", "tokens_in": 1_000, "max_tokens_out": 200}
        for i in range(count)
    ]


def _submit(base: str, key: str, items: list[JSONValue], **extra: str) -> E2EResponse:
    body: dict[str, JSONValue] = {"model": MISTRAL, "items": items, **extra}
    return Session(base).post("/api/v1/batches", body, headers=_headers(key))


def _submitted(r: E2EResponse, what: str) -> JSONObject:
    check(f"{what} is submitted (201)", r.status == 201, f"{r.status} {r.body[:400]}")
    return r.expect(201)


def _job(base: str, key: str, uid: str) -> JSONObject:
    return (
        Session(base).get(f"/api/v1/batches/{uid}", headers=_headers(key)).expect(200)
    )


def _item(job: JSONObject, index: int) -> JSONObject:
    return obj(job, f"items.{index}")


def _trailer(router: Session, uid: str) -> E2EResponse:
    return router.post(
        f"/api/v1/requests/{uid}/usage",
        {
            "source": "stream_trailer",
            "metrics": {"tokens_in": 1_000, "tokens_out": 200},
            "facts": {"finish_reason": "stop"},
        },
    )


def _complete(
    base: str, router: Session, key: str, job: JSONObject, index: int
) -> JSONObject:
    """Complete item ``index`` with the router's trailer and wait for the
    durable rater to bill it; the job as it then reads."""
    item = _item(job, index)
    r = _trailer(router, field(item, "request_id", str))
    check(
        f"the router's trailer completes item {field(item, 'custom_id', str)} (201)",
        r.status == 201,
        f"{r.status} {r.body[:300]}",
    )
    job_id = field(job, "id", str)
    deadline = time_mod.monotonic() + RATING_WAIT_SECONDS
    view = _job(base, key, job_id)
    while (
        Decimal(field(view, f"items.{index}.billed", str)) == 0
        and time_mod.monotonic() < deadline
    ):
        time_mod.sleep(0.1)
        view = _job(base, key, job_id)
    return view


def _request_view(base: str, key: str, uid: str) -> JSONObject:
    return (
        Session(base).get(f"/api/v1/requests/{uid}", headers=_headers(key)).expect(200)
    )


def _instant(raw: str) -> datetime:
    return datetime.fromisoformat(raw)


async def _no_enqueue(_request_id: int) -> None:
    """Usage settled in process is rated in process, after the writers."""
    return None


@dataclass(frozen=True, slots=True)
class _Rows:
    """One request as the database holds it."""

    request: InferenceRequest
    records: list[UsageRecord]
    ratings: list[Rating]
    entries: list[LedgerEntry]
    holds: list[UsageHold]

    @property
    def receivable(self) -> Decimal:
        return account_net(self.entries, LedgerAccount.CUSTOMER_RECEIVABLE)


async def _rows(db: Database, uid: str) -> _Rows:
    request = await InferenceRequest.objects.using(db).filter(uid=uid).first()
    return _Rows(
        request,
        await UsageRecord.objects.using(db).filter(request_id=request.id).all(),
        await Rating.objects.using(db).filter(request_id=request.id).all(),
        await LedgerEntry.objects.using(db).filter(request_id=request.id).all(),
        await UsageHold.objects.using(db).filter(request_id=request.id).all(),
    )


def _one(results: list[CheckResult]) -> CheckResult:
    return (
        results[0] if len(results) == 1 else CheckResult("", "", CheckStatus.SKIP, "")
    )


# ── The second offer ─────────────────────────────────────────────────────────


def batch_offer_tour(base: str) -> None:
    """Batch is a second offer of the listing, with its own card."""
    print("\n── the batch offer: a second offer, its own card ──")
    cara = sign_in(base, "cara")
    batch = objs(
        cara.get(f"/api/offers?model={MISTRAL}&mode=batch&tier=standard").expect(200),
        "offers",
    )
    realtime = objs(
        cara.get(f"/api/offers?model={MISTRAL}&mode=realtime&tier=standard").expect(
            200
        ),
        "offers",
    )
    check(
        "the index lists globex's mistral listing twice — a realtime offer and a "
        "separate batch offer of the same listing",
        len(batch) == 1
        and len(realtime) == 1
        and field(batch[0], "listing_id", int) == field(realtime[0], "listing_id", int)
        and field(batch[0], "id", int) != field(realtime[0], "id", int)
        and field(batch[0], "mode_id", int) != field(realtime[0], "mode_id", int),
        f"batch {batch} realtime {realtime}",
    )
    prices = {
        (field(p, "party", str), field(p, "dimension", str)): Decimal(
            field(p, "amount", str)
        )
        for p in (objs(batch[0], "cards.0.prices") if batch else [])
    }
    check(
        "the batch card is its own rows: 1.50 / 7.50 per million for the "
        "customer, 1.35 / 6.75 the provider's list",
        prices
        == {
            ("customer", "tokens_in"): Decimal("1.50"),
            ("customer", "tokens_out"): Decimal("7.50"),
            ("provider", "tokens_in"): Decimal("1.35"),
            ("provider", "tokens_out"): Decimal("6.75"),
        },
        str(prices),
    )
    costs: dict[str, Decimal] = {}
    for mode in ("batch", "realtime"):
        r = cara.post(
            "/api/quote",
            {
                "model": MISTRAL,
                "mode": mode,
                "tier": "standard",
                "tokens_in": 1_000_000,
                "tokens_out": 1_000_000,
            },
        )
        lines = objs(r.expect(200), "lines")
        costs[mode] = (
            Decimal(field(lines[0], "cost.amount", str)) if lines else Decimal(-1)
        )
    check(
        "a quote prices each mode by its own offer's card: 1M/1M tokens 9.00 in "
        "batch, 18.00 in realtime — two cards, no discount flag",
        costs == {"batch": Decimal("9.00"), "realtime": Decimal("18.00")},
        str(costs),
    )


# ── Submission, completion, disclosure ───────────────────────────────────────


@dataclass(slots=True)
class Keys:
    """The customer keys the tours submit with."""

    cara: str = ""
    uma: str = ""


def submit_tour(base: str, keys: Keys) -> JSONObject:
    """Submit a batch, refuse malformed ones, complete an item over HTTP; the
    job is its owner's alone. The job as it stands after (one item
    completed, two pending)."""
    print("\n── submitting a batch ──")
    cara = sign_in(base, "cara")
    keys.cara = mint_key(cara, "initech", "batch")
    job = _submitted(_submit(base, keys.cara, _items("tour", 3)), "a batch of three")
    job_id = field(job, "id", str)
    items = objs(job, "items")
    submitted = field(job, "submitted_at", str)
    due = field(job, "due_by", str)
    check(
        "the job is in progress with three pending items, sold on globex's batch "
        "offer, due one window (24 h) after submission",
        field(job, "state", str) == JobState.IN_PROGRESS.value
        and field(job, "provider", str) == "globex"
        and field(job, "item_count", int) == 3
        and [field(i, "state", str) for i in items] == [ItemState.PENDING.value] * 3
        and obj(job, "counts") == {"pending": 3, "completed": 0, "expired": 0}
        and bool(submitted)
        and bool(due)
        and _instant(due) - _instant(submitted) == BATCH_WINDOW,
        str(job)[:600],
    )
    check(
        "each item's input is quoted on the batch card: 1,000 tokens at 1.50 per "
        "million = 0.0015",
        len(items) == 3
        and all(
            Decimal(field(i, "quoted.total", str)) == Decimal("0.0015") for i in items
        ),
        excerpt_of(job),
    )
    refusals = (
        ("a realtime-mode batch", {"mode": "realtime"}, 400, "not a batch mode"),
        ("a model not in the catalog", {"model": "nobody/none"}, 404, "catalog"),
    )
    for what, extra, status, phrase in refusals:
        r = _submit(base, keys.cara, _items("bad", 1), **extra)
        check(
            f"{what} is refused {status}, by name",
            is_unified(r, status) and phrase in detail(r),
            f"{r.status} {r.body[:300]}",
        )
    twice = [
        {"custom_id": "same", "tokens_in": 10},
        {"custom_id": "same", "tokens_in": 20},
    ]
    r = _submit(base, keys.cara, twice)
    check(
        "two items under one custom_id are refused 400, naming it",
        is_unified(r, 400) and "same" in detail(r),
        f"{r.status} {r.body[:300]}",
    )

    router = sign_in(base, "rudy")
    rated = _complete(base, router, keys.cara, job, 0)
    first = _item(rated, 0)
    check(
        "the completed item is billed at the BATCH card exactly — 1,000 in / 200 "
        "out = 0.0015 + 0.0015 = 0.003 (realtime would be 0.006) — and the job "
        "is still in progress with two items pending",
        Decimal(field(first, "billed", str)) == ITEM_BILL
        and field(first, "state", str) == ItemState.COMPLETED.value
        and field(rated, "state", str) == JobState.IN_PROGRESS.value
        and Decimal(field(rated, "billed", str)) == ITEM_BILL,
        excerpt_of(rated),
    )
    view = _request_view(base, keys.cara, field(first, "request_id", str))
    check(
        "the item is a request like any other: succeeded, its window on it, its "
        "receivable lines priced by the batch card",
        field(view, "state", str) == RequestState.SUCCEEDED.value
        and nullable(view, "due_by", str) == due
        and Decimal(field(view, "net", str)) == ITEM_BILL,
        excerpt_of(view),
    )

    print("\n── disclosure ──")
    uma = sign_in(base, "uma")
    keys.uma = mint_key(uma, "umbrella", "batch")
    gil = sign_in(base, "gil")
    for who, session in (
        ("another customer", uma),
        ("the provider it was sold on", gil),
    ):
        r = session.get(f"/api/v1/batches/{job_id}")
        listed = _batch_ids(session)
        check(
            f"{who} reads the job as one that does not exist (404) and never lists it",
            is_unified(r, 404) and job_id not in listed,
            f"{r.status} {r.body[:200]} listed {listed}",
        )
    mine = _batch_ids(cara)
    check("its owner lists the job", job_id in mine, str(mine))
    return rated


def _policy_named(r: E2EResponse) -> list[str]:
    """The policy fields a 409 ``no_offer_matches_policy`` names."""
    return strs(obj(r.object(), "errors"), "no_offer_matches_policy")


def policy_tour(base: str, keys: Keys) -> None:
    """A batch is routed under the customer's routing policy exactly as an
    accept is: the organization's stored policy and the batch's own
    ``provider`` object, refused by name. Nothing is submitted here."""
    print("\n── a batch under the routing policy ──")
    cara = sign_in(base, "cara")
    r = cara.put("/api/v1/routing-policy", {"policy": {"only": ["acme"]}})
    check("initech's policy routes to acme only (201)", r.status == 201, r.body[:300])
    r = _submit(base, keys.cara, _items("policy", 2))
    check(
        "the organization's policy applies to a batch: globex's batch offer is "
        "excluded, 409 no_offer_matches_policy naming only",
        is_unified(r, 409) and _policy_named(r) == ["only"],
        f"{r.status} {r.body[:400]}",
    )
    r = cara.delete("/api/v1/routing-policy")
    check("the organization's policy is cleared", r.status == 200, r.body[:200])
    body: dict[str, JSONValue] = {
        "model": MISTRAL,
        "items": _items("capped", 2),
        "provider": {"max_price": {"request": "0.000001"}},
    }
    r = Session(base).post("/api/v1/batches", body, headers=_headers(keys.cara))
    check(
        "the batch's own provider object applies to every item's price: a "
        "per-request cap under every offer is 409 naming max_price",
        is_unified(r, 409) and _policy_named(r) == ["max_price"],
        f"{r.status} {r.body[:400]}",
    )
    body["provider"] = {"data_collection": "allow"}
    cara.put("/api/v1/routing-policy", {"policy": {"data_collection": "deny"}})
    r = Session(base).post("/api/v1/batches", body, headers=_headers(keys.cara))
    check(
        "a batch's provider object may narrow, never widen: 403 policy_widens",
        is_unified(r, 403)
        and obj(r.object(), "errors") == {"policy_widens": ["data_collection"]},
        f"{r.status} {r.body[:400]}",
    )
    cara.delete("/api/v1/routing-policy")
    body = {
        "model": MISTRAL,
        "items": _items("narrowed", 1),
        "provider": {"only": ["globex"]},
        "used_parameters": ["tools"],
    }
    r = Session(base).post("/api/v1/batches", body, headers=_headers(keys.cara))
    job = _submitted(r, "a batch whose own provider object still admits globex")
    frozen = asyncio.run(_frozen_route(field(job, "items.0.request_id", str)))
    check(
        "its item's snapshot freezes the policy the job was routed under, and "
        "no fallback candidates (a batch item never falls back)",
        frozen == ({"only": ["globex"]}, ["tools"], []),
        str(frozen),
    )


async def _frozen_route(
    uid: str,
) -> tuple[dict[str, JSONValue], list[str], list[int]]:
    """A request's frozen route: its own policy, its parameters, its
    fallback candidates."""
    db = Database(DB_URL, max_size=2)
    await db.connect()
    try:
        request = await InferenceRequest.objects.using(db).filter(uid=uid).first()
        snapshot = (
            await RequestSnapshot.objects.using(db)
            .filter(request_id=request.id)
            .first()
        )
        return (
            dict(snapshot.request_policy),
            list(snapshot.used_parameters),
            list(snapshot.route_candidates),
        )
    finally:
        await db.disconnect()


def _batch_ids(session: Session) -> list[str]:
    """The ids of the jobs ``session``'s organization lists."""
    return [
        field(b, "id", str)
        for b in objs(session.get("/api/v1/batches").expect(200), "batches")
    ]


async def _split_checks(uid: str) -> None:
    """The completed item's three parties, from the ledger."""
    db = Database(DB_URL, max_size=1)
    await db.connect()
    try:
        rows = await _rows(db, uid)
        check(
            "the batch item splits like any sale under globex's 550 bps listing "
            "take: receivable 0.003 = provider payable 0.002835 + platform "
            "revenue 0.000165, balanced",
            balance(rows.entries).balanced
            and rows.receivable == ITEM_BILL
            and account_net(rows.entries, LedgerAccount.PROVIDER_PAYABLE)
            == ITEM_PAYABLE
            and account_net(rows.entries, LedgerAccount.PLATFORM_REVENUE)
            == ITEM_REVENUE,
            str([(e.account.value, e.side.value, e.amount) for e in rows.entries]),
        )
    finally:
        await db.disconnect()


# ── Fixture 4: the window's end ──────────────────────────────────────────────


@dataclass(slots=True)
class ExpiryJobs:
    """The jobs the expiry checks settle, as submitted over HTTP."""

    tour: JSONObject
    partial: JSONObject = dataclass_field(default_factory=dict)
    failed: JSONObject = dataclass_field(default_factory=dict)
    complete: JSONObject = dataclass_field(default_factory=dict)


def expiry_jobs(base: str, keys: Keys, tour: JSONObject) -> ExpiryJobs:
    """Fixture 4's job (two items, one completed) and a job each for the
    other endings: every item expired (one holding an estimate), every item
    completed."""
    print("\n── jobs for the window's end ──")
    router = sign_in(base, "rudy")
    jobs = ExpiryJobs(tour)
    jobs.partial = _complete(
        base,
        router,
        keys.cara,
        _submitted(_submit(base, keys.cara, _items("fixture4", 2)), "fixture 4's job"),
        0,
    )
    jobs.failed = _submitted(
        _submit(base, keys.cara, _items("expires", 1)), "a job that will expire"
    )
    held = field(jobs.failed, "items.0.request_id", str)
    r = router.post(
        f"/api/v1/requests/{held}/usage",
        {"source": "router_estimate", "metrics": {"tokens_in": 1_000}},
    )
    check("the router's estimate for an item is taken (201)", r.status == 201, r.body)
    deadline = time_mod.monotonic() + RATING_WAIT_SECONDS
    while (
        not arr(_request_view(base, keys.cara, held), "holds")
        and time_mod.monotonic() < deadline
    ):
        time_mod.sleep(0.1)
    check(
        "the estimate is held (never a line)",
        bool(arr(_request_view(base, keys.cara, held), "holds")),
        "",
    )
    jobs.complete = _complete(
        base,
        router,
        keys.cara,
        _submitted(_submit(base, keys.cara, _items("all", 1)), "a job of one"),
        0,
    )
    return jobs


def _pending_uids(jobs: ExpiryJobs) -> set[str]:
    return {
        field(item, "request_id", str)
        for job in (jobs.tour, jobs.partial, jobs.failed, jobs.complete)
        for item in objs(job, "items")
        if field(item, "state", str) == ItemState.PENDING.value
    }


async def _due_pending(db: Database, at: datetime) -> set[str]:
    rows = (
        await InferenceRequest.objects.using(db)
        .filter(state__in=sorted(PENDING_STATES, key=lambda s: s.value), due_by__lte=at)
        .all()
    )
    return {r.uid for r in rows}


async def _run_expiry(at: datetime) -> tuple[ExpiryRun, set[str]]:
    """One expiry run at ``at``, and the uids of the requests it expired."""
    db = Database(DB_URL, max_size=2)
    await db.connect()
    try:
        run = await expire_due_items(db=db, at=at)
        rows = (
            await InferenceRequest.objects.using(db)
            .filter(id__in=list(run.expired))
            .all()
            if run.expired
            else []
        )
        return run, {r.uid for r in rows}
    finally:
        await db.disconnect()


async def _latest_due(uids: list[str]) -> tuple[datetime, datetime, set[str]]:
    """The earliest and latest window end of the jobs ``uids`` name, and the
    requests pending at the latest (every job's and any other)."""
    db = Database(DB_URL, max_size=1)
    await db.connect()
    try:
        jobs = await BatchJob.objects.using(db).filter(uid__in=uids).all()
        latest = max(j.due_by for j in jobs)
        return min(j.due_by for j in jobs), latest, await _due_pending(db, latest)
    finally:
        await db.disconnect()


async def _usage_past_window(uid: str) -> BaseException | None:
    """The router's trailer for a pending item, sent in process after its
    window's end (the wall clock moved): what ingest raised, if anything."""
    db = Database(DB_URL, max_size=1)
    await db.connect()
    try:
        await ingest_usage(
            uid,
            UsageReport(UsageSource.STREAM_TRAILER, {"tokens_in": 1_000}),
            enqueue_rating=_no_enqueue,
            db=db,
        )
    except BatchItemExpired as exc:
        return exc
    finally:
        await db.disconnect()
    return None


async def _expired_state(uids: set[str]) -> list[str]:
    """What is wrong with the expired requests ``uids``, if anything: each is
    expired, finished, and has no billable usage, no rating, no ledger line
    and no open hold."""
    wrong: list[str] = []
    db = Database(DB_URL, max_size=1)
    await db.connect()
    try:
        for uid in sorted(uids):
            rows = await _rows(db, uid)
            billable = [
                r for r in rows.records if r.source is not UsageSource.ROUTER_ESTIMATE
            ]
            if (
                rows.request.state is not RequestState.EXPIRED
                or rows.request.finished_at is None
                or billable
                or rows.ratings
                or rows.entries
                or any(h.valid_until is None for h in rows.holds)
            ):
                wrong.append(
                    f"{uid}: {rows.request.state.value} usage "
                    f"{[r.source.value for r in rows.records]} ratings "
                    f"{len(rows.ratings)} lines {len(rows.entries)} holds "
                    f"{[(h.valid_until, h.reason) for h in rows.holds]}"
                )
    finally:
        await db.disconnect()
    return wrong


async def _hold_reason(uid: str) -> list[str]:
    db = Database(DB_URL, max_size=1)
    await db.connect()
    try:
        return [h.reason for h in (await _rows(db, uid)).holds]
    finally:
        await db.disconnect()


async def _report_expired(uid: str) -> tuple[str, str, int, RequestState]:
    """Globex's own report of an expired item: its outcome, the issue's kind,
    and the request's ledger lines and state after."""
    db = Database(DB_URL, max_size=2)
    await db.connect()
    try:
        globex = await Provider.objects.using(db).filter(slug="globex").first()
        taken = await ingest_provider_report(
            globex,
            ProviderReport(uid, f"late-{uid}", {"tokens_in": 1_000, "tokens_out": 200}),
            enqueue_rating=_no_enqueue,
            engine=MeterEngine(db),
            db=db,
        )
        issue = (
            await UsageIssue.objects.using(db)
            .filter(usage_record_id=taken.record.id)
            .first()
        )
        rows = await _rows(db, uid)
        return (
            taken.outcome.value,
            "" if issue is None else issue.kind.value,
            len(rows.entries),
            rows.request.state,
        )
    finally:
        await db.disconnect()


def expiry_checks(base: str, keys: Keys, jobs: ExpiryJobs) -> None:
    """Fixture 4 and the other endings, the doctor's view of a stuck batch,
    and usage refused past the window."""
    print("\n── fixture 4: the window's end ──")
    ctx = DoctorContext(database_url=DB_URL)
    uids = [
        field(job, "id", str)
        for job in (jobs.tour, jobs.partial, jobs.failed, jobs.complete)
    ]
    earliest, latest, due_at_latest = asyncio.run(_latest_due(uids))
    expected = _pending_uids(jobs)
    check(
        "at the latest window's end exactly the four still-pending items are due "
        "(two of the tour's, fixture 4's second, the estimate-held one)",
        len(expected) == 4 and due_at_latest == expected,
        f"pending {sorted(expected)} due {sorted(due_at_latest)}",
    )
    before, _ = asyncio.run(_run_expiry(earliest - ONE_MICROSECOND))
    check(
        "a microsecond before the first window ends the expiry job expires nothing",
        before.expired == () and before.failed == (),
        str(before),
    )
    probe = min(expected)
    with shifted_wall_clock() as clock:
        clock.advance_past(latest + FINALIZE_GRACE)
        refused = asyncio.run(_usage_past_window(probe))
        stuck = _one(stuck_batches(ctx))
    check(
        "the router's usage for an item past its window, before the job ran, is "
        "refused (BatchItemExpired) and the item stays as it was",
        refused is not None and "expired" in str(refused),
        repr(refused),
    )
    check(
        "the doctor's stuck_batches WARNs when items have sat past their window "
        "beyond the grace (the expiry job is not running)",
        stuck.status is CheckStatus.WARN and int(stuck.metric_value or "0") >= 4,
        str(stuck),
    )
    run, expired = asyncio.run(_run_expiry(latest))
    check(
        "at the window's end the expiry job expires exactly the pending items — "
        "none completed, none failed, none left",
        expired == expected
        and run.completed == ()
        and run.failed == ()
        and not run.more,
        f"{run} expired {sorted(expired)} expected {sorted(expected)}",
    )
    wrong = asyncio.run(_expired_state(expired))
    check(
        "every expired item has no billable usage, no rating, no ledger line and "
        "no open hold: billed nothing",
        wrong == [],
        "; ".join(wrong),
    )
    held = field(jobs.failed, "items.0.request_id", str)
    check(
        "the estimate's hold is released at expiry, never rated",
        asyncio.run(_hold_reason(held)) == ["expired"],
        str(asyncio.run(_hold_reason(held))),
    )
    again, _ = asyncio.run(_run_expiry(latest))
    check("a second run expires nothing", again.expired == (), str(again))
    with shifted_wall_clock() as clock:
        clock.advance_past(latest + FINALIZE_GRACE)
        settled = _one(stuck_batches(ctx))
    check(
        "after the run the doctor's stuck_batches passes",
        settled.status is CheckStatus.PASS,
        str(settled),
    )

    partial = _job(base, keys.cara, field(jobs.partial, "id", str))
    check(
        "FIXTURE 4 — batch item expired: zero bill, job completed partial "
        "(completed item billed 0.003, expired item 0, job total 0.003)",
        field(partial, "state", str) == JobState.COMPLETED_PARTIAL.value
        and field(partial, "items.0.state", str) == ItemState.COMPLETED.value
        and Decimal(field(partial, "items.0.billed", str)) == ITEM_BILL
        and field(partial, "items.1.state", str) == ItemState.EXPIRED.value
        and Decimal(field(partial, "items.1.billed", str)) == 0
        and Decimal(field(partial, "billed", str)) == ITEM_BILL
        and obj(partial, "counts") == {"pending": 0, "completed": 1, "expired": 1},
        excerpt_of(partial),
    )
    tour = _job(base, keys.cara, field(jobs.tour, "id", str))
    check(
        "the tour's job (one of three completed) is completed_partial too, "
        "billed only the completed item",
        field(tour, "state", str) == JobState.COMPLETED_PARTIAL.value
        and Decimal(field(tour, "billed", str)) == ITEM_BILL,
        excerpt_of(tour),
    )
    failed = _job(base, keys.cara, field(jobs.failed, "id", str))
    complete = _job(base, keys.cara, field(jobs.complete, "id", str))
    check(
        "a job whose every item expired is failed and billed nothing; one whose "
        "every item completed is completed",
        field(failed, "state", str) == JobState.FAILED.value
        and Decimal(field(failed, "billed", str)) == 0
        and field(complete, "state", str) == JobState.COMPLETED.value
        and Decimal(field(complete, "billed", str)) == ITEM_BILL,
        f"failed {excerpt_of(failed)} complete {excerpt_of(complete)}",
    )
    check(
        "job state is a function of the items alone",
        job_state([ItemState.PENDING, ItemState.COMPLETED]) is JobState.IN_PROGRESS
        and job_state([ItemState.COMPLETED]) is JobState.COMPLETED
        and job_state([ItemState.COMPLETED, ItemState.EXPIRED])
        is JobState.COMPLETED_PARTIAL
        and job_state([ItemState.EXPIRED]) is JobState.FAILED,
        "",
    )

    router = sign_in(base, "rudy")
    gone = field(partial, "items.1.request_id", str)
    r = _trailer(router, gone)
    check(
        "the router's trailer for an expired item is refused 409 over HTTP, "
        "saying it expired",
        is_unified(r, 409) and "expired" in detail(r),
        f"{r.status} {r.body[:300]}",
    )
    outcome, kind, lines, state = asyncio.run(_report_expired(gone))
    check(
        "globex's own report of the expired item opens a late-report issue for "
        "the operator; the item stays expired and billed nothing",
        outcome == ReportOutcome.ISSUE_OPENED.value
        and kind == IssueKind.LATE_REPORT.value
        and lines == 0
        and state is RequestState.EXPIRED,
        f"{outcome} {kind} {lines} {state}",
    )


# ── Quota pools ──────────────────────────────────────────────────────────────


def _quota_errors(r: E2EResponse) -> list[str]:
    """The quota reason codes a 429 names (``errors.quota``), required."""
    return strs(r.object(), "errors.quota")


def _pools(s: Session) -> dict[str, JSONObject]:
    """The organization's pools as ``/api/quotas`` reads them, by code."""
    return {
        field(p, "pool", str): p
        for p in objs(s.get("/api/quotas").expect(200), "pools")
    }


def _pool(pools: dict[str, JSONObject], code: str) -> JSONObject:
    """Pool ``code`` of ``pools``; a pool the answer lacks raises naming it."""
    if code not in pools:
        raise E2EContractError(
            f"pools[pool={code}]", "object", "missing", excerpt_of(list(pools))
        )
    return pools[code]


def _accept(base: str, key: str) -> E2EResponse:
    return Session(base).post(
        "/api/v1/requests",
        {"model": MISTRAL, "mode": "realtime", "tier": "standard", "tokens_in": 1_000},
        headers=_headers(key),
    )


def quota_tour(base: str, keys: Keys) -> None:
    """The batch pool and the realtime pool are independent."""
    print("\n── quota pools ──")
    admin = sign_in(base, "admin", ADMIN_PASSWORD)
    uma = sign_in(base, "uma")
    umbrella = field(uma.get("/api/me").expect(200), "org_id", int)
    catalog = {
        field(m, "code", str): m
        for m in objs(uma.get("/api/catalog").expect(200), "modes")
    }
    grants: dict[str, JSONObject] = {}
    for limit in (2, 1):
        r = admin.post(
            "/api/quota-plans", {"name": f"in-flight-{limit}", "max_in_flight": limit}
        )
        check(f"the operator makes plan in-flight-{limit} (201)", r.status == 201)
    for mode, limit in (("batch", 2), ("priority", 1)):
        r = admin.post(
            "/api/quotas",
            {"org_id": umbrella, "mode": mode, "plan": f"in-flight-{limit}"},
        )
        check(
            f"the operator grants umbrella {limit} in the {mode} pool (201)",
            r.status == 201,
            r.body[:300],
        )
        grants[mode] = r.expect(201)
    pools = _pools(uma)
    check(
        "a grant through the priority mode is the realtime pool's (priority "
        "draws from realtime); umbrella reads batch 2 and realtime 1, nothing in "
        "flight, and no limit on the reserved pool",
        field(grants["priority"], "pool_mode_id", int)
        != field(grants["batch"], "pool_mode_id", int)
        and nullable(_pool(pools, "batch"), "max_in_flight", int) == 2
        and nullable(_pool(pools, "realtime"), "max_in_flight", int) == 1
        and nullable(_pool(pools, "reserved"), "max_in_flight", int) is None
        and all(field(p, "in_flight", int) == 0 for p in pools.values())
        and "priority" not in pools
        and "priority" in catalog,
        str(pools),
    )
    r = uma.post(
        "/api/quotas", {"org_id": umbrella, "mode": "batch", "plan": "in-flight-2"}
    )
    check(
        "a customer cannot grant itself a limit (403)",
        is_unified(r, 403),
        r.body[:200],
    )

    r = _submit(base, keys.uma, _items("q3", 3))
    check(
        "a batch of three is refused 429 by the batch pool's grant of two, "
        "naming org.batch.max_in_flight",
        is_unified(r, 429) and _quota_errors(r) == ["org.batch.max_in_flight"],
        f"{r.status} {r.body[:300]}",
    )
    pair = _submitted(_submit(base, keys.uma, _items("q2", 2)), "a batch of two")
    r = _accept(base, keys.uma)
    check(
        "with the batch pool full, a realtime request is still accepted — a "
        "batch never spends the realtime pool",
        r.status == 201,
        f"{r.status} {r.body[:300]}",
    )
    r = _accept(base, keys.uma)
    check(
        "a second realtime request is refused 429 naming org.realtime.max_in_flight",
        is_unified(r, 429) and _quota_errors(r) == ["org.realtime.max_in_flight"],
        f"{r.status} {r.body[:300]}",
    )
    r = _submit(base, keys.uma, _items("q1", 1))
    check(
        "one more batch item is refused 429 by the batch pool",
        is_unified(r, 429) and _quota_errors(r) == ["org.batch.max_in_flight"],
        f"{r.status} {r.body[:300]}",
    )
    pools = _pools(uma)
    check(
        "the pools read what is in flight: batch 2 of 2, realtime 1 of 1",
        field(_pool(pools, "batch"), "in_flight", int) == 2
        and field(_pool(pools, "realtime"), "in_flight", int) == 1,
        str(pools),
    )
    _complete(base, sign_in(base, "rudy"), keys.uma, pair, 0)
    _submitted(
        _submit(base, keys.uma, _items("q1b", 1)),
        "once a batch item completed, one more batch item",
    )


# ── The usage page follows an accepted issue (a signed meter correction) ─────


def _usage(s: Session, username: str) -> tuple[JSONObject, JSONObject]:
    """The organization's usage page: its total, and member ``username``'s
    own line (required: the page lists every active member)."""
    body = s.get("/api/usage").expect(200)
    mine = [m for m in objs(body, "members") if field(m, "username", str) == username]
    if len(mine) != 1:
        raise E2EContractError(
            f"members[username={username}]",
            "one member",
            f"{len(mine)} members",
            excerpt_of(body),
        )
    return obj(body, "usage"), obj(mine[0], "usage")


@dataclass(frozen=True, slots=True)
class _Corrected:
    """What the correction checks read in process."""

    first: str
    second: str
    issue_uid: str
    accepted: bool
    replay_closed: bool
    metered: list[dict[str, str]]
    corrections: int
    billed: Decimal


async def _report_first(uid: str) -> str:
    """Globex reports item ``uid`` (1,000 in / 200 out) before its deadline:
    the usage is final and metered at once. The report's outcome."""
    db = Database(DB_URL, max_size=2)
    await db.connect()
    try:
        globex = await Provider.objects.using(db).filter(slug="globex").first()
        first = await ingest_provider_report(
            globex,
            ProviderReport(
                uid, f"meter-a-{uid}", {"tokens_in": 1_000, "tokens_out": 200}
            ),
            enqueue_rating=_no_enqueue,
            engine=MeterEngine(db),
            db=db,
        )
        return first.outcome.value
    finally:
        await db.disconnect()


async def _report_lower_and_accept(uid: str, first: str) -> _Corrected:
    """Globex reports item ``uid`` again, lower (1,000 / 120): late (the usage
    is final), so an issue opens; the operator accepts it, and accepts it
    again."""
    db = Database(DB_URL, max_size=2)
    await db.connect()
    engine = MeterEngine(db)
    try:
        globex = await Provider.objects.using(db).filter(slug="globex").first()
        second = await ingest_provider_report(
            globex,
            ProviderReport(
                uid, f"meter-b-{uid}", {"tokens_in": 1_000, "tokens_out": 120}
            ),
            enqueue_rating=_no_enqueue,
            engine=engine,
            db=db,
        )
        issue = second.issue
        accepted = False
        replay_closed = False
        if issue is not None:
            await accept_issue(
                issue.uid,
                by=None,
                note="the provider's lower count is right",
                enqueue_rating=_no_enqueue,
                engine=engine,
                db=db,
            )
            accepted = True
            try:
                await accept_issue(
                    issue.uid,
                    by=None,
                    note="again",
                    enqueue_rating=_no_enqueue,
                    engine=engine,
                    db=db,
                )
            except IssueClosed:
                replay_closed = True
        request = await InferenceRequest.objects.using(db).filter(uid=uid).first()
        await rate_request(request.id, db=db)
        metered = [
            dict(row.metrics)
            for row in await MeteredUsage.objects.using(db)
            .filter(request_id=request.id)
            .order_by("id")
            .all()
        ]
        corrections = (
            0
            if issue is None
            else await MeterCorrection.objects.using(db)
            .filter(idempotency_key=f"{issue.uid}:meter")
            .count()
        )
        return _Corrected(
            first,
            second.outcome.value,
            "" if issue is None else issue.uid,
            accepted,
            replay_closed,
            metered,
            corrections,
            (await _rows(db, uid)).receivable,
        )
    finally:
        await db.disconnect()


def meter_correction_checks(base: str, keys: Keys) -> None:
    """An accepted issue that lowers a request's usage lowers the usage page —
    the member's line and the organization's rollup — once."""
    print("\n── the usage page follows an accepted issue ──")
    cara = sign_in(base, "cara")
    job = _submitted(_submit(base, keys.cara, _items("meter", 1)), "a job to correct")
    uid = field(job, "items.0.request_id", str)
    first = asyncio.run(_report_first(uid))
    total_before, member_before = _usage(cara, "cara")
    done = asyncio.run(_report_lower_and_accept(uid, first))
    total_after, member_after = _usage(cara, "cara")
    check(
        "the provider's report before the deadline is the final usage (metered "
        "1,000 / 200); its lower report after is late and opens an issue; the "
        "operator accepts it once — a second acceptance is refused",
        done.first == ReportOutcome.SUPERSEDED.value
        and done.second == ReportOutcome.ISSUE_OPENED.value
        and done.accepted
        and done.replay_closed,
        str(done),
    )
    check(
        "the metered usage follows the decision: the final event (one request, "
        "1,000 in / 200 out, 1,200 tokens in all) and one signed correction of "
        "the metrics that moved (−80 out, −80 in all), recorded once",
        done.metered
        == [
            {
                "requests": "1",
                "tokens_in": "1000",
                "tokens_out": "200",
                "tokens": "1200",
                # Every input token of this one is uncached: the remainder
                # of tokens_in the cache parts (none stated) leave.
                "uncached_tokens_in": "1000",
            },
            {"tokens_out": "-80", "tokens": "-80"},
        ]
        and done.corrections == 1,
        str(done),
    )

    def moved(before: JSONObject, after: JSONObject, dimension: str) -> int:
        return int(field(after, dimension, float)) - int(
            field(before, dimension, float)
        )

    check(
        "/api/usage is LOWERED by the accepted issue — 80 output tokens off the "
        "organization's rollup and off cara's own line, input and the request "
        "count unchanged",
        moved(total_before, total_after, "tokens_out") == -80
        and moved(total_before, total_after, "tokens_in") == 0
        and moved(total_before, total_after, "requests") == 0
        and moved(member_before, member_after, "tokens_out") == -80
        and moved(member_before, member_after, "tokens_in") == 0,
        f"total {total_before} → {total_after}; cara {member_before} → {member_after}",
    )
    check(
        "the money follows through the rater: 1,000 in / 120 out on the batch "
        "card = 0.0015 + 0.0009 = 0.0024",
        done.billed == Decimal("0.0024"),
        str(done.billed),
    )


# ── The race: completion against expiry at the deadline ──────────────────────

type _RaceResult = Ingested | ExpiryRun
type _Work = Callable[[], Coroutine[None, None, _RaceResult]]


async def _held_race(
    locker: Database, db: Database, request_id: int, *works: tuple[str, _Work]
) -> tuple[list[Writer[_RaceResult]], Overlap]:
    """Race ``works`` with all of them in flight at once: ``locker`` holds
    the request's row lock until every writer is blocked on it
    (``_marketplace_race``), then lets them go together."""
    async with locker.transaction():
        holder = await locker.query_val("SELECT pg_backend_pid()")
        await (
            InferenceRequest.objects.using(locker)
            .filter(id=request_id)
            .select_for_update()
            .first()
        )
        writers = [Writer(work, db, name) for name, work in works]
        overlap = await start_behind(
            locker, holder, writers, timeout_s=LOCK_WAIT_SECONDS
        )
    for writer in writers:
        await writer.joined()
    return writers, overlap


def race_jobs(base: str, keys: Keys) -> list[str]:
    """One single-item job per round, submitted over HTTP and not reported;
    initech registers an endpoint first, so each job's settlement is written
    to the outbox and the race can count it."""
    print("\n── jobs for the completion/expiry race ──")
    r = sign_in(base, "cara").post(
        "/api/webhooks", {"url": f"http://127.0.0.1:{HOOK_PORT}/initech"}
    )
    check("initech registers an endpoint for every event (201)", r.status == 201)
    return [
        field(
            _submitted(
                _submit(base, keys.cara, _items(f"race{i}", 1)), f"race job {i}"
            ),
            "id",
            str,
        )
        for i in range(RACE_ROUNDS)
    ]


async def race_checks(job_uids: list[str]) -> None:
    """An item's completion racing its expiry at the window's end, both in
    flight at once, each round judged by its outcome — exactly one of them,
    never which went first."""
    print("\n── the race: completion against expiry at the deadline ──")
    db = Database(DB_URL, max_size=4)
    locker = Database(DB_URL, max_size=2)
    await db.connect()
    await locker.connect()
    failures: list[str] = []
    outcomes: list[str] = []
    waits: list[float] = []
    try:
        for job_uid in job_uids:
            job = await BatchJob.objects.using(db).filter(uid=job_uid).first()
            request = (await _job_requests(db, job.id))[0]

            async def trailer(uid: str = request.uid) -> Ingested:
                return await ingest_usage(
                    uid,
                    UsageReport(
                        UsageSource.STREAM_TRAILER,
                        {"tokens_in": 1_000, "tokens_out": 200},
                        {"finish_reason": "stop"},
                    ),
                    enqueue_rating=_no_enqueue,
                    db=db,
                )

            async def expiry(at: datetime = job.due_by) -> ExpiryRun:
                return await expire_due_items(db=db, at=at)

            (completing, expiring), overlap = await _held_race(
                locker, db, request.id, ("trailer", trailer), ("expiry", expiry)
            )
            overlapped = overlap.overlapped
            waits.append(overlap.waited)
            await rate_request(request.id, db=db)
            rows = await _rows(db, request.uid)
            ran = expiring.result if isinstance(expiring.result, ExpiryRun) else None
            completed = (
                completing.error is None
                and rows.request.state is RequestState.SUCCEEDED
                and ran is not None
                and request.id not in ran.expired
                and len(rows.ratings) == 1
                and rows.receivable == ITEM_BILL
            )
            expired = (
                isinstance(completing.error, BatchItemExpired)
                and rows.request.state is RequestState.EXPIRED
                and ran is not None
                and request.id in ran.expired
                and rows.records == []
                and rows.ratings == []
                and rows.entries == []
            )
            announced = (
                await WebhookDelivery.objects.using(db)
                .filter(event_id=settled_event_id(job_uid))
                .count()
            )
            if (
                overlapped
                and expiring.error is None
                and completed != expired
                and announced == 1
            ):
                outcomes.append("completed" if completed else "expired")
                if not balance(rows.entries).balanced:
                    failures.append(f"{request.uid}: unbalanced")
            else:
                failures.append(
                    f"{request.uid}: overlapped={overlapped} ({overlap.diagnosis}) "
                    f"trailer "
                    f"{completing.result!r}/{completing.error!r} expiry "
                    f"{ran}/{expiring.error!r} state {rows.request.state.value} "
                    f"records {len(rows.records)} ratings {len(rows.ratings)} "
                    f"net {rows.receivable} announced {announced}"
                )
    finally:
        await locker.disconnect()
        await db.disconnect()
    check(
        f"an item's completion racing its expiry at the deadline "
        f"({len(job_uids)} rounds, both in flight): exactly one wins each round — "
        f"completed and billed at the batch card, or expired with the trailer "
        f"refused and nothing billed — and the job announced settled exactly once "
        f"(one outbox row) (outcomes {outcomes}; both seen waiting "
        f"within {max(waits, default=0.0) * 1000:.0f} ms)",
        failures == [] and len(outcomes) == len(job_uids),
        "; ".join(failures),
    )


async def _job_requests(db: Database, job_id: int) -> list[InferenceRequest]:
    items = await BatchJobItem.objects.using(db).filter(job_id=job_id).all()
    return (
        await InferenceRequest.objects.using(db)
        .filter(id__in=[i.request_id for i in items])
        .all()
    )


# ── Counters and balance ─────────────────────────────────────────────────────


async def _broken_expiry(request_id: int, when: datetime, db: Database) -> None:
    """An item the expiry job cannot settle (its transaction raises)."""
    raise RuntimeError(f"item {request_id} cannot be settled at {when.isoformat()}")


async def _failing_expiry(at: datetime) -> tuple[ExpiryRun, int]:
    """One expiry run at ``at`` in which every item fails to settle, and how
    far ``batch_items_total{outcome="failed"}`` moved in this process."""
    telemetry_metrics.enable()
    labels = (BatchItemOutcome.FAILED.value,)
    before = BATCH_ITEMS.value(labels) or 0
    db = Database(DB_URL, max_size=2)
    await db.connect()
    try:
        with patch.object(batch_module, "_expire", _broken_expiry):
            run = await expire_due_items(db=db, at=at)
    finally:
        await db.disconnect()
    return run, (BATCH_ITEMS.value(labels) or 0) - before


def failure_count_tour(base: str, keys: Keys) -> None:
    """An item the expiry job could not settle is counted, not only logged."""
    print("\n── the expiry job's failures are counted ──")
    job = _submitted(_submit(base, keys.uma, _items("unsettled", 2)), "a batch")
    due = _instant(field(job, "due_by", str))
    run, counted = asyncio.run(_failing_expiry(due + timedelta(seconds=1)))
    check(
        "every item the expiry job could not settle stays pending and is "
        "counted batch_items_total{outcome=failed}, once each",
        len(run.failed) >= 2 and counted == len(run.failed) and run.expired == (),
        f"failed {run.failed} counted {counted} expired {run.expired}",
    )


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
    """The server's own counters for what the tours drove over HTTP."""
    print("\n── metrics ──")
    # /metrics is the operator's read.
    scraper = sign_in(base, "admin", ADMIN_PASSWORD)
    wanted = (
        ("hyperdjango_marketplace_batch_jobs_total", {"result": "submitted"}),
        ("hyperdjango_marketplace_batch_jobs_total", {"result": "quota_exhausted"}),
        ("hyperdjango_marketplace_batch_items_total", {"outcome": "completed"}),
        (
            "hyperdjango_marketplace_quota_refusals_total",
            {"scope": "org", "limit": "max_in_flight"},
        ),
        ("hyperdjango_marketplace_accepts_total", {"result": "quota_exhausted"}),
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


@dataclass(frozen=True, slots=True)
class _Decisions:
    """The route decisions one tour looks for, as the database holds them."""

    routed: list[RouteDecision]
    refused: list[RouteDecision]


async def _batch_decisions(
    uids: list[str], after: datetime, db: Database
) -> _Decisions:
    """The decisions of the routed job's items (by their request uids) and
    those decided after ``after`` naming no request (the refused job's)."""
    routed = await RouteDecision.objects.using(db).filter(uid__in=uids).all()
    refused = (
        await RouteDecision.objects.using(db)
        .filter(decided_at__gt=after, request_id__isnull=True)
        .all()
    )
    return _Decisions(routed, refused)


async def _job_request_ids(uids: list[str], db: Database) -> dict[str, int]:
    rows = await InferenceRequest.objects.using(db).filter(uid__in=uids).all()
    return {row.uid: row.id for row in rows}


@dataclass(frozen=True, slots=True)
class _DecisionCounts:
    """A model's decisions in the database: all, routed, refused on price."""

    decisions: int
    routed: int
    refused_price: int


async def _model_decisions(model_id: int, db: Database) -> _DecisionCounts:
    rows = await RouteDecision.objects.using(db).filter(model_id=model_id).all()
    return _DecisionCounts(
        len(rows),
        sum(1 for r in rows if r.outcome is RouteOutcome.ROUTED),
        sum(1 for r in rows if r.outcome is RouteOutcome.REFUSED_PRICE),
    )


async def _fold(db: Database) -> bool:
    for _ in range(20):
        await run_rollup(db)
        if await caught_up(db):
            return True
    return False


def _metric_values(scraper: Session) -> dict[str, float]:
    text = scraper.get("/metrics").body
    return {
        outcome.value: _series(
            text,
            "hyperdjango_marketplace_route_decisions_total",
            {"outcome": outcome.value},
        )
        or 0.0
        for outcome in (
            RouteOutcome.ROUTED,
            RouteOutcome.REFUSED_PRICE,
            RouteOutcome.BATCH_REFUSED,
        )
    }


def decision_tour(base: str, keys: Keys) -> None:
    """Every batch item leaves a route decision, as an accept does: a routed
    job's items routed on its offer (explain reads them), a refused job's
    items each refused on its own reasons or with the job; counted in the
    route decision counter and folded into the demand grain."""
    print("\n── batch items' route decisions ──")
    scraper = sign_in(base, "admin", ADMIN_PASSWORD)
    before = _metric_values(scraper)
    job = _submitted(
        _submit(base, keys.cara, _items("decided", 2)), "a batch of two to decide"
    )
    uids = [field(i, "request_id", str) for i in objs(job, "items")]
    body: dict[str, JSONValue] = {
        "model": MISTRAL,
        "items": [
            {"custom_id": "small", "tokens_in": 100, "max_tokens_out": 10},
            {"custom_id": "large", "tokens_in": 1_000, "max_tokens_out": 200},
        ],
        "provider": MIXED_CAP,
    }
    r = Session(base).post("/api/v1/batches", body, headers=_headers(keys.cara))
    check(
        "a batch whose one item is over the per-request cap is refused 409 naming "
        "max_price",
        is_unified(r, 409) and _policy_named(r) == ["max_price"],
        f"{r.status} {r.body[:400]}",
    )
    after = _instant(field(job, "submitted_at", str))
    deadline = time_mod.monotonic() + DECISION_WAIT_SECONDS
    found = asyncio.run(with_db(DB_URL, lambda db: _batch_decisions(uids, after, db)))
    while (
        len(found.routed) < 2 or len(found.refused) < 2
    ) and time_mod.monotonic() < deadline:
        time_mod.sleep(0.1)
        found = asyncio.run(
            with_db(DB_URL, lambda db: _batch_decisions(uids, after, db))
        )
    ids = asyncio.run(with_db(DB_URL, lambda db: _job_request_ids(uids, db)))
    offer = field(job, "offer_id", int)
    check(
        "each item of the routed job has one decision, keyed by its request: "
        "routed on the job's offer, first among its candidates, sorted 'batch'",
        sorted(d.uid for d in found.routed) == sorted(uids)
        and all(
            d.outcome is RouteOutcome.ROUTED
            and d.request_id == ids[d.uid]
            and d.chosen_offer_id == offer
            and d.candidates[:1] == [offer]
            and d.sort == BATCH_SORT
            for d in found.routed
        ),
        str([(d.uid, d.outcome, d.chosen_offer_id, d.sort) for d in found.routed]),
    )
    outcomes = sorted(d.outcome.value for d in found.refused)
    priced = [d for d in found.refused if d.outcome is RouteOutcome.REFUSED_PRICE]
    check(
        "the refused job's two items each have one decision naming no request: "
        "the large item refused on price with its unfilled demand, the small "
        "one batch_refused (its own routing left the offer)",
        outcomes
        == sorted([RouteOutcome.REFUSED_PRICE.value, RouteOutcome.BATCH_REFUSED.value])
        and len(priced) == 1
        and priced[0].unfilled_worst is not None
        and priced[0].unfilled_worst > 0,
        str([(d.uid, d.outcome, d.unfilled_worst) for d in found.refused]),
    )
    route = (
        Session(base)
        .get(f"/api/v1/requests/{uids[0]}/route", headers=_headers(keys.cara))
        .expect(200)
    )
    check(
        "explain reads a batch item's decision: routed, chosen the job's offer, "
        "sorted 'batch'",
        field(route, "outcome", str) == RouteOutcome.ROUTED.value
        and nullable(route, "chosen_offer_id", int) == offer
        and field(route, "sort.by", str) == BATCH_SORT,
        excerpt_of(route),
    )

    deadline = time_mod.monotonic() + METRICS_WAIT_SECONDS
    grown = _metric_values(scraper)
    wanted = {
        RouteOutcome.ROUTED.value: 2.0,
        RouteOutcome.REFUSED_PRICE.value: 1.0,
        RouteOutcome.BATCH_REFUSED.value: 1.0,
    }
    while (
        any(grown[k] - before[k] < n for k, n in wanted.items())
        and time_mod.monotonic() < deadline
    ):
        time_mod.sleep(0.05)
        grown = _metric_values(scraper)
    check(
        "route_decisions_total counts the batch items: two more routed, one more "
        "refused on price, one batch_refused",
        all(grown[k] - before[k] >= n for k, n in wanted.items()),
        f"{before} → {grown}",
    )

    check("the rollup folds every decision", asyncio.run(with_db(DB_URL, _fold)))
    model_id = found.routed[0].model_id if found.routed else 0
    counted = asyncio.run(with_db(DB_URL, lambda db: _model_decisions(model_id, db)))
    market = obj(
        scraper.get(f"/api/internal/spot?model={MISTRAL}&window=24h").expect(200),
        "market",
    )
    check(
        "the demand grain counts batch items: the model's decisions, routed and "
        "refused on price there are every decision the database holds for it — "
        "the batch items' among them",
        field(market, "decisions", int) == counted.decisions
        and field(market, "routed", int) == counted.routed
        and field(obj(market, "unfilled"), "refused_on_price", int)
        == counted.refused_price
        and counted.routed >= 2
        and counted.refused_price >= 1,
        f"{excerpt_of(market)} {counted}",
    )


async def _journal_balanced() -> None:
    db = Database(DB_URL, max_size=1)
    await db.connect()
    try:
        groups = await unbalanced_groups(LedgerEntry, db)
    finally:
        await db.disconnect()
    check(
        "every request's ledger balances after every tour and race",
        groups == [],
        str(groups),
    )


def main() -> bool:
    print("=" * 64)
    print("marketplace — batch jobs, the second offer, quota pools")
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
        # Development target settings: the race's endpoint is on loopback.
        "HYPER_WEBHOOK_ALLOW_HTTP": "1",
        "HYPER_WEBHOOK_ALLOWED_PRIVATE_NETWORKS": "127.0.0.1/32",
    }
    keys = Keys()
    with AppRunner(APP, port=PORT, readiness_path="/health", env=server_env) as runner:
        base = runner.url()
        batch_offer_tour(base)
        tour = submit_tour(base, keys)
        asyncio.run(_split_checks(field(tour, "items.0.request_id", str)))
        jobs = expiry_jobs(base, keys, tour)
        expiry_checks(base, keys, jobs)
        quota_tour(base, keys)
        meter_correction_checks(base, keys)
        race = race_jobs(base, keys)
        asyncio.run(race_checks(race))
        failure_count_tour(base, keys)
        metrics_tour(base)
        policy_tour(base, keys)
        decision_tour(base, keys)
    asyncio.run(_journal_balanced())
    return finish()


if __name__ == "__main__":
    run_main(main)
