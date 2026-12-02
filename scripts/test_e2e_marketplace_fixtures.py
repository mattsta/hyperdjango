#!/usr/bin/env python3
# hyper-test: e2e
"""The marketplace's ten fixtures to keep forever, one test function each.

The architecture names ten scenarios that must hold for as long as the
marketplace exists (its §10.6, "test fixtures you should keep forever"). The
other marketplace e2e files prove each of them among many other claims; this
file states the ten on their own, each a named function driving the service
over HTTP on its own keys and requests, with the exact numbers the seed
fixes. One fresh database (``hyper setup --drop --seed``), one native server
(``AppRunner``). Where time must move (a report deadline, a batch window) the
service's own verbs run in this process under
``hyperdjango.testkit.clock.shifted_wall_clock`` — the clock moved, never
slept on — and the result is read back over HTTP.

  1. ``fixture_01_windows_1659_vs_1701_et`` — acme's llama offer, one listing
     and two windowed cards: a quote at 16:59 ET on a weekday prices the
     peak card (1M in + 1M out = 2.10), at 17:00 and 17:01 the off-peak card
     (1.05); every instant is priced by exactly one card, and the offer's
     windows as published cover every minute of the week exactly once.
  2. ``fixture_02_trailer_then_report_one_reversal_bundle`` — the seeded
     reasoning card (acme's deepseek-r1, content and reasoning priced as two
     metrics, input by its parts): the trailer (15,000 in of which 5,000
     cached, 800 content out, 2,000 reasoning) rates 0.012332, acme owed
     0.0110988; acme's report with 2,400 reasoning re-rates in ONE rating
     whose reversal lines reverse every line of the first, to 0.013208 (acme
     owed 0.0118872); and the worked example on globex's mistral, 0.072 →
     0.078 (payable 0.07371, revenue 0.00429). The report wins.
  3. ``fixture_03_report_after_deadline_opens_issue_invoice_unchanged`` — a
     mistral request rated 0.072; globex's report (3,000 out) after the
     deadline (in process, the clock moved past ``report_due_at``) is kept
     disputed and opens a ``late_report`` issue; the customer's lines and
     statement do not move (the rater run again writes nothing); the
     operator accepts over HTTP, the server's clock moved with this
     process's (``AppRunner(follows_clock=True)``: one clock for every write
     to the issue), and the request is re-rated in one bundle to 0.075.
  4. ``fixture_04_batch_item_expired_zero_bill_completed_partial`` — a batch
     of two mistral items, one completed by the router's trailer (billed
     0.003 on the batch card), the other expired at the job's window (in
     process at ``due_by``): no line, billed 0, the job reads
     ``completed_partial`` and bills 0.003; the router's usage after is 409.
  5. ``fixture_05_content_filter_completion_free_prompt_per_card`` — on
     globex's llama card a filtered completion is free and the prompt still
     billed (0.0007; unfiltered 0.001175 = the quote); on a card acme
     publishes with both prices overridden a filtered request bills 0
     (unfiltered 0.0008).
  6. ``fixture_06_platform_vs_provider_funded_same_charge`` — −20 % on the
     worked example: the customer pays 0.0576 whoever funds it; the
     platform's promotion leaves globex owed 0.068832 (take on the
     discounted amount) or 0.06804 (take on list) and posts 0.0144 to
     ``promo_expense``; globex's own leaves it owed 0.054432 or 0.05364.
  7. ``fixture_07_subkey_429_while_organization_has_budget`` — initech holds
     ten in flight, its key A one: A's second request is 429 with
     ``errors.quota == ["key.realtime.max_in_flight"]`` and that bucket's
     ``RateLimit-Policy`` / ``RateLimit`` / ``Retry-After``, while the
     organization is at 1 of 10 and key B is accepted.
  8. ``fixture_08_unknown_metric_widget_tokens_quarantined`` — a trailer
     carrying ``widget_tokens`` is taken naming it; the operator's
     ``/api/unmapped`` shows it with its quantity; the known meters rate to
     exactly the quote.
  9. ``fixture_09_offer_paused_after_accept_keeps_frozen_offer`` — after
     accept acme pauses the listing AND closes the offer itself; the
     trailer still rates on the frozen offer, card and contract (3,000 in /
     250 out = 0.00105, acme owed 0.000945).
 10. ``fixture_10_unbalanced_ledger_fails_the_rater_not_the_report_query`` —
     a sale whose frozen terms cannot balance (a second writer's spread
     contract over a card with no provider prices): the router's trailer is
     taken 201, the durable rater refuses and holds it as an ``unratable``
     issue the platform opened (no rating, no task retried or
     dead-lettered), the request stays readable, and the journal balances.
     Then the rater faces a genuinely unbalanced set of lines (its split
     made one-sided through a seam, in process): refused by its own sum
     inside the transaction (``UnbalancedLedger``), and — with that sum
     blinded — by the database's ``balanced_by`` check at COMMIT (23H04),
     which the rater classifies the same way; either way nothing commits,
     ONE unratable issue holds it, and a second run opens nothing new.

Shared state: fixture 5 adds a flex llama offer, fixture 6 leaves umbrella a
plain 550 bps rider on globex's mistral listing (the listing contract's own
terms), fixture 7 leaves initech's realtime pool granted ten in flight (the
later fixtures hold at most two), fixtures 9 and 10 publish, pause, close and
re-contract listings of their own. The fixtures run in number order and each
uses fresh keys and its own requests. Every request's ledger balances at the
end (``hyperdjango.journal.unbalanced_groups``).

Peak RSS from the run JSON: about 450 MB (this process, the setup subprocess
and the native server; every body is a few hundred bytes).

Usage:
    uv run hyper-test e2e_marketplace_fixtures
"""

