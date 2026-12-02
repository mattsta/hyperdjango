#!/usr/bin/env python3
# hyper-test: e2e
"""The Marketplace's settlement end to end (step 9): issues, reserves, dual statements.

One fresh database (``hyper setup --drop --seed``), one native server
(``AppRunner``, the real clock) and — for the steps that need a period to
have ended — the platform's wall clock moved in this process
(``testkit.clock.shifted_wall_clock``). ``P`` is the month the server is in;
everything the server writes before ``P`` closes is posted in it.

  - **terms**: the operator signs globex's mistral listing a contract with a
    10 % dispute reserve (``reserve_bps = 1000``) beside the 550 bps take; a
    reserve over 100 % is 400;
  - **a month of sales** in ``P``: the worked example (the fixture-3 request),
    a request re-rated by globex's report before its deadline, initech
    requests under a platform-funded and a provider-funded promotion, a
    reservation (seat-hour lines), a two-item batch, and a customer's usage
    dispute answered by globex and accepted with a provider-funded credit;
  - **fixture 3 with reserves**: past the deadlines, globex reports the
    worked example again with 2,700 completion tokens — an issue is opened,
    the invoice is unchanged (0.072); ``P`` is closed: every party's
    statement is issued from the same lines, each total equals its account
    summed straight from the rows, the parties sum to zero exactly, globex's
    reserve is 10 % of what it is owed under the reserve contract, rounded
    once; promotions show as discounts on initech's invoice and as funding on
    globex's settlement, the reservation's seat-hours and the credit are on
    both; the statements, the lines, the period and the postings are refused
    UPDATE and DELETE by the database; a tampered line is a reconciliation
    finding and a doctor FAIL;
  - **a correction after the close**: the operator accepts the late report
    over HTTP, the server's clock moved with this process's to the instant
    the issue was opened (``AppRunner(follows_clock=True)``: one clock for
    every write to the issue) — the re-rating is posted in the NEXT period
    (``adjustment``), ``P``'s
    statements do not move and still reconcile; the customer is credited
    0.0015 and globex debited 0.0014175 as adjustments on ``P+1``;
  - **the reserve**: an issue on ``P`` still open at ``P+1``'s close holds
    ``P``'s reserve; once withdrawn, ``P+2``'s close APPLIES exactly 0.0014175
    of it — the payable correction it covers — and releases the rest;
    after ``P+1`` closes, ``P``'s dispute window is shut: a new issue or a
    late report on it is 409;
  - **issues**: one decider per move (the customer cannot accept, the
    provider cannot withdraw a customer's issue, an escalated issue cannot be
    answered), the SLA timer escalates an unanswered issue, every state is
    announced to both parties' endpoints (``issue.<state>``) and every
    statement to its party (``statement.issued``);
  - **races** through the shared harness (``_marketplace_race``): the
    operator's acceptance with a credit against the opener's withdrawal, and
    an acceptance against a rejection, both in flight at once — exactly one
    decision, the credit posted at most once, the history linear;
  - **disclosure**: an organization lists and reads only its own statements
    and issues (another's is a 404), and only the operator closes a period.

Peak RSS from the run JSON: about 400 MB (this process, the setup subprocess
and the native server; every body is a few hundred bytes).

Usage:
    uv run hyper-test e2e_marketplace_settlement
"""

import asyncio
import dataclasses
import os
import sys
import time as time_mod
from collections import Counter
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _marketplace_e2e import (  # noqa: E402
    bearer,
    is_unified,
    mint_key,
    open_rating_requests,
    rating_jobs,
    sign_in,
)
from _marketplace_race import Overlap, Writer, start_behind  # noqa: E402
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

from hyperdjango.clock import utc_now  # noqa: E402
from hyperdjango.database import Database  # noqa: E402
from hyperdjango.db.pgzig_connection import (  # noqa: E402
    QUERY_CANCELED_SQLSTATE,
    DatabaseError,
    QueryCanceled,
)
from hyperdjango.doctor import CheckResult, CheckStatus, DoctorContext  # noqa: E402
from hyperdjango.jobs.queue import JobQueue  # noqa: E402
from hyperdjango.journal import unbalanced_groups  # noqa: E402
from hyperdjango.locks import locked_key  # noqa: E402
from hyperdjango.metering import MeterEngine  # noqa: E402
from hyperdjango.pricing import (  # noqa: E402
    pricing_context,
    quantize_for_ledger,
    total,
)
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    override_setting,
    run_main,
)
from hyperdjango.testkit.clock import shifted_wall_clock  # noqa: E402
from hyperdjango.testkit.reads import (  # noqa: E402
    JSONObject,
    field,
    nullable,
    objs,
    strs,
)
from hyperdjango.webhooks import (  # noqa: E402
    WebhookDelivery,
    install_webhooks,
)
from services.marketplace.accept import RequestOrder, accept_request  # noqa: E402
from services.marketplace.checks import (  # noqa: E402
    CLOSE_GRACE,
    settlement_close_due,
    settlement_reconciliation,
)
from services.marketplace.issues import (  # noqa: E402
    ESCALATION_BATCH,
    Actor,
    DisputeWindowClosed,
    EscalationRun,
    IssueClosed,
    IssueView,
    SubjectRef,
    escalate_overdue,
    open_party_issue,
    unsettled_on,
    withdraw_issue,
)
from services.marketplace.models import (  # noqa: E402
    FundedBy,
    InferenceRequest,
    IssueDecider,
    IssueKind,
    IssueState,
    IssueStateInterval,
    IssueSubject,
    LedgerAccount,
    LedgerEntry,
    LedgerSide,
    Provider,
    Rating,
    RequestSnapshot,
    RequestState,
    ReservationEntry,
    SettlementEntry,
    SettlementKind,
    SettlementPeriod,
    Statement,
    StatementCategory,
    StatementLine,
    StatementSource,
    StatementView,
    UsageFinality,
    UsageIssue,
    UsageRecord,
    UsageSource,
)
from services.marketplace.periods import (  # noqa: E402
    CLOSE_STATEMENT_TIMEOUT,
    PERIOD_LOCK,
    close_statement_timeout,
    following,
    is_closed,
    last_closed,
    period_end,
    period_label,
    period_of,
)
from services.marketplace.rating import RatingOutcome, rate_request  # noqa: E402
from services.marketplace.reports import (  # noqa: E402
    Acceptance,
    FinalizeRun,
    ProviderReport,
    ReportOutcome,
    ReportTaken,
    accept_issue,
    finalize_due_usage,
    ingest_provider_report,
    reject_issue,
)
from services.marketplace.settlement import (  # noqa: E402
    ClosedPeriod,
    CloseRefused,
    Unreconciled,
    close_period,
    reconcile,
)
from services.marketplace.traffic import (  # noqa: E402
    Ingested,
    RequestTimedOut,
    TimeoutRun,
    UsageReport,
    fail_timed_out,
    ingest_usage,
)

PORT = TEST_PORTS["marketplace_settlement"]
HOOK_PORT = TEST_PORTS["marketplace_settlement_hook"]
APP = service_app("marketplace")
SEED = service_seed("marketplace")

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

# The verbs this file runs in process (late reports, the closes, issue
# decisions, the SLA timer) announce through the webhook outbox in their own
# transaction; the delivery tasks go on a queue of this file's that is never
# started — the checks read the outbox rows, not a receiver.
install_webhooks(JobQueue(Database(DB_URL), name="marketplace.webhooks.settlement_e2e"))

MISTRAL = "mistralai/mistral-large"
USD = "USD"
LOOPBACK_NETWORK = "127.0.0.1/32"
RESERVE_BPS = 1000
RACE_ROUNDS = 3

# timing-window: the longest the durable rating queue may take to pick up a
# task and write its rating; the wait ends as soon as the row is there.
RATING_WAIT_SECONDS = 30.0

# timing-window: a harness defect's bound — the race waits end the moment
# every writer is seen blocked behind the held lock.
LOCK_WAIT_SECONDS = 20.0

ONE_SECOND = timedelta(seconds=1)

#: What globex is owed in the first period under the reserve contract (its
#: PROVIDER_PAYABLE rows on that contract, requests and the reservation), from
#: the month tour's sales, each as the rater prices it at the listing's 550 bps
#: take: "late" 0.06804 (0.072 list); "rerated" 0.07371 (0.078 after the
#: report, its first 0.06804 rating reversed in the same period); "promo"
#: 0.02868 (the platform funds its 20 %, so globex's share is untouched);
#: "funded" 0.025515 (0.028515 less the 0.003 = 10 % of 0.030 list globex
#: funds itself); the two batch items 2 x 0.002835; the two seat-hours at
#: 0.50 less the take, 0.945. Sum 1.146615 — so the reserve is 0.1146615.
OWED_UNDER_RESERVE = Decimal("1.146615")


# ── Helpers ──────────────────────────────────────────────────────────────────


def _d(value: str) -> Decimal:
    return Decimal(value)


def _sub(a: Decimal, b: Decimal) -> Decimal:
    return pricing_context().subtract(a, b)


@dataclass(slots=True)
class World:
    """What the tours share: the server, sessions, keys, ids, and what they
    made."""

    runner: AppRunner
    base: str
    admin: Session
    uma: Session
    cara: Session
    gil: Session
    pat: Session
    rudy: Session
    uma_key: str
    cara_key: str
    umbrella: int = 0
    initech: int = 0
    globex_org: int = 0
    listing: int = 0
    reserved_offer: int = 0
    reserve_contract: int = 0
    period: date = date(2000, 1, 1)
    uids: dict[str, str] = dataclasses.field(default_factory=dict)
    issues: dict[str, str] = dataclasses.field(default_factory=dict)
    #: An issue opened in this process on the moved clock, by name: an instant
    #: after it was opened (the server decides it on that clock).
    opened: dict[str, datetime] = dataclasses.field(default_factory=dict)
    endpoints: dict[int, int] = dataclasses.field(default_factory=dict)


def world(runner: AppRunner) -> World:
    print("\n── accounts, keys, the seeded listing ──")
    base = runner.url()
    admin = sign_in(base, "admin", ADMIN_PASSWORD)
    uma = sign_in(base, "uma")
    cara = sign_in(base, "cara")
    gil = sign_in(base, "gil")
    w = World(
        runner=runner,
        base=base,
        admin=admin,
        uma=uma,
        cara=cara,
        gil=gil,
        pat=sign_in(base, "pat"),
        rudy=sign_in(base, "rudy"),
        uma_key=mint_key(uma, "umbrella", "settle-buyer"),
        cara_key=mint_key(cara, "initech", "settle-buyer"),
    )
    w.umbrella = uma.get("/api/me").field("org_id", int)
    w.initech = cara.get("/api/me").field("org_id", int)
    w.globex_org = gil.get("/api/me").field("org_id", int)
    offers = objs(
        uma.get(f"/api/offers?model={MISTRAL}&mode=realtime&tier=standard").expect(200),
        "offers",
    )
    reserved = objs(
        uma.get(f"/api/offers?model={MISTRAL}&mode=reserved&tier=standard").expect(200),
        "offers",
    )
    globex = [o for o in offers if field(o, "provider", str) == "globex"]
    w.listing = field(globex[0], "listing_id", int) if len(globex) == 1 else 0
    w.reserved_offer = field(reserved[0], "id", int) if len(reserved) == 1 else 0
    w.period = period_of(utc_now())
    check(
        "the seed's globex mistral listing and its reserved offer are on sale",
        bool(w.listing and w.reserved_offer and w.umbrella and w.initech),
        f"{offers} {reserved}",
    )
    return w


