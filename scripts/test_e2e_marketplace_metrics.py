#!/usr/bin/env python3
# hyper-test: e2e
"""Rate cards that price catalog metrics, and a quarantined code mapped (M5c, M5b).

One fresh database (``hyper setup --drop --seed``), one native server
(``AppRunner``, the real clock) and — for the closes — the platform's wall
clock moved in this process (``testkit.clock.shifted_wall_clock``). ``P`` is
the month the server is in.

  - **publishing**: a card is a list of per-metric prices (``prices``:
    metric, amount per ``per`` of a unit, the provider's list); a code the
    catalog does not know, a fact, a sum priced beside a part of it
    (double billing), a metric priced twice, a unit of another dimension, a
    provider list for one metric only, and an override of a metric the card
    does not sell are each refused 400; the spread check judges EVERY metric
    (a reasoning price the provider is owed with none stated, or above the
    customer's, is refused, naming the metric); the card as read shows each
    metric on the usage meter in its unit;
  - **rating**: the seed's reasoning card (uncached input 0.55, content 2.19,
    reasoning 2.19, cached input tokens 0.14 per million; acme's 10 % take)
    rates 15,000 in (10,000 uncached), 800 content out, 2,000
    reasoning and 5,000 cached input tokens to exactly 0.012332 — a line per metric —
    and acme is owed 0.0110988; the billable ``tool_calls`` it does not sell
    is listed ``unpriced`` and rated at nothing; fixture 2 as written — a
    provider report with 2,400 reasoning tokens re-rates in one reversal
    bundle to 0.013208; the usage page's catalog meter counts the final
    reasoning and cached input tokens;
  - **quoting**: a declared input quantity (``images_in``) is priced on a
    card that sells it; an output meter declared is refused 400;
  - **promotions over catalog metrics**: a platform −10 % restricted to
    ``reasoning_tokens`` discounts that line alone (0.000438); a promotion on
    a code that is not a billable catalog metric is refused 400;
  - **fixture 8**: an unknown ``cached_tokens`` (and ``widget_tokens``) is
    quarantined while the known meters rate (a cache read under an unknown
    code is ordinary input until the code is mapped: tokens_in is every
    input token, and its uncached remainder is what the stated cache parts
    leave);
  - **the close of P with the new metrics**: the statements reconcile to zero
    and the invoice carries a line per metric (reasoning, cached input tokens);
  - **mapping (M5b)**: the operator maps ``cached_tokens`` onto
    ``cached_tokens_in`` (refused: a known code, a code never quarantined,
    a fact target, a derived target, both or neither, twice, a customer);
    every request whose usage carried it is decided ONCE on its FROZEN card:
    two whose card sells cached input tokens are re-rated (a reversal bundle, the
    lines posted in P+1 as adjustments — P's statements do not move and still
    reconcile — the usage page corrected on the catalog meter), one on a card
    that does not sell them is ``unpriced`` (recorded, nothing changes), and
    a provisional one keeps its settlement clock (the provider's report
    still supersedes the adjustment, its own ``cached_tokens`` recorded as
    cached input tokens); a run again decides nothing; after the mapping a report's
    ``cached_tokens`` is recorded as ``cached_tokens_in`` (a replay is a
    duplicate, a changed one 409), and one also stating the metric itself
    has the code quarantined ``duplicate``;
  - **a quantity never lost**: a late report carrying ``cached_tokens`` is
    disputed when the code is mapped (``not_billed`` for that request), and
    accepting it later bills the report's 3,000 as cached input tokens; an operator's
    corrected-usage acceptance carries the billed usage's quarantined code;
    ``/api/unmapped`` lists each code once per request (the record holding
    it now, never a replaced record's copy);
  - **a code defined, not aliased**: ``widget_tokens`` defined as a metric of
    its own re-rates nothing (no frozen card could sell a code the catalog
    did not know) — every request that carried it is ``unpriced`` — and a
    later report records it as a metric, listed ``unpriced``;
  - **a race** through the shared harness (``_marketplace_race``): a
    mapping's re-rating of a request and the provider's report of it, both
    in flight at once behind a held row lock, three rounds — whichever wins,
    the report is the one final usage, its mapped code recorded as the
    metric, the mapping decided once, the request priced once and balanced;
  - **the doctor** (``marketplace.remap_backlog``): a mapping whose re-rating
    has not reached a request that carried its code is a WARN naming the
    code once past the grace, and a PASS once it has;
  - **the close of P+1**: its statements reconcile, the re-ratings are
    adjustment lines on the cache-read metric; every request balances.

Peak RSS from the run JSON: about 450 MB (this process, the setup subprocess
and the native server; every body is a few hundred bytes).

Usage:
    uv run hyper-test e2e_marketplace_metrics
"""

import asyncio
import os
import sys
import time as time_mod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import date, datetime, timedelta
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

from hyperdjango.clock import utc_now  # noqa: E402
from hyperdjango.database import Database  # noqa: E402
from hyperdjango.doctor import CheckStatus, DoctorContext  # noqa: E402
from hyperdjango.jobs.queue import JobQueue  # noqa: E402
from hyperdjango.journal import unbalanced_groups  # noqa: E402
from hyperdjango.metering import MeterEngine  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.clock import shifted_wall_clock  # noqa: E402
from hyperdjango.testkit.reads import (  # noqa: E402
    JSONObject,
    arr,
    field,
    nullable,
    obj,
    objs,
    strs,
)
from hyperdjango.webhooks import install_webhooks  # noqa: E402
from services.marketplace.checks import (  # noqa: E402
    FINALIZE_GRACE,
    remap_backlog_check,
)
from services.marketplace.models import (  # noqa: E402
    InferenceRequest,
    LedgerEntry,
    MetricDirection,
    MetricMapping,
    MetricRemap,
    Provider,
    Rating,
    RemapOutcome,
    RequestSnapshot,
    SettlementPeriod,
    Statement,
    StatementLine,
    StatementView,
    UsageMetric,
    UsageRecord,
)
from services.marketplace.periods import (  # noqa: E402
    following,
    period_end,
    period_of,
)
from services.marketplace.policy import NewMetric, map_metric  # noqa: E402
from services.marketplace.rating import rate_request  # noqa: E402
from services.marketplace.reports import (  # noqa: E402
    ProviderReport,
    ReportTaken,
    finalize_due_usage,
    ingest_provider_report,
    remap_request,
    remap_requests,
)
from services.marketplace.settlement import close_period, reconcile  # noqa: E402

PORT = TEST_PORTS["marketplace_metrics"]
APP = service_app("marketplace")
SEED = service_seed("marketplace")

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

# The closes this file runs in process announce statements through the
# webhook outbox in their own transaction; the delivery tasks go on a queue of
# this file's that is never started (no endpoint is registered here).
install_webhooks(JobQueue(Database(DB_URL), name="marketplace.webhooks.metrics_e2e"))

LLAMA = "meta-llama/llama-3.1-70b"
REASONER = "deepseek/deepseek-r1"
USD = "USD"
ONE_SECOND = timedelta(seconds=1)

# timing-window: the longest the durable rating queue may take to pick up a
# task (a rating, or a mapping's re-rating) and write its rows; each wait ends
# as soon as they are there.
QUEUE_WAIT_SECONDS = 30.0