import asyncio
import os
import secrets
import sys
import time as time_mod
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _marketplace_e2e import (  # noqa: E402
    MintedKey,
    bearer,
    detail,
    is_unified,
    mint,
    open_rating_requests,
    rating_jobs,
    sign_in,
    troubled_rating_jobs,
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

from hyperdjango.civil import MINUTES_PER_WEEK  # noqa: E402
from hyperdjango.clock import utc_now  # noqa: E402
from hyperdjango.database import Database  # noqa: E402
from hyperdjango.doctor import CheckResult, CheckStatus, DoctorContext  # noqa: E402
from hyperdjango.jobs.queue import JobQueue  # noqa: E402
from hyperdjango.journal import unbalanced_groups  # noqa: E402
from hyperdjango.logging import logger  # noqa: E402
from hyperdjango.logging._record import LogRecord  # noqa: E402
from hyperdjango.metering import MeterEngine  # noqa: E402
from hyperdjango.orgs import Organization  # noqa: E402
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
from hyperdjango.webhooks import install_webhooks  # noqa: E402
from services.marketplace import rating as rating_module  # noqa: E402
from services.marketplace.accept import RequestOrder, accept_request  # noqa: E402
from services.marketplace.batch import expire_due_items  # noqa: E402
from services.marketplace.checks import (  # noqa: E402
    FINALIZE_GRACE,
    open_issues,
    rating_backlog_check,
)
from services.marketplace.contracts import contract_scope  # noqa: E402
from services.marketplace.issues import open_issue, request_subject  # noqa: E402
from services.marketplace.market import (  # noqa: E402
    LoadedCard,
    PriceSelection,
    load_card,
    load_offer_cards,
)
from services.marketplace.models import (  # noqa: E402
    DEFAULT_REPORT_DEADLINE,
    Contract,
    ContractKind,
    InferenceRequest,
    IssueKind,
    IssueParty,
    LedgerAccount,
    LedgerEntry,
    Provider,
    Rating,
    RequestSnapshot,
    RequestState,
    UsageFinality,
    UsageHold,
    UsageIssue,
    UsageRecord,
    UsageSource,
)
from services.marketplace.rating import (  # noqa: E402
    Balance,
    Parties,
    SplitLine,
    SplitTerms,
    UnbalancedLedger,
    account_net,
    balance,
    rate_request,
    split_usage,
)
from services.marketplace.reports import (  # noqa: E402
    ProviderReport,
    ReportOutcome,
    ingest_provider_report,
    rate_or_hold,
    reject_issue,
)
from services.marketplace.traffic import UsageReport, ingest_usage  # noqa: E402

PORT = TEST_PORTS["marketplace_fixtures"]
APP = service_app("marketplace")
SEED = service_seed("marketplace")

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

# The settlement verbs this file runs in process (a late report, a batch
# expiry) announce issue states and settled jobs through the webhook outbox,
# in their own transaction; the delivery tasks go on a queue of this file's
# that is never started (no endpoint is registered here, so none is written).
install_webhooks(JobQueue(Database(DB_URL), name="marketplace.webhooks.fixtures_e2e"))

NEW_YORK = ZoneInfo("America/New_York")
LLAMA = "meta-llama/llama-3.1-70b"
MISTRAL = "mistralai/mistral-large"
REASONER = "deepseek/deepseek-r1"
MILLION = 1_000_000

# timing-window: the longest the durable rating queue may take to pick up a
# task and write its rating (or hold its refusal as an issue); every wait ends
# as soon as the row is there.
RATING_WAIT_SECONDS = 30.0

# A request body this file builds and sends (never a response read).
type Payload = dict[str, JSONValue]


# ── Helpers ──────────────────────────────────────────────────────────────────


def _money(body: JSONValue, path: str) -> Decimal:
    """The exact decimal the server wrote as a string at ``path``, required."""
    return Decimal(field(body, path, str))


def _on_sale(provider: Session, listing_id: int) -> bool:
    """Put a provider's draft listing on sale the only way there is: the
    provider submits it for review and the operator approves it."""
    submitted = provider.post(
        f"/api/provider/listings/{listing_id}/state", {"state": "in_review"}
    )
    operator = sign_in(provider.base_url, "admin", ADMIN_PASSWORD)
    approved = operator.post(
        f"/api/listings/{listing_id}/review", {"decision": "approve"}
    )
    return submitted.status == 200 and approved.status == 200


def _accept(
    base: str,
    key: MintedKey,
    model: str,
    providers: list[str],
    tokens_in: int,
    max_out: int,
    tier: str = "standard",
) -> E2EResponse:
    return Session(base).post(
        "/api/v1/requests",
        {
            "model": model,
            "mode": "realtime",
            "tier": tier,
            "tokens_in": tokens_in,
            "max_tokens_out": max_out,
            "allow_providers": providers,
        },
        headers=bearer(key.raw),
    )


def _accepted(r: E2EResponse, what: str) -> JSONObject:
    check(f"{what} is accepted (201)", r.status == 201, f"{r.status} {r.body[:300]}")
    return r.expect(201)


def _uid(accepted: JSONObject) -> str:
    return field(accepted, "id", str)


def _usage(
    router: Session,
    uid: str,
    metrics: dict[str, int],
    facts: dict[str, str] | None = None,
    source: str = "stream_trailer",
) -> E2EResponse:
    return router.post(
        f"/api/v1/requests/{uid}/usage",
        {"source": source, "metrics": metrics, "facts": facts or {}},
    )


def _usage_taken(
    router: Session, uid: str, metrics: dict[str, int], facts: dict[str, str]
) -> None:
    """The router's first usage of ``uid`` is a new record: 201."""
    r = _usage(router, uid, metrics, facts)
    check(
        f"the router's usage for {uid[:12]}… ({facts}) is taken (201)",
        r.status == 201,
        f"{r.status} {r.body[:300]}",
    )


def _trailer_taken(router: Session, uid: str, metrics: dict[str, int]) -> None:
    r = _usage(router, uid, metrics, {"finish_reason": "stop"})
    check(
        f"the router's trailer for {uid[:12]}… is taken (201)",
        r.status == 201,
        f"{r.status} {r.body[:300]}",
    )


def _provider_report(
    base: str, key: MintedKey, uid: str, generation: str, metrics: dict[str, int]
) -> E2EResponse:
    return Session(base).post(
        "/api/provider/reports",
        {"request_id": uid, "generation_id": generation, "metrics": metrics},
        headers=bearer(key.raw),
    )


def _view(base: str, key: MintedKey, uid: str) -> JSONObject:
    return (
        Session(base)
        .get(f"/api/v1/requests/{uid}", headers=bearer(key.raw))
        .expect(200)
    )


#: The durable task states a rating task is still on its way from.


async def _rating_settled(uid: str, ratings: int) -> None:
    """Wait (to the bound) until ``uid`` has at least ``ratings`` ratings AND
    no rating task of it is still open — so a rating more than expected,
    written by a task still in flight when the count was reached, is seen."""
    db = Database(DB_URL, max_size=1)
    await db.connect()
    try:
        deadline = time_mod.monotonic() + RATING_WAIT_SECONDS
        while time_mod.monotonic() < deadline:
            request = await InferenceRequest.objects.using(db).filter(uid=uid).first()
            if request is not None:
                written = (
                    await Rating.objects.using(db).filter(request_id=request.id).count()
                )
                in_flight = [
                    rid
                    for rid in open_rating_requests(await rating_jobs(db))
                    if rid == request.id
                ]
                if written >= ratings and not in_flight:
                    return
            await asyncio.sleep(0.1)
    finally:
        await db.disconnect()


def _wait_rated(base: str, key: MintedKey, uid: str, ratings: int) -> JSONObject:
    """The request once the durable queue has written ``ratings`` ratings of
    it and holds no rating task of it still open — the rater runs off the
    ingest path, so the test waits for its tasks to settle, then counts
    exactly."""
    asyncio.run(_rating_settled(uid, ratings))
    view = _view(base, key, uid)
    check(
        f"request {uid[:12]}… has {ratings} rating(s)",
        len(arr(view, "ratings")) == ratings,
        str(view)[:400],
    )
    return view


def _statement_net(s: Session, path: str, uid: str) -> Decimal:
    """``uid``'s net on a party's statement (the customer's receivable or the
    provider's payable); -1 when the statement does not carry it."""
    for entry in objs(s.get(f"{path}?limit=500").expect(200), "results"):
        if field(entry, "request_id", str) == uid:
            return _money(entry, "net")
    return Decimal(-1)


def _line(quote: JSONObject, provider: str) -> JSONObject:
    """The quote's one line of ``provider``, required."""
    found = [x for x in objs(quote, "lines") if field(x, "provider", str) == provider]
    if len(found) != 1:
        raise E2EContractError(
            f"lines[provider={provider}]",
            "exactly one line",
            f"{len(found)} lines",
            excerpt_of(quote),
        )
    return found[0]


def _quote(s: Session, body: Payload) -> JSONObject:
    r = s.post("/api/quote", body)
    check(f"a quote at {body.get('at')} answers 200", r.status == 200, r.body[:300])
    return r.expect(200)


def _quote_amount(
    s: Session, model: str, at: str, provider: str, tin: int, tout: int
) -> Decimal:
    quote = _quote(s, {"model": model, "at": at, "tokens_in": tin, "tokens_out": tout})
    return _money(_line(quote, provider), "cost.amount")


def _next_weekday_at(after: datetime, hour: int, minute: int) -> datetime:
    """The first Tuesday at least two days after ``after``, at ``hour:minute``
    New York wall-clock time, as a UTC instant — inside every seeded offer that
    starts at the seed and never ends."""
    day = (after + timedelta(days=2)).astimezone(NEW_YORK).date()
    while day.weekday() != 1:
        day += timedelta(days=1)
    return datetime.combine(day, time(hour, minute), tzinfo=NEW_YORK).astimezone(UTC)


async def _with_db[T](fn: Callable[[Database], Awaitable[T]]) -> T:
    db = Database(DB_URL, max_size=2)
    await db.connect()
    try:
        return await fn(db)
    finally:
        await db.disconnect()


@dataclass(frozen=True, slots=True)
class Books:
    """One request's ledger as the database holds it: each account's net on
    its normal side, whether it balances, its ratings and its lines."""

    customer: Decimal
    provider: Decimal
    revenue: Decimal
    promo: Decimal
    balanced: bool
    ratings: tuple[int, ...]
    lines: tuple[LedgerEntry, ...]

    def one_bundle(self) -> bool:
        """Two ratings, and every line of the first reversed exactly once by a
        line of the second — the reversal bundle of one re-rating."""
        if len(self.ratings) != 2:
            return False
        first, second = self.ratings
        prior = [e.id for e in self.lines if e.rating_id == first]
        reversals = [e for e in self.lines if e.reverses_id is not None]
        return (
            bool(prior)
            and sorted(e.reverses_id for e in reversals) == sorted(prior)
            and all(e.rating_id == second for e in reversals)
            and all(e.reverses_id is None for e in self.lines if e.rating_id == first)
        )


async def _books_of(db: Database, uid: str) -> Books:
    request = await InferenceRequest.objects.using(db).filter(uid=uid).first()
    if request is None:
        return Books(Decimal(-1), Decimal(-1), Decimal(-1), Decimal(-1), False, (), ())
    ratings = (
        await Rating.objects.using(db)
        .filter(request_id=request.id)
        .order_by("id")
        .all()
    )
    lines = (
        await LedgerEntry.objects.using(db)
        .filter(request_id=request.id)
        .order_by("id")
        .all()
    )
    return Books(
        account_net(lines, LedgerAccount.CUSTOMER_RECEIVABLE),
        account_net(lines, LedgerAccount.PROVIDER_PAYABLE),
        account_net(lines, LedgerAccount.PLATFORM_REVENUE),
        account_net(lines, LedgerAccount.PROMO_EXPENSE),
        balance(lines).balanced,
        tuple(r.id for r in ratings),
        tuple(lines),
    )


def _books(uid: str) -> Books:
    async def run(db: Database) -> Books:
        return await _books_of(db, uid)

    return asyncio.run(_with_db(run))


@dataclass(frozen=True, slots=True)
class World:
    """The server, and the sessions every fixture signs in once."""

    runner: AppRunner
    base: str
    admin: Session
    pat: Session
    gil: Session
    cara: Session
    uma: Session
    rudy: Session


# ── 1. Same listing, two windows: 16:59 vs 17:01 ET ──────────────────────────


async def _windows_partition_the_week(offer_id: int) -> tuple[bool, list[int], int]:
    """Whether the offer's cards, as published, carry a windowed choice that
    covers the week; how many of its windows hold each minute of the week
    (the distinct counts), and how many windows there are."""

    async def run(db: Database) -> tuple[bool, list[int], int]:
        cards = (await load_offer_cards([offer_id], db)).get(offer_id)
        choice = None if cards is None else cards.choice
        if choice is None:
            return False, [], 0
        windows = [c.window for c in choice.choices]
        counts = {
            sum(1 for w in windows if w.contains_minute(minute))
            for minute in range(MINUTES_PER_WEEK)
        }
        return choice.covers_week, sorted(counts), len(windows)

    return await _with_db(run)


def fixture_01_windows_1659_vs_1701_et(w: World) -> None:
    print("\n── fixture 1: one listing, two windows, 16:59 vs 17:01 ET ──")
    now = utc_now()
    lines: dict[str, JSONObject] = {}
    for label, hour, minute in (
        ("16:59", 16, 59),
        ("17:00", 17, 0),
        ("17:01", 17, 1),
    ):
        at = _next_weekday_at(now, hour, minute)
        quote = _quote(
            w.cara,
            {
                "model": LLAMA,
                "mode": "realtime",
                "tier": "standard",
                "at": at.isoformat(),
                "tokens_in": MILLION,
                "tokens_out": MILLION,
            },
        )
        acme = [x for x in objs(quote, "lines") if field(x, "provider", str) == "acme"]
        check(
            f"at {label} ET acme's one offer is priced by exactly one card",
            len(acme) == 1,
            str(acme)[:300],
        )
        lines[label] = acme[0] if acme else {}
    peak, edge, off = lines["16:59"], lines["17:00"], lines["17:01"]

    def card(line: JSONObject) -> tuple[str, str | None]:
        return field(line, "card.name", str), nullable(line, "card.window", str)

    def cost(line: JSONObject) -> Decimal:
        return _money(line, "cost.amount")

    check(
        "16:59 ET on a weekday: the peak card (window ny-peak), 1M in + 1M out "
        "= exactly 2.10 (0.90 + 1.20)",
        card(peak) == ("peak", "ny-peak") and cost(peak) == Decimal("2.10"),
        f"{card(peak)} {cost(peak)}",
    )
    check(
        "17:01 ET: the off-peak card (window ny-off-peak), exactly 1.05 (0.45 + 0.60)",
        card(off) == ("off-peak", "ny-off-peak") and cost(off) == Decimal("1.05"),
        f"{card(off)} {cost(off)}",
    )
    check(
        "the windows are half-open: 17:00:00 ET is already off-peak, never both",
        card(edge) == ("off-peak", "ny-off-peak") and cost(edge) == Decimal("1.05"),
        f"{card(edge)} {cost(edge)}",
    )
    check(
        "the two instants are priced by different cards of the SAME offer",
        field(peak, "offer_id", int) == field(off, "offer_id", int)
        and field(peak, "listing_id", int) == field(off, "listing_id", int)
        and field(peak, "card.id", int) != field(off, "card.id", int),
        f"{str(peak)[:200]} {str(off)[:200]}",
    )
    offer_id = field(peak, "offer_id", int)
    covers, counts, windows = asyncio.run(_windows_partition_the_week(offer_id))
    check(
        "as published, the offer's two windows cover the week without overlap: "
        "every one of the 10,080 minutes is in exactly one window",
        covers and counts == [1] and windows == 2,
        f"covers {covers} per-minute counts {counts} windows {windows}",
    )


# ── 2. Trailer then report: one reversal bundle, the report wins ─────────────


REASONED = {
    "tokens_in": 15_000,
    "content_tokens_out": 800,
    "reasoning_tokens": 2_000,
    "cached_tokens_in": 5_000,
}
"""The reasoning trailer: 800 tokens of visible completion and 2,000 of
reasoning (tokens_out, their sum, is 2,800 — the platform derives it) and
15,000 input tokens of which 5,000 cached (uncached_tokens_in, the 10,000 the
cache parts leave, is derived and priced at the uncached input price)."""


def fixture_02_trailer_then_report_one_reversal_bundle(w: World) -> None:
    print("\n── fixture 2: trailer then report, one reversal bundle ──")
    key = mint(w.cara, "initech", "fixture-2")
    acme_key = mint(w.pat, "acme-inference", "fixture-2-reports")
    globex_key = mint(w.gil, "globex-gpu", "fixture-2-reports")

    # The seeded reasoning card: input 0.55, the visible completion 2.19 and
    # the reasoning 2.19 per million, cached input 0.14; acme's 10 % take.
    uid = _uid(
        _accepted(
            _accept(w.base, key, REASONER, ["acme"], 10_000, 3_000),
            "a request on acme's reasoning card",
        )
    )
    _trailer_taken(w.rudy, uid, REASONED)
    first = _wait_rated(w.base, key, uid, 1)
    check(
        "the trailer rates exactly 0.012332 (0.0055 in + 0.001752 out + "
        "0.00438 reasoning + 0.0007 cache reads), provisional",
        _money(first, "net") == Decimal("0.012332")
        and [field(u, "finality", str) for u in objs(first, "usage")]
        == ["provisional"],
        str(first)[:400],
    )
    check(
        "acme is owed 0.0110988 on its statement (the list less its 10 % take)",
        _statement_net(w.pat, "/api/provider/statement", uid) == Decimal("0.0110988"),
        "",
    )
    r = _provider_report(
        w.base, acme_key, uid, "fixture-2-r1", {**REASONED, "reasoning_tokens": 2_400}
    )
    check(
        "acme's report with 2,400 reasoning tokens (not 2,000), before the "
        "deadline, is taken final and supersedes the trailer (201)",
        field(report := r.expect(201), "outcome", str) == "superseded"
        and field(report, "finality", str) == "final",
        f"{r.status} {r.body[:300]}",
    )
    view = _wait_rated(w.base, key, uid, 2)
    ratings = objs(view, "ratings")
    check(
        "the report wins: exactly 0.013208 (+400 × 2.19 / 1M), the trailer "
        "superseded, the report final",
        _money(view, "net") == Decimal("0.013208")
        and [
            (field(u, "source", str), field(u, "finality", str))
            for u in objs(view, "usage")
        ]
        == [("stream_trailer", "superseded"), ("provider_report", "final")]
        and len(ratings) == 2
        and nullable(ratings[1], "replaces", int) == field(ratings[0], "id", int),
        str(view)[:600],
    )
    books = _books(uid)
    check(
        "ONE reversal bundle: the second rating reverses every one of the "
        "first rating's lines (4 metrics × 3 parties = 12) and writes its own; "
        "balanced — receivable 0.013208 = payable 0.0118872 + revenue 0.0013208",
        books.one_bundle()
        and len([e for e in books.lines if e.reverses_id is not None]) == 12
        and books.balanced
        and (books.customer, books.provider, books.revenue)
        == (Decimal("0.013208"), Decimal("0.0118872"), Decimal("0.0013208")),
        f"{books.ratings} {(books.customer, books.provider, books.revenue)} "
        f"{[(e.rating_id, e.account.value, e.amount, e.reverses_id) for e in books.lines]}",
    )

    # The architecture's worked example on globex's mistral (550 bps take).
    worked = _uid(
        _accepted(
            _accept(w.base, key, MISTRAL, ["globex"], 10_000, 3_200),
            "the worked example's request",
        )
    )
    _trailer_taken(w.rudy, worked, {"tokens_in": 10_000, "tokens_out": 2_800})
    check(
        "the worked example's trailer rates exactly 0.072",
        _money(_wait_rated(w.base, key, worked, 1), "net") == Decimal("0.072"),
        "",
    )
    r = _provider_report(
        w.base,
        globex_key,
        worked,
        "fixture-2-g1",
        {"tokens_in": 10_000, "tokens_out": 3_200},
    )
    check("globex's report (3,200 out) is taken (201)", r.status == 201, r.body[:300])
    rerated = _wait_rated(w.base, key, worked, 2)
    books = _books(worked)
    check(
        "re-rated in one bundle (all six lines reversed) to 0.078 = payable "
        "0.07371 + revenue 0.00429, balanced; globex's statement shows 0.07371",
        _money(rerated, "net") == Decimal("0.078")
        and books.one_bundle()
        and len([e for e in books.lines if e.reverses_id is not None]) == 6
        and books.balanced
        and (books.customer, books.provider, books.revenue)
        == (Decimal("0.078"), Decimal("0.07371"), Decimal("0.00429"))
        and _statement_net(w.gil, "/api/provider/statement", worked)
        == Decimal("0.07371"),
        f"{field(rerated, 'net', str)} "
        f"{(books.customer, books.provider, books.revenue)}",
    )


# ── 3. Report after the deadline: an issue, the invoice unchanged ────────────


async def _no_rating(request_id: int) -> None:
    """An enqueue the late-report path must never call."""
    raise AssertionError(f"a late report enqueued a rating of request {request_id}")


@dataclass(frozen=True, slots=True)
class LateReport:
    outcome: ReportOutcome
    finality: UsageFinality
    issue_uid: str
    rerun_wrote: bool
    lines_before: tuple[int, ...]
    lines_after: tuple[int, ...]
    #: The moved clock just after the report was taken: the issue it opened
    #: holds its open state from before this instant.
    reported_at: datetime


async def _report_late(uid: str, report_due_at: datetime) -> LateReport:
    """Globex reports ``uid`` with the platform's clock moved past its
    deadline; then the rater is run again on it."""

    async def run(db: Database) -> LateReport:
        before = await _books_of(db, uid)
        globex = await Provider.objects.using(db).filter(slug="globex").first()
        with shifted_wall_clock() as clock:
            clock.advance_past(report_due_at)
            taken = await ingest_provider_report(
                globex,
                ProviderReport(
                    uid, "fixture-3-late", {"tokens_in": 10_000, "tokens_out": 3_000}
                ),
                enqueue_rating=_no_rating,
                engine=MeterEngine(db),
                db=db,
            )
            reported_at = clock.now()
        request = await InferenceRequest.objects.using(db).filter(uid=uid).first()
        rerun = await rate_request(request.id, db=db)
        after = await _books_of(db, uid)
        return LateReport(
            taken.outcome,
            taken.record.finality,
            "" if taken.issue is None else taken.issue.uid,
            bool(rerun.written),
            tuple(e.id for e in before.lines),
            tuple(e.id for e in after.lines),
            reported_at,
        )

    return await _with_db(run)


def fixture_03_report_after_deadline_opens_issue_invoice_unchanged(w: World) -> None:
    print("\n── fixture 3: a report after the deadline ──")
    key = mint(w.cara, "initech", "fixture-3")
    uid = _uid(
        _accepted(
            _accept(w.base, key, MISTRAL, ["globex"], 10_000, 3_200),
            "a request on globex's mistral",
        )
    )
    _trailer_taken(w.rudy, uid, {"tokens_in": 10_000, "tokens_out": 2_800})
    rated = _wait_rated(w.base, key, uid, 1)
    invoiced = _statement_net(w.cara, "/api/statement", uid)
    check(
        "rated 0.072 and on initech's statement at 0.072",
        _money(rated, "net") == Decimal("0.072") and invoiced == Decimal("0.072"),
        f"{field(rated, 'net', str)} {invoiced}",
    )
    due = field(rated, "snapshot.report_due_at", str)
    late = asyncio.run(_report_late(uid, datetime.fromisoformat(due)))
    check(
        "a report after the deadline opens an issue and is kept disputed",
        late.outcome is ReportOutcome.ISSUE_OPENED
        and late.finality is UsageFinality.DISPUTED
        and late.issue_uid != "",
        f"{late.outcome} {late.finality} {late.issue_uid!r}",
    )
    check(
        "the rater run again writes nothing: the lines are the same lines",
        not late.rerun_wrote and late.lines_after == late.lines_before,
        f"{late}",
    )
    view = _view(w.base, key, uid)
    check(
        "until it is accepted the invoice is unchanged: the request still owes "
        "0.072 with an open late_report issue, and the statement still says 0.072",
        _money(view, "net") == Decimal("0.072")
        and [
            (field(i, "kind", str), field(i, "state", str))
            for i in objs(view, "issues")
        ]
        == [("late_report", "open")]
        and len(arr(view, "ratings")) == 1
        and _statement_net(w.cara, "/api/statement", uid) == Decimal("0.072"),
        str(view)[:400],
    )
    accept = f"/api/issues/{late.issue_uid}/accept"
    r = w.cara.post(accept, {"note": "mine"})
    check(
        "the customer cannot decide the issue (403)", is_unified(r, 403), r.body[:200]
    )
    # The issue was opened in process on the clock moved past the deadline;
    # the server decides it on that same clock (on the real one its decision
    # would start before the open state, and the issue's ledger refuses time
    # going backwards).
    with shifted_wall_clock(w.runner) as clock:
        clock.advance_past(late.reported_at)
        r = w.admin.post(accept, {"note": "the provider's numbers are right"})
        check(
            "the operator accepts over HTTP: open → accepted",
            [field(h, "state", str) for h in objs(r.expect(200), "history")]
            == ["open", "accepted"],
            f"{r.status} {r.body[:300]}",
        )
        rerated = _wait_rated(w.base, key, uid, 2)
    books = _books(uid)
    check(
        "accepted, the request is re-rated in ONE bundle to 0.075 (0.03 + "
        "3,000 × 15 / 1M); the adjustment is final, the rest superseded; the "
        "statement follows",
        _money(rerated, "net") == Decimal("0.075")
        and books.one_bundle()
        and books.balanced
        and [
            (field(u, "source", str), field(u, "finality", str))
            for u in objs(rerated, "usage")
        ]
        == [
            ("stream_trailer", "superseded"),
            ("provider_report", "superseded"),
            ("adjustment", "final"),
        ]
        and _statement_net(w.cara, "/api/statement", uid) == Decimal("0.075"),
        str(rerated)[:400],
    )


# ── 4. Batch item expired: zero bill, job completed_partial ──────────────────


async def _expire_at(due_by: datetime) -> tuple[list[str], list[int]]:
    """The expiry job at the window's end, with the clock moved there: the
    uids it expired, and what it completed or failed."""

    async def run(db: Database) -> tuple[list[str], list[int]]:
        with shifted_wall_clock() as clock:
            clock.advance_past(due_by)
            run = await expire_due_items(db=db, at=due_by)
        rows = (
            await InferenceRequest.objects.using(db)
            .filter(id__in=list(run.expired))
            .all()
            if run.expired
            else []
        )
        return sorted(r.uid for r in rows), [*run.completed, *run.failed]

    return await _with_db(run)


def fixture_04_batch_item_expired_zero_bill_completed_partial(w: World) -> None:
    print("\n── fixture 4: a batch item expires ──")
    key = mint(w.cara, "initech", "fixture-4")
    r = Session(w.base).post(
        "/api/v1/batches",
        {
            "model": MISTRAL,
            "items": [
                {
                    "custom_id": f"fixture4-{i}",
                    "tokens_in": 1_000,
                    "max_tokens_out": 200,
                }
                for i in range(2)
            ],
        },
        headers=bearer(key.raw),
    )
    job = r.expect(201)
    items = objs(job, "items")
    check(
        "a batch of two items is submitted (201)",
        len(items) == 2,
        f"{r.status} {r.body[:300]}",
    )
    job_uid = field(job, "id", str)
    done = field(items[0], "request_id", str) if items else ""
    gone = field(items[1], "request_id", str) if len(items) == 2 else ""
    _trailer_taken(w.rudy, done, {"tokens_in": 1_000, "tokens_out": 200})
    _wait_rated(w.base, key, done, 1)
    due = field(job, "due_by", str)
    expired, other = asyncio.run(_expire_at(datetime.fromisoformat(due)))
    check(
        "at the job's window end the expiry job expires exactly the pending item",
        expired == [gone] and other == [],
        f"expired {expired} other {other} want {gone}",
    )
    read = (
        Session(w.base)
        .get(f"/api/v1/batches/{job_uid}", headers=bearer(key.raw))
        .expect(200)
    )
    states = [
        (field(i, "state", str), _money(i, "billed")) for i in objs(read, "items")
    ]
    check(
        "FIXTURE 4: the job reads completed_partial and bills 0.003 — the "
        "completed item 0.003 on the batch card, the expired one 0",
        field(read, "state", str) == "completed_partial"
        and states == [("completed", Decimal("0.003")), ("expired", Decimal(0))]
        and _money(read, "billed") == Decimal("0.003")
        and obj(read, "counts") == {"pending": 0, "completed": 1, "expired": 1},
        str(read)[:500],
    )
    view = _view(w.base, key, gone)
    check(
        "the expired item has no usage, no rating and no ledger line: net 0",
        field(view, "state", str) == "expired"
        and arr(view, "usage") == []
        and arr(view, "ratings") == []
        and arr(view, "ledger") == []
        and _money(view, "net") == 0,
        str(view)[:400],
    )
    r = _usage(w.rudy, gone, {"tokens_in": 1_000, "tokens_out": 200})
    check(
        "the router's usage for the expired item is refused 409",
        is_unified(r, 409) and "expired" in detail(r),
        f"{r.status} {r.body[:200]}",
    )


# ── 5. content_filter: completion $0, prompt per card ────────────────────────


def _predicate_id(s: Session, code: str) -> int:
    for entry in objs(s.get("/api/predicates").expect(200), "predicates"):
        if field(entry, "code", str) == code:
            return field(entry, "id", int)
    return 0


def _own_listing(pat: Session, ref: str, display: str) -> int:
    """A llama listing of acme's own, activated."""
    r = pat.post(
        "/api/provider/listings",
        {"model": LLAMA, "display_name": display, "provider_ref": ref},
    )
    listing_id = field(r.expect(201), "id", int)
    on_sale = _on_sale(pat, listing_id)
    check(
        f"acme lists llama as {ref!r} and it goes on sale (submitted, approved)",
        on_sale,
        f"{r.status} {r.body[:200]}",
    )
    return listing_id


def _card(name: str, tin: str, tout: str) -> Payload:
    """A card pricing input and output tokens per million — ordinary metric
    prices, like every other."""
    return {
        "name": name,
        "currency": "USD",
        "window_id": None,
        "prices": [
            {"metric": "tokens_in", "amount": tin, "per": 1, "unit": "M_tokens"},
            {"metric": "tokens_out", "amount": tout, "per": 1, "unit": "M_tokens"},
        ],
    }


def _rated_net(base: str, key: MintedKey, uid: str) -> Decimal:
    return _money(_wait_rated(base, key, uid, 1), "net")


def fixture_05_content_filter_completion_free_prompt_per_card(w: World) -> None:
    print("\n── fixture 5: a content_filter output predicate ──")
    key = mint(w.cara, "initech", "fixture-5")
    usage = {"tokens_in": 1_000, "tokens_out": 500}

    # Variant 1 — globex's seeded llama card (0.70 / 0.95): the completion is
    # free when filtered, the prompt still billed.
    first = _accepted(
        _accept(w.base, key, LLAMA, ["globex"], 1_000, 500), "a request on globex"
    )
    filtered = _uid(first)
    unfiltered = _uid(
        _accepted(_accept(w.base, key, LLAMA, ["globex"], 1_000, 500), "a second one")
    )
    _usage_taken(w.rudy, filtered, usage, {"finish_reason": "content_filter"})
    _usage_taken(w.rudy, unfiltered, usage, {"finish_reason": "stop"})
    view = _wait_rated(w.base, key, filtered, 1)
    out_lines = [
        _money(x, "amount")
        for x in objs(view, "ledger")
        if field(x, "metric_code", str) == "tokens_out"
    ]
    check(
        "globex's card: a filtered completion is billed 0 and the prompt still "
        "is — net 0.0007 (1,000 × 0.70 / 1M)",
        _money(view, "net") == Decimal("0.0007") and out_lines == [Decimal(0)],
        f"{field(view, 'net', str)} {out_lines}",
    )
    priced_at = field(first, "priced_at", str)
    check(
        "the same usage unfiltered is billed both — 0.001175, exactly the quote "
        "(an output-phase price never reaches a quote)",
        _rated_net(w.base, key, unfiltered) == Decimal("0.001175")
        and _quote_amount(w.cara, LLAMA, priced_at, "globex", 1_000, 500)
        == Decimal("0.001175"),
        "",
    )

    # Variant 2 — a card of acme's whose filtered requests bill nothing at all.
    content_filter = _predicate_id(w.pat, "content-filter")
    listing = _own_listing(w.pat, "fixture-5", "Llama (fixture 5, filter-free)")
    free_when_filtered = {
        **_card("filter-free", "0.40", "0.80"),
        "overrides": [
            {"predicate_id": content_filter, "metric": metric, "amount": "0"}
            for metric in ("tokens_in", "tokens_out")
        ],
    }
    r = w.pat.post(
        "/api/provider/offers",
        {
            "listing_id": listing,
            "mode": "realtime",
            "tier": "flex",
            "cards": [free_when_filtered],
        },
    )
    check("acme publishes the filter-free card (201)", r.status == 201, r.body[:300])
    filtered2 = _uid(
        _accepted(
            _accept(w.base, key, LLAMA, ["acme"], 1_000, 500, tier="flex"),
            "a flex request",
        )
    )
    unfiltered2 = _uid(
        _accepted(
            _accept(w.base, key, LLAMA, ["acme"], 1_000, 500, tier="flex"),
            "a second flex request",
        )
    )
    _usage_taken(w.rudy, filtered2, usage, {"finish_reason": "content_filter"})
    _usage_taken(w.rudy, unfiltered2, usage, {"finish_reason": "length"})
    check(
        "acme's card: a filtered request is billed nothing, the prompt free too",
        _rated_net(w.base, key, filtered2) == 0,
        "",
    )
    check(
        "and unfiltered it is billed both: 0.0008 (0.0004 + 0.0004)",
        _rated_net(w.base, key, unfiltered2) == Decimal("0.0008"),
        "",
    )


# ── 6. Platform-funded −20 % vs provider-funded −20 % ────────────────────────


def fixture_06_platform_vs_provider_funded_same_charge(w: World) -> None:
    print("\n── fixture 6: platform-funded vs provider-funded −20 % ──")
    key = mint(w.uma, "umbrella", "fixture-6")
    umbrella = w.uma.get("/api/me").field("org_id", int)
    offers = objs(
        w.uma.get(f"/api/offers?model={MISTRAL}&mode=realtime&tier=standard").expect(
            200
        ),
        "offers",
    )
    globex = [o for o in offers if field(o, "provider", str) == "globex"]
    listing = field(globex[0], "listing_id", int) if len(globex) == 1 else 0
    scope: Payload = {
        "kind": "percent",
        "percent_bps": 2000,
        "listing_id": listing,
        "customer_org_id": umbrella,
    }
    rider: Payload = {
        "kind": "customer_rider",
        "customer_org_id": umbrella,
        "listing_id": listing,
        "take_bps": 550,
    }
    uids: dict[str, str] = {}

    def accept(name: str) -> None:
        uids[name] = _uid(
            _accepted(
                _accept(w.base, key, MISTRAL, ["globex"], 10_000, 2_800),
                f"request {name}",
            )
        )

    # A publish or a signature creates a row (201); ending a promotion
    # changes one that exists (200).
    def post(s: Session, path: str, body: Payload, what: str, status: int) -> None:
        r = s.post(path, body)
        check(f"{what} ({status})", r.status == status, f"{r.status} {r.body[:300]}")

    post(
        w.admin,
        "/api/promotions",
        {"code": "fixture6-platform", **scope},
        "the operator publishes a platform-funded 20 % for umbrella",
        201,
    )
    accept("platform/discounted")
    post(
        w.admin,
        "/api/contracts",
        {**rider, "take_base": "list"},
        "the operator signs umbrella a rider taking 550 bps on the LIST amount",
        201,
    )
    accept("platform/list")
    post(
        w.admin,
        "/api/promotions/fixture6-platform/end",
        {},
        "the platform's ends",
        200,
    )
    post(
        w.gil,
        "/api/provider/promotions",
        {"code": "fixture6-globex", **scope},
        "globex publishes its own (provider-funded) 20 % for umbrella",
        201,
    )
    accept("provider/list")
    post(
        w.admin,
        "/api/contracts",
        rider,
        "the rider's next version takes on the discounted amount (the default)",
        201,
    )
    accept("provider/discounted")
    post(
        w.gil,
        "/api/provider/promotions/fixture6-globex/end",
        {},
        "globex's ends",
        200,
    )
    for uid in uids.values():
        _trailer_taken(w.rudy, uid, {"tokens_in": 10_000, "tokens_out": 2_800})
        _wait_rated(w.base, key, uid, 1)
    want = {
        # (customer, provider owed, platform revenue, promo_expense)
        "platform/discounted": ("0.0576", "0.068832", "0.003168", "0.0144"),
        "platform/list": ("0.0576", "0.06804", "0.00396", "0.0144"),
        "provider/discounted": ("0.0576", "0.054432", "0.003168", "0"),
        "provider/list": ("0.0576", "0.05364", "0.00396", "0"),
    }
    for name, (customer, owed, revenue, promo) in want.items():
        books = _books(uids[name])
        got = (books.customer, books.provider, books.revenue, books.promo)
        check(
            f"{name}: customer {customer}, globex owed {owed}, platform "
            f"{revenue}, promo_expense {promo}, balanced",
            got == tuple(Decimal(x) for x in (customer, owed, revenue, promo))
            and books.balanced,
            str(got),
        )
    charged = {
        name: _statement_net(w.uma, "/api/statement", uid) for name, uid in uids.items()
    }
    payable = {
        name: _statement_net(w.gil, "/api/provider/statement", uid)
        for name, uid in uids.items()
    }
    check(
        "FIXTURE 6 on the statements: umbrella is charged 0.0576 on all four; "
        "globex's payable differs by who funded — 0.068832 / 0.06804 "
        "(platform) vs 0.054432 / 0.05364 (provider)",
        set(charged.values()) == {Decimal("0.0576")}
        and payable
        == {
            "platform/discounted": Decimal("0.068832"),
            "platform/list": Decimal("0.06804"),
            "provider/list": Decimal("0.05364"),
            "provider/discounted": Decimal("0.054432"),
        },
        f"{charged} {payable}",
    )


# ── 7. Sub-key 429 while the organization has budget ─────────────────────────


def _quota_errors(r: E2EResponse) -> list[str]:
    return strs(r.object(), "errors.quota")


def _used_remaining(
    view: JSONObject, pool: str, scope: str, limit: str
) -> tuple[int, int] | None:
    """``(used, remaining)`` of the ``limit`` reading of the grant on ``pool``
    at ``scope``; None when no such grant or reading is listed."""
    for grant in objs(view, "grants"):
        if field(grant, "pool", str) == pool and field(grant, "scope", str) == scope:
            for reading in objs(grant, "limits"):
                if field(reading, "limit", str) == limit:
                    return field(reading, "used", int), field(reading, "remaining", int)
    return None


def fixture_07_subkey_429_while_organization_has_budget(w: World) -> None:
    print("\n── fixture 7: a sub-key's 429 while the organization has budget ──")
    initech = w.cara.get("/api/me").field("org_id", int)
    key_a = mint(w.cara, "initech", "fixture-7-a")
    key_b = mint(w.cara, "initech", "fixture-7-b")
    for plan in (
        {"name": "fixture7-org-ten", "max_in_flight": 10},
        {"name": "fixture7-sub-one", "max_in_flight": 1},
    ):
        r = w.admin.post("/api/quota-plans", plan)
        check(f"the operator makes plan {plan['name']} (201)", r.status == 201)
    for body, what in (
        (
            {"org_id": initech, "plan": "fixture7-org-ten", "mode": "realtime"},
            "initech ten in flight in the realtime pool",
        ),
        (
            {
                "org_id": initech,
                "plan": "fixture7-sub-one",
                "mode": "realtime",
                "key_id": key_a.id,
            },
            "initech's key A one in flight",
        ),
    ):
        r = w.admin.post("/api/quotas", body)
        check(f"the operator grants {what} (201)", r.status == 201, r.body[:300])
    # The "1 of 10" below counts every initech request in flight in the pool,
    # the earlier fixtures' included: state that they left none, so the count
    # is this fixture's own.
    quotas = w.cara.get("/api/quotas").expect(200)
    before = _used_remaining(quotas, "realtime", "org", "max_in_flight")
    check(
        "before key A's first request initech has nothing in flight in the "
        "realtime pool: 0 of 10 used",
        before == (0, 10),
        f"{before} {str(arr(quotas, 'grants'))[:400]}",
    )
    first = _uid(
        _accepted(
            _accept(w.base, key_a, MISTRAL, ["globex"], 1_000, 100),
            "key A's first request",
        )
    )
    r = _accept(w.base, key_a, MISTRAL, ["globex"], 1_000, 100)
    check(
        "key A's second is refused 429 and the reason code is the sub-key's: "
        'errors.quota == ["key.realtime.max_in_flight"]',
        is_unified(r, 429) and _quota_errors(r) == ["key.realtime.max_in_flight"],
        f"{r.status} {r.body[:300]}",
    )
    check(
        "the refusal carries that bucket's RateLimit-Policy q=1, RateLimit r=0 "
        "and Retry-After",
        r.headers.get("ratelimit-policy") == '"key.realtime.max_in_flight";q=1'
        and r.headers.get("ratelimit") == '"key.realtime.max_in_flight";r=0'
        and r.headers.get("retry-after") == "1",
        str(r.headers),
    )
    view = w.cara.get("/api/quotas").expect(200)
    org = _used_remaining(view, "realtime", "org", "max_in_flight")
    sub = _used_remaining(view, "realtime", "key", "max_in_flight")
    check(
        "the organization has budget: 1 of 10 in flight, 9 remaining; the "
        "sub-key 1 of 1",
        org == (1, 9) and sub == (1, 0),
        str(arr(view, "grants"))[:500],
    )
    second = _uid(
        _accepted(
            _accept(w.base, key_b, MISTRAL, ["globex"], 1_000, 100),
            "the organization's other key B — only A's bucket is full —",
        )
    )
    # Leave nothing in flight: the router reports both, and key A's place is
    # free again.
    for uid in (first, second):
        _trailer_taken(w.rudy, uid, {"tokens_in": 1_000, "tokens_out": 100})
    again = _uid(
        _accepted(
            _accept(w.base, key_a, MISTRAL, ["globex"], 1_000, 100),
            "key A's next request, its first completed,",
        )
    )
    _trailer_taken(w.rudy, again, {"tokens_in": 1_000, "tokens_out": 100})


# ── 8. Unknown metric widget_tokens ──────────────────────────────────────────


def fixture_08_unknown_metric_widget_tokens_quarantined(w: World) -> None:
    print("\n── fixture 8: an unknown metric, widget_tokens ──")
    key = mint(w.cara, "initech", "fixture-8")
    accepted = _accepted(
        _accept(w.base, key, LLAMA, ["acme"], 100, 50), "a request on acme's llama"
    )
    uid = _uid(accepted)
    metrics = {"tokens_in": 100, "tokens_out": 50, "widget_tokens": 7}
    r = _usage(w.rudy, uid, metrics, {"finish_reason": "stop"})
    check(
        "the trailer carrying widget_tokens is taken (201), naming what it quarantined",
        strs(r.expect(201), "unmapped") == ["widget_tokens"],
        f"{r.status} {r.body[:300]}",
    )
    net = _rated_net(w.base, key, uid)
    priced_at = field(accepted, "priced_at", str)
    quoted = _quote_amount(w.cara, LLAMA, priced_at, "acme", 100, 50)
    check(
        "the known meters still rate: the net is exactly the quote for 100 / 50",
        net == quoted and net > 0,
        f"net {net} quote {quoted}",
    )
    rows = [
        x
        for x in objs(w.admin.get("/api/unmapped").expect(200), "unmapped")
        if field(x, "request_id", str) == uid
    ]
    check(
        "the operator's /api/unmapped shows widget_tokens once, quantity 7, "
        "reason unknown",
        [
            (
                field(x, "metric_code", str),
                nullable(x, "quantity", int),
                field(x, "reason", str),
            )
            for x in rows
        ]
        == [("widget_tokens", 7, "unknown")],
        str(rows),
    )
    check(
        "a customer cannot read the quarantine (403)",
        is_unified(w.cara.get("/api/unmapped"), 403),
        "",
    )


# ── 9. Offer paused after accept keeps the frozen offer ──────────────────────


def fixture_09_offer_paused_after_accept_keeps_frozen_offer(w: World) -> None:
    print("\n── fixture 9: an offer paused and closed after accept ──")
    key = mint(w.cara, "initech", "fixture-9")
    listing = _own_listing(w.pat, "fixture-9", "Llama (fixture 9)")
    r = w.pat.post(
        "/api/provider/offers",
        {
            "listing_id": listing,
            "mode": "realtime",
            "tier": "priority",
            "cards": [_card("frozen", "0.30", "0.60")],
        },
    )
    check("acme publishes a priority llama offer (201)", r.status == 201, r.body[:300])
    offer_id = field(r.expect(201), "id", int)
    accepted = _accepted(
        _accept(w.base, key, LLAMA, ["acme"], 3_000, 300, tier="priority"),
        "a request on it",
    )
    uid = _uid(accepted)
    frozen = obj(accepted, "rate_card")
    frozen_id = field(frozen, "id", int)
    check(
        "the snapshot froze that offer and its card",
        field(accepted, "offer_id", int) == offer_id
        and field(frozen, "name", str) == "frozen",
        str(accepted)[:300],
    )
    r = w.pat.post(f"/api/provider/listings/{listing}/state", {"state": "paused"})
    check("acme pauses the listing after accept (200)", r.status == 200, r.body[:200])
    r = w.pat.post(f"/api/provider/offers/{offer_id}/close", {"reason": "fixture 9"})
    closed = w.pat.get(f"/api/offers/{offer_id}").expect(200)
    check(
        "and closes the offer itself (200): it has ended",
        r.status == 200 and nullable(closed, "ended_at", str) is not None,
        f"{r.status} {r.body[:200]} {closed}",
    )
    check(
        "nothing new can be sold on it (409) and the index no longer lists it",
        is_unified(_accept(w.base, key, LLAMA, ["acme"], 1, 1, tier="priority"), 409)
        and arr(
            w.cara.get(f"/api/offers?model={LLAMA}&mode=realtime&tier=priority").expect(
                200
            ),
            "offers",
        )
        == [],
        "",
    )
    _trailer_taken(w.rudy, uid, {"tokens_in": 3_000, "tokens_out": 250})
    view = _wait_rated(w.base, key, uid, 1)
    snap = obj(view, "snapshot")
    check(
        "the in-flight request is rated on its frozen offer, card and contract: "
        "3,000 × 0.30 / 1M + 250 × 0.60 / 1M = 0.00105",
        field(snap, "offer_id", int) == offer_id
        and field(snap, "rate_card_id", int) == frozen_id
        and nullable(snap, "contract_id", int) == nullable(accepted, "contract_id", int)
        and _money(view, "net") == Decimal("0.00105"),
        f"{snap} {field(view, 'net', str)}",
    )
    check(
        "acme is owed 0.000945 for it (its 10 % take)",
        _statement_net(w.pat, "/api/provider/statement", uid) == Decimal("0.000945"),
        "",
    )
    first, again = asyncio.run(_ended_card_twice(frozen_id))
    check(
        "the closed offer's frozen card, loaded again for another rating, is "
        "the same built object — an ended offer's cards are kept (apart from "
        "the live ones), not rebuilt per rating",
        first is again,
        f"{id(first)} {id(again)}",
    )


async def _ended_card_twice(rate_card_id: int) -> tuple[LoadedCard, LoadedCard]:
    async def run(db: Database) -> tuple[LoadedCard, LoadedCard]:
        return await load_card(rate_card_id, db), await load_card(rate_card_id, db)

    return await _with_db(run)


# ── 10. Unbalanced after a fixture: the rater fails, not the report query ────


async def _spread_and_unratable(listing_id: int, template_uid: str) -> tuple[int, str]:
    """A second writer puts the listing under spread terms (its card states no
    provider prices, so the sign verb would refuse), then writes a request
    whose snapshot froze those terms — what the rater must refuse. The spread
    contract's id and the request's uid."""

    async def run(db: Database) -> tuple[int, str]:
        spread = await Contract.replace(
            {"scope": contract_scope(ContractKind.LISTING, listing_id=listing_id)},
            valid_until=None,
            by=None,
            reason="superseded",
            db=db,
            kind=ContractKind.LISTING,
            listing_id=listing_id,
            take_bps=None,
            report_deadline=DEFAULT_REPORT_DEADLINE,
        )
        initech = await Organization.objects.using(db).filter(slug="initech").first()
        found = (
            await InferenceRequest.objects.using(db).filter(uid=template_uid).first()
        )
        template = (
            await RequestSnapshot.objects.using(db)
            .filter(request_id=found.id, org_id=initech.id)
            .first()
        )
        now = utc_now()
        request = InferenceRequest(
            uid=f"req_{secrets.token_hex(16)}",
            org_id=template.org_id,
            pool_mode_id=template.mode_id,
            listing_id=template.listing_id,
            offer_id=template.offer_id,
            state=RequestState.RUNNING,
        )
        await request.save(db=db)
        await RequestSnapshot(
            request_id=request.id,
            org_id=template.org_id,
            key_id=None,
            user_id=template.user_id,
            model_id=template.model_id,
            mode_id=template.mode_id,
            tier_id=template.tier_id,
            listing_id=template.listing_id,
            offer_id=template.offer_id,
            deployment_id=template.deployment_id,
            provider_id=template.provider_id,
            provider_org_id=template.provider_org_id,
            rate_card_id=template.rate_card_id,
            contract_id=spread.id,
            currency=template.currency,
            priced_at=now,
            report_due_at=now + DEFAULT_REPORT_DEADLINE,
            declared={"tokens_in": 100, "max_tokens_out": 10},
        ).save(db=db)
        return spread.id, request.uid

    return await _with_db(run)


@dataclass(frozen=True, slots=True)
class RaterRecord:
    ratings: int
    lines: int
    bad_tasks: list[str]
    tasks: int
    unbalanced: list[str]


async def _rater_record(uid: str) -> RaterRecord:
    async def run(db: Database) -> RaterRecord:
        request = await InferenceRequest.objects.using(db).filter(uid=uid).first()
        tasks = await rating_jobs(db)
        return RaterRecord(
            await Rating.objects.using(db).filter(request_id=request.id).count(),
            await LedgerEntry.objects.using(db).filter(request_id=request.id).count(),
            troubled_rating_jobs(tasks),
            len(tasks),
            [str(g) for g in await unbalanced_groups(LedgerEntry, db)],
        )

    return await _with_db(run)


def _wait_issue(admin: Session, uid: str) -> JSONObject | None:
    """The operator's view of the first issue on request ``uid``, once the
    durable rating queue has opened it; None when none is opened within the
    bound."""
    deadline = time_mod.monotonic() + RATING_WAIT_SECONDS

    def found() -> JSONObject | None:
        for entry in objs(admin.get("/api/issues").expect(200), "issues"):
            if nullable(entry, "request_id", str) == uid:
                return entry
        return None

    issue = found()
    while issue is None and time_mod.monotonic() < deadline:
        time_mod.sleep(0.1)
        issue = found()
    return issue


async def _rate_later(_request_id: int) -> None:
    """The in-process sales below are rated here, by hand, not by the server's
    queue."""
    return None


def _one_sided(
    card: LoadedCard,
    terms: SplitTerms,
    metrics: Mapping[str, Decimal],
    parties: Parties,
    selection: PriceSelection | None = None,
    *,
    cap: Decimal | None = None,
) -> list[SplitLine]:
    """The rater's split with its last line dropped — a set of lines that
    cannot balance, whatever the terms (the seam the rater is fed through)."""
    return split_usage(card, terms, metrics, parties, selection, cap=cap)[:-1]


def _looks_balanced(entries: Sequence[LedgerEntry]) -> Balance:
    """A balance check that sees nothing wrong, so the lines reach COMMIT."""
    return Balance(Decimal(len(entries)), Decimal(len(entries)))


@dataclass(frozen=True, slots=True)
class Unbalanced:
    """What the rater did with a set of lines that cannot balance."""

    raised: str
    held: bool
    ratings: int
    lines: int
    issues: list[tuple[str, str, str]]
    issues_after_rerun: int
    holds_before_reject: int
    holds_after_reject: int


async def _rate_unbalanced(org_id: int, *, past_the_check: bool) -> Unbalanced:
    """Sell acme's llama in process, take its trailer, then rate it with the
    rater's split made one-sided — caught by the rater's own sum, or (with
    ``past_the_check``) let through it to the database's ``balanced_by``
    check at COMMIT (SQLSTATE 23H04)."""

    async def run(db: Database) -> Unbalanced:
        accepted = await accept_request(
            RequestOrder(LLAMA, "realtime", "standard", 100, 10, ("acme",)),
            org_id=org_id,
            user_id=None,
            key_id=None,
            db=db,
        )
        uid = accepted.request.uid
        request_id = accepted.request.id
        # The router's estimate first: the rater holds it against initech.
        await ingest_usage(
            uid,
            UsageReport(
                UsageSource.ROUTER_ESTIMATE, {"tokens_in": 100, "tokens_out": 10}
            ),
            enqueue_rating=_rate_later,
            db=db,
        )
        await rate_request(request_id, db=db)
        await ingest_usage(
            uid,
            UsageReport(
                UsageSource.STREAM_TRAILER, {"tokens_in": 100, "tokens_out": 10}
            ),
            enqueue_rating=_rate_later,
            db=db,
        )
        with ExitStack() as seams:
            seams.enter_context(patch.object(rating_module, "split_usage", _one_sided))
            if past_the_check:
                seams.enter_context(
                    patch.object(rating_module, "balance", _looks_balanced)
                )
            try:
                await rate_request(request_id, db=db)
                raised = "nothing"
            except UnbalancedLedger as exc:
                raised = str(exc)
            held = await rate_or_hold(request_id, db=db) is None
            await rate_or_hold(request_id, db=db)
        issues = await UsageIssue.objects.using(db).filter(request_id=request_id).all()
        holds = UsageHold.objects.using(db).filter(request_id=request_id)
        held_before = await holds.current(utc_now()).count()
        for issue in issues:
            await reject_issue(issue.uid, by=None, note="write off", db=db)
        return Unbalanced(
            raised,
            held,
            await Rating.objects.using(db).filter(request_id=request_id).count(),
            await LedgerEntry.objects.using(db).filter(request_id=request_id).count(),
            [(i.kind.value, i.opened_by.value, i.detail) for i in issues],
            len(issues),
            held_before,
            await holds.current(utc_now()).count(),
        )

    return await _with_db(run)


def _unbalanced_checks(w: World) -> None:
    """The rater facing a genuinely unbalanced set of lines: refused inside
    its transaction by its own sum, and — past that sum — by the database at
    COMMIT; either way nothing commits, the refusal is an unratable issue the
    platform opened (once), and it is never handed to the queue to retry."""
    initech = asyncio.run(_org_id("initech"))
    for past, where, marker in (
        (False, "the rater's own sum", "debits"),
        (True, "the database at COMMIT (23H04)", "COMMIT"),
    ):
        out = asyncio.run(_rate_unbalanced(initech, past_the_check=past))
        check(
            f"a one-sided set of lines is refused by {where}: UnbalancedLedger, "
            "no rating and no line committed, held as ONE unratable issue the "
            "platform opened (a second run opens nothing new), never retried",
            marker in out.raised
            and out.held
            and out.ratings == 0
            and out.lines == 0
            and len(out.issues) == 1
            and out.issues[0][:2] == ("unratable", "platform")
            and marker in out.issues[0][2]
            and out.issues_after_rerun == 1,
            str(out),
        )
        check(
            f"({where}) the estimate's hold stays open while the issue waits, "
            "and rejecting it — the usage written off — releases the hold",
            out.holds_before_reject == 1 and out.holds_after_reject == 0,
            f"before {out.holds_before_reject} after {out.holds_after_reject}",
        )
    found, cleared = asyncio.run(_stale_hold_finding())
    check(
        "a hold still open on a finished request with nothing to decide is the "
        "doctor's finding past the grace (open_issues WARN), and gone once closed",
        found.status is CheckStatus.WARN
        and "hold" in found.message
        and "hold" not in cleared.message,
        f"{found.status} {found.message} / {cleared.status} {cleared.message}",
    )
    lagging, caught_up = asyncio.run(_rating_lag(asyncio.run(_org_id("initech"))))
    check(
        "billable usage left unrated past the grace (the rating queue stopped) "
        "is the doctor's rating_backlog WARN, and a PASS once rated",
        lagging.status is CheckStatus.WARN
        and "not rated" in lagging.message
        and caught_up.status is CheckStatus.PASS,
        f"{lagging.status} {lagging.message} / {caught_up.status} {caught_up.message}",
    )
    held, answered, seen = asyncio.run(_second_finding())
    check(
        "a finding of another kind about a usage record that already holds an "
        "issue joins that issue (one per record) and is logged with what it "
        "found — never dropped silently",
        answered == held
        and any("declaration_mismatch" in line and held in line for line in seen),
        f"{held} {answered} {seen}",
    )


async def _second_finding() -> tuple[str, str, list[str]]:
    """A declaration-mismatch finding about a usage record that already
    holds an unratable issue: which issue the verb answers, and the warnings
    it logged."""

    async def run(db: Database) -> tuple[str, str, list[str]]:
        held = (
            await UsageIssue.objects.using(db)
            .filter(kind=IssueKind.UNRATABLE, usage_record_id__isnull=False)
            .order_by("-id")
            .first()
        )
        request = (
            await InferenceRequest.objects.using(db).filter(id=held.request_id).first()
        )
        snapshot = (
            await RequestSnapshot.objects.using(db)
            .filter(request_id=request.id)
            .first()
        )
        seen: list[str] = []

        def capture(record: LogRecord, message: str) -> None:
            seen.append(str(message))

        sink = logger.add(capture, level="WARNING", enqueue=False)
        try:
            async with db.transaction():
                answered = await open_issue(
                    await request_subject(request, snapshot, db),
                    opened_by=IssueParty.PLATFORM,
                    kind=IssueKind.DECLARATION_MISMATCH,
                    detail="measured input outside the declared band",
                    usage_record_id=held.usage_record_id,
                    db=db,
                )
        finally:
            # Every record logged before this has reached the sink.
            logger.complete()
            logger.remove(sink)
        return held.uid, answered.uid, seen

    return await _with_db(run)


async def _stale_hold_finding() -> tuple[CheckResult, CheckResult]:
    """A hold left open by hand on a finished request with nothing to decide
    (what rejecting its unratable issue used to leave): the doctor's
    open_issues past the grace, then after the hold is closed again."""

    async def run(db: Database) -> tuple[CheckResult, CheckResult]:
        written_off = (
            await UsageIssue.objects.using(db)
            .filter(kind=IssueKind.UNRATABLE, usage_record_id__isnull=False)
            .order_by("-id")
            .first()
        )
        request = (
            await InferenceRequest.objects.using(db)
            .filter(id=written_off.request_id)
            .first()
        )
        snapshot = (
            await RequestSnapshot.objects.using(db)
            .filter(request_id=request.id)
            .first()
        )
        # Its trailer's record: the estimate's record already names the hold
        # that the rejection closed.
        record = (
            await UsageRecord.objects.using(db)
            .filter(request_id=request.id)
            .order_by("-id")
            .first()
        )
        await UsageHold.open(
            {"request_id": request.id},
            valid_until=None,
            db=db,
            org_id=snapshot.org_id,
            usage_record_id=record.id,
            rate_card_id=snapshot.rate_card_id,
            amount=Decimal("0.000001"),
            currency=snapshot.currency,
        )
        ctx = DoctorContext(database_url=DB_URL)
        try:
            with shifted_wall_clock() as clock:
                clock.advance(FINALIZE_GRACE + timedelta(minutes=1))
                found = (await asyncio.to_thread(open_issues, ctx))[0]
        finally:
            await UsageHold.close({"request_id": request.id}, reason="test", db=db)
        return found, (await asyncio.to_thread(open_issues, ctx))[0]

    return await _with_db(run)


async def _rating_lag(org_id: int) -> tuple[CheckResult, CheckResult]:
    """A trailer taken with its rating never enqueued (a stopped rating
    queue): the doctor's rating_backlog past the grace, then once rated."""

    async def run(db: Database) -> tuple[CheckResult, CheckResult]:
        accepted = await accept_request(
            RequestOrder(LLAMA, "realtime", "standard", 100, 10, ("acme",)),
            org_id=org_id,
            user_id=None,
            key_id=None,
            db=db,
        )
        await ingest_usage(
            accepted.request.uid,
            UsageReport(
                UsageSource.STREAM_TRAILER, {"tokens_in": 100, "tokens_out": 10}
            ),
            enqueue_rating=_rate_later,
            db=db,
        )
        ctx = DoctorContext(database_url=DB_URL)
        with shifted_wall_clock() as clock:
            clock.advance(FINALIZE_GRACE + timedelta(minutes=1))
            lagging = (await asyncio.to_thread(rating_backlog_check, ctx))[0]
            await rate_request(accepted.request.id, db=db)
            caught_up = (await asyncio.to_thread(rating_backlog_check, ctx))[0]
        return lagging, caught_up

    return await _with_db(run)


async def _org_id(slug: str) -> int:
    async def run(db: Database) -> int:
        org = await Organization.objects.using(db).filter(slug=slug).first()
        return 0 if org is None else org.id

    return await _with_db(run)


def fixture_10_unbalanced_ledger_fails_the_rater_not_the_report_query(w: World) -> None:
    print("\n── fixture 10: a sale that cannot balance fails the rater ──")
    key = mint(w.cara, "initech", "fixture-10")
    listing = _own_listing(w.pat, "fixture-10", "Llama (fixture 10)")
    r = w.pat.post(
        "/api/provider/offers",
        {
            "listing_id": listing,
            "mode": "realtime",
            "tier": "realtime",
            # No provider prices: under a take contract it balances; under
            # spread terms the provider would be owed nothing it could name.
            "cards": [_card("take-only", "0.20", "0.40")],
        },
    )
    check("acme publishes a realtime-tier llama offer (201)", r.status == 201, r.body)
    template = _uid(
        _accepted(
            _accept(w.base, key, LLAMA, ["acme"], 100, 10, tier="realtime"),
            "a request on it under acme's take",
        )
    )
    _trailer_taken(w.rudy, template, {"tokens_in": 100, "tokens_out": 10})
    check(
        "under a take contract it rates and balances (100 × 0.20 / 1M + "
        "10 × 0.40 / 1M = 0.000024)",
        _rated_net(w.base, key, template) == Decimal("0.000024")
        and _books(template).balanced,
        "",
    )
    _spread_id, uid = asyncio.run(_spread_and_unratable(listing, template))
    r = _accept(w.base, key, LLAMA, ["acme"], 100, 10, tier="realtime")
    check(
        "under the second writer's spread terms accept refuses the sale (409)",
        is_unified(r, 409) and "cannot be rated" in detail(r),
        f"{r.status} {r.body[:300]}",
    )
    r = _usage(w.rudy, uid, {"tokens_in": 100, "tokens_out": 10}, {})
    check(
        "the report query is not what fails: the router's trailer for the "
        "frozen unratable sale is taken (201)",
        field(r.expect(201), "duplicate", bool) is False,
        f"{r.status} {r.body[:300]}",
    )
    issue = _wait_issue(w.admin, uid)
    check(
        "the RATER fails: its refusal is held as an unratable issue the "
        "platform opened, naming the provider side it cannot balance",
        issue is not None
        and field(issue, "kind", str) == IssueKind.UNRATABLE.value
        and field(issue, "opened_by", str) == "platform"
        and field(issue, "state", str) == "open"
        and "provider" in field(issue, "detail", str),
        str(issue)[:400],
    )
    record = asyncio.run(_rater_record(uid))
    check(
        "nothing was rated or written for it, no rating task was retried or "
        "dead-lettered, and the journal is balanced",
        record.ratings == 0
        and record.lines == 0
        and record.tasks > 0
        and record.bad_tasks == []
        and record.unbalanced == [],
        str(record),
    )
    view = _view(w.base, key, uid)
    check(
        "the customer still reads the request: its usage, no rating, net 0, "
        "the unratable issue open",
        [field(u, "source", str) for u in objs(view, "usage")] == ["stream_trailer"]
        and arr(view, "ratings") == []
        and _money(view, "net") == 0
        and [
            (field(i, "kind", str), field(i, "state", str))
            for i in objs(view, "issues")
        ]
        == [("unratable", "open")],
        str(view)[:400],
    )
    issue_uid = "" if issue is None else field(issue, "id", str)
    r = w.admin.post(f"/api/issues/{issue_uid}/reject", {"note": "write off"})
    check(
        "the operator writes it off by rejecting it",
        field(r.expect(200), "state", str) == "rejected",
        f"{r.status} {r.body[:200]}",
    )
    _unbalanced_checks(w)


# ── The run ──────────────────────────────────────────────────────────────────


async def _journal_balanced(when: str) -> None:
    async def run(db: Database) -> tuple[list[str], int]:
        groups = await unbalanced_groups(LedgerEntry, db)
        return [str(g) for g in groups], await LedgerEntry.objects.using(db).count()

    groups, lines = await _with_db(run)
    check(
        f"{when}: no ledger group is out of balance ({lines} lines)",
        groups == [] and lines > 0,
        str(groups),
    )


FIXTURES: tuple[Callable[[World], None], ...] = (
    fixture_01_windows_1659_vs_1701_et,
    fixture_02_trailer_then_report_one_reversal_bundle,
    fixture_03_report_after_deadline_opens_issue_invoice_unchanged,
    fixture_04_batch_item_expired_zero_bill_completed_partial,
    fixture_05_content_filter_completion_free_prompt_per_card,
    fixture_06_platform_vs_provider_funded_same_charge,
    fixture_07_subkey_429_while_organization_has_budget,
    fixture_08_unknown_metric_widget_tokens_quarantined,
    fixture_09_offer_paused_after_accept_keeps_frozen_offer,
    fixture_10_unbalanced_ledger_fails_the_rater_not_the_report_query,
)


def main() -> bool:
    print("=" * 64)
    print("marketplace — the ten fixtures to keep forever")
    print("=" * 64)
    env = {"HYPER_DATABASE_URL": DB_URL}
    try:
        hyper_setup(APP, seed=SEED, drop=True, env={**os.environ, **env})
    except HyperSetupError as exc:
        print(exc)
        check("database set up and seeded", False, str(exc)[:500])
        return finish()
    check("database set up and seeded", True)
    with AppRunner(
        APP, port=PORT, readiness_path="/health", env=env, follows_clock=True
    ) as runner:
        base = runner.url()
        world = World(
            runner,
            base,
            sign_in(base, "admin", ADMIN_PASSWORD),
            sign_in(base, "pat"),
            sign_in(base, "gil"),
            sign_in(base, "cara"),
            sign_in(base, "uma"),
            sign_in(base, "rudy"),
        )
        for fixture in FIXTURES:
            fixture(world)
    asyncio.run(_journal_balanced("after the ten fixtures"))
    return finish()


if __name__ == "__main__":
    run_main(main)