def _accept(w: World, key: str, name: str, tokens_in: int = 10_000) -> str:
    r = Session(w.base).post(
        "/api/v1/requests",
        {
            "model": MISTRAL,
            "tokens_in": tokens_in,
            "max_tokens_out": 4_000,
            "allow_providers": ["globex"],
        },
        headers=bearer(key),
    )
    check(f"request {name} is accepted (201)", r.status == 201, r.body[:300])
    w.uids[name] = field(r.expect(201), "id", str)
    return w.uids[name]


def _trailer(w: World, uid: str, tokens_in: int, tokens_out: int) -> None:
    r = w.rudy.post(
        f"/api/v1/requests/{uid}/usage",
        {
            "source": "stream_trailer",
            "metrics": {"tokens_in": tokens_in, "tokens_out": tokens_out},
            "facts": {"finish_reason": "stop"},
        },
    )
    check(
        f"the router's trailer for {uid[:12]}… is taken (201)",
        r.status == 201,
        r.body[:300],
    )


async def _rated(uids: list[str], ratings: int = 1) -> bool:
    """Whether every request in ``uids`` has exactly ``ratings`` ratings,
    judged once each has at least that many AND no rating task of it is still
    open (so a rating more than expected, from a task still in flight when
    the count was reached, is counted), waiting for the server's durable
    rater up to the bound."""
    db = Database(DB_URL, max_size=1)
    await db.connect()
    try:
        deadline = time_mod.monotonic() + RATING_WAIT_SECONDS
        while True:
            open_args = [[rid] for rid in open_rating_requests(await rating_jobs(db))]
            counts: list[int] = []
            settled = True
            for uid in uids:
                request = (
                    await InferenceRequest.objects.using(db).filter(uid=uid).first()
                )
                count = (
                    0
                    if request is None
                    else await Rating.objects.using(db)
                    .filter(request_id=request.id)
                    .count()
                )
                counts.append(count)
                settled = (
                    settled
                    and request is not None
                    and count >= ratings
                    and [request.id] not in open_args
                )
            if settled or time_mod.monotonic() >= deadline:
                return settled and all(count == ratings for count in counts)
            await asyncio.sleep(0.1)
    finally:
        await db.disconnect()


def _net(request_view: JSONObject) -> Decimal:
    return Decimal(field(request_view, "net", str))


def _request_view(w: World, key: str, uid: str) -> JSONObject:
    return (
        Session(w.base).get(f"/api/v1/requests/{uid}", headers=bearer(key)).expect(200)
    )


# ── Terms ────────────────────────────────────────────────────────────────────


def terms_tour(w: World) -> None:
    print("\n── terms: a dispute reserve on globex's mistral listing ──")
    body = {"kind": "listing", "listing_id": w.listing, "take_bps": 550}
    r = w.admin.post("/api/contracts", {**body, "reserve_bps": 10_001})
    check("a reserve over 100 % is refused (400)", is_unified(r, 400), r.body[:200])
    r = w.admin.post("/api/contracts", {**body, "reserve_bps": RESERVE_BPS})
    signed = r.expect(201)
    w.reserve_contract = field(signed, "id", int)
    check(
        "the operator signs the listing's next version: 550 bps take, a 10 % "
        "dispute reserve",
        field(signed, "reserve_bps", int) == RESERVE_BPS,
        r.body[:300],
    )
    # Endpoints on loopback (the server allows it for this run) — nothing
    # listens; the outbox rows are what the checks read.
    for who, session in (("umbrella", w.uma), ("globex", w.gil)):
        r = session.post(
            "/api/webhooks", {"url": f"http://127.0.0.1:{HOOK_PORT}/{who}"}
        )
        check(
            f"{who} registers an endpoint for every event (201)",
            r.status == 201,
            r.body[:200],
        )
        org = w.umbrella if who == "umbrella" else w.globex_org
        w.endpoints[field(r.expect(201), "id", int)] = org


# ── A month of sales ─────────────────────────────────────────────────────────


def month_tour(w: World) -> None:
    print("\n── a month of sales in the server's period ──")
    late = _accept(w, w.uma_key, "late")
    _trailer(w, late, 10_000, 2_800)
    rerated = _accept(w, w.uma_key, "rerated")
    _trailer(w, rerated, 10_000, 2_800)
    # A RE-rate needs a first rating: the rater always rates the newest usage
    # record, so a report stored before the trailer's rating task ran would
    # be rated once, as the only rating (the durable queue may run late).
    check(
        "the trailer's rating is written before globex's report",
        asyncio.run(_rated([rerated])),
    )
    r = Session(w.base).post(
        "/api/provider/reports",
        {
            "request_id": rerated,
            "generation_id": "settle-rerate-1",
            "metrics": {"tokens_in": 10_000, "tokens_out": 3_200},
        },
        headers=bearer(mint_key(w.gil, "globex-gpu", "settle-reporter")),
    )
    check(
        "globex's report before the deadline re-rates the request in the month "
        "(201 superseded)",
        field(r.expect(201), "outcome", str) == "superseded",
        r.body[:300],
    )
    scope = {
        "kind": "percent",
        "listing_id": w.listing,
        "customer_org_id": w.initech,
    }
    r = w.admin.post(
        "/api/promotions", {"code": "settle-p20", "percent_bps": 2000, **scope}
    )
    check("the platform funds 20 % for initech (201)", r.status == 201, r.body[:200])
    promo = _accept(w, w.cara_key, "promo", tokens_in=5_000)
    w.admin.post("/api/promotions/settle-p20/end", {})
    r = w.gil.post(
        "/api/provider/promotions",
        {"code": "settle-g10", "percent_bps": 1000, **scope},
    )
    check("globex funds 10 % for initech (201)", r.status == 201, r.body[:200])
    funded = _accept(w, w.cara_key, "funded", tokens_in=5_000)
    w.gil.post("/api/provider/promotions/settle-g10/end", {})
    _trailer(w, promo, 5_000, 1_000)
    _trailer(w, funded, 5_000, 1_000)
    r = Session(w.base).post(
        "/api/v1/reservations",
        {"model": MISTRAL, "offer_id": w.reserved_offer, "seats": 1, "hours": 2},
        headers=bearer(w.uma_key),
    )
    check("umbrella reserves a seat for two hours (201)", r.status == 201, r.body[:300])
    r = Session(w.base).post(
        "/api/v1/batches",
        {
            "model": MISTRAL,
            "items": [
                {"custom_id": f"s{i}", "tokens_in": 1_000, "max_tokens_out": 200}
                for i in range(2)
            ],
        },
        headers=bearer(w.cara_key),
    )
    check("initech submits a two-item batch (201)", r.status == 201, r.body[:300])
    job = r.expect(201)
    w.uids["job"] = field(job, "id", str)
    for index, item in enumerate(objs(job, "items")):
        w.uids[f"item{index}"] = field(item, "request_id", str)
        _trailer(w, w.uids[f"item{index}"], 1_000, 200)
    rated = asyncio.run(
        _rated([late, promo, funded, w.uids["item0"], w.uids["item1"]])
    ) and asyncio.run(_rated([rerated], ratings=2))
    check("every sale of the month is rated", rated)
    _dispute_tour(w, rerated)


def _dispute_tour(w: World, rerated: str) -> None:
    """A customer's usage dispute in the month: globex answers it, only the
    operator decides it, and it is accepted with a credit globex funds."""
    r = w.uma.post(
        "/api/v1/issues",
        {
            "subject": "request",
            "id": rerated,
            "kind": "usage_dispute",
            "detail": "we sent 3,000 completion tokens, not 3,200",
            "amount_claimed": "0.006",
        },
    )
    opened = r.expect(201)
    uid = field(opened, "id", str)
    w.issues["dispute"] = uid
    check(
        "umbrella opens a usage dispute on its request (201): open, with an "
        "answer deadline for globex",
        field(opened, "state", str) == "open"
        and field(opened, "opened_by", str) == "customer"
        and nullable(opened, "respond_by", str) is not None,
        r.body[:300],
    )
    r = w.cara.post(
        "/api/v1/issues",
        {"subject": "request", "id": rerated, "kind": "quality", "detail": "x"},
    )
    check(
        "initech opens nothing on umbrella's request: the answer for a request "
        "that does not exist (404)",
        is_unified(r, 404),
        r.body[:200],
    )
    r = w.uma.post(
        "/api/v1/issues",
        {"subject": "request", "id": rerated, "kind": "late_report", "detail": "x"},
    )
    check("a customer opens no late_report (400)", is_unified(r, 400), r.body[:200])
    r = w.uma.post(f"/api/v1/issues/{uid}/answer", {"note": "mine"})
    check("the opener cannot answer its own issue (403)", is_unified(r, 403), r.body)
    r = w.gil.post(f"/api/v1/issues/{uid}/withdraw", {"note": "no"})
    check("the counterparty cannot withdraw it (403)", is_unified(r, 403), r.body)
    r = w.gil.post(
        f"/api/v1/issues/{uid}/answer", {"note": "our count is 3,200; we'll credit"}
    )
    answered = r.expect(200)
    check(
        "globex answers (open → answered, decided by the counterparty)",
        field(answered, "state", str) == "answered"
        and field(objs(answered, "history")[-1], "decider", str) == "counterparty",
        r.body[:300],
    )
    r = w.uma.post(f"/api/issues/{uid}/accept", {"note": "mine"})
    check("the customer cannot accept (403)", is_unified(r, 403), r.body[:200])
    r = w.admin.post(
        f"/api/issues/{uid}/accept",
        {"note": "credited", "credit": "0.005", "funded_by": "provider"},
    )
    check(
        "the operator accepts with a 0.005 credit globex funds",
        field(r.expect(200), "state", str) == "accepted",
        r.body[:300],
    )
    r = w.admin.post(f"/api/issues/{uid}/reject", {"note": "again"})
    check("a decided issue is decided once (409)", is_unified(r, 409), r.body[:200])