RACE_ROUNDS = 3

# timing-window: a harness defect's bound — the race's wait ends the moment
# both writers are seen blocked behind the held row lock.
LOCK_WAIT_SECONDS = 20.0


# ── Helpers ──────────────────────────────────────────────────────────────────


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


@dataclass
class World:
    """The server, and the sessions, keys and requests the tours share."""

    runner: AppRunner
    base: str
    admin: Session
    pat: Session
    cara: Session
    rudy: Session
    cara_key: str
    acme_key: str
    uids: dict[str, str] = dataclass_field(default_factory=dict)
    issues: dict[str, str] = dataclass_field(default_factory=dict)
    #: An issue opened in this process on the moved clock, by name: an instant
    #: after it was opened (the server decides it on that clock).
    opened: dict[str, datetime] = dataclass_field(default_factory=dict)
    period: date = dataclass_field(default_factory=lambda: period_of(utc_now()))


def _accept(w: World, model: str, providers: list[str], tin: int, tout: int) -> str:
    r = Session(w.base).post(
        "/api/v1/requests",
        {
            "model": model,
            "tokens_in": tin,
            "max_tokens_out": tout,
            "allow_providers": providers,
        },
        headers=bearer(w.cara_key),
    )
    return field(r.expect(201), "id", str)


def _trailer(w: World, uid: str, metrics: dict[str, int]) -> E2EResponse:
    return w.rudy.post(
        f"/api/v1/requests/{uid}/usage",
        {"source": "stream_trailer", "metrics": metrics, "facts": {}},
    )


def _report(
    w: World, uid: str, generation: str, metrics: dict[str, int]
) -> E2EResponse:
    return Session(w.base).post(
        "/api/provider/reports",
        {"request_id": uid, "generation_id": generation, "metrics": metrics},
        headers=bearer(w.acme_key),
    )


def _view(w: World, uid: str) -> JSONObject:
    return (
        Session(w.base)
        .get(f"/api/v1/requests/{uid}", headers=bearer(w.cara_key))
        .expect(200)
    )


def _wait_rated(w: World, uid: str, ratings: int) -> JSONObject:
    deadline = time_mod.monotonic() + QUEUE_WAIT_SECONDS
    view = _view(w, uid)
    while len(arr(view, "ratings")) < ratings and time_mod.monotonic() < deadline:
        time_mod.sleep(0.1)
        view = _view(w, uid)
    check(
        f"request {uid[:12]}… has {ratings} rating(s)",
        len(arr(view, "ratings")) == ratings,
        str(view)[:400],
    )
    return view


def _net(view: JSONObject) -> Decimal:
    """A request view's net receivable, exact."""
    return Decimal(field(view, "net", str))


def _lines(view: JSONObject, rating_index: int) -> dict[str, Decimal]:
    """A request's fresh receivable lines of its ``rating_index``-th rating,
    by metric."""
    rating = field(view, f"ratings.{rating_index}.id", int)
    return {
        field(x, "metric_code", str): Decimal(field(x, "amount", str))
        for x in objs(view, "ledger")
        if field(x, "rating_id", int) == rating and nullable(x, "reverses", int) is None
    }


def _reversals(view: JSONObject) -> list[JSONObject]:
    """A request view's ledger lines that reverse another."""
    return [x for x in objs(view, "ledger") if nullable(x, "reverses", int) is not None]


def _finalities(view: JSONObject) -> list[tuple[str, str]]:
    """Each usage record of a request view as (source, finality)."""
    return [
        (field(u, "source", str), field(u, "finality", str))
        for u in objs(view, "usage")
    ]


def _catalog_usage(s: Session) -> JSONObject:
    """The organization's usage page: every metric on the one usage meter."""
    return obj(s.get("/api/usage").expect(200), "usage")


def _count(usage: JSONObject, code: str) -> int:
    return int(field(usage, code, float))


def _outcomes(w: World, code: str) -> dict[str, int]:
    """What the mapping of ``code`` decided so far, by outcome."""
    for m in objs(w.admin.get("/api/metrics/mappings").expect(200), "mappings"):
        if field(m, "code", str) == code:
            requests = obj(m, "requests")
            return {outcome: field(requests, outcome, int) for outcome in requests}
    check(f"the mapping of {code} is listed", False, code)
    return {}


def _wait_remapped(w: World, code: str, decided: int) -> dict[str, int]:
    """The outcomes of the mapping of ``code`` once its re-rating decided
    ``decided`` requests (it runs on the rating queue)."""
    deadline = time_mod.monotonic() + QUEUE_WAIT_SECONDS
    found = _outcomes(w, code)
    while sum(found.values()) < decided and time_mod.monotonic() < deadline:
        time_mod.sleep(0.1)
        found = _outcomes(w, code)
    return found


def _unmapped(w: World) -> list[JSONObject]:
    """The operator's quarantine rows."""
    return objs(w.admin.get("/api/unmapped").expect(200), "unmapped")


async def _with_db[T](fn: Callable[[Database], Awaitable[T]]) -> T:
    return await with_db(DB_URL, fn)


# ── Publishing ───────────────────────────────────────────────────────────────


def _tokens(
    metric: str, amount: str, provider: str | None = None
) -> dict[str, str | int]:
    """``metric`` per million tokens (and the provider's own list, when given)."""
    price: dict[str, str | int] = {
        "metric": metric,
        "amount": amount,
        "per": 1,
        "unit": "M_tokens",
    }
    if provider is not None:
        price["provider_amount"] = provider
    return price


def _card(*more: dict, provider: bool = False, **extra: object) -> dict:
    """A reasoning card — input 0.60 and the visible completion 2.40 per
    million (and, with ``provider``, the provider's list 0.50 / 2.00) — plus
    ``more`` prices."""
    return {
        "name": "c",
        "currency": USD,
        "prices": [
            _tokens("tokens_in", "0.60", "0.50" if provider else None),
            _tokens("content_tokens_out", "2.40", "2.00" if provider else None),
            *more,
        ],
        **extra,
    }