# ── The books, recomputed straight from the rows ─────────────────────────────


@dataclass(frozen=True, slots=True)
class Straight:
    """A period's accounts per party, summed from its raw rows in every
    journal — independent of how the close groups them."""

    customers: dict[int, Decimal]
    providers: dict[int, Decimal]
    reserves: dict[int, Decimal]
    platform: Decimal
    lines: int


async def _straight(db: Database, period: date) -> Straight:
    rows: list[LedgerEntry | ReservationEntry | SettlementEntry] = [
        *await LedgerEntry.objects.using(db).filter(period_start=period).all(),
        *await ReservationEntry.objects.using(db).filter(period_start=period).all(),
        *await SettlementEntry.objects.using(db).filter(period_start=period).all(),
    ]
    sums: dict[tuple[LedgerAccount, int | None], list[Decimal]] = {}
    for row in rows:
        credit_normal = row.account in (
            LedgerAccount.PROVIDER_PAYABLE,
            LedgerAccount.PLATFORM_REVENUE,
            LedgerAccount.DISPUTE_RESERVE,
        )
        grows = (row.side is LedgerSide.CREDIT) == credit_normal
        sums.setdefault((row.account, row.party_org_id), []).append(
            row.amount if grows else pricing_context().minus(row.amount)
        )
    nets = {key: total(values) for key, values in sums.items()}

    def by(account: LedgerAccount) -> dict[int, Decimal]:
        return {
            party: amount
            for (acc, party), amount in nets.items()
            if acc is account and party is not None
        }

    revenue = nets.get((LedgerAccount.PLATFORM_REVENUE, None), Decimal(0))
    promo = nets.get((LedgerAccount.PROMO_EXPENSE, None), Decimal(0))
    return Straight(
        by(LedgerAccount.CUSTOMER_RECEIVABLE),
        by(LedgerAccount.PROVIDER_PAYABLE),
        by(LedgerAccount.DISPUTE_RESERVE),
        _sub(revenue, promo),
        len(rows),
    )


async def _statements(
    db: Database, period: date
) -> dict[tuple[StatementView, int | None], tuple[Statement, list[StatementLine]]]:
    closed = (
        await SettlementPeriod.objects.using(db)
        .filter(currency=USD, period_start=period)
        .first()
    )
    if closed is None:
        return {}
    out: dict[
        tuple[StatementView, int | None], tuple[Statement, list[StatementLine]]
    ] = {}
    for s in await Statement.objects.using(db).filter(period_id=closed.id).all():
        lines = (
            await StatementLine.objects.using(db)
            .filter(statement_id=s.id)
            .order_by("id")
            .all()
        )
        out[(s.view, s.party_org_id)] = (s, lines)
    return out


def _lines_of(
    stated: dict, view: StatementView, party: int | None
) -> list[StatementLine]:
    entry = stated.get((view, party))
    return [] if entry is None else entry[1]


def _sum_lines(
    lines: list[StatementLine],
    category: StatementCategory,
    *,
    adjustment: bool | None = None,
    source: StatementSource | None = None,
) -> Decimal:
    return total(
        line.amount
        for line in lines
        if line.category is category
        and (adjustment is None or line.adjustment is adjustment)
        and (source is None or line.source is source)
    )


def _reconciles(stated: dict, straight: Straight) -> list[str]:
    """Where the issued statements differ from the straight sums, and
    whether the parties sum to zero."""
    found: list[str] = []
    for org, amount in straight.customers.items():
        entry = stated.get((StatementView.CUSTOMER_INVOICE, org))
        if entry is None or entry[0].total != amount:
            found.append(f"customer {org}: {entry and entry[0].total} != {amount}")
    for org, amount in straight.providers.items():
        entry = stated.get((StatementView.PROVIDER_SETTLEMENT, org))
        if entry is None or entry[0].total != amount:
            found.append(f"provider {org}: {entry and entry[0].total} != {amount}")
    platform = stated.get((StatementView.PLATFORM_BOOK, None))
    if platform is None or platform[0].total != straight.platform:
        found.append(
            f"platform: {platform and platform[0].total} != {straight.platform}"
        )
    for (view, party), (statement, lines) in stated.items():
        stated_total = total(line.amount for line in lines if not line.memo)
        if stated_total != statement.total:
            found.append(
                f"{view.value} {party}: lines {stated_total} != {statement.total}"
            )
    zero = _sub(
        _sub(
            _sub(
                total(straight.customers.values()), total(straight.providers.values())
            ),
            total(straight.reserves.values()),
        ),
        straight.platform,
    )
    if zero != 0:
        found.append(f"the parties sum to {zero}")
    return found


# ── Fixture 3 with reserves, and the close of P ──────────────────────────────


async def _late_report(w: World, uid: str, generation: str, tokens_out: int):
    db = Database(DB_URL, max_size=2)
    await db.connect()
    try:
        globex = await Provider.objects.using(db).filter(slug="globex").first()
        return await ingest_provider_report(
            globex,
            ProviderReport(
                uid, generation, {"tokens_in": 10_000, "tokens_out": tokens_out}
            ),
            enqueue_rating=_no_enqueue,
            engine=MeterEngine(db),
            db=db,
        )
    finally:
        await db.disconnect()


async def _no_enqueue(_request_id: int) -> None:
    """A verb run in process whose rating is not wanted (or never enqueued)."""


async def _deadlines(db: Database) -> datetime:
    rows = await RequestSnapshot.objects.using(db).order_by("-report_due_at").first()
    return utc_now() if rows is None else rows.report_due_at


async def _close(period: date) -> ClosedPeriod:
    db = Database(DB_URL, max_size=2)
    await db.connect()
    try:
        return await close_period(USD, period, by=None, db=db)
    finally:
        await db.disconnect()


async def _p_checks(w: World) -> tuple[Decimal, Decimal]:
    """The first close's books. Answers (the reserve globex holds for P,
    what it is owed under the reserve contract in P)."""
    db = Database(DB_URL, max_size=2)
    await db.connect()
    try:
        stated = await _statements(db, w.period)
        straight = await _straight(db, w.period)
        found = _reconciles(stated, straight)
        check(
            "the period's statements are its lines: every customer's invoice, "
            "provider's settlement and the platform's book equals its account "
            "summed straight from the rows, and the parties sum to zero",
            found == [] and bool(straight.customers) and bool(straight.providers),
            "; ".join(found),
        )
        owed_rows = [
            *await LedgerEntry.objects.using(db)
            .filter(
                period_start=w.period,
                account=LedgerAccount.PROVIDER_PAYABLE,
                contract_id=w.reserve_contract,
            )
            .all(),
            *await ReservationEntry.objects.using(db)
            .filter(
                period_start=w.period,
                account=LedgerAccount.PROVIDER_PAYABLE,
                contract_id=w.reserve_contract,
            )
            .all(),
        ]
        owed = total(
            r.amount
            if r.side is LedgerSide.CREDIT
            else pricing_context().minus(r.amount)
            for r in owed_rows
        )
        expected = quantize_for_ledger(pricing_context().multiply(owed, Decimal("0.1")))
        holds = (
            await SettlementEntry.objects.using(db)
            .filter(kind=SettlementKind.RESERVE_HOLD, reserve_period=w.period)
            .all()
        )
        held = total(
            h.amount for h in holds if h.account is LedgerAccount.DISPUTE_RESERVE
        )
        globex = _lines_of(stated, StatementView.PROVIDER_SETTLEMENT, w.globex_org)
        check(
            "globex's reserve for P is 10 % of what it is owed under the reserve "
            "contract, rounded once — a posting from its payable to "
            "dispute_reserve, on its settlement as reserve_held",
            owed == OWED_UNDER_RESERVE
            and held == _d("0.1146615")
            and held == expected
            and len({h.contract_id for h in holds}) == 1
            and _sum_lines(globex, StatementCategory.RESERVE_HELD)
            == pricing_context().minus(expected)
            and _sum_lines(globex, StatementCategory.RESERVE_BALANCE) == expected,
            f"owed {owed} held {held} expected {expected}",
        )
        initech = _lines_of(stated, StatementView.CUSTOMER_INVOICE, w.initech)
        umbrella = _lines_of(stated, StatementView.CUSTOMER_INVOICE, w.umbrella)
        check(
            "initech's invoice shows its promotions as discounts, each by who "
            "funds it; globex's settlement carries the one it funded and, as a "
            "memo, the one the platform funded; the platform's book the expense",
            _sum_lines(initech, StatementCategory.DISCOUNT_PLATFORM) < 0
            and _sum_lines(initech, StatementCategory.DISCOUNT_PROVIDER) < 0
            and _sum_lines(globex, StatementCategory.DISCOUNT_PROVIDER)
            == _sum_lines(initech, StatementCategory.DISCOUNT_PROVIDER)
            and _sum_lines(globex, StatementCategory.DISCOUNT_PLATFORM)
            == pricing_context().minus(
                _sum_lines(initech, StatementCategory.DISCOUNT_PLATFORM)
            )
            and _sum_lines(
                _lines_of(stated, StatementView.PLATFORM_BOOK, None),
                StatementCategory.PROMO_EXPENSE,
            )
            < 0,
            str([(x.category.value, x.amount) for x in initech]),
        )
        seat = _sum_lines(
            umbrella, StatementCategory.LIST, source=StatementSource.RESERVATION
        )
        check(
            "the reservation's seat-hours are on umbrella's invoice and globex's "
            "settlement (the reservation journal, stated beside the requests)",
            seat > 0
            and _sum_lines(
                globex, StatementCategory.PAYABLE, source=StatementSource.RESERVATION
            )
            > 0
            and stated[(StatementView.CUSTOMER_INVOICE, w.umbrella)][0].reservations
            == 1,
            f"seat {seat}",
        )
        check(
            "the accepted dispute's credit is on both: umbrella −0.005, globex −0.005",
            _sum_lines(umbrella, StatementCategory.ISSUE_CREDIT) == _d("-0.005")
            and _sum_lines(globex, StatementCategory.ISSUE_CREDIT) == _d("-0.005"),
            str([(x.category.value, x.amount) for x in umbrella]),
        )
        check(
            "the batch's items are requests on initech's invoice; nothing in P "
            "is an adjustment (the re-rating before the deadline is inside P)",
            # Exactly five: the seed's one llama sale to initech (acme's) and
            # the month tour's promo, funded and the two batch items (globex's).
            stated[(StatementView.CUSTOMER_INVOICE, w.initech)][0].requests == 5
            and not any(x.adjustment for (_s, lines) in stated.values() for x in lines),
            str(stated[(StatementView.CUSTOMER_INVOICE, w.initech)][0].requests),
        )
        return held, owed
    finally:
        await db.disconnect()


async def _immutable(w: World) -> None:
    """A closed period's rows refuse UPDATE and DELETE from any writer."""
    db = Database(DB_URL, max_size=1)
    await db.connect()
    try:
        closed = (
            await SettlementPeriod.objects.using(db)
            .filter(currency=USD, period_start=w.period)
            .first()
        )
        statement = (
            await Statement.objects.using(db).filter(period_id=closed.id).first()
        )
        line = (
            await StatementLine.objects.using(db)
            .filter(statement_id=statement.id)
            .first()
        )
        posting = await SettlementEntry.objects.using(db).first()
        for table, row_id, sql in (
            (
                "mkt_statement_lines",
                line.id,
                "UPDATE mkt_statement_lines SET amount = 0 WHERE id = $1",
            ),
            (
                "mkt_statement_lines",
                line.id,
                "DELETE FROM mkt_statement_lines WHERE id = $1",
            ),
            (
                "mkt_statements",
                statement.id,
                "UPDATE mkt_statements SET total = 0 WHERE id = $1",
            ),
            (
                "mkt_settlement_periods",
                closed.id,
                "UPDATE mkt_settlement_periods SET receivable = 0 WHERE id = $1",
            ),
            (
                "mkt_settlement_entries",
                posting.id,
                "DELETE FROM mkt_settlement_entries WHERE id = $1",
            ),
        ):
            refused: DatabaseError | None = None
            try:
                await db.execute(sql, row_id)
            except DatabaseError as exc:
                refused = exc
            check(
                f"the database refuses {sql.split()[0]} on {table} (23001)",
                refused is not None and refused.sqlstate == "23001",
                repr(refused),
            )
    finally:
        await db.disconnect()


async def _tamper(w: World, add: Decimal) -> None:
    """Move one statement line's amount by ``add`` with the table's triggers
    off — what only a restore or a hand session can do."""
    db = Database(DB_URL, max_size=1)
    await db.connect()
    try:
        closed = (
            await SettlementPeriod.objects.using(db)
            .filter(currency=USD, period_start=w.period)
            .first()
        )
        statement = (
            await Statement.objects.using(db)
            .filter(period_id=closed.id, view=StatementView.PLATFORM_BOOK)
            .first()
        )
        line = (
            await StatementLine.objects.using(db)
            .filter(statement_id=statement.id)
            .order_by("id")
            .first()
        )
        async with db.transaction():
            await db.execute("ALTER TABLE mkt_statement_lines DISABLE TRIGGER USER")
            await db.execute(
                "UPDATE mkt_statement_lines SET amount = amount + $1 WHERE id = $2",
                add,
                line.id,
            )
            await db.execute("ALTER TABLE mkt_statement_lines ENABLE TRIGGER USER")
    finally:
        await db.disconnect()


async def _period_findings(period: date) -> list[str]:
    db = Database(DB_URL, max_size=1)
    await db.connect()
    try:
        row = (
            await SettlementPeriod.objects.using(db)
            .filter(currency=USD, period_start=period)
            .first()
        )
        return ["not closed"] if row is None else await reconcile(row, db)
    finally:
        await db.disconnect()


async def _provider_org(slug: str) -> int:
    """The organization a seeded provider sells as."""
    db = Database(DB_URL, max_size=1)
    await db.connect()
    try:
        provider = await Provider.objects.using(db).filter(slug=slug).first()
        return 0 if provider is None else provider.org_id
    finally:
        await db.disconnect()


def fixture_3_tour(w: World) -> tuple[Decimal, dict]:
    """Fixture 3 with reserves, then the close of P. Answers globex's reserve
    for P and P's statements as issued."""
    print("\n── fixture 3 with reserves; the close of P ──")
    late = w.uids["late"]

    async def finalize_and_report() -> tuple[object, object]:
        db = Database(DB_URL, max_size=2)
        await db.connect()
        try:
            await finalize_due_usage(engine=MeterEngine(db), db=db)
        finally:
            await db.disconnect()
        return (
            await _late_report(w, late, "settle-late-1", 2_700),
            await _late_report(w, late, "settle-late-1", 2_700),
        )

    async def last_deadline() -> datetime:
        db = Database(DB_URL, max_size=1)
        await db.connect()
        try:
            return await _deadlines(db)
        finally:
            await db.disconnect()

    target = max(period_end(w.period), asyncio.run(last_deadline())) + ONE_SECOND
    with shifted_wall_clock() as clock:
        clock.advance_past(target)
        taken, again = asyncio.run(finalize_and_report())
        w.opened["late"] = clock.now()
        view = _request_view(w, w.uma_key, late)
        check(
            "fixture 3: globex's report after the deadline opens an issue; the "
            "invoice is unchanged (0.072) until it is accepted",
            taken.outcome is ReportOutcome.ISSUE_OPENED
            and taken.issue is not None
            and again.outcome is ReportOutcome.DUPLICATE
            and _net(view) == _d("0.072")
            and [field(i, "state", str) for i in objs(view, "issues")] == ["open"],
            f"{taken.outcome} {str(view)[:400]}",
        )
        w.issues["late"] = "" if taken.issue is None else taken.issue.uid
        r = w.admin.post(
            "/api/settlement/close", {"period": period_label(w.period), "currency": USD}
        )
        check(
            "over HTTP the server, on the real clock, refuses to close a period "
            "that has not ended (409)",
            is_unified(r, 409),
            r.body[:200],
        )
        r = w.uma.post(
            "/api/settlement/close", {"period": period_label(w.period), "currency": USD}
        )
        check("a customer closes no period (403)", is_unified(r, 403), r.body[:200])
        r = w.admin.post(
            "/api/settlement/close", {"period": "2026-13", "currency": USD}
        )
        check("a period that is not YYYY-MM is 400", is_unified(r, 400), r.body[:200])
        closed = asyncio.run(_close(w.period))
        refused: CloseRefused | None = None
        try:
            asyncio.run(_close(w.period))
        except CloseRefused as exc:
            refused = exc
        check(
            "a period closes once: again is refused by name",
            refused is not None and "already closed" in str(refused),
            repr(refused),
        )
        refused = None
        try:
            asyncio.run(_close(following(w.period)))
        except CloseRefused as exc:
            refused = exc
        check(
            "the next period has not ended: refused by name",
            refused is not None and "has not ended" in str(refused),
            repr(refused),
        )
    # The parties of P: the two customers (initech, umbrella), the two
    # providers that sold in it (globex the month tour, acme the seed's llama
    # sale) and the platform's book — each once.
    acme = asyncio.run(_provider_org("acme"))
    issued = Counter((s.view, s.party_org_id) for s in closed.statements)
    check(
        "the close issued one statement per party and the platform's book",
        issued
        == Counter(
            {
                (StatementView.CUSTOMER_INVOICE, w.initech): 1,
                (StatementView.CUSTOMER_INVOICE, w.umbrella): 1,
                (StatementView.PROVIDER_SETTLEMENT, w.globex_org): 1,
                (StatementView.PROVIDER_SETTLEMENT, acme): 1,
                (StatementView.PLATFORM_BOOK, None): 1,
            }
        ),
        str([(s.view.value, s.party_org_id) for s in closed.statements]),
    )
    held, _owed = asyncio.run(_p_checks(w))
    asyncio.run(_immutable(w))
    stated = asyncio.run(_snapshot(w.period))
    ctx = DoctorContext(database_url=DB_URL)
    passing = settlement_reconciliation(ctx)[0]
    asyncio.run(_tamper(w, _d("0.01")))
    tampered = asyncio.run(_period_findings(w.period))
    failing = settlement_reconciliation(ctx)[0]
    asyncio.run(_tamper(w, _d("-0.01")))
    restored = asyncio.run(_period_findings(w.period))
    check(
        "the doctor reconciles the closed period (PASS); a statement line moved "
        "with the triggers off is a finding and a FAIL; put back, it passes",
        passing.status is CheckStatus.PASS
        and failing.status is CheckStatus.FAIL
        and tampered != []
        and restored == [],
        f"{passing.status} {failing.status} {tampered} {restored}",
    )
    statements = objs(w.uma.get("/api/statements").expect(200), "statements")
    check(
        "umbrella lists its invoice for P over HTTP",
        [field(s, "view", str) for s in statements] == ["customer_invoice"]
        and field(statements[0], "period", str) == period_label(w.period),
        str(statements),
    )
    return held, stated


async def _snapshot(period: date) -> dict:
    """P's statements as rows, to compare later."""
    db = Database(DB_URL, max_size=1)
    await db.connect()
    try:
        stated = await _statements(db, period)
        return {
            key: (
                statement.total,
                [(x.id, x.category, x.amount, x.quantity) for x in lines],
            )
            for key, (statement, lines) in stated.items()
        }
    finally:
        await db.disconnect()


# ── A correction after the close; the reserve held, then applied ────────────