def publishing_tour(w: World) -> int:
    """A card prices any catalog metric; what it may not sell is refused. The
    listing the tour published on."""
    print("\n── publishing metric prices ──")
    r = w.pat.post(
        "/api/provider/listings",
        {"model": REASONER, "display_name": "R1 (bf16)", "provider_ref": "bf16"},
    )
    listing = field(r.expect(201), "id", int)
    check(
        "acme lists the reasoning model a second time and it goes on sale "
        "(submitted, approved)",
        _on_sale(w.pat, listing),
        f"{r.status} {r.body[:200]}",
    )
    offer = {"listing_id": listing, "mode": "realtime", "tier": "flex"}

    refusals = [
        (
            "a code the catalog does not know",
            {"metric": "moon_units", "amount": "1"},
            "not a metric in the catalog",
        ),
        ("a fact", {"metric": "finish_reason", "amount": "1"}, "fact"),
        (
            "a sum beside a part of it (tokens_out beside the content it sums)",
            _tokens("tokens_out", "1"),
            "twice",
        ),
        (
            "a sum beside a part of it (tokens_in — every input token — beside "
            "the cached input it sums)",
            _tokens("cached_tokens_in", "0.10"),
            "twice",
        ),
        ("a metric priced twice", _tokens("tokens_in", "1"), "priced twice"),
        (
            "a unit of another dimension (reasoning tokens per minute)",
            {"metric": "reasoning_tokens", "amount": "1", "unit": "min"},
            "measures",
        ),
        (
            "a provider list for one metric only",
            {"metric": "tool_calls", "amount": "0.01", "provider_amount": "0.005"},
            "what the provider is owed",
        ),
    ]
    for what, price, reason in refusals:
        r = w.pat.post("/api/provider/offers", {**offer, "cards": [_card(price)]})
        check(
            f"a card pricing {what} is refused 400, by name",
            is_unified(r, 400) and reason in detail(r),
            r.body[:200],
        )

    r = w.pat.post(
        "/api/provider/offers",
        {
            **offer,
            "cards": [_card(_tokens("reasoning_tokens", "2.40"), provider=True)],
        },
    )
    check(
        "spread per metric: reasoning tokens the customer pays for with no "
        "provider list, on a card that states one, are refused 400 by name",
        is_unified(r, 400) and "reasoning_tokens" in detail(r),
        r.body[:300],
    )
    r = w.pat.post(
        "/api/provider/offers",
        {
            **offer,
            "cards": [
                _card(_tokens("reasoning_tokens", "2.40", "2.60"), provider=True)
            ],
        },
    )
    check(
        "spread per metric: a provider reasoning price above the customer's is "
        "refused 400 by name",
        is_unified(r, 400) and "reasoning_tokens" in detail(r),
        r.body[:300],
    )
    predicates = {
        field(p, "code", str): field(p, "id", int)
        for p in objs(w.pat.get("/api/predicates").expect(200), "predicates")
    }
    content_filter = predicates["content-filter"]
    r = w.pat.post(
        "/api/provider/offers",
        {
            **offer,
            "cards": [
                _card(
                    overrides=[
                        {
                            "predicate_id": content_filter,
                            "metric": "tool_calls",
                            "amount": "0",
                        }
                    ]
                )
            ],
        },
    )
    check(
        "an override of a metric the card does not sell is refused 400",
        is_unified(r, 400) and "tool_calls" in detail(r),
        r.body[:200],
    )
    r = w.pat.post(
        "/api/provider/offers",
        {
            **offer,
            "cards": [
                _card(
                    {"metric": "images_in", "amount": "0.002"},
                    {"metric": "tool_calls", "amount": "0.01"},
                    {"metric": "web_search", "amount": "0"},
                    overrides=[
                        {
                            "predicate_id": content_filter,
                            "metric": "tool_calls",
                            "amount": "0",
                        }
                    ],
                )
            ],
        },
    )
    rows = {
        (field(p, "dimension", str), field(p, "predicate", str)): p
        for p in objs(r.expect(201), "cards.0.prices")
        if field(p, "party", str) == "customer"
    }
    image = rows[("images_in", "any")]
    check(
        "a card selling images, tool calls and a free web search publishes "
        "(201); each metric is on the usage meter in its canonical unit (a "
        "unit left out), and an output-phase override may zero a metric the "
        "card sells",
        field(image, "meter", str) == "marketplace_usage"
        and field(image, "unit", str) == "images"
        and Decimal(field(image, "amount", str)) == Decimal("0.002")
        and Decimal(field(image, "per", str)) == Decimal(1)
        and field(rows[("tool_calls", "any")], "unit", str) == "requests"
        and Decimal(field(rows[("web_search", "any")], "amount", str)) == Decimal(0)
        and ("tool_calls", "content-filter") in rows,
        f"{r.status} {r.body[:400]}",
    )
    return listing


def quoting_tour(w: World) -> None:
    print("\n── quoting declared input quantities ──")
    ask = {
        "model": REASONER,
        "tier": "flex",
        "tokens_in": 1_000_000,
        "tokens_out": 0,
        "quantities": {"images_in": 3},
    }
    r = w.cara.post("/api/quote", ask)
    line = obj(r.expect(200), "lines.0")
    cost = {
        field(c, "dimension", str): Decimal(field(c, "amount", str))
        for c in objs(line, "cost.lines")
    }
    check(
        "a declared image count is priced on the card that sells it: 0.60 for "
        "the tokens and 3 × 0.002 = 0.006 for the images, 0.606 in all",
        cost.get("images_in") == Decimal("0.006")
        and Decimal(field(line, "cost.amount", str)) == Decimal("0.606"),
        f"{r.status} {r.body[:400]}",
    )
    r = w.cara.post("/api/quote", {**ask, "quantities": {"reasoning_tokens": 5}})
    check(
        "an output meter is not declared before the call (400)",
        is_unified(r, 400),
        r.body[:200],
    )
    r = w.cara.post("/api/quote", {**ask, "quantities": {"moon_units": 5}})
    check("an unknown quantity is refused 400", is_unified(r, 400), r.body[:200])


# ── Rating ───────────────────────────────────────────────────────────────────


REASONED = {
    "tokens_in": 15_000,
    "content_tokens_out": 800,
    "reasoning_tokens": 2_000,
    "cached_tokens_in": 5_000,
    "tool_calls": 3,
}


def rating_tour(w: World) -> None:
    print("\n── a card pricing reasoning and cached input tokens ──")
    before = _catalog_usage(w.cara)
    uid = _accept(w, REASONER, ["acme"], 10_000, 1_000)
    w.uids["r0"] = uid
    r = _trailer(w, uid, REASONED)
    check("the trailer is taken (201)", r.status == 201, r.body[:200])
    view = _wait_rated(w, uid, 1)
    check(
        "rated exactly on the frozen card: 0.0055 in, 0.001752 out, 0.00438 "
        "reasoning, 0.0007 cached input tokens — net 0.012332",
        _lines(view, 0)
        == {
            "uncached_tokens_in": Decimal("0.0055"),
            "content_tokens_out": Decimal("0.001752"),
            "reasoning_tokens": Decimal("0.00438"),
            "cached_tokens_in": Decimal("0.0007"),
        }
        and _net(view) == Decimal("0.012332"),
        f"{_lines(view, 0)} {_net(view)}",
    )
    check(
        "the billable tool calls the card does not sell are listed unpriced "
        "(rated at nothing), never silent",
        strs(view, "unpriced") == ["tool_calls"],
        str(arr(view, "unpriced")),
    )
    owed = {
        field(row, "request_id", str): row
        for row in objs(w.pat.get("/api/provider/statement").expect(200), "results")
    }[uid]
    check(
        "acme is owed 0.0110988 (the list less its 10 % take, per metric)",
        Decimal(field(owed, "net", str)) == Decimal("0.0110988"),
        str(owed)[:300],
    )
    r = _report(w, uid, "acme-r0", {**REASONED, "reasoning_tokens": 2_400})
    check(
        "fixture 2 as written: acme reports 2,400 reasoning tokens before the "
        "deadline — final at once",
        field(r.expect(201), "outcome", str) == "superseded",
        r.body[:300],
    )
    view = _wait_rated(w, uid, 2)
    reversals = _reversals(view)
    check(
        "one reversal bundle, the report wins: the four receivable lines "
        "reversed and four written, net 0.013208 (+400 × 2.19 / 1M)",
        len(reversals) == 4
        and _lines(view, 1).get("reasoning_tokens") == Decimal("0.005256")
        and _net(view) == Decimal("0.013208"),
        f"{len(reversals)} {_lines(view, 1)} {_net(view)}",
    )
    after = _catalog_usage(w.cara)
    check(
        "the usage page's catalog meter counts the final usage once: +2,400 "
        "reasoning, +5,000 cached input tokens, +3 tool calls",
        _count(after, "reasoning_tokens") - _count(before, "reasoning_tokens") == 2_400
        and _count(after, "cached_tokens_in") - _count(before, "cached_tokens_in")
        == 5_000
        and _count(after, "tool_calls") - _count(before, "tool_calls") == 3,
        f"{before} → {after}",
    )