def correction_tour(w: World, held: Decimal, stated_p: dict) -> None:
    print("\n── a correction after the close lands in the next period ──")
    late = w.uids["late"]
    # The issue was opened in process on the clock moved past P's end; the
    # server decides it on that same clock (on the real one its decision would
    # start before the open state, and the issue's ledger refuses time going
    # backwards). The operator signs in on it: a session from the real clock
    # may have aged out by then.
    with shifted_wall_clock(w.runner) as clock:
        clock.advance_past(w.opened["late"])
        admin = sign_in(w.base, "admin", ADMIN_PASSWORD)
        r = admin.post(
            f"/api/issues/{w.issues['late']}/accept", {"note": "the report is right"}
        )
        check(
            "the operator accepts the late report (the server past P's end, P closed)",
            field(r.expect(200), "state", str) == "accepted",
            r.body[:300],
        )
        check("the re-rating is written", asyncio.run(_rated([late], ratings=2)))
    view = _request_view(w, w.uma_key, late)
    check(
        "the customer now owes 0.0705 on the request (0.03 + 2,700 × 15 / 1M)",
        _net(view) == _d("0.0705"),
        str(view)[:300],
    )
    nxt = following(w.period)
    lines = asyncio.run(_request_lines(late))
    rerating = [x for x in lines if x.rating_id == max(y.rating_id for y in lines)]
    check(
        "the re-rating — reversal bundle and new lines — is posted in P+1, "
        "marked adjustment; P keeps only the first rating's lines",
        all(x.period_start == nxt and x.adjustment for x in rerating)
        and all(x.period_start == w.period for x in lines if x not in rerating),
        str([(x.period_start, x.adjustment) for x in lines]),
    )
    check(
        "P's statements did not move and still reconcile",
        asyncio.run(_snapshot(w.period)) == stated_p
        and asyncio.run(_period_findings(w.period)) == [],
    )
    r = w.uma.post(
        "/api/v1/issues",
        {
            "subject": "request",
            "id": late,
            "kind": "quality",
            "detail": "slow answer; asking for a gesture",
        },
    )
    check(
        "umbrella opens a quality issue on the P request while P's window is "
        "open (201)",
        r.status == 201,
        r.body[:200],
    )
    w.issues["hold"] = field(r.expect(201), "id", str)
    with shifted_wall_clock() as clock:
        clock.advance_past(period_end(nxt) + ONE_SECOND)
        second = asyncio.run(_close(nxt))
    check(
        "at P+1's close the open issue on P holds P's reserve: nothing of it "
        "is applied or released, and nothing is held for P+1 (globex owes back)",
        not any(m.reserve_period == w.period for m in second.moves)
        and not any(
            m.kind is SettlementKind.RESERVE_HOLD and m.provider_org_id == w.globex_org
            for m in second.moves
        ),
        str(second.moves),
    )
    asyncio.run(_p1_checks(w, nxt))
    r = w.uma.post(
        "/api/v1/issues",
        {"subject": "request", "id": late, "kind": "quality", "detail": "again"},
    )
    check(
        "P+1 closed, so P's dispute window is shut: a new issue on its request is 409",
        is_unified(r, 409),
        r.body[:200],
    )
    late_again = asyncio.run(_late_report_refused(w, w.uids["rerated"]))
    check(
        "and a provider's late report on it is refused (409 DisputeWindowClosed)",
        late_again,
    )
    r = w.uma.post(f"/api/v1/issues/{w.issues['hold']}/withdraw", {"note": "fine"})
    withdrawn = r.expect(200)
    check(
        "umbrella withdraws the quality issue (the opener's move)",
        field(withdrawn, "state", str) == "withdrawn"
        and field(objs(withdrawn, "history")[-1], "decider", str) == "opener",
        r.body[:300],
    )
    third_period = following(nxt)
    with shifted_wall_clock() as clock:
        clock.advance_past(period_end(third_period) + ONE_SECOND)
        third = asyncio.run(_close(third_period))
    applied = total(
        m.amount
        for m in third.moves
        if m.kind is SettlementKind.RESERVE_APPLIED and m.reserve_period == w.period
    )
    released = total(
        m.amount
        for m in third.moves
        if m.kind is SettlementKind.RESERVE_RELEASE and m.reserve_period == w.period
    )
    correction = _d("0.0014175")
    check(
        "at P+2's close, with no issue on P undecided, P's reserve goes back "
        "by postings: exactly 0.0014175 APPLIED — the payable correction it "
        "covers — and the rest released",
        held > correction
        and applied == correction
        and released == _sub(held, correction),
        f"held {held} applied {applied} released {released}",
    )
    asyncio.run(_p2_checks(w, third_period, applied, released))


async def _request_lines(uid: str) -> list[LedgerEntry]:
    db = Database(DB_URL, max_size=1)
    await db.connect()
    try:
        request = await InferenceRequest.objects.using(db).filter(uid=uid).first()
        return (
            await LedgerEntry.objects.using(db)
            .filter(request_id=request.id)
            .order_by("id")
            .all()
        )
    finally:
        await db.disconnect()


async def _late_report_refused(w: World, uid: str) -> bool:
    try:
        await _late_report(w, uid, "settle-too-late", 100)
    except DisputeWindowClosed:
        return True
    return False


async def _p1_checks(w: World, period: date) -> None:
    db = Database(DB_URL, max_size=1)
    await db.connect()
    try:
        stated = await _statements(db, period)
        straight = await _straight(db, period)
        found = _reconciles(stated, straight)
        umbrella = _lines_of(stated, StatementView.CUSTOMER_INVOICE, w.umbrella)
        globex = _lines_of(stated, StatementView.PROVIDER_SETTLEMENT, w.globex_org)
        check(
            "P+1's statements carry the correction as adjustments: umbrella is "
            "credited 0.0015 on its list, globex's payable goes down 0.0014175, "
            "and the period reconciles to zero",
            found == []
            and _sum_lines(umbrella, StatementCategory.LIST, adjustment=True)
            == _d("-0.0015")
            and stated[(StatementView.CUSTOMER_INVOICE, w.umbrella)][0].total
            == _d("-0.0015")
            and _sum_lines(globex, StatementCategory.PAYABLE, adjustment=True)
            == _d("-0.0014175"),
            f"{found} {[(x.category.value, x.adjustment, x.amount) for x in umbrella]} "
            f"{[(x.category.value, x.adjustment, x.amount) for x in globex]}",
        )
    finally:
        await db.disconnect()


async def _p2_checks(
    w: World, period: date, applied: Decimal, released: Decimal
) -> None:
    db = Database(DB_URL, max_size=1)
    await db.connect()
    try:
        stated = await _statements(db, period)
        straight = await _straight(db, period)
        found = _reconciles(stated, straight)
        globex = _lines_of(stated, StatementView.PROVIDER_SETTLEMENT, w.globex_org)
        balance = total(
            (
                e.amount
                if e.side is LedgerSide.CREDIT
                else pricing_context().minus(e.amount)
            )
            for e in await SettlementEntry.objects.using(db)
            .filter(
                account=LedgerAccount.DISPUTE_RESERVE,
                reserve_period=w.period,
                party_org_id=w.globex_org,
            )
            .all()
        )
        check(
            "P+2's settlement for globex shows the reserve applied and released, "
            "adjustments of P; its reserve for P is now zero; the period "
            "reconciles, and every posting balances",
            found == []
            and _sum_lines(globex, StatementCategory.RESERVE_APPLIED) == applied
            and _sum_lines(globex, StatementCategory.RESERVE_RELEASED) == released
            and balance == 0
            and await unbalanced_groups(SettlementEntry, db) == [],
            f"{found} {[(x.category.value, x.amount) for x in globex]} {balance}",
        )
    finally:
        await db.disconnect()


# ── Issues: the SLA timer, the parties' announcements, disclosure ────────────


def sla_tour(w: World) -> None:
    print("\n── the answer deadline, announcements, disclosure ──")
    uid = _accept(w, w.uma_key, "sla")
    _trailer(w, uid, 1_000, 100)
    asyncio.run(_rated([uid]))
    r = w.uma.post(
        "/api/v1/issues",
        {
            "subject": "request",
            "id": uid,
            "kind": "usage_dispute",
            "detail": "no answer will come",
        },
    )
    issue = r.expect(201)
    w.issues["sla"] = field(issue, "id", str)
    respond_by = datetime.fromisoformat(field(issue, "respond_by", str))
    with shifted_wall_clock() as clock:
        clock.advance_past(respond_by)
        run = asyncio.run(_escalate())
    view = w.gil.get(f"/api/v1/issues/{w.issues['sla']}").expect(200)
    history = objs(view, "history")
    check(
        "the SLA timer escalates an unanswered issue past its deadline: the "
        "timer's move, readable by both parties",
        w.issues["sla"] in run
        and field(view, "state", str) == "escalated"
        and field(history[-1], "decider", str) == IssueDecider.TIMER.value,
        f"{run} {history}",
    )
    r = w.gil.post(f"/api/v1/issues/{w.issues['sla']}/answer", {"note": "late"})
    check(
        "an escalated issue is not answered any more (403: no such move)",
        is_unified(r, 403),
        r.body[:200],
    )
    announced = asyncio.run(_announced(w, w.issues["sla"]))
    check(
        "every state the issue entered is announced to both parties' endpoints "
        "(issue.open, issue.escalated), once each — one outbox row per "
        "(endpoint, state), none to another endpoint",
        announced
        == Counter(
            {
                (w.umbrella, "issue.open"): 1,
                (w.umbrella, "issue.escalated"): 1,
                (w.globex_org, "issue.open"): 1,
                (w.globex_org, "issue.escalated"): 1,
            }
        ),
        str(announced),
    )
    delivered, stated = asyncio.run(_statement_events(w))
    check(
        "every statement of a party with an endpoint is announced to that "
        "party exactly once (statement.issued, one outbox row per statement), "
        "never to another: umbrella's two invoices (P, and P+1's correction) "
        "and globex's three settlements",
        delivered == stated
        and all(n == 1 for n in delivered.values())
        and sum(1 for org, _ in stated if org == w.umbrella) == 2
        and sum(1 for org, _ in stated if org == w.globex_org) == 3,
        f"delivered {delivered} stated {stated}",
    )
    _disclosure(w)


def escalation_backlog_tour(w: World) -> None:
    """The SLA timer pages the issues still open, not every issue whose
    deadline passed: more than a page of decided issues past their deadlines
    must not hide the one open issue behind them."""
    print("\n── the SLA timer past a page of decided overdue issues ──")
    uid = _accept(w, w.uma_key, "sla-backlog")
    _trailer(w, uid, 1_000, 100)
    asyncio.run(_rated([uid]))
    decided, waiting, run = asyncio.run(_escalation_backlog(w, uid))
    check(
        f"{ESCALATION_BATCH + 1} withdrawn issues past their deadline (more "
        "than a page of the timer's read) do not hide the one still open: the "
        "timer escalates exactly it and nothing else",
        decided == ESCALATION_BATCH + 1
        and run.escalated == (waiting,)
        and run.failed == ()
        and not run.more,
        f"decided {decided} escalated {run.escalated} failed {run.failed}",
    )


async def _escalation_backlog(w: World, uid: str) -> tuple[int, str, EscalationRun]:
    db = Database(DB_URL, max_size=2)
    await db.connect()
    try:
        buyer = Actor(w.umbrella, None)
        ref = SubjectRef(IssueSubject.REQUEST, uid)
        decided = 0
        for n in range(ESCALATION_BATCH + 1):
            opened = await open_party_issue(
                ref,
                actor=buyer,
                kind=IssueKind.USAGE_DISPUTE,
                detail=f"backlog {n}",
                amount_claimed=None,
                db=db,
            )
            view = await withdraw_issue(opened.uid, buyer, "settled", db=db)
            decided += view.state is IssueState.WITHDRAWN
        waiting = await open_party_issue(
            ref,
            actor=buyer,
            kind=IssueKind.USAGE_DISPUTE,
            detail="the one nobody answered",
            amount_claimed=None,
            db=db,
        )
        with shifted_wall_clock() as clock:
            clock.advance_past(waiting.respond_by or utc_now())
            run = await escalate_overdue(db=db)
        return decided, waiting.uid, run
    finally:
        await db.disconnect()