def promotion_tour(w: World, acme_listing: int) -> None:
    print("\n── a promotion restricted to one catalog metric ──")
    body = {
        "code": "reasoning-tenth",
        "kind": "percent",
        "percent_bps": 1000,
        "dimension": "reasoning_tokens",
        "listing_id": acme_listing,
    }
    for bad in ("moon_units", "finish_reason", "seat_hours"):
        r = w.admin.post(
            "/api/promotions", {**body, "code": f"bad-{bad[:8]}", "dimension": bad}
        )
        check(
            f"a promotion on {bad} (not a billable catalog metric) is refused 400",
            is_unified(r, 400),
            r.body[:200],
        )
    r = w.admin.post("/api/promotions", body)
    check("the operator publishes it (201)", r.status == 201, r.body[:200])
    uid = _accept(w, REASONER, ["acme"], 10_000, 1_000)
    w.admin.post("/api/promotions/reasoning-tenth/end", {})
    r = _trailer(w, uid, REASONED)
    view = _wait_rated(w, uid, 1)
    discounts = [
        x
        for x in objs(view, "ledger")
        if field(x, "account", str) == "customer_receivable"
    ]
    check(
        "a −10 % on reasoning tokens discounts that line alone: the customer "
        "owes 0.012332 − 0.000438 = 0.011894, the reasoning line 0.003942",
        _net(view) == Decimal("0.011894")
        and _lines(view, 0).get("reasoning_tokens") == Decimal("0.003942")
        and _lines(view, 0).get("cached_tokens_in") == Decimal("0.0007")
        and len(discounts) == 4,
        f"{_net(view)} {_lines(view, 0)}",
    )


# ── Fixture 8, the close of P ────────────────────────────────────────────────


def fixture_8_tour(w: World) -> None:
    print("\n── fixture 8: unknown codes quarantined, known meters rate ──")
    w.uids["r1"] = _accept(w, REASONER, ["acme"], 1_000, 200)
    r = _trailer(
        w,
        w.uids["r1"],
        {
            "tokens_in": 5_000,
            "content_tokens_out": 100,
            "cached_tokens": 4_000,
            "widget_tokens": 42,
        },
    )
    check(
        "a trailer carrying cached_tokens and widget_tokens is taken (201) with "
        "both codes quarantined",
        strs(r.expect(201), "unmapped") == ["cached_tokens", "widget_tokens"],
        r.body[:300],
    )
    view = _wait_rated(w, w.uids["r1"], 1)
    check(
        "the known meters still rate — the 4,000 cache reads under an unknown "
        "code are, for now, input like any other: 5,000 uncached × 0.55 + 100 × "
        "2.19 = 0.00275 + 0.000219 = 0.002969",
        _net(view) == Decimal("0.002969"),
        str(_net(view)),
    )
    w.uids["r2"] = _accept(w, LLAMA, ["globex"], 1_000, 200)
    _trailer(
        w, w.uids["r2"], {"tokens_in": 1_000, "tokens_out": 100, "cached_tokens": 700}
    )
    view = _wait_rated(w, w.uids["r2"], 1)
    check(
        "a request on globex's llama card (which sells no cached input tokens) rates "
        "its tokens: 0.0007 + 0.000095 = 0.000795",
        _net(view) == Decimal("0.000795"),
        str(_net(view)),
    )
    w.uids["r3"] = _accept(w, REASONER, ["acme"], 2_000, 400)
    third = {
        "tokens_in": 4_000,
        "content_tokens_out": 200,
        "reasoning_tokens": 100,
        "cached_tokens": 2_000,
    }
    _trailer(w, w.uids["r3"], third)
    _wait_rated(w, w.uids["r3"], 1)
    r = _report(w, w.uids["r3"], "acme-r3", third)
    check(
        "acme's report of the third request (its own cached_tokens quarantined "
        "too) makes its usage final",
        strs(r.expect(201), "unmapped") == ["cached_tokens"],
        r.body[:300],
    )
    view = _wait_rated(w, w.uids["r3"], 2)
    check(
        "it rates its 4,000 input tokens — 2,000 of them cache reads under a code "
        "not yet mapped — as uncached: 0.0022 + 0.000438 + 0.000219 = 0.002857",
        _net(view) == Decimal("0.002857"),
        str(_net(view)),
    )
    rows = _unmapped(w)
    check(
        "the operator reads cached_tokens in the quarantine, not yet mapped",
        any(
            field(x, "metric_code", str) == "cached_tokens"
            and field(x, "quantity", int) == 4_000
            and nullable(x, "mapped_to", str) is None
            for x in rows
        ),
        str(rows)[:300],
    )


async def _last_deadline(db: Database) -> datetime:
    row = await RequestSnapshot.objects.using(db).order_by("-report_due_at").first()
    return utc_now() if row is None else row.report_due_at


async def _finalize_and_close(period: date) -> list[str]:
    """Finalize every due request, then close ``period``; the reconciliation
    findings of the closed period (empty when it reconciles)."""

    async def run(db: Database) -> list[str]:
        await finalize_due_usage(engine=MeterEngine(db), db=db)
        await close_period(USD, period, by=None, db=db)
        row = (
            await SettlementPeriod.objects.using(db)
            .filter(currency=USD, period_start=period)
            .first()
        )
        return ["not closed"] if row is None else await reconcile(row, db)

    return await _with_db(run)


async def _invoice_metrics(
    period: date, org_slug_id: int
) -> dict[tuple[str, bool], Decimal]:
    """A customer's invoice for ``period``: its list lines by (metric,
    adjustment)."""

    async def run(db: Database) -> dict[tuple[str, bool], Decimal]:
        statement = (
            await Statement.objects.using(db)
            .filter(
                period_start=period,
                view=StatementView.CUSTOMER_INVOICE,
                party_org_id=org_slug_id,
            )
            .first()
        )
        if statement is None:
            return {}
        lines = (
            await StatementLine.objects.using(db)
            .filter(statement_id=statement.id)
            .all()
        )
        return {
            (line.metric_code, line.adjustment): line.amount
            for line in lines
            if line.category.value == "list"
        }

    return await _with_db(run)


async def _org_of(uid: str) -> int:
    async def run(db: Database) -> int:
        row = await InferenceRequest.objects.using(db).filter(uid=uid).first()
        return 0 if row is None else row.org_id

    return await _with_db(run)


def close_p_tour(w: World) -> int:
    """The close of P with the new metrics. initech's organization id."""
    print("\n── the close of P: statements carry the catalog metrics ──")
    target = (
        max(period_end(w.period), asyncio.run(_with_db(_last_deadline))) + ONE_SECOND
    )
    with shifted_wall_clock() as clock:
        clock.advance_past(target)
        findings = asyncio.run(_finalize_and_close(w.period))
    initech = asyncio.run(_org_of(w.uids["r0"]))
    invoice = asyncio.run(_invoice_metrics(w.period, initech))
    check(
        "P closes and reconciles to zero with the new metrics on its lines",
        findings == [],
        "; ".join(findings),
    )
    check(
        "initech's invoice for P lists each metric its cards sold: reasoning "
        "tokens and cached input tokens beside the token pair",
        {"tokens_in", "content_tokens_out", "reasoning_tokens", "cached_tokens_in"}
        <= {metric for metric, _ in invoice},
        str(invoice),
    )
    return initech


# ── Mapping ──────────────────────────────────────────────────────────────────


def mapping_refusals_tour(w: World) -> None:
    print("\n── mapping: refused by name ──")
    cases = [
        (
            "a code the catalog knows",
            {"code": "reasoning_tokens", "metric_code": "tokens_out"},
            "already a metric",
        ),
        (
            "a code never quarantined",
            {"code": "never_seen", "metric_code": "tokens_out"},
            "never been quarantined",
        ),
        (
            "a fact target",
            {"code": "cached_tokens", "metric_code": "finish_reason"},
            "not a quantity",
        ),
        (
            "a derived target (a sum no report states)",
            {"code": "cached_tokens", "metric_code": "tokens"},
            "derived",
        ),
        ("neither target nor definition", {"code": "cached_tokens"}, "one of the two"),
        (
            "both a target and a definition",
            {
                "code": "cached_tokens",
                "metric_code": "cached_tokens_in",
                "define": {"direction": "output", "unit": "token"},
            },
            "one of the two",
        ),
    ]
    for what, body, reason in cases:
        r = w.admin.post("/api/metrics/map", body)
        check(
            f"mapping {what} is refused 400, by name",
            is_unified(r, 400) and reason in detail(r),
            r.body[:200],
        )
    r = w.cara.post(
        "/api/metrics/map",
        {"code": "cached_tokens", "metric_code": "cached_tokens_in"},
    )
    check("a customer maps nothing (403)", is_unified(r, 403), r.body[:200])


async def _late_disputed(
    uid: str, report_due_at: datetime
) -> tuple[ReportTaken, datetime]:
    """``uid`` made final at its deadline, then acme's report of it with
    3,000 ``cached_tokens`` after the deadline — kept disputed, a late_report
    issue opened (the clock moved in this process); and the moved clock just
    after the report was taken."""

    async def run(db: Database) -> tuple[ReportTaken, datetime]:
        acme = await Provider.objects.using(db).filter(slug="acme").first()
        engine = MeterEngine(db)
        with shifted_wall_clock() as clock:
            clock.advance_past(report_due_at)
            await finalize_due_usage(engine=engine, db=db)
            taken = await ingest_provider_report(
                acme,
                ProviderReport(
                    uid,
                    "acme-r6-late",
                    {
                        "tokens_in": 4_000,
                        "content_tokens_out": 100,
                        "cached_tokens": 3_000,
                    },
                ),
                enqueue_rating=_no_enqueue,
                engine=engine,
                db=db,
            )
            return taken, clock.now()

    return await _with_db(run)


def late_disputed_tour(w: World) -> None:
    """A late report carrying a code the operator maps WHILE the report is
    disputed: the mapping decides the request ``not_billed`` (the code is not
    on its billable usage), and accepting the report later bills the mapped
    quantity — a quarantined quantity is never lost."""
    print("\n── a code quarantined on a disputed late report ──")
    w.uids["r6"] = _accept(w, REASONER, ["acme"], 1_000, 200)
    _trailer(w, w.uids["r6"], {"tokens_in": 1_000, "content_tokens_out": 100})
    view = _wait_rated(w, w.uids["r6"], 1)
    due = field(view, "snapshot.report_due_at", str)
    taken, w.opened["r6"] = asyncio.run(
        _late_disputed(w.uids["r6"], datetime.fromisoformat(due))
    )
    w.issues["r6"] = "" if taken.issue is None else taken.issue.uid
    check(
        "acme's report after the deadline, carrying 3,000 cached_tokens, is "
        "kept disputed behind a late_report issue",
        taken.issue is not None and taken.unmapped == ("cached_tokens",),
        f"{taken.outcome} {taken.unmapped} {w.issues['r6']!r}",
    )


def late_accepted_tour(w: World) -> None:
    print("\n── the disputed report accepted after the mapping ──")
    # The issue was opened in process on the clock moved past the deadline;
    # the server decides it on that same clock (on the real one its decision
    # would start before the open state, and the issue's ledger refuses time
    # going backwards).
    with shifted_wall_clock(w.runner) as clock:
        clock.advance_past(w.opened["r6"])
        r = w.admin.post(
            f"/api/issues/{w.issues.get('r6', '')}/accept",
            {"note": "acme's numbers are right"},
        )
        check(
            "the operator accepts the late report (200)", r.status == 200, r.body[:300]
        )
        view = _wait_rated(w, w.uids["r6"], 2)
    adjustment = objs(view, "usage")[-1]
    check(
        "the adjustment bills the report's cached_tokens as the cached input tokens the "
        "code was mapped to since: 0.000769 + 3,000 × 0.14 / 1M = 0.001189",
        _net(view) == Decimal("0.001189")
        and field(adjustment, "source", str) == "adjustment"
        and field(adjustment, "metrics.cached_tokens_in", str) == "3000",
        f"{_net(view)} {arr(view, 'usage')}",
    )
    rows = _unmapped(w)
    left = [x for x in rows if field(x, "request_id", str) == w.uids["r6"]]
    check(
        "nothing of the accepted report is left in the quarantine (the mapped "
        "code is a metric now)",
        not left,
        str(left),
    )
    per_request: dict[tuple[str, str], int] = {}
    for x in rows:
        key = (field(x, "request_id", str), field(x, "metric_code", str))
        per_request[key] = per_request.get(key, 0) + 1
    check(
        "the quarantine lists each code once per request — the record that "
        "holds it now, not every record an adjustment copied it from (r1's "
        "widget_tokens: its trailer was replaced by the mapping's adjustment)",
        per_request.get((w.uids["r1"], "widget_tokens")) == 1
        and all(n == 1 for n in per_request.values()),
        str(per_request),
    )