def unrated_issue_tour(w: World) -> None:
    """An issue opened on a request before it is rated has no period frozen
    on it; once the request is stated, the issue is about that period — it
    holds the provider's reserve for it while undecided, and says so."""
    print("\n── an issue opened before its request is rated ──")
    uid = _accept(w, w.uma_key, "unrated")
    r = w.uma.post(
        "/api/v1/issues",
        {
            "subject": "request",
            "id": uid,
            "kind": "quality",
            "detail": "opened before any usage came in",
        },
    )
    opened = r.expect(201)
    check(
        "the customer opens a quality issue on its unrated request (201), no "
        "period stated yet",
        nullable(opened, "period", str) is None,
        r.body[:300],
    )
    issue_uid = field(opened, "id", str)
    _trailer(w, uid, 1_000, 100)
    asyncio.run(_rated([uid]))
    held, stated = asyncio.run(_unsettled_for(w, uid))
    view = w.gil.get(f"/api/v1/issues/{issue_uid}").expect(200)
    withdrawn = w.uma.post(f"/api/v1/issues/{issue_uid}/withdraw", {"note": "fine"})
    after, _ = asyncio.run(_unsettled_for(w, uid))
    check(
        "once rated, the issue is about the period the request was first "
        "stated in: the provider's reserve for that period counts it as "
        "undecided (one more than after it is withdrawn), and it reads that "
        "period",
        stated is not None
        and held - after == 1
        and withdrawn.status == 200
        and nullable(view, "period", str) == period_label(stated),
        f"held {held} after {after} stated {stated} view {str(view)[:300]}",
    )


async def _unsettled_for(w: World, uid: str) -> tuple[int, date | None]:
    """How many undecided issues hold globex's reserve for the period
    ``uid`` was first stated in, and that period."""
    db = Database(DB_URL, max_size=1)
    await db.connect()
    try:
        request = await InferenceRequest.objects.using(db).filter(uid=uid).first()
        first = (
            await LedgerEntry.objects.using(db)
            .filter(request_id=request.id)
            .order_by("period_start")
            .first()
        )
        if first is None:
            return 0, None
        return (
            await unsettled_on(w.globex_org, USD, first.period_start, db),
            first.period_start,
        )
    finally:
        await db.disconnect()


async def _escalate() -> tuple[str, ...]:
    db = Database(DB_URL, max_size=2)
    await db.connect()
    try:
        return (await escalate_overdue(db=db)).escalated
    finally:
        await db.disconnect()


async def _announced(w: World, issue_uid: str) -> Counter[tuple[int, str]]:
    """Every outbox row announcing ``issue_uid``, counted per (the endpoint's
    organization, event): a duplicate or a row to another organization's
    endpoint shows as a count, never collapses."""
    db = Database(DB_URL, max_size=1)
    await db.connect()
    try:
        rows = (
            await WebhookDelivery.objects.using(db)
            .filter(event_id__startswith=f"{issue_uid}.")
            .all()
        )
        return Counter((w.endpoints.get(r.endpoint_id, 0), r.event_type) for r in rows)
    finally:
        await db.disconnect()


async def _statement_events(
    w: World,
) -> tuple[Counter[tuple[int, str]], Counter[tuple[int, str]]]:
    """The ``statement.issued`` outbox rows counted per (endpoint's
    organization, event id), and what they must be: one per statement whose
    party has an endpoint, under the statement's event id."""
    db = Database(DB_URL, max_size=1)
    await db.connect()
    try:
        rows = (
            await WebhookDelivery.objects.using(db)
            .filter(event_type="statement.issued")
            .all()
        )
        delivered = Counter(
            (w.endpoints.get(row.endpoint_id, 0), row.event_id) for row in rows
        )
        hooked = set(w.endpoints.values())
        stated = Counter(
            (s.party_org_id, f"{s.uid}.issued")
            for s in await Statement.objects.using(db).all()
            if s.party_org_id in hooked
        )
        return delivered, stated
    finally:
        await db.disconnect()


def _disclosure(w: World) -> None:
    mine = objs(w.cara.get("/api/statements").expect(200), "statements")
    theirs = objs(w.uma.get("/api/statements").expect(200), "statements")
    settled = objs(w.gil.get("/api/statements").expect(200), "statements")
    check(
        "each organization lists only its own statements: initech's and "
        "umbrella's invoices, globex's settlements",
        {field(s, "view", str) for s in mine} == {"customer_invoice"}
        and {field(s, "view", str) for s in settled} == {"provider_settlement"}
        and not {field(s, "id", str) for s in mine}
        & {field(s, "id", str) for s in theirs},
        f"{mine} {settled}",
    )
    other = field(theirs[0], "id", str) if theirs else ""
    r = w.cara.get(f"/api/statements/{other}")
    check("umbrella's invoice is a 404 to initech", is_unified(r, 404), r.body[:200])
    r = w.gil.get(f"/api/statements/{other}")
    check("and to globex, whose sales it lists", is_unified(r, 404), r.body[:200])
    r = w.uma.get(f"/api/statements/{other}")
    lines = objs(r.expect(200), "lines")
    check("umbrella reads it, with its lines", bool(lines), r.body[:200])
    theirs_line = field(lines[0], "id", int)
    never = 999_999_999
    answers = {
        line_id: w.cara.post(
            "/api/v1/issues",
            {
                "subject": "statement_line",
                "id": str(line_id),
                "kind": "statement_error",
                "detail": "probe",
            },
        )
        for line_id in (theirs_line, never)
    }
    details = {
        line_id: a.field("detail", str).replace(str(line_id), "N")
        for line_id, a in answers.items()
    }
    check(
        "an issue on another organization's statement line and on a line that "
        "does not exist are the same 404 in the same words (line ids are "
        "sequential: no existence oracle)",
        all(is_unified(a, 404) for a in answers.values())
        and details[theirs_line] == details[never],
        str({k: (a.status, a.body[:160]) for k, a in answers.items()}),
    )
    r = w.uma.get("/api/settlement/periods")
    check("the closed periods are the operator's (403)", is_unified(r, 403), r.body)
    periods = objs(w.admin.get("/api/settlement/periods").expect(200), "periods")
    one = [
        w.admin.get(
            f"/api/settlement/periods/{field(p, 'period', str)}"
            f"/{field(p, 'currency', str)}"
        )
        for p in periods
    ]
    check(
        "the operator lists three closed periods — a list, no recomputation "
        "(no findings on it) — and reads each one reconciled on demand, with no "
        "finding",
        len(periods) == 3
        and all("findings" not in p for p in periods)
        and all(strs(x.expect(200), "findings") == [] for x in one),
        f"{str(periods)[:300]} {[x.body[:120] for x in one]}",
    )
    r = w.admin.get("/api/settlement/periods/1999-01/USD")
    check("a period never closed is 404", is_unified(r, 404), r.body[:200])
    r = w.admin.get("/api/settlement/periods/1999-13/USD")
    check("a label that is not YYYY-MM is 400", is_unified(r, 400), r.body[:200])
    r = w.uma.get(f"/api/settlement/periods/{period_label(w.period)}/USD")
    check("one period is the operator's too (403)", is_unified(r, 403), r.body)
    listed = {
        field(i, "id", str)
        for i in objs(w.cara.get("/api/v1/issues").expect(200), "issues")
    }
    check(
        "initech lists none of umbrella's issues",
        not listed & {w.issues["dispute"], w.issues["late"], w.issues["sla"]},
        str(listed),
    )
    r = w.cara.get(f"/api/v1/issues/{w.issues['sla']}")
    check("umbrella's issue is a 404 to initech", is_unified(r, 404), r.body[:200])
    party = objs(w.gil.get(f"/api/v1/issues/{w.issues['sla']}").expect(200), "history")
    queued = [
        objs(i, "history")
        for i in objs(w.admin.get("/api/issues").expect(200), "issues")
        if field(i, "id", str) == w.issues["sla"]
    ]
    check(
        "a party reads an issue's history without the accounts that set each "
        "state (the counterparty's user ids); the operator's queue names them",
        bool(party)
        and all("set_by" not in h for h in party)
        and len(queued) == 1
        and bool(queued[0])
        and all("set_by" in h for h in queued[0]),
        f"{party} {queued}",
    )
    r = w.pat.get(f"/api/v1/issues/{w.issues['sla']}")
    check("and to acme, which did not sell the request", is_unified(r, 404), r.body)
    r = w.cara.post(f"/api/v1/issues/{w.issues['sla']}/withdraw", {"note": "x"})
    check("initech moves none of them (404)", is_unified(r, 404), r.body[:200])
    gil_sees = {
        field(i, "id", str)
        for i in objs(w.gil.get("/api/v1/issues").expect(200), "issues")
    }
    check(
        "globex lists the issues on its sales",
        {w.issues["dispute"], w.issues["late"], w.issues["sla"]} <= gil_sees,
        str(gil_sees),
    )


# ── Races: two decisions at once ─────────────────────────────────────────────

type _RaceResult = IssueView
type _Work = Callable[[], Coroutine[None, None, _RaceResult]]


def race_issues(w: World) -> list[tuple[str, str]]:
    """Two fresh disputed requests per race, rated in the open period."""
    print("\n── issues for the decision races ──")
    made: list[tuple[str, str]] = []
    for i in range(2 * RACE_ROUNDS):
        uid = _accept(w, w.uma_key, f"race{i}", tokens_in=1_000)
        _trailer(w, uid, 1_000, 100)
        made.append((uid, ""))
    asyncio.run(_rated([uid for uid, _ in made]))
    out: list[tuple[str, str]] = []
    for uid, _ in made:
        r = w.uma.post(
            "/api/v1/issues",
            {
                "subject": "request",
                "id": uid,
                "kind": "usage_dispute",
                "detail": "race",
                "amount_claimed": "0.001",
            },
        )
        out.append((uid, field(r.expect(201), "id", str)))
    return out