def corrected_usage_tour(w: World) -> None:
    """The operator accepts a usage dispute with corrected counts: the code
    the billed usage held in quarantine goes with the adjustment."""
    print("\n── corrected usage keeps the quarantine ──")
    uid = _accept(w, REASONER, ["acme"], 1_000, 200)
    r = _trailer(
        w, uid, {"tokens_in": 1_000, "content_tokens_out": 100, "gizmo_units": 7}
    )
    check(
        "a trailer with an unknown gizmo_units is taken, the code quarantined",
        strs(r.expect(201), "unmapped") == ["gizmo_units"],
        r.body[:300],
    )
    _wait_rated(w, uid, 1)
    r = Session(w.base).post(
        "/api/v1/issues",
        {
            "subject": "request",
            "id": uid,
            "kind": "usage_dispute",
            "detail": "fewer output tokens",
        },
        headers=bearer(w.cara_key),
    )
    issue = field(r.expect(201), "id", str)
    r = w.admin.post(
        f"/api/issues/{issue}/accept",
        {
            "note": "corrected",
            "metrics": {"tokens_in": 1_000, "content_tokens_out": 50},
        },
    )
    check("the operator accepts it with corrected counts", r.status == 200, r.body)
    view = _wait_rated(w, uid, 2)
    adjustments = [
        field(u, "id", int)
        for u in objs(view, "usage")
        if field(u, "source", str) == "adjustment"
    ]
    rows = [x for x in _unmapped(w) if field(x, "request_id", str) == uid]
    check(
        "the corrected adjustment carries gizmo_units in quarantine — listed "
        "once, on the adjustment — and bills the corrected counts "
        "(0.00055 + 50 × 2.19 / 1M = 0.0006595)",
        len(adjustments) == 1
        and [
            (
                field(x, "metric_code", str),
                field(x, "quantity", int),
                field(x, "usage_record_id", int),
            )
            for x in rows
        ]
        == [("gizmo_units", 7, adjustments[0])]
        and _net(view) == Decimal("0.0006595"),
        f"{rows} adjustments {adjustments} net {_net(view)}",
    )


def mapping_tour(w: World) -> None:
    print("\n── mapping cached_tokens onto cached_tokens_in (M5b) ──")
    # A request still provisional at the mapping: accepted after P closed.
    w.uids["r5"] = _accept(w, REASONER, ["acme"], 1_000, 200)
    _trailer(
        w,
        w.uids["r5"],
        {"tokens_in": 2_000, "content_tokens_out": 100, "cached_tokens": 1_000},
    )
    _wait_rated(w, w.uids["r5"], 1)
    before = _catalog_usage(w.cara)
    r = w.admin.post(
        "/api/metrics/map",
        {
            "code": "cached_tokens",
            "metric_code": "cached_tokens_in",
            "note": "vendor name",
        },
    )
    check(
        "the operator maps cached_tokens onto cached_tokens_in (201)",
        field(r.expect(201), "metric_code", str) == "cached_tokens_in",
        r.body[:200],
    )
    r = w.admin.post(
        "/api/metrics/map",
        {"code": "cached_tokens", "metric_code": "cached_tokens_in"},
    )
    check("a code is mapped once (409)", is_unified(r, 409), r.body[:200])
    outcomes = _wait_remapped(w, "cached_tokens", 5)
    check(
        "every request whose usage carried it is decided once on its frozen "
        "card: three re-rated, the one on a card that sells no cached input tokens "
        "unpriced, and the one whose code sits on a disputed late report "
        "not_billed (until the report is decided)",
        outcomes == {"rerated": 3, "unpriced": 1, "not_billed": 1},
        str(outcomes),
    )
    r1 = _wait_rated(w, w.uids["r1"], 2)
    reversals = _reversals(r1)
    check(
        "a re-rated request: one reversal bundle, the mapped 4,000 cached input tokens "
        "priced on its frozen card (0.00056) — net 0.001329",
        len(reversals) == 2
        and _lines(r1, 1).get("cached_tokens_in") == Decimal("0.00056")
        and _net(r1) == Decimal("0.001329")
        and _finalities(r1)
        == [("stream_trailer", "superseded"), ("adjustment", "final")]
        and field(r1, "usage.1.metrics.cached_tokens_in", str) == "4000",
        f"{len(reversals)} {_lines(r1, 1)} {_net(r1)} {arr(r1, 'usage')}",
    )
    r2 = _view(w, w.uids["r2"])
    check(
        "the request on a card that sells no cached input tokens keeps its lines: one "
        "rating, 0.000795 — the mapping is recorded and nothing changes",
        len(arr(r2, "ratings")) == 1 and _net(r2) == Decimal("0.000795"),
        f"{arr(r2, 'ratings')} {_net(r2)}",
    )
    r3 = _wait_rated(w, w.uids["r3"], 3)
    check(
        "the request whose final usage was a provider report is re-rated on "
        "the report's numbers plus 2,000 cached input tokens: 0.002037",
        _net(r3) == Decimal("0.002037"),
        str(_net(r3)),
    )
    after = _catalog_usage(w.cara)
    check(
        "the usage page follows the final usage the mapping re-rated: +6,000 "
        "cached input tokens (4,000 counted fresh on a request that had none, 2,000 a "
        "correction of an event that had reasoning)",
        _count(after, "cached_tokens_in") - _count(before, "cached_tokens_in") == 6_000,
        f"{before} → {after}",
    )
    r5 = _wait_rated(w, w.uids["r5"], 2)
    check(
        "a provisional request is re-rated on a provisional adjustment "
        "(1,000 cached input tokens: 0.000769 + 0.00014 = 0.000909) — its settlement "
        "clock goes on",
        _net(r5) == Decimal("0.000909")
        and _finalities(r5)
        == [("stream_trailer", "superseded"), ("adjustment", "provisional")],
        f"{_net(r5)} {arr(r5, 'usage')}",
    )
    r = _report(
        w,
        w.uids["r5"],
        "acme-r5",
        {"tokens_in": 4_000, "content_tokens_out": 100, "cached_tokens": 3_000},
    )
    check(
        "the provider's report before the deadline still supersedes it, its "
        "own cached_tokens recorded as cached input tokens (nothing quarantined)",
        field(r.expect(201), "outcome", str) == "superseded"
        and strs(r.expect(201), "unmapped") == [],
        r.body[:300],
    )
    r5 = _wait_rated(w, w.uids["r5"], 3)
    check(
        "and the report wins: 0.000769 + 3,000 × 0.14 / 1M = 0.001189",
        _net(r5) == Decimal("0.001189")
        and _finalities(r5)[-1] == ("provider_report", "final"),
        f"{_net(r5)} {arr(r5, 'usage')}",
    )
    cached = [
        x for x in _unmapped(w) if field(x, "metric_code", str) == "cached_tokens"
    ]
    check(
        "the quarantine names what cached_tokens now means",
        bool(cached)
        and all(nullable(x, "mapped_to", str) == "cached_tokens_in" for x in cached),
        str(cached)[:300],
    )


async def _adjustment_lines(uid: str) -> list[LedgerEntry]:
    """The lines of ``uid``'s latest rating."""

    async def run(db: Database) -> list[LedgerEntry]:
        request = await InferenceRequest.objects.using(db).filter(uid=uid).first()
        if request is None:
            return []
        rating = (
            await Rating.objects.using(db)
            .filter(request_id=request.id)
            .order_by("-id")
            .first()
        )
        if rating is None:
            return []
        return await LedgerEntry.objects.using(db).filter(rating_id=rating.id).all()

    return await _with_db(run)


async def _p_findings(period: date) -> list[str]:
    async def run(db: Database) -> list[str]:
        row = (
            await SettlementPeriod.objects.using(db)
            .filter(currency=USD, period_start=period)
            .first()
        )
        return ["not closed"] if row is None else await reconcile(row, db)

    return await _with_db(run)


async def _rerun(code: str) -> int:
    async def run(db: Database) -> int:
        mapping = await MetricMapping.objects.using(db).filter(code=code).first()
        if mapping is None:
            return -1

        async def nothing(_request_id: int) -> None:
            return None

        again = await remap_requests(
            mapping.id, enqueue_rating=nothing, engine=MeterEngine(db), db=db
        )
        return len(again.decided) + len(again.failed)

    return await _with_db(run)


def after_the_close_tour(w: World) -> None:
    print("\n── re-ratings of a closed period are adjustments of the next ──")
    lines = asyncio.run(_adjustment_lines(w.uids["r1"]))
    check(
        "the re-rating of a request P stated is posted in P+1, every line an "
        "adjustment (P's statement is never edited)",
        bool(lines)
        and all(x.period_start == following(w.period) and x.adjustment for x in lines),
        str([(x.period_start, x.adjustment) for x in lines]),
    )
    check(
        "P still reconciles to what its close issued",
        asyncio.run(_p_findings(w.period)) == [],
        "",
    )
    check(
        "the mapping's re-rating run again decides nothing (each request once)",
        asyncio.run(_rerun("cached_tokens")) == 0,
        "",
    )


def alias_ingest_tour(w: World) -> None:
    print("\n── after the mapping: a report's code means the metric ──")
    uid = _accept(w, REASONER, ["acme"], 1_000, 200)
    sent = {"tokens_in": 3_000, "content_tokens_out": 100, "cached_tokens": 2_000}
    r = _trailer(w, uid, sent)
    check(
        "a trailer's cached_tokens is recorded as cached_tokens_in, nothing "
        "quarantined (201)",
        strs(r.expect(201), "unmapped") == [],
        r.body[:200],
    )
    view = _wait_rated(w, uid, 1)
    check(
        "and priced at once: 0.000769 + 0.00028 = 0.001049",
        _net(view) == Decimal("0.001049")
        and field(view, "usage.0.metrics.cached_tokens_in", str) == "2000",
        f"{_net(view)} {arr(view, 'usage')}",
    )
    r = _trailer(w, uid, sent)
    check(
        "the same trailer again is a duplicate — compared with what was SENT",
        field(r.expect(200), "duplicate", bool) is True,
        r.body[:200],
    )
    r = _trailer(w, uid, {**sent, "cached_tokens": 2_001})
    check("the same key with other numbers is 409", is_unified(r, 409), r.body[:200])
    other = _accept(w, REASONER, ["acme"], 1_000, 200)
    r = _trailer(
        w,
        other,
        {
            "tokens_in": 1_000,
            "content_tokens_out": 100,
            "cached_tokens_in": 500,
            "cached_tokens": 9,
        },
    )
    check(
        "a report stating the metric AND its mapped code has the code "
        "quarantined (duplicate): one meter is not stated twice",
        strs(r.expect(201), "unmapped") == ["cached_tokens"],
        r.body[:200],
    )
    rows = [x for x in _unmapped(w) if field(x, "request_id", str) == other]
    check(
        "its quarantine reason is duplicate",
        [field(x, "reason", str) for x in rows] == ["duplicate"],
        str(rows),
    )


def defined_code_tour(w: World) -> None:
    print("\n── a code defined as a metric of its own ──")
    r = w.admin.post(
        "/api/metrics/map",
        {
            "code": "widget_tokens",
            "define": {"direction": "output", "unit": "units"},
            "note": "a provider's own meter",
        },
    )
    check(
        "the operator defines widget_tokens as a catalog metric (201)",
        field(r.expect(201), "defined", bool) is True,
        r.body[:200],
    )
    outcomes = _wait_remapped(w, "widget_tokens", 2)
    check(
        "every request that carried it is unpriced — no frozen card could "
        "sell a code the catalog did not know — and nothing is re-rated",
        outcomes == {"unpriced": 2},
        str(outcomes),
    )
    check(
        "the first request keeps its two ratings",
        len(arr(_view(w, w.uids["r1"]), "ratings")) == 2,
        "",
    )
    codes = {
        field(m, "code", str)
        for m in objs(w.cara.get("/api/metrics").expect(200), "metrics")
    }
    check("widget_tokens is in the catalog", "widget_tokens" in codes, "")
    uid = _accept(w, REASONER, ["acme"], 1_000, 200)
    r = _trailer(
        w, uid, {"tokens_in": 1_000, "content_tokens_out": 100, "widget_tokens": 7}
    )
    view = _wait_rated(w, uid, 1)
    check(
        "a later report records widget_tokens as a metric, listed unpriced on "
        "its request (the card does not sell it)",
        strs(r.expect(201), "unmapped") == []
        and strs(view, "unpriced") == ["widget_tokens"]
        and _net(view) == Decimal("0.000769"),
        f"{r.body[:200]} {arr(view, 'unpriced')} {_net(view)}",
    )


# ── The race: a mapping's re-rating against the provider's report ────────────


type _RaceResult = RemapOutcome | None | ReportTaken


async def _no_enqueue(_request_id: int) -> None:
    """Nothing is enqueued in process: the race's rating is run here after
    both writers, not by the server's queue."""
    return None


async def _race_one(
    locker: Database, db: Database, mapping: MetricMapping, uid: str, generation: str
) -> tuple[list[Writer[_RaceResult]], Overlap]:
    """The re-rating of ``uid`` and acme's report of it, both in flight at
    once behind a third connection holding the request's row lock."""
    request = await InferenceRequest.objects.using(db).filter(uid=uid).first()
    provider = await Provider.objects.using(db).filter(slug="acme").first()
    request_id = 0 if request is None else request.id
    engine = MeterEngine(db)

    async def remap() -> _RaceResult:
        return await remap_request(
            mapping, request_id, enqueue_rating=_no_enqueue, engine=engine, db=db
        )

    async def report() -> _RaceResult:
        return await ingest_provider_report(
            provider,
            ProviderReport(
                uid,
                generation,
                {"tokens_in": 4_000, "content_tokens_out": 100, "cache_hits": 3_000},
            ),
            enqueue_rating=_no_enqueue,
            engine=engine,
            db=db,
        )

    async with locker.transaction():
        holder = await locker.query_val("SELECT pg_backend_pid()")
        await (
            InferenceRequest.objects.using(locker)
            .filter(id=request_id)
            .select_for_update()
            .first()
        )
        writers = [Writer(remap, db, "remap"), Writer(report, db, "report")]
        overlap = await start_behind(
            locker, holder, writers, timeout_s=LOCK_WAIT_SECONDS
        )
    for writer in writers:
        await writer.joined()
    await rate_request(request_id, db=db)
    return writers, overlap


async def _race_state(
    db: Database, uid: str
) -> tuple[list[str], dict[str, Decimal], str]:
    """``uid``'s usage records (source/finality), the metrics of its billable
    one, and what the mapping decided for it."""
    request = await InferenceRequest.objects.using(db).filter(uid=uid).first()
    request_id = 0 if request is None else request.id
    records = (
        await UsageRecord.objects.using(db)
        .filter(request_id=request_id)
        .order_by("id")
        .all()
    )
    rows = (
        await UsageMetric.objects.using(db)
        .filter(
            usage_record_id__in=[r.id for r in records if r.finality.value == "final"]
        )
        .all()
    )
    remap = await MetricRemap.objects.using(db).filter(request_id=request_id).first()
    return (
        [f"{r.source.value}/{r.finality.value}" for r in records],
        {m.metric_code: m.quantity for m in rows},
        "" if remap is None else remap.outcome.value,
    )