async def race_checks(w: World, issues: list[tuple[str, str]]) -> None:
    """Accept-with-credit against withdraw, and accept against reject, each
    in flight at once behind the request's held lock (the shared harness),
    judged by outcome: one decision, a credit at most once, a linear
    history."""
    print("\n── races: two decisions of one issue at once ──")
    db = Database(DB_URL, max_size=4)
    locker = Database(DB_URL, max_size=2)
    await db.connect()
    await locker.connect()
    engine = MeterEngine(db)

    def accept(uid: str) -> _Work:
        async def work() -> IssueView:
            return await accept_issue(
                uid,
                by=None,
                note="race",
                enqueue_rating=_no_enqueue,
                engine=engine,
                db=db,
                effect=Acceptance(credit=_d("0.001"), funded_by=FundedBy.PROVIDER),
            )

        return work

    def withdraw(uid: str) -> _Work:
        async def work() -> IssueView:
            return await withdraw_issue(uid, Actor(w.umbrella, None), "race", db=db)

        return work

    def reject(uid: str) -> _Work:
        async def work() -> IssueView:
            return await reject_issue(uid, by=None, note="race", db=db)

        return work

    failures: list[str] = []
    try:
        for index, (request_uid, issue_uid) in enumerate(issues):
            other = withdraw if index < RACE_ROUNDS else reject
            request = (
                await InferenceRequest.objects.using(db).filter(uid=request_uid).first()
            )
            pair, overlap = await _held_race(
                locker,
                db,
                request.id,
                ("accept", accept(issue_uid)),
                ("other", other(issue_uid)),
            )
            won = [x for x in pair if isinstance(x.result, IssueView)]
            lost = [x for x in pair if isinstance(x.error, IssueClosed)]
            issue = await UsageIssue.objects.using(db).filter(uid=issue_uid).first()
            states = [
                s.state
                for s in await IssueStateInterval.objects.using(db)
                .filter(issue_id=issue.id)
                .order_by("valid_from", "id")
                .all()
            ]
            credits = (
                await SettlementEntry.objects.using(db)
                .filter(issue_id=issue.id)
                .count()
            )
            accepted = states[-1] is IssueState.ACCEPTED
            if not (
                overlap.overlapped
                and len(won) == 1
                and len(lost) == 1
                and len(states) == 2
                and states[0] is IssueState.OPEN
                and credits == (2 if accepted else 0)
            ):
                failures.append(
                    f"{issue_uid}: overlapped={overlap.overlapped} "
                    f"{overlap.diagnosis} won {len(won)} errors "
                    f"{[repr(x.error) for x in pair]} states {states} credits {credits}"
                )
    finally:
        await locker.disconnect()
        await db.disconnect()
    check(
        f"two decisions of one issue at once ({2 * RACE_ROUNDS} rounds: accept "
        "with a credit vs the opener's withdrawal, accept vs reject): one "
        "decides, the other is refused 'not open', the credit is posted once or "
        "never, the history is open → one final state",
        failures == [],
        "; ".join(failures),
    )


async def _held_race(
    locker: Database, db: Database, request_id: int, *works: tuple[str, _Work]
) -> tuple[list[Writer[_RaceResult]], Overlap]:
    """Race ``works`` with all of them in flight at once: ``locker`` holds
    the request's row lock (the first lock a decision takes) until every
    writer is blocked on it (``_marketplace_race``), then lets them go."""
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


@dataclass(frozen=True, slots=True)
class _Blocked:
    """A close refused over books that do not add up, and what came after."""

    refused: Unreconciled | None
    closed_while_bad: bool
    doctor: CheckResult
    later: CloseRefused | None
    closed: ClosedPeriod | None
    delivered: Counter[str]
    empty: CheckResult
    empty_label: str


async def _probe_line(db: Database, request_uid: str, add: bool) -> None:
    """Write (``add``) or remove one one-sided ledger line of a request with
    the table's own triggers off — what a restore or a hand session does."""
    request = await InferenceRequest.objects.using(db).filter(uid=request_uid).first()
    async with db.transaction():
        await db.execute("ALTER TABLE mkt_ledger_entries DISABLE TRIGGER USER")
        if add:
            await db.execute(
                "INSERT INTO mkt_ledger_entries (request_id, rating_id, "
                "usage_record_id, rate_card_price_id, contract_id, "
                "metric_code, quantity, unit_price, amount, currency, "
                "account, side, role, party_org_id, customer_org_id, "
                "provider_org_id, period_start, adjustment, created_at, "
                "updated_at) "
                "SELECT request_id, rating_id, usage_record_id, "
                "rate_card_price_id, contract_id, 'close-probe', quantity, "
                "unit_price, amount, currency, account, side, role, "
                "party_org_id, customer_org_id, provider_org_id, "
                "period_start, adjustment, created_at, updated_at FROM "
                "mkt_ledger_entries WHERE request_id = $1 ORDER BY id DESC LIMIT 1",
                request.id,
            )
        else:
            await db.execute(
                "DELETE FROM mkt_ledger_entries WHERE request_id = $1 AND "
                "metric_code = 'close-probe'",
                request.id,
            )
        await db.execute("ALTER TABLE mkt_ledger_entries ENABLE TRIGGER USER")


async def _blocked_close(w: World) -> _Blocked:
    """The next period of the book holds a line written around the verbs:
    its close is refused by name, the doctor names it, the period after
    waits; repaired, it closes and its statements are announced."""
    db = Database(DB_URL, max_size=2)
    await db.connect()
    try:
        last = await last_closed(USD, db)
        nxt = last.period_end if last is not None else w.period
        await _probe_line(db, w.uids["sla"], add=True)
        with shifted_wall_clock() as clock:
            clock.advance_past(period_end(following(nxt)) + ONE_SECOND)
            refused: Unreconciled | None = None
            try:
                await close_period(USD, nxt, by=None, db=db)
            except Unreconciled as exc:
                refused = exc
            closed_while_bad = await is_closed(USD, nxt, db)
            doctor = (
                await asyncio.to_thread(
                    settlement_close_due, DoctorContext(database_url=DB_URL)
                )
            )[0]
            later: CloseRefused | None = None
            try:
                await close_period(USD, following(nxt), by=None, db=db)
            except CloseRefused as exc:
                later = exc
            await _probe_line(db, w.uids["sla"], add=False)
            closed = await close_period(USD, nxt, by=None, db=db)
            # The period after holds no line: nothing names it but the rule
            # that periods close in order — it is the next to close.
            clock.advance_past(period_end(following(nxt)) + CLOSE_GRACE)
            empty = (
                await asyncio.to_thread(
                    settlement_close_due, DoctorContext(database_url=DB_URL)
                )
            )[0]
        uids = {f"{s.uid}.issued" for s in closed.statements}
        delivered = Counter(
            row.event_id
            for row in await WebhookDelivery.objects.using(db)
            .filter(event_type="statement.issued")
            .all()
            if row.event_id in uids
        )
        return _Blocked(
            refused,
            closed_while_bad,
            doctor,
            later,
            closed,
            delivered,
            empty,
            f"{period_label(following(nxt))} {USD}",
        )
    finally:
        await db.disconnect()


#: The close's bound in the bounded-close tour: far below the wait it is put
#: behind (a writer that never lets go of the book), so the proof is the
#: SQLSTATE, never how long the close took.
BOUNDED_CLOSE_SECONDS = 0.3


@dataclass(slots=True)
class _Bounded:
    bound: float
    cancelled: QueryCanceled | None
    closed: bool


def _close_cancelled(db: Database, period: date) -> QueryCanceled | None:
    """Run the close on the calling thread; the cancellation it raised."""
    try:
        asyncio.run(close_period(USD, period, by=None, db=db))
    except QueryCanceled as exc:
        return exc
    return None


async def _bounded_close(w: World) -> _Bounded:
    """A close behind a writer holding the book's key runs under the
    setting's bound and is cancelled by it, committing nothing."""
    locker = Database(DB_URL, max_size=2)
    db = Database(DB_URL, max_size=2)
    await locker.connect()
    await db.connect()
    try:
        last = await last_closed(USD, db)
        nxt = last.period_end if last is not None else w.period
        cancelled: QueryCanceled | None = None
        with override_setting(CLOSE_STATEMENT_TIMEOUT, BOUNDED_CLOSE_SECONDS):
            bound = close_statement_timeout()
            async with locker.transaction():
                # A writer of a line: the key held SHARED, never released
                # while the close waits for it exclusively.
                await locked_key(locker, PERIOD_LOCK, USD, shared=True)
                # The close on a thread of its own: this thread's connection
                # is the holder's, and a session never waits on its own key.
                cancelled = await asyncio.to_thread(_close_cancelled, db, nxt)
        return _Bounded(bound, cancelled, await is_closed(USD, nxt, db))
    finally:
        await db.disconnect()
        await locker.disconnect()


def bounded_close_tour(w: World) -> None:
    print("\n── a close is bounded by MARKETPLACE_CLOSE_STATEMENT_TIMEOUT ──")
    out = asyncio.run(_bounded_close(w))
    check(
        "the close reads its bound from the setting",
        out.bound == BOUNDED_CLOSE_SECONDS,
        repr(out.bound),
    )
    check(
        "a close waiting on the book's key past the bound is cancelled "
        "(QueryCanceled, 57014) and the period stays open",
        out.cancelled is not None
        and out.cancelled.sqlstate == QUERY_CANCELED_SQLSTATE
        and not out.closed,
        f"{out.cancelled!r} closed={out.closed}",
    )


def blocked_close_tour(w: World) -> None:
    print("\n── a period that does not reconcile, and the periods behind it ──")
    out = asyncio.run(_blocked_close(w))
    check(
        "a close over books that do not add up is refused Unreconciled, naming "
        "why (the parties do not sum to 0); nothing commits",
        out.refused is not None
        and any("sum to" in f for f in out.refused.findings)
        and not out.closed_while_bad,
        f"{out.refused!r} closed={out.closed_while_bad}",
    )
    check(
        "the doctor's settlement_close_due FAILs naming that period as the one "
        "every later close waits for, with its findings",
        out.doctor.status is CheckStatus.FAIL
        and "cannot close" in out.doctor.message
        and "sum to" in out.doctor.detail,
        f"{out.doctor.status} {out.doctor.message} {out.doctor.detail}",
    )
    check(
        "the period after waits for it (periods close in order), and once the "
        "line is repaired the blocked period closes",
        out.later is not None
        and "in order" in str(out.later)
        and out.closed is not None,
        f"{out.later!r} {out.closed}",
    )
    hooked = {
        f"{s.uid}.issued"
        for s in (out.closed.statements if out.closed else ())
        if s.party_org_id in set(w.endpoints.values())
    }
    check(
        "its statements are announced after the close commits, once per "
        "statement of a hooked party",
        set(out.delivered) == hooked and all(n == 1 for n in out.delivered.values()),
        f"{out.delivered} vs {hooked}",
    )
    check(
        "an ended month with no line is still the next to close: past the grace "
        "the doctor names it (next to close), not a PASS",
        out.empty.status is CheckStatus.WARN
        and f"next to close: {out.empty_label}" in out.empty.message,
        f"{out.empty.status} {out.empty.message}",
    )


# ── Races the audit found untested: the book, the clocks, the rater ──────────


type _Lock = Callable[[Database], Coroutine[None, None, None]]


async def _behind(
    locker: Database, db: Database, lock: _Lock, *works: tuple[str, _Work2]
) -> tuple[list[Writer[_Race2]], Overlap]:
    """``works`` in flight at once behind ``lock`` held on ``locker`` — a
    request's row or the book's key — each writer seen by its own backend
    waiting on the holder (``_marketplace_race``)."""
    async with locker.transaction():
        holder = await locker.query_val("SELECT pg_backend_pid()")
        await lock(locker)
        writers = [Writer(work, db, name) for name, work in works]
        overlap = await start_behind(
            locker, holder, writers, timeout_s=LOCK_WAIT_SECONDS
        )
    for writer in writers:
        await writer.joined()
    return writers, overlap