def race_tour(w: World) -> None:
    print("\n── the race: a mapping's re-rating against the provider's report ──")
    uids = [_accept(w, REASONER, ["acme"], 1_000, 200) for _ in range(RACE_ROUNDS)]
    for uid in uids:
        _trailer(
            w, uid, {"tokens_in": 4_000, "content_tokens_out": 100, "cache_hits": 3_000}
        )
        _wait_rated(w, uid, 1)

    async def run() -> list[str]:
        db = Database(DB_URL, max_size=4)
        locker = Database(DB_URL, max_size=2)
        await db.connect()
        await locker.connect()
        failures: list[str] = []
        try:
            # Mapped in process with no re-rating enqueued: the server's
            # queue never reaches these requests; the race does.
            mapping = await map_metric(
                "cache_hits",
                metric_code="cached_tokens_in",
                define=None,
                by=None,
                note="race",
                enqueue_remap=_no_enqueue,
                db=db,
            )
            for n, uid in enumerate(uids):
                writers, overlap = await _race_one(
                    locker, db, mapping, uid, f"acme-race-{n}"
                )
                errors = [f"{x.name}: {x.error!r}" for x in writers if x.error]
                records, metrics, outcome = await _race_state(db, uid)
                ok = (
                    overlap.overlapped
                    and not errors
                    and records[-1] == "provider_report/final"
                    and metrics.get("cached_tokens_in") == 3_000
                    and "cache_hits" not in metrics
                    and outcome in {"rerated", "not_billed"}
                    and await unbalanced_groups(LedgerEntry, db) == []
                )
                if not ok:
                    failures.append(
                        f"round {n}: overlap={overlap} errors={errors} "
                        f"records={records} metrics={metrics} outcome={outcome}"
                    )
        finally:
            await locker.disconnect()
            await db.disconnect()
        return failures

    failures = asyncio.run(run())
    check(
        f"{RACE_ROUNDS} rounds, both writers in flight at once: whichever wins, "
        "the provider's report is the one final usage, its mapped cache_hits "
        "recorded as 3,000 cached input tokens, the mapping decided once (re-rated, "
        "or found the report already carrying the metric), the ledger balanced",
        failures == [],
        "; ".join(failures),
    )
    nets = [_net(_view(w, uid)) for uid in uids]
    check(
        "and each request owes the report priced once: 0.000769 + 3,000 × 0.14 "
        "/ 1M = 0.001189",
        nets == [Decimal("0.001189")] * RACE_ROUNDS,
        str(nets),
    )


def doctor_tour(w: World) -> None:
    print("\n── the doctor: a mapping whose re-rating waits ──")
    uid = _accept(w, REASONER, ["acme"], 1_000, 200)
    _trailer(w, uid, {"tokens_in": 1_000, "content_tokens_out": 100, "stale_units": 5})
    _wait_rated(w, uid, 1)

    async def map_without_rerating(db: Database) -> None:
        await map_metric(
            "stale_units",
            metric_code=None,
            define=NewMetric(MetricDirection.OUTPUT, "unit"),
            by=None,
            note="its re-rating never enqueued",
            enqueue_remap=_no_enqueue,
            db=db,
        )

    asyncio.run(_with_db(map_without_rerating))
    ctx = DoctorContext(database_url=DB_URL)
    fresh = remap_backlog_check(ctx)[0]
    with shifted_wall_clock() as clock:
        clock.advance(FINALIZE_GRACE + ONE_SECOND)
        waiting = remap_backlog_check(ctx)[0]
    check(
        "a mapping just made is not a finding; one whose re-rating has not "
        "reached its request past the grace is a WARN naming the code",
        fresh.status is CheckStatus.PASS
        and waiting.status is CheckStatus.WARN
        and "stale_units: 1 request(s)" in waiting.detail,
        f"{fresh.status} {waiting.status} {waiting.detail}",
    )

    async def rerate(db: Database) -> int:
        mapping = (
            await MetricMapping.objects.using(db).filter(code="stale_units").first()
        )
        run = await remap_requests(
            0 if mapping is None else mapping.id,
            enqueue_rating=_no_enqueue,
            engine=MeterEngine(db),
            db=db,
        )
        return len(run.decided)

    decided = asyncio.run(_with_db(rerate))
    with shifted_wall_clock() as clock:
        clock.advance(FINALIZE_GRACE + ONE_SECOND)
        after = remap_backlog_check(ctx)[0]
    check(
        "once the re-rating decides it, the check passes",
        decided == 1 and after.status is CheckStatus.PASS,
        f"{decided} {after.status}",
    )


def close_p1_tour(w: World, initech: int) -> None:
    print("\n── the close of P+1: the re-ratings are its adjustments ──")
    nxt = following(w.period)
    target = max(period_end(nxt), asyncio.run(_with_db(_last_deadline))) + ONE_SECOND
    with shifted_wall_clock() as clock:
        clock.advance_past(target)
        findings = asyncio.run(_finalize_and_close(nxt))
    invoice = asyncio.run(_invoice_metrics(nxt, initech))
    check("P+1 closes and reconciles to zero", findings == [], "; ".join(findings))
    check(
        "initech's invoice for P+1 carries the re-ratings of P's requests as "
        "adjustment lines, cached input tokens among them",
        ("cached_tokens_in", True) in invoice,
        str(invoice),
    )


async def _balanced() -> list[str]:
    async def run(db: Database) -> list[str]:
        return [str(g) for g in await unbalanced_groups(LedgerEntry, db)]

    return await _with_db(run)


def main() -> bool:
    print("=" * 64)
    print("marketplace — catalog metrics on cards, a quarantined code mapped")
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
        admin = sign_in(base, "admin", ADMIN_PASSWORD)
        pat = sign_in(base, "pat")
        cara = sign_in(base, "cara")
        w = World(
            runner,
            base,
            admin,
            pat,
            cara,
            sign_in(base, "rudy"),
            mint_key(cara, "initech", "metrics"),
            mint_key(pat, "acme-inference", "billing"),
        )
        publishing_tour(w)
        quoting_tour(w)
        rating_tour(w)
        listings = {
            field(x, "display_name", str): field(x, "id", int)
            for x in objs(pat.get("/api/provider").expect(200), "listings")
        }
        reasoner_listing = listings["DeepSeek R1 (fp8)"]
        promotion_tour(w, reasoner_listing)
        fixture_8_tour(w)
        initech = close_p_tour(w)
        late_disputed_tour(w)
        mapping_refusals_tour(w)
        mapping_tour(w)
        late_accepted_tour(w)
        corrected_usage_tour(w)
        after_the_close_tour(w)
        alias_ingest_tour(w)
        defined_code_tour(w)
        race_tour(w)
        doctor_tour(w)
        close_p1_tour(w, initech)
    check(
        "every request's lines balance at the end",
        asyncio.run(_balanced()) == [],
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