type _Race2 = (
    RatingOutcome | ClosedPeriod | FinalizeRun | ReportTaken | Ingested | TimeoutRun
)
type _Work2 = Callable[[], Coroutine[None, None, _Race2]]


def _row(request_id: int) -> _Lock:
    async def lock(locker: Database) -> None:
        await (
            InferenceRequest.objects.using(locker)
            .filter(id=request_id)
            .select_for_update()
            .first()
        )

    return lock


async def _book(locker: Database) -> None:
    await locked_key(locker, PERIOD_LOCK, USD)


async def _sale(w: World, db: Database, trailer: bool) -> InferenceRequest:
    """An umbrella request on globex's mistral, sold in process — its
    trailer taken (never enqueued: the races rate it) when ``trailer``."""
    accepted = await accept_request(
        RequestOrder(MISTRAL, "realtime", "standard", 1_000, 100, ("globex",)),
        org_id=w.umbrella,
        user_id=None,
        key_id=None,
        db=db,
    )
    if trailer:
        await ingest_usage(
            accepted.request.uid,
            UsageReport(
                UsageSource.STREAM_TRAILER, {"tokens_in": 1_000, "tokens_out": 100}
            ),
            enqueue_rating=_no_enqueue,
            db=db,
        )
    return accepted.request


@dataclass(slots=True)
class _Races:
    failures: list[str] = dataclasses.field(default_factory=list)
    seen: list[str] = dataclasses.field(default_factory=list)


async def _more_races(w: World) -> _Races:
    out = _Races()
    db = Database(DB_URL, max_size=4)
    locker = Database(DB_URL, max_size=2)
    await db.connect()
    await locker.connect()
    engine = MeterEngine(db)
    globex = await Provider.objects.using(db).filter(slug="globex").first()
    try:
        # The rater against the rater: one rating, one chain.
        for n in range(RACE_ROUNDS):
            request = await _sale(w, db, trailer=True)

            async def rate(rid: int = request.id) -> RatingOutcome:
                return await rate_request(rid, db=db)

            pair, overlap = await _behind(
                locker, db, _row(request.id), ("rater 1", rate), ("rater 2", rate)
            )
            ratings = (
                await Rating.objects.using(db).filter(request_id=request.id).count()
            )
            written = [
                x
                for x in pair
                if isinstance(x.result, RatingOutcome) and x.result.written
            ]
            if not (overlap.overlapped and ratings == 1 and len(written) == 1):
                out.failures.append(
                    f"rater/rater {n}: {overlap.diagnosis} ratings {ratings} "
                    f"written {len(written)} {[repr(x.error) for x in pair]}"
                )
        out.seen.append("rater vs rater")

        # The timeout job against the router's trailer at the deadline.
        for n in range(RACE_ROUNDS):
            request = await _sale(w, db, trailer=False)

            async def trailer_in(uid: str = request.uid) -> Ingested:
                return await ingest_usage(
                    uid,
                    UsageReport(
                        UsageSource.STREAM_TRAILER,
                        {"tokens_in": 1_000, "tokens_out": 100},
                    ),
                    enqueue_rating=_no_enqueue,
                    db=db,
                )

            async def timeout(at: datetime = request.timeout_at) -> TimeoutRun:
                return await fail_timed_out(db=db, at=at)

            (took, ran), overlap = await _behind(
                locker,
                db,
                _row(request.id),
                ("trailer", trailer_in),
                ("timeout", timeout),
            )
            after = (
                await InferenceRequest.objects.using(db).filter(id=request.id).first()
            )
            records = (
                await UsageRecord.objects.using(db)
                .filter(request_id=request.id)
                .count()
            )
            run = ran.result if isinstance(ran.result, TimeoutRun) else None
            completed = (
                took.error is None
                and after.state is RequestState.SUCCEEDED
                and records == 1
                and run is not None
                and request.id not in run.failed
            )
            failed = (
                isinstance(took.error, RequestTimedOut)
                and after.state is RequestState.FAILED
                and records == 0
                and run is not None
                and request.id in run.failed
            )
            if not (overlap.overlapped and ran.error is None and completed != failed):
                out.failures.append(
                    f"timeout/trailer {n}: {overlap.diagnosis} state "
                    f"{after.state.value} records {records} {took.error!r} {run}"
                )
        out.seen.append("timeout vs trailer")

        # The finalize job at the deadline against the provider's report.
        for n in range(RACE_ROUNDS):
            request = await _sale(w, db, trailer=True)
            snapshot = (
                await RequestSnapshot.objects.using(db)
                .filter(request_id=request.id)
                .first()
            )

            async def finalize(at: datetime = snapshot.report_due_at) -> FinalizeRun:
                return await finalize_due_usage(engine=engine, db=db, at=at)

            async def report(uid: str = request.uid, g: int = n) -> ReportTaken:
                return await ingest_provider_report(
                    globex,
                    ProviderReport(
                        uid, f"final-race-{g}", {"tokens_in": 1_000, "tokens_out": 150}
                    ),
                    enqueue_rating=_no_enqueue,
                    engine=engine,
                    db=db,
                )

            (_fin, rep), overlap = await _behind(
                locker, db, _row(request.id), ("finalize", finalize), ("report", report)
            )
            records = (
                await UsageRecord.objects.using(db).filter(request_id=request.id).all()
            )
            final = [r for r in records if r.finality is UsageFinality.FINAL]
            issues = (
                await UsageIssue.objects.using(db).filter(request_id=request.id).count()
            )
            taken = rep.result if isinstance(rep.result, ReportTaken) else None
            report_won = (
                len(final) == 1
                and final[0].source is UsageSource.PROVIDER_REPORT
                and issues == 0
            )
            finalize_won = (
                len(final) == 1
                and final[0].source is UsageSource.STREAM_TRAILER
                and taken is not None
                and taken.record.finality is UsageFinality.DISPUTED
                and issues == 1
            )
            if not (overlap.overlapped and report_won != finalize_won):
                out.failures.append(
                    f"finalize/report {n}: {overlap.diagnosis} final "
                    f"{[(r.source.value, r.finality.value) for r in records]} "
                    f"issues {issues} {rep.error!r}"
                )
        out.seen.append("finalize vs report")

        # The rater against the period close, then two closes at once — each
        # one period (a close consumes it).
        last = await last_closed(USD, db)
        period = last.period_end if last is not None else w.period
        request = await _sale(w, db, trailer=True)
        with shifted_wall_clock() as clock:
            clock.advance_past(period_end(period) + ONE_SECOND)

            async def rate_it(rid: int = request.id) -> RatingOutcome:
                return await rate_request(rid, db=db)

            async def close_it(p: date = period) -> ClosedPeriod:
                return await close_period(USD, p, by=None, db=db)

            (rated, closed), overlap = await _behind(
                locker, db, _book, ("rater", rate_it), ("close", close_it)
            )
            lines = (
                await LedgerEntry.objects.using(db).filter(request_id=request.id).all()
            )
            posted = {e.period_start for e in lines}
            row = (
                await SettlementPeriod.objects.using(db)
                .filter(currency=USD, period_start=period)
                .first()
            )
            findings = ["not closed"] if row is None else await reconcile(row, db)
            if not (
                overlap.overlapped
                and rated.error is None
                and closed.error is None
                and len(posted) == 1
                and posted <= {period, following(period)}
                and findings == []
            ):
                out.failures.append(
                    f"rater/close: {overlap.diagnosis} posted {posted} findings "
                    f"{findings} {rated.error!r} {closed.error!r}"
                )
            out.seen.append(
                "rater vs close (the line landed in "
                + ("the closing period" if posted == {period} else "the next")
                + ")"
            )
            nxt = following(period)
            clock.advance_past(period_end(nxt) + ONE_SECOND)

            async def close_next(p: date = nxt) -> ClosedPeriod:
                return await close_period(USD, p, by=None, db=db)

            pair, overlap = await _behind(
                locker, db, _book, ("close 1", close_next), ("close 2", close_next)
            )
            won = [x for x in pair if isinstance(x.result, ClosedPeriod)]
            refused = [
                x
                for x in pair
                if isinstance(x.error, CloseRefused)
                and "already closed" in str(x.error)
            ]
            rows = (
                await SettlementPeriod.objects.using(db)
                .filter(currency=USD, period_start=nxt)
                .count()
            )
            if not (
                overlap.overlapped and len(won) == 1 and len(refused) == 1 and rows == 1
            ):
                out.failures.append(
                    f"close/close: {overlap.diagnosis} won {len(won)} rows {rows} "
                    f"{[repr(x.error) for x in pair]}"
                )
            out.seen.append("close vs close")
    finally:
        await locker.disconnect()
        await db.disconnect()
    return out


def more_races_tour(w: World) -> None:
    print("\n── races: the rater, the clocks, the book ──")
    out = asyncio.run(_more_races(w))
    check(
        f"each pair in flight at once (both writers' own backends behind the "
        f"held lock), judged by outcome: two raters write one rating; the "
        f"timeout and the trailer end one way (completed or failed and the "
        f"trailer refused); the finalize job and a report make one final usage "
        f"(the report, or the trailer with the report disputed behind an "
        f"issue); a rating racing its period's close lands in that period or "
        f"the next and the closed period still reconciles; two closes of one "
        f"period close it once ({RACE_ROUNDS} rounds each where a round does "
        f"not consume the period; seen: {out.seen})",
        out.failures == [],
        "; ".join(out.failures),
    )


async def _journals_balanced() -> list:
    db = Database(DB_URL, max_size=1)
    await db.connect()
    try:
        return [
            *await unbalanced_groups(LedgerEntry, db),
            *await unbalanced_groups(ReservationEntry, db),
            *await unbalanced_groups(SettlementEntry, db),
        ]
    finally:
        await db.disconnect()


def main() -> bool:
    print("=" * 64)
    print("marketplace — issues, reserves, dual statements")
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
        # Development target settings: the endpoints are on loopback.
        "HYPER_WEBHOOK_ALLOW_HTTP": "1",
        "HYPER_WEBHOOK_ALLOWED_PRIVATE_NETWORKS": LOOPBACK_NETWORK,
    }
    with AppRunner(
        APP, port=PORT, readiness_path="/health", env=server_env, follows_clock=True
    ) as runner:
        w = world(runner)
        terms_tour(w)
        month_tour(w)
        held, stated_p = fixture_3_tour(w)
        correction_tour(w, held, stated_p)
        sla_tour(w)
        escalation_backlog_tour(w)
        unrated_issue_tour(w)
        asyncio.run(race_checks(w, race_issues(w)))
        bounded_close_tour(w)
        blocked_close_tour(w)
        more_races_tour(w)
    check(
        "every request's, reservation's and settlement posting's lines balance "
        "at the end",
        asyncio.run(_journals_balanced()) == [],
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
