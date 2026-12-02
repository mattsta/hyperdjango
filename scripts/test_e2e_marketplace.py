#!/usr/bin/env python3
# hyper-test: e2e
"""The Marketplace service end to end: catalog, offers in time, windowed cards, RBAC.

One fresh database (``hyper setup --drop --seed``), one native server
(``AppRunner``), and the step-1 claims of the marketplace driven over HTTP:

  - a customer browses the catalog and quotes; the quote prices declared tokens
    with the card in force at the instant, chosen by the NEW YORK wall clock:
    at 16:59 ET on a weekday acme's llama offer charges its peak card, at
    17:01 its off-peak card — each amount exact, and the cheaper offer first;
  - the offer index returns only the offers on sale at the instant asked
    about: globex's llama offer that ran 60→30 days ago appears at an instant
    inside that span and nowhere else, and its replacement appears now;
  - a provider publishes an offer (201, cards attached, routable at once);
  - a second offer of the same listing, mode and tier that shares an instant
    is refused 409 with the unified error body — and the database itself
    refuses the same row written straight through the ORM (SQLSTATE 23P01,
    the interval ledger's exclusion constraint), so the rule holds for every
    writer, not only the verb;
  - windowed cards that leave part of the week unpriced are refused 400;
  - RBAC: a customer cannot publish (the guard: no ``offer.publish`` in its
    organization), and a provider cannot publish on another provider's listing;
  - closing an offer ends it at an instant and the index follows; pausing a
    listing takes its offers out of the index and activating puts them back;
  - traffic (step 2): an unknown key is 401, a key whose member holds no
    ``inference.accept`` is 403; a buyer key accepts a request and the
    snapshot freezes acme's offer and card; the router's stream trailer is
    taken once (a replay is idempotent, a changed replay 409) and the durable
    queue's rater writes lines whose net equals the quote for those token
    counts exactly; an estimate is a HOLD at its quote and never a ledger
    line, and the trailer after it is the first rating (no reversal) and
    closes the hold; a listing paused after accept leaves the in-flight
    request rated on its frozen card; the database refuses UPDATE and DELETE
    on ledger lines and UPDATE on snapshots (23001), and the ORM's set-based
    writers refuse the ledger (write authority);
  - settlement (step 3): the architecture's worked example rates to receivable
    0.072 = provider payable 0.06804 + platform revenue 0.00396 exactly, the
    provider's statement and the customer's show the same request from their
    own sides; a contract version signed after accept leaves the in-flight
    request on the take it froze while the next request takes the new one; a
    customer rider wins over the listing contract; every rated request
    balances; a spread-priced contract over a card whose provider price
    exceeds the customer's can no longer be sold — publish, signing and
    accept refuse it (the rater facing a genuinely unbalanced set of lines is
    fixture 10, ``test_e2e_marketplace_fixtures``); the same card under
    spread pricing owes the provider its list (0.0648);
  - predicates (step 4): a content_filter OUTPUT predicate zeroes the
    completion on globex's card while the prompt is still billed, and on a
    card that overrides both nothing is billed (fixture 5, both variants) —
    the quote never shows an output-phase price; an output predicate cannot
    key an offer; an offer keyed by an input predicate sells alongside the
    ``any`` offer of the same listing, mode and tier and serves only the
    requests declaring its fact; a private offer refuses a customer outside
    its allow list 403 with the reason code ``not_allowlisted`` and serves the
    listed one; an unknown metric code is quarantined (201, visible to the
    operator once, a replay adds nothing) while the known meters rate to the
    quote (fixture 8); in process, the windows, the windowed choice and the
    cards a quote reads are built once and reused by identity, repeated quotes
    are identical and 16:59 / 17:01 ET still pick peak / off-peak; and one
    predicate decides an access rule and a price override together;
  - disclosure (M4b): one rule for the offer list, one offer by id, the quote
    and a refusal — a private offer is listed to the customer its allow rule
    names and to its provider, never to another customer (list, 404 by id,
    409 at accept rather than a 403 naming it); a deny rule with a condition
    other than the customer keeps the offer listed and refuses the one
    request it matches with ``denied_by_rule``;
  - the settlement clock (step 5): fixture 2 — the trailer rates 0.072, the
    provider's report with 2,400 reasoning tokens (not 2,000) is final at
    once and the rater reverses all six lines and writes six new in ONE
    rating (receivable 0.078 = payable 0.07371 + revenue 0.00429); a report
    for another provider's listing is 403, a customer's key 403, the router's
    own meter 400, a duplicate 200, a changed duplicate 409; with the
    platform's wall clock MOVED (never slept on), the finalize job leaves the
    trailer provisional a second before the deadline and makes it final at
    it; fixture 3 — a report after the deadline opens an issue, is kept
    disputed, and the customer's lines do not move; the operator (never a
    party) accepts it over HTTP, the server's clock moved with this
    process's (``AppRunner(follows_clock=True)``: one clock for every write
    to the issue), and the request is re-rated in one bundle to 0.075,
    and rejects another, whose lines stay; the usage page counts each request
    once, when its usage became final;
  - the fresh-eyes audit's findings (A2): the finalize job settles the exact
    due set around one request it cannot settle and a member who left, in
    batches under a time budget; a sale that can never balance is refused at
    publish, signing and accept, and the durable rater holds its permanent
    refusal as an issue instead of dead-lettering; measured input prices the
    usage and a broken declaration opens an issue; currencies are never
    compared or summed together; the service's counters are read back from
    /metrics; concurrent writers on one listing (real transactions on their
    own threads) wait on its lock; hostile numbers and spans are refused by
    name; quarantine reasons, router-asserted facts, paged statements,
    frozen provider organizations and write authorities;
  - the platform's guarantees adopted (A2-X2): every column that is a fact —
    a usage record's all but its finality, a contract's terms, the payload
    of every frozen interval ledger, a provider's, listing's, deployment's
    and request's owner — is refused by the database from any writer
    (23H03); the ledger balances at the database (a raw unbalanced line is
    refused at COMMIT, 23H04; ``unbalanced_groups`` is empty after the seed
    and after every tour); an ended offer's cards are served and never kept;
    a provider's state moves only through the operator's verb, which
    re-routes it; and three settlement races run with both transactions in
    flight — trailer vs provider report, two acceptances of one issue, the
    rater vs a provider report — each ending with one winner, the right
    usage priced and the request balanced.

Peak RSS from the run JSON: 440 MB (this process, the setup subprocess and the
native server; every request body is a few hundred bytes).

Usage:
    uv run hyper-test e2e_marketplace
"""

import asyncio
import os
import secrets
import subprocess
import sys
import time as time_mod
import urllib.parse
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _marketplace_e2e import (  # noqa: E402
    bearer,
    detail,
    is_unified,
    mint_key,
    open_rating_requests,
    rating_jobs,
    sign_in,
    troubled_rating_jobs,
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
from hyperdjango.db.pgzig_connection import (  # noqa: E402
    DatabaseError,
    ImmutableColumnError,
    IntegrityError,
    UnbalancedJournalError,
)
from hyperdjango.doctor import CheckResult, CheckStatus, DoctorContext  # noqa: E402
from hyperdjango.expressions import Q  # noqa: E402
from hyperdjango.jobs.queue import JobQueue  # noqa: E402
from hyperdjango.journal import unbalanced_groups  # noqa: E402
from hyperdjango.metering import (  # noqa: E402
    MeterEngine,
    MeterEvent,
    MeterValue,
    org_account,
)
from hyperdjango.orgs import Organization  # noqa: E402
from hyperdjango.orgs.metering import (  # noqa: E402
    deactivate_member_account,
    provision_member_account,
)
from hyperdjango.pricing import total  # noqa: E402
from hyperdjango.tenancy import TenantRef  # noqa: E402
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
    field,
    has,
    nullable,
    nullable_obj,
    obj,
    objs,
    parse_json_object,
    strs,
)
from hyperdjango.webhooks import install_webhooks  # noqa: E402
from hyperdjango.write_authority import WriteAuthorityError  # noqa: E402
from services.marketplace import market as market_module  # noqa: E402
from services.marketplace.checks import (  # noqa: E402
    DOCTOR_CATEGORY,
    FINALIZE_GRACE,
    ISSUE_STALE,
    finalize_backlog_check,
    ledger_balance,
    open_issues,
)
from services.marketplace.contracts import contract_scope  # noqa: E402
from services.marketplace.market import (  # noqa: E402
    INDEX_HISTORY,
    USAGE_METER,
    CardSpec,
    CatalogFull,
    MetricPrice,
    OfferSpec,
    PublishRefused,
    Quote,
    SpanSpec,
    built_object_stats,
    built_windows,
    close_offer,
    create_window,
    load_card,
    load_offer_cards,
    loaded_card,
    publish_offer,
    quote_offers,
    set_listing_state,
    spans_from_spec,
)
from services.marketplace.models import (  # noqa: E402
    DEFAULT_REPORT_DEADLINE,
    AccessEffect,
    AccessRule,
    CatalogModel,
    Contract,
    ContractKind,
    Deployment,
    FulfillmentMode,
    InferenceRequest,
    IssueKind,
    IssueState,
    IssueStateInterval,
    LedgerAccount,
    LedgerEntry,
    Listing,
    ListingState,
    MetricDefinition,
    MetricDirection,
    MetricKind,
    Offer,
    OfferIndex,
    Predicate,
    PredicatePhase,
    PriceParty,
    PricingWindow,
    Provider,
    ProviderState,
    RateCard,
    RateCardPrice,
    Rating,
    Region,
    RequestSnapshot,
    RequestState,
    ServiceTier,
    UsageFinality,
    UsageHold,
    UsageIssue,
    UsageMetric,
    UsageRecord,
    UsageSource,
)
from services.marketplace.observability import BACKLOG  # noqa: E402
from services.marketplace.policy import (  # noqa: E402
    CompiledRule,
    RequestFacts,
    compile_predicate,
    decide_access,
)
from services.marketplace.rating import (  # noqa: E402
    SOURCE_RANK,
    Parties,
    RatingOutcome,
    SplitTerms,
    account_net,
    balance,
    rate_request,
    split_usage,
)
from services.marketplace.reports import (  # noqa: E402
    IssueClosed,
    IssueView,
    ProviderReport,
    ReportOutcome,
    ReportTaken,
    accept_issue,
    finalize_due_usage,
    ingest_provider_report,
)
from services.marketplace.traffic import (  # noqa: E402
    Ingested,
    UsageReport,
    ingest_usage,
)

PORT = TEST_PORTS["marketplace"]
APP = service_app("marketplace")
SEED = service_seed("marketplace")

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

# The settlement verbs this file runs in process (late reports, issue
# decisions) announce each issue state through the webhook outbox, in their
# own transaction; its delivery jobs go on a queue of this file's that is
# never started (no endpoint is registered here, so none is written).
install_webhooks(JobQueue(Database(DB_URL), name="marketplace.webhooks.main_e2e"))

NEW_YORK = ZoneInfo("America/New_York")
LLAMA = "meta-llama/llama-3.1-70b"
MISTRAL = "mistralai/mistral-large"
MILLION = 1_000_000

# timing-window: the longest the durable rating queue may take to pick up a
# task and write its rating; the wait ends as soon as the row is there.
RATING_WAIT_SECONDS = 30.0

# timing-window: the longest the telemetry drain thread may take to publish a
# counter the server bumped to /metrics; the wait ends at the first tick that
# shows it.
METRICS_WAIT_SECONDS = 10.0

# timing-window: the longest a concurrent writer may take to reach the lock
# another transaction holds; the wait ends as soon as PostgreSQL shows it
# blocked (or it finished without waiting, which fails the check).
LOCK_WAIT_SECONDS = 10.0

# timing-window: the longest `hyper doctor --app` may take to load the service
# and run its six checks; the call returns as soon as it has.
DOCTOR_TIMEOUT_SECONDS = 180

REPO_ROOT = Path(__file__).resolve().parent.parent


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


def _next_weekday_at(after: datetime, hour: int, minute: int) -> datetime:
    """The first Tuesday at least two days after ``after``, at ``hour:minute``
    New York wall-clock time, as a UTC instant — inside every seeded offer that
    starts at the seed and never ends."""
    day = (after + timedelta(days=2)).astimezone(NEW_YORK).date()
    while day.weekday() != 1:
        day += timedelta(days=1)
    return datetime.combine(day, time(hour, minute), tzinfo=NEW_YORK).astimezone(UTC)


def _quote(s: Session, at: datetime, tier: str = "standard") -> JSONObject:
    r = s.post(
        "/api/quote",
        {
            "model": LLAMA,
            "mode": "realtime",
            "tier": tier,
            "at": at.isoformat(),
            "tokens_in": MILLION,
            "tokens_out": MILLION,
        },
    )
    check(f"a quote at {at.isoformat()} answers 200", r.status == 200, r.body[:300])
    return r.expect(200)


def _line(quote: JSONObject, provider: str) -> JSONObject | None:
    """The quote's line for ``provider``, or None when it carries none."""
    for line in objs(quote, "lines"):
        if field(line, "provider", str) == provider:
            return line
    return None


def _amount(line: JSONObject | None) -> Decimal | None:
    """A quote line's exact cost, read back as the Decimal the server wrote;
    None when there is no line."""
    if line is None:
        return None
    return Decimal(field(line, "cost.amount", str))


def _providers(quote: JSONObject) -> list[str]:
    """The providers of a quote's lines, in the order it ranks them."""
    return [field(line, "provider", str) for line in objs(quote, "lines")]


def _currencies(quote: JSONObject) -> list[tuple[str, str]]:
    """Each quote line's provider and the currency of its cost."""
    return [
        (field(line, "provider", str), field(line, "cost.currency", str))
        for line in objs(quote, "lines")
    ]


def _index(s: Session, at: datetime, tier: str = "standard") -> list[JSONObject]:
    at_param = at.isoformat().replace("+", "%2B")
    r = s.get(f"/api/offers?model={LLAMA}&mode=realtime&tier={tier}&at={at_param}")
    check(
        f"the offer index at {at.isoformat()} answers 200",
        r.status == 200,
        r.body[:300],
    )
    return objs(r.expect(200), "offers")


def _ids(offers: list[JSONObject]) -> list[int]:
    return [field(o, "id", int) for o in offers]


def _per_million_tokens(tin: str, tout: str) -> tuple[MetricPrice, ...]:
    """Input and output tokens per million, as the publish verb's prices."""
    return (
        MetricPrice("tokens_in", Decimal(tin), unit="M_tokens"),
        MetricPrice("tokens_out", Decimal(tout), unit="M_tokens"),
    )


def _token_price(metric: str, amount: str, provider: str | None) -> JSONObject:
    """One token metric per million tokens, and the provider's own list when
    given — a price like any other metric's."""
    price: JSONObject = {
        "metric": metric,
        "amount": amount,
        "per": 1,
        "unit": "M_tokens",
    }
    if provider is not None:
        price["provider_amount"] = provider
    return price


def _card(
    name: str,
    window_id: int | None,
    tin: str,
    tout: str,
    provider_in: str | None = None,
    provider_out: str | None = None,
) -> JSONObject:
    """A card pricing input and output tokens per million (and the provider's
    own list for either)."""
    return {
        "name": name,
        "currency": "USD",
        "window_id": window_id,
        "prices": [
            _token_price("tokens_in", tin, provider_in),
            _token_price("tokens_out", tout, provider_out),
        ],
    }


# ── The tour ─────────────────────────────────────────────────────────────────


def readiness_tour(base: str) -> None:
    """/ready is the platform's and runs each job queue's checks -- the
    queue's own name and its halves, ``<queue>.workers`` and
    ``<queue>.housekeeping`` (the thread that fires the settlement schedules
    and runs the monitor): a hand-written /health once stood in its place and
    nothing ran the check."""
    print("\n── readiness ──")
    r = Session(base).get("/ready")
    checks = obj(r.expect(200), "checks")
    check(
        "/ready reports each job queue and its two halves running",
        # Readiness names hold dots: compared as keys, not field() paths.
        {
            f"{queue}{half}": "ok"
            for queue in (
                "marketplace.rating",
                "marketplace.webhooks",
                "marketplace.sweeps",
            )
            for half in ("", ".workers", ".housekeeping")
        }.items()
        <= checks.items(),
        r.body[:300],
    )
    check(
        "…and the database",
        field(checks, "database", str) == "ok",
        r.body[:300],
    )


def customer_tour(base: str, now: datetime) -> None:
    print("\n── customer ──")
    anon = Session(base)
    r = anon.get("/api/catalog")
    check("an anonymous catalog read is refused", r.status in (401, 403), str(r.status))

    cara = sign_in(base, "cara")
    me = cara.get("/api/me").expect(200)
    check("initech is not a provider", nullable_obj(me, "provider") is None, str(me))

    catalog = cara.get("/api/catalog").expect(200)
    check(
        "the catalog lists the models, modes and tiers",
        LLAMA in {field(m, "slug", str) for m in objs(catalog, "models")}
        and {"realtime", "batch"}
        <= {field(m, "code", str) for m in objs(catalog, "modes")}
        and [field(t, "code", str) for t in objs(catalog, "tiers")]
        == ["flex", "standard", "priority", "realtime"],
        str(catalog)[:300],
    )

    # 16:59 vs 17:01 New York time, on a Tuesday: the peak card, then off-peak.
    before = _quote(cara, _next_weekday_at(now, 16, 59))
    after = _quote(cara, _next_weekday_at(now, 17, 1))
    acme_before, acme_after = _line(before, "acme"), _line(after, "acme")
    check(
        "at 16:59 ET acme quotes its peak card",
        acme_before is not None
        and field(acme_before, "card.name", str) == "peak"
        and field(acme_before, "card.window", str) == "ny-peak",
        str(acme_before)[:300],
    )
    check(
        "at 17:01 ET acme quotes its off-peak card",
        acme_after is not None
        and field(acme_after, "card.name", str) == "off-peak"
        and field(acme_after, "card.window", str) == "ny-off-peak",
        str(acme_after)[:300],
    )
    check(
        "a million in and a million out cost exactly 2.10 at peak and 1.05 off-peak",
        acme_before is not None
        and acme_after is not None
        and _amount(acme_before) == Decimal("2.10")
        and _amount(acme_after) == Decimal("1.05")
        and field(acme_before, "cost.display", str) == "2.10"
        and field(acme_after, "cost.display", str) == "1.05",
        f"{acme_before} / {acme_after}"[:400],
    )
    check(
        "globex's single card quotes the same at both instants (1.65)",
        _amount(_line(before, "globex")) == Decimal("1.65")
        and _amount(_line(after, "globex")) == Decimal("1.65"),
        f"{_line(before, 'globex')}",
    )
    check(
        "a quote counts the offers on sale beside the lines it carries",
        field(before, "count", int) == len(objs(before, "lines")) == 2,
        str(before)[:300],
    )
    check(
        "the cheaper offer comes first: globex at peak, acme off-peak",
        _providers(before) == ["globex", "acme"]
        and _providers(after) == ["acme", "globex"],
        f"{_providers(before)} / {_providers(after)}",
    )

    # The index at an instant holds only what was on sale then.
    live_now = _index(cara, now + timedelta(minutes=5))
    cards_now = {
        field(o, "provider", str): [field(c, "name", str) for c in objs(o, "cards")]
        for o in live_now
    }
    check(
        "now: acme's windowed offer and globex's current offer, nothing else",
        cards_now == {"acme": ["peak", "off-peak"], "globex": ["standard"]},
        str(cards_now),
    )
    live_then = _index(cara, now - timedelta(days=45))
    cards_then = {
        field(o, "provider", str): [field(c, "name", str) for c in objs(o, "cards")]
        for o in live_then
    }
    check(
        "45 days ago: only globex's launch offer, which has since ended",
        cards_then == {"globex": ["launch"]},
        str(cards_then),
    )
    check(
        "before any offer, the index is empty",
        _index(cara, now - timedelta(days=90)) == [],
        "",
    )

    # A customer publishes nothing: its organization carries no offer.publish.
    listings = objs(cara.get(f"/api/listings?model={LLAMA}").expect(200), "results")
    acme_listing = next(
        (field(x, "id", int) for x in listings if field(x, "provider", str) == "acme"),
        0,
    )
    r = cara.post(
        "/api/provider/offers",
        {
            "listing_id": acme_listing,
            "mode": "realtime",
            "tier": "flex",
            "cards": [_card("cheap", None, "0.01", "0.01")],
        },
    )
    check(
        "a customer cannot publish (403, unified body)",
        is_unified(r, 403),
        f"{r.status} {r.body[:200]}",
    )


def provider_tour(base: str, now: datetime) -> dict[str, int]:
    """Drive acme's publisher; returns the ids the database check needs."""
    print("\n── provider ──")
    pat = sign_in(base, "pat")
    me = pat.get("/api/me").expect(200)
    check(
        "pat acts for acme with the publisher role",
        field(me, "provider.slug", str) == "acme"
        and "publisher" in strs(me, "org_roles"),
        str(me),
    )
    mine = pat.get("/api/provider").expect(200)
    listing_id = field(mine, "listings.0.id", int)
    windows = {
        field(w, "name", str): field(w, "id", int) for w in objs(mine, "windows")
    }
    check(
        "acme's listing and its two windows are visible to its publisher",
        listing_id > 0 and set(windows) == {"ny-peak", "ny-off-peak"},
        str(mine)[:300],
    )

    windowed = [
        _card("peak", windows["ny-peak"], "1.00", "2.00"),
        _card("off-peak", windows["ny-off-peak"], "0.50", "1.00"),
    ]
    r = pat.post(
        "/api/provider/offers",
        {
            "listing_id": listing_id,
            "mode": "realtime",
            "tier": "priority",
            "cards": windowed,
        },
    )
    published = r.expect(201)
    check(
        "a provider publishes a windowed offer (201, both cards attached)",
        [field(c, "name", str) for c in objs(published, "cards")]
        == ["peak", "off-peak"],
        f"{r.status} {r.body[:300]}",
    )
    offer_id = field(published, "id", int)
    check(
        "the new offer is routable at once",
        _ids(_index(pat, now + timedelta(minutes=5), "priority")) == [offer_id],
        "",
    )

    r = pat.post(
        "/api/provider/offers",
        {
            "listing_id": listing_id,
            "mode": "realtime",
            "tier": "priority",
            "valid_from": (now + timedelta(days=10)).isoformat(),
            "cards": [_card("later", None, "0.10", "0.20")],
        },
    )
    check(
        "an offer overlapping the open one on the same listing, mode and tier "
        "is refused 409 with the unified body",
        is_unified(r, 409) and "overlaps" in detail(r),
        f"{r.status} {r.body[:300]}",
    )

    r = pat.post(
        "/api/provider/offers",
        {
            "listing_id": listing_id,
            "mode": "realtime",
            "tier": "flex",
            "cards": [windowed[0]],
        },
    )
    check(
        "windowed cards that leave part of the week unpriced are refused 400",
        is_unified(r, 400) and "unpriced" in detail(r),
        f"{r.status} {r.body[:300]}",
    )

    listings = objs(pat.get(f"/api/listings?model={LLAMA}").expect(200), "results")
    globex_listing = next(
        (
            field(x, "id", int)
            for x in listings
            if field(x, "provider", str) == "globex"
        ),
        0,
    )
    r = pat.post(
        "/api/provider/offers",
        {
            "listing_id": globex_listing,
            "mode": "realtime",
            "tier": "flex",
            "cards": [_card("poach", None, "0.01", "0.01")],
        },
    )
    absent = pat.post(
        "/api/provider/offers",
        {
            "listing_id": 999_999_999,
            "mode": "realtime",
            "tier": "flex",
            "cards": [_card("poach", None, "0.01", "0.01")],
        },
    )
    check(
        "a provider cannot publish on another provider's listing: the 404 of a "
        "listing that does not exist, in the same words (listing ids are "
        "sequential — 'not yours' is no existence oracle)",
        is_unified(r, 404)
        and is_unified(absent, 404)
        and detail(r).replace(str(globex_listing), "N")
        == detail(absent).replace("999999999", "N"),
        f"{r.status} {r.body[:300]} | {absent.body[:300]}",
    )
    other_offer = next(
        (
            field(x, "id", int)
            for x in objs(pat.get(f"/api/offers?model={MISTRAL}").expect(200), "offers")
            if field(x, "provider", str) == "globex"
        ),
        0,
    )
    for verb, path, body in (
        ("close", f"/api/provider/offers/{other_offer}/close", {}),
        (
            "guard",
            f"/api/provider/offers/{other_offer}/access",
            {"effect": "deny", "predicate_id": 1},
        ),
        (
            "pause",
            f"/api/provider/listings/{globex_listing}/state",
            {"state": "paused"},
        ),
        (
            "deploy on",
            f"/api/provider/listings/{globex_listing}/deployments",
            {"region": "x", "quantization": "fp8"},
        ),
    ):
        r = pat.post(path, body)
        check(
            f"acme cannot {verb} globex's: a 404, as for one that does not exist",
            is_unified(r, 404) and "does not exist" in detail(r),
            f"{r.status} {r.body[:200]}",
        )

    # A future offer is in the index for its span only.
    starts = now + timedelta(days=10)
    r = pat.post(
        "/api/provider/offers",
        {
            "listing_id": listing_id,
            "mode": "realtime",
            "tier": "flex",
            "valid_from": starts.isoformat(),
            "valid_until": (starts + timedelta(days=7)).isoformat(),
            "cards": [_card("flex", None, "0.20", "0.40")],
        },
    )
    check("a future offer publishes", r.status == 201, f"{r.status} {r.body[:300]}")
    future_id = field(r.expect(201), "id", int)
    check(
        "a future offer is not live now, is live inside its span, and not after",
        _index(pat, now + timedelta(minutes=5), "flex") == []
        and _ids(_index(pat, starts + timedelta(days=1), "flex")) == [future_id]
        and _index(pat, starts + timedelta(days=8), "flex") == [],
        "",
    )

    # Closing ends the offer at an instant; the index follows.
    ends = now + timedelta(days=5)
    r = pat.post(f"/api/provider/offers/{offer_id}/close", {"at": ends.isoformat()})
    check(
        "closing the priority offer ends it at the instant asked",
        nullable(r.expect(200), "valid_until", str) is not None,
        f"{r.status} {r.body[:300]}",
    )
    check(
        "the closed offer is live before its end and gone after it",
        _ids(_index(pat, ends - timedelta(hours=1), "priority")) == [offer_id]
        and _index(pat, ends + timedelta(hours=1), "priority") == [],
        "",
    )

    # Pausing the listing takes every one of its offers out of routing.
    r = pat.post(f"/api/provider/listings/{listing_id}/state", {"state": "paused"})
    providers = {
        field(o, "provider", str) for o in _index(pat, now + timedelta(minutes=5))
    }
    check(
        "a paused listing's offers leave the index",
        r.status == 200 and providers == {"globex"},
        f"{r.status} {providers}",
    )
    r = pat.post(f"/api/provider/listings/{listing_id}/state", {"state": "active"})
    providers = {
        field(o, "provider", str) for o in _index(pat, now + timedelta(minutes=5))
    }
    check(
        "reactivating the listing routes them again",
        r.status == 200 and providers == {"acme", "globex"},
        f"{r.status} {providers}",
    )
    catalog_surface(pat)
    return {"listing_id": listing_id}


def catalog_surface(pat: Session) -> None:
    """The rest of a publisher's surface: a listing, a deployment, a window."""
    r = pat.post(
        "/api/provider/listings",
        {"model": "mistralai/mistral-large", "display_name": "Mistral at Acme"},
    )
    listed = r.expect(201)
    new_listing = field(listed, "id", int)
    check(
        "a publisher lists a catalog model, as a draft",
        field(listed, "state", str) == "draft",
        f"{r.status} {r.body[:200]}",
    )
    r = pat.post(
        "/api/provider/listings",
        {"model": "mistralai/mistral-large", "display_name": "again"},
    )
    check(
        "listing the same model twice is a 409",
        is_unified(r, 409),
        f"{r.status} {r.body[:200]}",
    )
    r = pat.post(
        f"/api/provider/listings/{new_listing}/deployments",
        {"region": "us-west", "quantization": "fp8"},
    )
    check(
        "a deployment is recorded on the new listing",
        r.status == 201,
        f"{r.status} {r.body[:200]}",
    )
    r = pat.post(
        "/api/provider/windows",
        {
            "name": "weekend",
            "zone": "Europe/Berlin",
            "spans": [
                {"start_day": "fri", "start": "18:00", "end_day": "mon", "end": "06:00"}
            ],
        },
    )
    check(
        "a publisher stores a weekly window (Fri 18:00 → Mon 06:00 is 60 hours)",
        field(r.expect(201), "minutes_per_week", int) == 60 * 60,
        f"{r.status} {r.body[:200]}",
    )
    r = pat.post(
        "/api/provider/windows",
        {
            "name": "clash",
            "zone": "Europe/Berlin",
            "spans": [
                {"days": ["mon", "tue"], "start": "09:00", "end": "17:00"},
                {"days": ["tue"], "start": "16:00", "end": "18:00"},
            ],
        },
    )
    check(
        "a window whose spans share a minute is refused 400",
        is_unified(r, 400) and "overlap" in detail(r),
        f"{r.status} {r.body[:200]}",
    )
    r = pat.post(
        "/api/provider/windows",
        {
            "name": "nowhere",
            "zone": "Mars/Olympus_Mons",
            "spans": [{"days": ["mon"], "start": "09:00", "end": "17:00"}],
        },
    )
    check("a window in a zone that does not exist is refused 400", is_unified(r, 400))


def _accept(
    base: str,
    key: str,
    tokens_in: int,
    max_out: int,
    providers: list[str],
    model: str = LLAMA,
) -> E2EResponse:
    return Session(base).post(
        "/api/v1/requests",
        {
            "model": model,
            "mode": "realtime",
            "tier": "standard",
            "tokens_in": tokens_in,
            "max_tokens_out": max_out,
            "allow_providers": providers,
        },
        headers=bearer(key),
    )


def _report(
    router: Session, uid: str, source: str, tokens_in: int, tokens_out: int
) -> E2EResponse:
    return router.post(
        f"/api/v1/requests/{uid}/usage",
        {
            "source": source,
            "metrics": {"tokens_in": tokens_in, "tokens_out": tokens_out},
        },
    )


def _request_view(base: str, key: str, uid: str) -> JSONObject:
    return Session(base).get(f"/api/v1/requests/{uid}", headers=bearer(key)).expect(200)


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


def _wait_rated(base: str, key: str, uid: str, ratings: int) -> JSONObject:
    """The request once the durable queue has written ``ratings`` ratings of
    it and holds no rating task of it still open — the rater runs off the
    ingest path, so the test waits for its tasks to settle, then counts
    exactly."""
    asyncio.run(_rating_settled(uid, ratings))
    view = _request_view(base, key, uid)
    check(
        f"request {uid[:12]}… has {ratings} rating(s)",
        len(arr(view, "ratings")) == ratings,
        str(view)[:400],
    )
    return view


def _wait_held(base: str, key: str, uid: str) -> JSONObject:
    """The request once the durable queue has held its estimate."""
    deadline = time_mod.monotonic() + RATING_WAIT_SECONDS
    view = _request_view(base, key, uid)
    while not arr(view, "holds") and time_mod.monotonic() < deadline:
        time_mod.sleep(0.1)
        view = _request_view(base, key, uid)
    check(f"request {uid[:12]}… holds its estimate", bool(arr(view, "holds")), "")
    return view


def _quote_amount(s: Session, at: str, provider: str, tin: int, tout: int) -> Decimal:
    r = s.post(
        "/api/quote",
        {"model": LLAMA, "at": at, "tokens_in": tin, "tokens_out": tout},
    )
    amount = _amount(_line(r.expect(200), provider))
    return amount if amount is not None else Decimal(-1)


def _card_amount(card: JSONObject, tin: int, tout: int) -> Decimal:
    """What the frozen card itself says ``tin``/``tout`` tokens cost the
    customer."""
    total = Decimal(0)
    for price in objs(card, "prices"):
        if field(price, "party", str) != "customer":
            continue
        units = {"tokens_in": tin, "tokens_out": tout}[field(price, "dimension", str)]
        total += (
            Decimal(units)
            * Decimal(field(price, "amount", str))
            / Decimal(field(price, "per", str))
        )
    return total


def _lines(view: JSONObject, side: str) -> list[JSONObject]:
    return [line for line in objs(view, "ledger") if field(line, "side", str) == side]


def traffic_tour(base: str) -> dict[str, str]:
    """Keys accept requests; the router reports usage; the rater writes lines."""
    print("\n── traffic ──")
    cara = sign_in(base, "cara")
    pat = sign_in(base, "pat")
    rudy = sign_in(base, "rudy")
    buyer_key = mint_key(cara, "initech", "inference")
    provider_key = mint_key(pat, "acme-inference", "not-a-buyer")

    r = _accept(base, "sk_not_a_real_key_at_all", 10, 10, [])
    check(
        "an unknown key is refused 401 with the unified body",
        is_unified(r, 401),
        f"{r.status} {r.body[:200]}",
    )
    r = _accept(base, provider_key, 10, 10, [])
    check(
        "a key whose member holds no inference.accept is refused 403",
        is_unified(r, 403),
        f"{r.status} {r.body[:200]}",
    )
    r = _accept(base, buyer_key, 10, 10, ["nobody"])
    check(
        "no allowed offer on sale is a 409",
        is_unified(r, 409),
        f"{r.status} {r.body[:200]}",
    )

    # accept → trailer → rated lines equal the quote for those tokens.
    r = _accept(base, buyer_key, 1_000, 500, ["acme"])
    accepted = r.expect(201)
    uid = field(accepted, "id", str)
    check(
        "a buyer key accepts a request (201): acme's offer and card are frozen",
        uid.startswith("req_")
        and field(accepted, "provider", str) == "acme"
        and field(accepted, "rate_card.name", str) in {"peak", "off-peak"},
        f"{r.status} {r.body[:300]}",
    )
    offer_seen = cara.get(f"/api/offers/{field(accepted, 'offer_id', int)}").expect(200)
    deployment = nullable(accepted, "deployment_id", int)
    check(
        "the snapshot names the deployment the routed offer serves from",
        deployment is not None
        and deployment == nullable(offer_seen, "deployment_id", int),
        f"{deployment} {nullable(offer_seen, 'deployment_id', int)}",
    )
    check(
        "the snapshot quotes the declared input only",
        set(obj(accepted, "quoted")) == {"tokens_in", "total"}
        and obj(accepted, "declared") == {"tokens_in": 1_000, "max_tokens_out": 500},
        str(accepted)[:300],
    )
    r = Session(base).post(
        f"/api/v1/requests/{uid}/usage",
        {"source": "stream_trailer", "metrics": {"tokens_in": 1, "tokens_out": 1}},
        headers=bearer(buyer_key),
    )
    check(
        "a customer key cannot report usage (403)",
        is_unified(r, 403),
        f"{r.status} {r.body[:200]}",
    )
    r = _report(rudy, uid, "stream_trailer", 1_234, 567)
    check(
        "the router's trailer is taken (201)",
        field(r.expect(201), "duplicate", bool) is False,
        f"{r.status} {r.body[:200]}",
    )
    r = _report(rudy, uid, "stream_trailer", 1_234, 567)
    check(
        "the same trailer again is idempotent (200, duplicate)",
        field(r.expect(200), "duplicate", bool) is True,
        f"{r.status} {r.body[:200]}",
    )
    r = _report(rudy, uid, "stream_trailer", 1_234, 999)
    check(
        "a trailer replayed with different counts is a 409",
        is_unified(r, 409),
        f"{r.status} {r.body[:200]}",
    )
    view = _wait_rated(base, buyer_key, uid, 1)
    quoted = _quote_amount(cara, field(accepted, "priced_at", str), "acme", 1_234, 567)
    check(
        "the rated lines equal the quote for those token counts, exactly",
        Decimal(field(view, "net", str)) == quoted
        and len(_lines(view, "debit")) == 2
        and _lines(view, "credit") == [],
        f"net {field(view, 'net', str)} quote {quoted} {arr(view, 'ledger')}",
    )
    check(
        "the duplicate trailer rated once and the request succeeded, with "
        "nothing billable left unpriced",
        len(arr(view, "usage")) == 1
        and field(view, "state", str) == "succeeded"
        and arr(view, "unpriced") == [],
        str(view)[:300],
    )

    # estimate, then trailer: the estimate is a hold, never a ledger line;
    # the trailer is the first rating and closes the hold.
    second = _accept(base, buyer_key, 2_000, 1_000, ["acme"]).expect(201)
    uid2 = field(second, "id", str)
    r = _report(rudy, uid2, "router_estimate", 2_000, 1_000)
    check("the estimate is taken (201)", r.status == 201, f"{r.status} {r.body[:200]}")
    estimated = _wait_held(base, buyer_key, uid2)
    at2 = field(second, "priced_at", str)
    holds = objs(estimated, "holds")
    check(
        "the estimate is held at its quote and billed nothing: no rating, no line",
        len(holds) == 1
        and field(holds[0], "open", bool) is True
        and Decimal(field(holds[0], "amount", str))
        == _quote_amount(cara, at2, "acme", 2_000, 1_000)
        and arr(estimated, "ratings") == []
        and arr(estimated, "ledger") == []
        and Decimal(field(estimated, "net", str)) == 0,
        str(estimated)[:500],
    )
    r = _report(rudy, uid2, "stream_trailer", 2_000, 1_600)
    check("the trailer after it is taken (201)", r.status == 201, r.body[:200])
    rated2 = _wait_rated(base, buyer_key, uid2, 1)
    check(
        "the trailer is the first rating: it replaces nothing and reverses nothing",
        [nullable(x, "replaces", int) for x in objs(rated2, "ratings")] == [None]
        and all(
            nullable(line, "reverses", int) is None for line in objs(rated2, "ledger")
        )
        and _lines(rated2, "credit") == [],
        str(arr(rated2, "ledger"))[:500],
    )
    check(
        "the rated net is exactly the trailer's quote",
        Decimal(field(rated2, "net", str))
        == _quote_amount(cara, at2, "acme", 2_000, 1_600),
        f"{field(rated2, 'net', str)}",
    )
    closed = objs(rated2, "holds")
    check(
        "the trailer's rating closed the hold",
        len(closed) == 1
        and field(closed[0], "open", bool) is False
        and nullable(closed[0], "reason", str) == "rated",
        str(closed),
    )
    r = _report(rudy, uid2, "router_estimate", 2_000, 1_000)
    later = _request_view(base, buyer_key, uid2)
    check(
        "a replayed estimate after the trailer changes nothing",
        r.status == 200
        and len(arr(later, "ratings")) == 1
        and len(arr(later, "holds")) == 1,
        f"{r.status} {arr(later, 'ratings')} {arr(later, 'holds')}",
    )
    # An estimate that arrives only AFTER the trailer: taken, and (the ledger
    # phase runs the rater on it directly) never held.
    fourth = _accept(base, buyer_key, 500, 50, ["acme"]).expect(201)
    uid4 = field(fourth, "id", str)
    _report(rudy, uid4, "stream_trailer", 500, 50)
    _wait_rated(base, buyer_key, uid4, 1)
    r = _report(rudy, uid4, "router_estimate", 500, 50)
    check("an estimate after the trailer is taken (201)", r.status == 201, r.body[:200])

    # An offer paused after accept: the in-flight request keeps its card.
    third = _accept(base, buyer_key, 3_000, 300, ["acme"]).expect(201)
    uid3 = field(third, "id", str)
    listing_id = field(third, "listing_id", int)
    r = pat.post(f"/api/provider/listings/{listing_id}/state", {"state": "paused"})
    check(
        "acme pauses the listing after accept; new requests cannot reach it",
        r.status == 200 and _accept(base, buyer_key, 1, 1, ["acme"]).status == 409,
        f"{r.status} {r.body[:200]}",
    )
    _report(rudy, uid3, "stream_trailer", 3_000, 250)
    paused_view = _wait_rated(base, buyer_key, uid3, 1)
    frozen = obj(third, "rate_card")
    check(
        "the in-flight request is rated on its frozen card",
        field(paused_view, "snapshot.rate_card_id", int) == field(frozen, "id", int)
        and Decimal(field(paused_view, "net", str)) == _card_amount(frozen, 3_000, 250),
        f"{field(paused_view, 'net', str)} {frozen}",
    )
    r = pat.post(f"/api/provider/listings/{listing_id}/state", {"state": "active"})
    check("acme reactivates the listing", r.status == 200, r.body[:200])

    r = _report(rudy, "req_does_not_exist", "stream_trailer", 1, 1)
    check("usage for an unknown request is a 404", is_unified(r, 404), r.body[:200])
    return {"uid": uid, "uid2": uid2, "uid4": uid4}


def _statement(s: Session, path: str) -> dict[str, JSONObject]:
    """A party's statement, by request id."""
    r = s.get(path)
    check(f"GET {path} answers 200", r.status == 200, f"{r.status} {r.body[:200]}")
    return {
        field(row, "request_id", str): row for row in objs(r.expect(200), "results")
    }


def _sides(row: JSONObject) -> set[str]:
    return {field(line, "side", str) for line in objs(row, "lines")}


def _sign(admin: Session, body: dict[str, str | int | None]) -> JSONObject:
    r = admin.post("/api/contracts", body)
    check(
        f"the operator signs a {body['kind']} contract (201)",
        r.status == 201,
        f"{r.status} {r.body[:200]}",
    )
    return r.expect(201)


def settlement_tour(base: str) -> dict[str, str]:
    """Three parties on every dollar: the worked example, contracts frozen at
    accept, both statements over the same lines, and the fixture that must
    not balance."""
    print("\n── settlement ──")
    cara = sign_in(base, "cara")
    pat = sign_in(base, "pat")
    gil = sign_in(base, "gil")
    rudy = sign_in(base, "rudy")
    admin = sign_in(base, "admin", ADMIN_PASSWORD)
    key = mint_key(cara, "initech", "settlement")
    initech_org = field(cara.get("/api/me").expect(200), "org_id", int)
    acme_id = field(pat.get("/api/me").expect(200), "provider.id", int)

    # The worked example: 10,000 prompt tokens, 800 completion + 2,000
    # reasoning (output, priced alike — 2,800 output tokens on this meter), at
    # 3 / 15 per million for the customer under a 550 bps listing take.
    r = _accept(base, key, 10_000, 2_800, ["globex"], model=MISTRAL)
    example = r.expect(201)
    uid = field(example, "id", str)
    check(
        "the worked example is accepted on globex's mistral offer (201)",
        field(example, "provider", str) == "globex",
        f"{r.status} {r.body[:300]}",
    )
    _report(rudy, uid, "stream_trailer", 10_000, 2_800)
    view = _wait_rated(base, key, uid, 1)
    check(
        "the customer owes exactly 0.072 (0.03 + 0.012 + 0.03)",
        Decimal(field(view, "net", str)) == Decimal("0.072")
        and _lines(view, "credit") == [],
        f"{field(view, 'net', str)} {arr(view, 'ledger')}",
    )
    owed = _statement(gil, "/api/provider/statement")[uid]
    billed = _statement(cara, "/api/statement")[uid]
    check(
        "globex's statement shows the same request as a payable of exactly "
        "0.06804 (customer 0.072 less the 5.5 % take), credits only",
        Decimal(field(owed, "net", str)) == Decimal("0.06804")
        and _sides(owed) == {"credit"}
        and len(arr(owed, "lines")) == 2,
        str(owed)[:400],
    )
    check(
        "initech's statement shows the same request as a receivable of 0.072, "
        "debits only",
        Decimal(field(billed, "net", str)) == Decimal("0.072")
        and _sides(billed) == {"debit"},
        str(billed)[:400],
    )
    check(
        "acme's statement does not carry globex's request",
        uid not in _statement(pat, "/api/provider/statement"),
        "",
    )

    # A contract version signed after accept does not reach the request.
    r = cara.post("/api/contracts", {"kind": "platform_default", "take_bps": 0})
    check("a customer cannot sign a contract (403)", is_unified(r, 403), r.body[:200])
    r = admin.post(
        "/api/contracts",
        {
            "kind": "provider",
            "take_bps": 100,
            "provider_id": acme_id,
            "valid_from": (utc_now() - timedelta(days=1)).isoformat(),
        },
    )
    check("a back-dated contract version is refused 400", is_unified(r, 400))
    r = admin.post("/api/contracts", {"kind": "listing", "take_bps": 100})
    check(
        "a contract naming parties its kind does not is refused 400",
        is_unified(r, 400),
        r.body[:200],
    )
    before = _accept(base, key, 1_000, 100, ["acme"]).expect(201)
    u_before = field(before, "id", str)
    raised = _sign(
        admin, {"kind": "provider", "take_bps": 2000, "provider_id": acme_id}
    )
    raised_id = field(raised, "id", int)
    _report(rudy, u_before, "stream_trailer", 1_000, 100)
    v_before = _wait_rated(base, key, u_before, 1)
    after = _accept(base, key, 1_000, 100, ["acme"]).expect(201)
    u_after = field(after, "id", str)
    _report(rudy, u_after, "stream_trailer", 1_000, 100)
    v_after = _wait_rated(base, key, u_after, 1)
    before_contract = nullable(before, "contract_id", int)
    after_contract = nullable(after, "contract_id", int)
    check(
        "the request accepted before the new version froze the old contract; "
        "the one after froze the new",
        before_contract not in (None, raised_id) and after_contract == raised_id,
        f"{before_contract} {after_contract} {raised}",
    )
    acme_owed = _statement(pat, "/api/provider/statement")
    check(
        "acme is owed 90 % on the in-flight request (the frozen 1000 bps) and "
        "80 % on the next (the new 2000 bps)",
        Decimal(field(acme_owed[u_before], "net", str))
        == Decimal(field(v_before, "net", str)) * Decimal("0.9")
        and Decimal(field(acme_owed[u_after], "net", str))
        == Decimal(field(v_after, "net", str)) * Decimal("0.8"),
        f"{acme_owed[u_before]} {field(v_before, 'net', str)} / "
        f"{acme_owed[u_after]} {field(v_after, 'net', str)}",
    )

    # A customer rider is the most specific scope.
    rider = _sign(
        admin,
        {
            "kind": "customer_rider",
            "take_bps": 300,
            "customer_org_id": initech_org,
            "listing_id": field(example, "listing_id", int),
        },
    )
    rider_id = field(rider, "id", int)
    ridden = _accept(base, key, 100, 10, ["globex"], model=MISTRAL).expect(201)
    example_contract = nullable(example, "contract_id", int)
    check(
        "a customer rider on the listing wins over the listing contract",
        nullable(ridden, "contract_id", int) == rider_id
        and example_contract not in (None, rider_id),
        f"{nullable(ridden, 'contract_id', int)} {rider} {example_contract}",
    )

    # The fixture that must not balance — a card whose provider price is
    # above the customer's, under a spread-priced contract (no take) — can no
    # longer be sold (A2-2): publish refuses the card, signing refuses a
    # spread contract over an offer it cannot rate, and accept refuses the
    # combination a second writer might still make (unratable_checks).
    mine = objs(pat.get("/api/provider").expect(200), "listings")
    acme_mistral = next(
        (
            field(x, "id", int)
            for x in mine
            if field(x, "display_name", str) == "Mistral at Acme"
        ),
        0,
    )
    check(
        "acme's mistral listing goes on sale (submitted, approved)",
        _on_sale(pat, acme_mistral),
    )
    lopsided = _card("lopsided", None, "1.00", "1.00", provider_in="0.90")
    r = pat.post(
        "/api/provider/offers",
        {
            "listing_id": acme_mistral,
            "mode": "realtime",
            "tier": "standard",
            "cards": [lopsided],
        },
    )
    check(
        "a card stating the provider's list for one metric and not another is "
        "refused (400), naming the metric nothing says the provider is owed for",
        is_unified(r, 400) and "tokens_out" in detail(r),
        r.body[:200],
    )
    offer = {"listing_id": acme_mistral, "mode": "realtime", "tier": "standard"}
    r = pat.post(
        "/api/provider/offers",
        {
            **offer,
            "cards": [
                _card(
                    "lopsided",
                    None,
                    "1.00",
                    "1.00",
                    provider_in="2.00",
                    provider_out="2.00",
                )
            ],
        },
    )
    check(
        "a card whose provider prices would be owed above what the customer pays "
        "is refused at publish (400), naming the dimension",
        is_unified(r, 400)
        and "above what the customer pays" in detail(r)
        and "tokens_in" in detail(r),
        f"{r.status} {r.body[:300]}",
    )
    two_sided = _card(
        "two-sided", None, "1.00", "1.00", provider_in="0.80", provider_out="0.80"
    )
    r = pat.post("/api/provider/offers", {**offer, "cards": [two_sided]})
    card = obj(r.expect(201), "cards.0")
    check(
        "acme publishes a card pricing both sides of the market (201)",
        sorted(
            (field(p, "party", str), field(p, "dimension", str))
            for p in objs(card, "prices")
        )
        == [
            ("customer", "tokens_in"),
            ("customer", "tokens_out"),
            ("provider", "tokens_in"),
            ("provider", "tokens_out"),
        ],
        f"{r.status} {r.body[:300]}",
    )
    acme_llama = next(
        (
            field(x, "id", int)
            for x in mine
            if field(x, "display_name", str) == "Llama 3.1 70B (fp8)"
        ),
        0,
    )
    r = admin.post(
        "/api/contracts",
        {"kind": "listing", "take_bps": None, "listing_id": acme_llama},
    )
    check(
        "a spread contract over a listing whose cards state no provider prices "
        "is refused at signing (400), naming the offer",
        is_unified(r, 400)
        and "no provider prices" in detail(r)
        and "offer " in detail(r),
        f"{r.status} {r.body[:300]}",
    )
    _sign(admin, {"kind": "listing", "take_bps": None, "listing_id": acme_mistral})
    r = _accept(base, key, 1_000, 100, ["acme"], model=MISTRAL)
    spread = _accepted_uid(r, "a request on the two-sided card, spread-priced")
    _report(rudy, spread, "stream_trailer", 1_000, 100)
    view = _wait_rated(base, key, spread, 1)
    owed = _statement(pat, "/api/provider/statement")[spread]
    check(
        "under spread pricing the customer owes its card (0.0011) and acme is "
        "owed its own list (0.00088), exactly",
        Decimal(field(view, "net", str)) == Decimal("0.0011")
        and Decimal(field(owed, "net", str)) == Decimal("0.00088"),
        f"{field(view, 'net', str)} {owed}",
    )
    return {"example": uid, "spread": spread}


async def ledger_checks(traffic: dict[str, str], settlement: dict[str, str]) -> None:
    """The rater and the ledger, read and driven straight against the
    database: the worked example's three lines, balance per request, spread
    pricing, and a re-rating."""
    print("\n── ledger balance ──")
    db = Database(DB_URL, max_size=2)
    await db.connect()
    try:

        async def request_of(uid: str) -> InferenceRequest:
            return await InferenceRequest.objects.using(db).filter(uid=uid).first()

        example = await request_of(settlement["example"])
        entries = (
            await LedgerEntry.objects.using(db).filter(request_id=example.id).all()
        )
        check(
            "the worked example posts receivable 0.072 = payable 0.06804 + "
            "platform revenue 0.00396, exactly",
            account_net(entries, LedgerAccount.CUSTOMER_RECEIVABLE) == Decimal("0.072")
            and account_net(entries, LedgerAccount.PROVIDER_PAYABLE)
            == Decimal("0.06804")
            and account_net(entries, LedgerAccount.PLATFORM_REVENUE)
            == Decimal("0.00396")
            and all(
                (e.party_org_id is None)
                == (e.account is LedgerAccount.PLATFORM_REVENUE)
                for e in entries
            ),
            str([(e.account.value, e.side.value, e.amount) for e in entries]),
        )
        everything = await LedgerEntry.objects.using(db).all()
        by_request: dict[int, list[LedgerEntry]] = {}
        for entry in everything:
            by_request.setdefault(entry.request_id, []).append(entry)
        unbalanced = [
            rid for rid, rows in by_request.items() if not balance(rows).balanced
        ]
        billable = (
            await UsageRecord.objects.using(db)
            .filter(source__in=list(SOURCE_RANK))
            .all()
        )
        held = await UsageIssue.objects.using(db).filter(kind=IssueKind.UNRATABLE).all()
        expected = {r.request_id for r in billable} - {i.request_id for i in held}
        check(
            f"exactly the requests with billable usage were rated — every one "
            f"but the unratable — and each balances ({len(by_request)} requests)",
            set(by_request) == expected and len(held) == 1 and unbalanced == [],
            f"rated {sorted(by_request)} expected {sorted(expected)} "
            f"unbalanced {unbalanced}",
        )

        # Spread pricing on the same card: the provider is owed its list
        # (0.0648) and the platform keeps the spread (0.0072).
        snapshot = (
            await RequestSnapshot.objects.using(db)
            .filter(request_id=example.id)
            .first()
        )
        card = await load_card(snapshot.rate_card_id, db)
        spread = split_usage(
            card,
            SplitTerms(None),
            {"tokens_in": 10_000, "tokens_out": 2_800},
            Parties(1, 2),
        )
        check(
            "under spread pricing the card's provider list is owed (0.0648) and "
            "the platform keeps the spread (0.0072), balanced",
            balance(spread).balanced
            and total(
                x.amount for x in spread if x.account is LedgerAccount.PROVIDER_PAYABLE
            )
            == Decimal("0.0648")
            and total(
                x.amount for x in spread if x.account is LedgerAccount.PLATFORM_REVENUE
            )
            == Decimal("0.0072"),
            str(spread),
        )

        # The spread-priced request (A2-2's balanced case): three parties,
        # the platform keeping the spread.
        spread = await request_of(settlement["spread"])
        spread_lines = (
            await LedgerEntry.objects.using(db).filter(request_id=spread.id).all()
        )
        check(
            "the spread-priced request posts receivable 0.0011 = payable 0.00088 "
            "+ platform revenue 0.00022, balanced",
            balance(spread_lines).balanced
            and account_net(spread_lines, LedgerAccount.CUSTOMER_RECEIVABLE)
            == Decimal("0.0011")
            and account_net(spread_lines, LedgerAccount.PROVIDER_PAYABLE)
            == Decimal("0.00088")
            and account_net(spread_lines, LedgerAccount.PLATFORM_REVENUE)
            == Decimal("0.00022"),
            str([(e.account.value, e.side.value, e.amount) for e in spread_lines]),
        )

        # A2-12 / A2-6: the provider's organization is frozen at accept, and
        # the provider row itself can no longer be re-pointed (its org_id is
        # fixed at insert, from any writer). A re-rating of the spread request
        # from a correction still names the organization acme was when the
        # request was sold.
        acme = await Provider.objects.using(db).filter(slug="acme").first()
        umbrella = await Organization.objects.using(db).filter(slug="umbrella").first()
        spread_snapshot = (
            await RequestSnapshot.objects.using(db).filter(request_id=spread.id).first()
        )
        repointed: ImmutableColumnError | None = None
        try:
            await (
                Provider.objects.using(db).filter(id=acme.id).update(org_id=umbrella.id)
            )
        except ImmutableColumnError as exc:
            repointed = exc
        check(
            "a provider's organization is fixed once the row exists: the ORM "
            "refuses to re-point it (23H03)",
            repointed is not None and "org_id" in str(repointed),
            repr(repointed),
        )
        correction = UsageRecord(
            idempotency_key=f"{spread.uid}:correction",
            request_id=spread.id,
            offer_id=spread_snapshot.offer_id,
            source=UsageSource.ADJUSTMENT,
            occurred_at=utc_now(),
            report_due_at=spread_snapshot.report_due_at,
        )
        await correction.save(db=db)
        await UsageMetric.objects.using(db).bulk_create(
            [
                UsageMetric(usage_record_id=correction.id, metric_code=code, quantity=n)
                for code, n in (("tokens_in", 2_000), ("tokens_out", 100))
            ]
        )
        rerated = await rate_request(spread.id, db=db)
        payable = (
            await LedgerEntry.objects.using(db)
            .filter(request_id=spread.id, account=LedgerAccount.PROVIDER_PAYABLE)
            .all()
        )
        check(
            "a re-rating from a correction still names the "
            "organization frozen at accept on every payable line",
            rerated.written
            and rerated.reversed_lines > 0
            and spread_snapshot.provider_org_id == acme.org_id
            and {e.party_org_id for e in payable} == {acme.org_id},
            f"{rerated} {[(e.party_org_id, e.side.value) for e in payable]}",
        )

        # An estimate that came after the trailer is never held.
        late = await request_of(traffic["uid4"])
        outcome = await rate_request(late.id, db=db)
        holds = await UsageHold.objects.using(db).filter(request_id=late.id).all()
        check(
            "the rater holds no estimate for a request with billable usage",
            outcome.hold_id is None and not outcome.written and holds == [],
            f"{outcome} {holds}",
        )
    finally:
        await db.disconnect()


async def database_refuses_ledger_edits(uid: str) -> None:
    """Ledger lines and snapshots are append-only at the database: an UPDATE
    sent around every verb is refused (restrict_violation)."""
    print("\n── ledger ──")
    db = Database(DB_URL, max_size=2)
    await db.connect()
    try:
        request = await InferenceRequest.objects.using(db).filter(uid=uid).first()
        entry = (
            await LedgerEntry.objects.using(db)
            .filter(request_id=request.id)
            .order_by("id")
            .first()
        )
        for table, row_id, statement in (
            (
                "mkt_ledger_entries",
                entry.id,
                "UPDATE mkt_ledger_entries SET amount = 0 WHERE id = $1",
            ),
            (
                "mkt_ledger_entries",
                entry.id,
                "DELETE FROM mkt_ledger_entries WHERE id = $1",
            ),
            (
                "mkt_request_snapshots",
                request.id,
                "UPDATE mkt_request_snapshots SET rate_card_id = rate_card_id WHERE request_id = $1",
            ),
        ):
            refused: DatabaseError | None = None
            try:
                await db.execute(statement, row_id)
            except DatabaseError as exc:
                refused = exc
            check(
                f"the database refuses {statement.split()[0]} on {table} (23001)",
                refused is not None and refused.sqlstate == "23001",
                repr(refused),
            )
        refused_orm: WriteAuthorityError | None = None
        try:
            await (
                LedgerEntry.objects.using(db)
                .filter(id=entry.id)
                .update(amount=Decimal(0))
            )
        except WriteAuthorityError as exc:
            refused_orm = exc
        check(
            "the ORM refuses a set-based write to the ledger (write authority)",
            refused_orm is not None,
            repr(refused_orm),
        )
        # A2-26: the routing-coupled tables have one writer each.
        generic_writes = (
            ("the routing index", OfferIndex.objects.using(db).filter(id=0).delete()),
            ("offers", Offer.objects.using(db).filter(id=0).update(reason="x")),
            ("access rules", AccessRule.objects.using(db).filter(id=0).delete()),
            ("contracts", Contract.objects.using(db).filter(id=0).update(take_bps=0)),
            (
                "a listing's state",
                Listing.objects.using(db)
                .filter(id=0)
                .update(state=ListingState.ACTIVE),
            ),
            (
                "a provider's state",
                Provider.objects.using(db)
                .filter(id=0)
                .update(state=ProviderState.PAUSED),
            ),
        )
        for what, write in generic_writes:
            refused_write: WriteAuthorityError | None = None
            try:
                await write
            except WriteAuthorityError as exc:
                refused_write = exc
            check(
                f"the ORM's generic writers refuse {what} (write authority)",
                refused_write is not None,
                repr(refused_write),
            )
        await _database_refuses_rewrites(db)
        await _database_refuses_unbalanced(db, request)
    finally:
        await db.disconnect()


_REWRITES: tuple[tuple[str, str, str], ...] = (
    # (what, the row it picks, the rewrite) — every one sent as raw SQL,
    # around every verb and the ORM's own refusal.
    (
        "a usage record's instant (only its finality moves)",
        "SELECT min(id) FROM mkt_usage_records",
        "UPDATE mkt_usage_records SET occurred_at = occurred_at + interval '1 "
        "second' WHERE id = $1",
    ),
    (
        "a contract's take",
        "SELECT min(id) FROM mkt_contracts",
        "UPDATE mkt_contracts SET take_bps = coalesce(take_bps, 0) + 1 WHERE id = $1",
    ),
    (
        "a contract's report deadline",
        "SELECT min(id) FROM mkt_contracts",
        "UPDATE mkt_contracts SET report_deadline = report_deadline + interval "
        "'1 hour' WHERE id = $1",
    ),
    (
        "an offer's publisher",
        "SELECT min(id) FROM mkt_offers",
        "UPDATE mkt_offers SET published_by = coalesce(published_by, 0) + 1 "
        "WHERE id = $1",
    ),
    (
        "an open offer's span, ended in the past",
        "SELECT min(id) FROM mkt_offers WHERE valid_until IS NULL",
        "UPDATE mkt_offers SET valid_until = valid_from WHERE id = $1",
    ),
    (
        "an access rule's effect",
        "SELECT min(id) FROM mkt_access_rules",
        "UPDATE mkt_access_rules SET created_by = coalesce(created_by, 0) + 1 "
        "WHERE id = $1",
    ),
    (
        "a hold's amount",
        "SELECT min(id) FROM mkt_usage_holds",
        "UPDATE mkt_usage_holds SET amount = amount + 1 WHERE id = $1",
    ),
    (
        "an issue state's note",
        "SELECT min(id) FROM mkt_issue_states",
        "UPDATE mkt_issue_states SET note = note || 'x' WHERE id = $1",
    ),
    (
        "a provider's organization",
        "SELECT min(id) FROM mkt_providers",
        "UPDATE mkt_providers SET org_id = org_id + 1000000 WHERE id = $1",
    ),
    (
        "a listing's model",
        "SELECT min(id) FROM mkt_listings",
        "UPDATE mkt_listings SET model_id = model_id + 1000000 WHERE id = $1",
    ),
    (
        "a deployment's listing",
        "SELECT min(id) FROM mkt_deployments",
        "UPDATE mkt_deployments SET listing_id = listing_id + 1000000 WHERE id = $1",
    ),
    (
        "a request's organization",
        "SELECT min(id) FROM mkt_requests",
        "UPDATE mkt_requests SET org_id = org_id + 1000000 WHERE id = $1",
    ),
)


async def _database_refuses_rewrites(db: Database) -> None:
    """A2-6: the columns that are facts — a usage record's everything but its
    finality, a contract's terms, the payload of every frozen interval
    ledger, a provider's, listing's, deployment's and request's owner — are
    refused by the database from any writer (SQLSTATE 23H03), naming the
    column; the columns that move still move."""
    for what, pick, statement in _REWRITES:
        row_id = await db.query_val(pick)
        refused: DatabaseError | None = None
        try:
            await db.execute(statement, row_id)
        except DatabaseError as exc:
            refused = exc
        check(
            f"the database refuses a rewrite of {what} (23H03)",
            row_id is not None
            and isinstance(refused, ImmutableColumnError)
            and refused.sqlstate == "23H03",
            f"row {row_id} {refused!r}",
        )
    record_id = await db.query_val("SELECT min(id) FROM mkt_usage_records")
    moved = await db.execute(
        "UPDATE mkt_usage_records SET finality = finality WHERE id = $1", record_id
    )
    check(
        "a usage record's finality is the column that still moves",
        moved == 1,
        str(moved),
    )


async def _database_refuses_unbalanced(db: Database, request: InferenceRequest) -> None:
    """A2-7: a request's lines balance at the database. A second writer that
    appends one more line of a rated request, around the rater, is refused
    at COMMIT (SQLSTATE 23H04, naming the group), and nothing it wrote stays."""
    before = await LedgerEntry.objects.using(db).filter(request_id=request.id).count()
    refused: DatabaseError | None = None
    try:
        async with db.transaction():
            await db.execute(
                "INSERT INTO mkt_ledger_entries (request_id, rating_id, "
                "usage_record_id, rate_card_price_id, contract_id, metric_code, "
                "quantity, unit_price, amount, currency, account, side, role, "
                "party_org_id, customer_org_id, provider_org_id, period_start, "
                "adjustment, created_at, updated_at) SELECT request_id, "
                "rating_id, usage_record_id, rate_card_price_id, contract_id, "
                "metric_code, quantity, unit_price, amount, currency, account, "
                "side, role, party_org_id, customer_org_id, provider_org_id, "
                "period_start, adjustment, created_at, updated_at FROM "
                "mkt_ledger_entries WHERE request_id = $1 ORDER BY id LIMIT 1",
                request.id,
            )
    except DatabaseError as exc:
        refused = exc
    after = await LedgerEntry.objects.using(db).filter(request_id=request.id).count()
    check(
        "the database refuses a COMMIT that leaves a request's lines unbalanced "
        "(23H04, naming the group), and the line is not kept",
        isinstance(refused, UnbalancedJournalError)
        and refused.sqlstate == "23H04"
        and "mkt_ledger_entries" in str(refused)
        and after == before
        and before > 0,
        f"{refused!r} lines {before} → {after}",
    )


async def _journal_balanced(when: str) -> None:
    """A2-7: no request's lines are out of balance — every ``(request,
    currency)`` group of the ledger, read whole (``unbalanced_groups`` is the
    first thing to run on a ledger that gains the trigger)."""
    db = Database(DB_URL, max_size=1)
    await db.connect()
    try:
        groups = await unbalanced_groups(LedgerEntry, db)
        lines = await LedgerEntry.objects.using(db).count()
    finally:
        await db.disconnect()
    check(
        f"{when}: no ledger group is out of balance ({lines} lines)",
        groups == [],
        str(groups),
    )


async def database_refuses_overlap(listing_id: int, now: datetime) -> None:
    """The rule is the database's: a row written straight through the ORM,
    bypassing the publish verb and its lock, is refused by the exclusion
    constraint the interval ledger derives."""
    print("\n── database ──")
    db = Database(DB_URL, max_size=2)
    await db.connect()
    try:
        mode = await FulfillmentMode.objects.using(db).filter(code="realtime").first()
        anything = await Predicate.objects.using(db).filter(code="any").first()
        tier = await ServiceTier.objects.using(db).filter(code="standard").first()
        listing = await Listing.objects.using(db).filter(id=listing_id).first()
        check("the listing is found directly", listing is not None, str(listing_id))
        refused: IntegrityError | None = None
        try:
            await Offer(
                listing_id=listing_id,
                mode_id=mode.id,
                tier_id=tier.id,
                predicate_id=anything.id,
                valid_from=now + timedelta(days=3),
                valid_until=None,
            ).save(db=db)
        except IntegrityError as exc:
            refused = exc
        check(
            "the database refuses an overlapping offer from any writer (23P01)",
            refused is not None and refused.sqlstate == "23P01",
            repr(refused),
        )
        # A2-24: the per-owner key's NULLs collide, so a second platform
        # (NULL-owner) "any" is refused whoever writes it.
        second_any: IntegrityError | None = None
        try:
            await Predicate(code="any", phase=PredicatePhase.EITHER).save(db=db)
        except IntegrityError as exc:
            second_any = exc
        platform_any = (
            await Predicate.objects.using(db)
            .filter(owner_provider_id__isnull=True, code="any")
            .count()
        )
        check(
            "the database refuses a second platform 'any' predicate (23505: the "
            "per-owner key is NULLS NOT DISTINCT)",
            second_any is not None
            and second_any.sqlstate == "23505"
            and platform_any == 1,
            f"{second_any!r} platform any rows {platform_any}",
        )
        # A2-19: the per-request tables count past 2^31 rows, and the keys
        # that point at them follow.
        wide = [
            (table, column)
            for table, column in (
                ("mkt_requests", "id"),
                ("mkt_request_snapshots", "id"),
                ("mkt_attempts", "id"),
                ("mkt_usage_records", "id"),
                ("mkt_usage_metrics", "id"),
                ("mkt_usage_metrics", "usage_record_id"),
                ("mkt_unmapped_metrics", "id"),
                ("mkt_usage_holds", "id"),
                ("mkt_ratings", "id"),
                ("mkt_ledger_entries", "id"),
                ("mkt_ledger_entries", "request_id"),
                ("mkt_ledger_entries", "rating_id"),
            )
            if await db.query_val(
                "SELECT data_type FROM information_schema.columns WHERE "
                "table_schema = current_schema() AND table_name = $1 AND "
                "column_name = $2",
                table,
                column,
            )
            != "bigint"
        ]
        check(
            "the per-request tables' ids, and the keys that point at them, are 64-bit",
            wide == [],
            str(wide),
        )
        # A2-29: the request row carries no second copy of the mode and tier
        # its snapshot froze.
        copies = await db.query_val(
            "SELECT count(*) FROM information_schema.columns WHERE "
            "table_schema = current_schema() AND table_name = 'mkt_requests' "
            "AND column_name IN ('served_mode_id', 'served_tier_id')"
        )
        check(
            "the request row holds no copy of the snapshot's mode and tier",
            copies == 0,
            str(copies),
        )
        # A2-17: the routing index holds what is routable, not history.
        ended = (
            await Offer.objects.using(db)
            .filter(valid_until__lt=utc_now() - INDEX_HISTORY)
            .all()
        )
        indexed = {row.offer_id for row in await OfferIndex.objects.using(db).all()}
        check(
            "no offer that ended before the index's history is in the index (the "
            "launch offer that ran 60 → 30 days ago is read from the offers when "
            "an instant inside it is asked about)",
            ended != [] and indexed.isdisjoint({o.id for o in ended}),
            f"ended {[o.id for o in ended]} indexed {sorted(indexed)}",
        )
    finally:
        await db.disconnect()


# ── A2-9: concurrent writers on one listing ─────────────────────────────────

type _RaceResult = Offer | Listing | Ingested | ReportTaken | IssueView | RatingOutcome
"""What a racing verb returns — the listing verbs' rows, and the settlement
verbs' outcomes."""

type _Work = Callable[[], Coroutine[None, None, _RaceResult]]

type _Lock = Callable[[Database], Awaitable[Listing | InferenceRequest | None]]
"""Takes the row lock the racing verbs will ask for, on the holder's
connection."""


async def _behind(
    locker: Database,
    db: Database,
    lock: _Lock,
    *works: tuple[str, _Work],
    then: Callable[[], Awaitable[Listing]] | None = None,
) -> tuple[list[Writer[_RaceResult]], Overlap]:
    """Race ``works`` with every one of them IN FLIGHT at once, through the
    shared harness (``_marketplace_race``): ``locker`` takes the row lock the
    verbs ask for (``lock``), each writer runs on a thread of its own on
    ``db`` and is identified by its own backend pid, and the holder lets go
    only once each has reported its row-locking statement sent and the lock
    manager shows THAT backend behind the holder — no other backend on the
    server can stand in for one. ``then`` runs in the holder's transaction
    after they are seen waiting (a write that commits before theirs). The
    writers, finished, and the overlap proof."""
    async with locker.transaction():
        holder = await locker.query_val("SELECT pg_backend_pid()")
        await lock(locker)
        writers = [Writer(work, db, name) for name, work in works]
        overlap = await start_behind(
            locker, holder, writers, timeout_s=LOCK_WAIT_SECONDS
        )
        if then is not None:
            await then()
    for writer in writers:
        await writer.joined()
    return writers, overlap


def _listing_lock(listing_id: int) -> _Lock:
    async def lock(locker: Database) -> Listing | None:
        return await (
            Listing.objects.using(locker)
            .filter(id=listing_id)
            .select_for_update()
            .first()
        )

    return lock


def _request_lock(request_id: int) -> _Lock:
    async def lock(locker: Database) -> InferenceRequest | None:
        return await (
            InferenceRequest.objects.using(locker)
            .filter(id=request_id)
            .select_for_update()
            .first()
        )

    return lock


async def concurrency_checks() -> None:
    """Real concurrent transactions on one listing, each on its own
    connection: publishes of different keys, a publish racing a pause, and a
    state change racing a retirement. Every transaction that rebuilds the
    listing's routing rows takes the listing's row lock first, so none of
    them re-inserts another's rows (a unique violation, a 500 before) and a
    retirement is never undone by a change that read the state before it."""
    print("\n── concurrent writers on one listing (A2-9) ──")
    locker = Database(DB_URL, max_size=2)
    writer = Database(DB_URL, max_size=4)
    await locker.connect()
    await writer.connect()
    try:
        acme = await Provider.objects.using(writer).filter(slug="acme").first()
        mistral = await CatalogModel.objects.using(writer).filter(slug=MISTRAL).first()
        listing = Listing(
            provider_id=acme.id,
            model_id=mistral.id,
            display_name="race",
            provider_ref="race",
            state=ListingState.ACTIVE,
        )
        await listing.save(db=writer)
        # A deployment names a registered region (the seed's us-east).
        region = await Region.objects.using(writer).filter(code="us-east").first()
        deployment = Deployment(listing_id=listing.id, region_id=region.id)
        await deployment.save(db=writer)
        modes = await FulfillmentMode.objects.using(writer).order_by("id").all()
        tiers = await ServiceTier.objects.using(writer).order_by("id").all()
        reserved = {m.code for m in modes if m.requires_reservation}
        keys = [(m.code, t.code) for m in modes for t in tiers]
        card = CardSpec("race", "USD", _per_million_tokens("1.00", "1.00"))
        # An offer in a mode that sells reserved capacity names its
        # deployment and prices a seat-hour.
        seat_card = CardSpec(
            "race",
            "USD",
            _per_million_tokens("1.00", "1.00"),
            seat_hour=Decimal("0.10"),
        )

        def publish(
            key: tuple[str, str],
        ) -> _Work:
            sells_seats = key[0] in reserved

            async def work() -> Offer | Listing:
                return await publish_offer(
                    acme,
                    OfferSpec(
                        listing.id,
                        key[0],
                        key[1],
                        (seat_card if sells_seats else card,),
                        deployment_id=deployment.id if sells_seats else None,
                    ),
                    by=None,
                    db=writer,
                )

            return work

        def state(
            to: ListingState,
        ) -> _Work:
            async def work() -> Offer | Listing:
                return await set_listing_state(acme, listing.id, to, db=writer)

            return work

        on_listing = _listing_lock(listing.id)
        failures: list[BaseException] = []
        missed: list[str] = []
        for round_ in range(5):
            pair, overlap = await _behind(
                locker,
                writer,
                on_listing,
                ("publish a", publish(keys[2 * round_])),
                ("publish b", publish(keys[2 * round_ + 1])),
            )
            failures += [r.error for r in pair if r.error is not None]
            if not overlap.overlapped:
                missed.append(overlap.diagnosis)
        for round_ in range(3):
            pair, overlap = await _behind(
                locker,
                writer,
                on_listing,
                ("publish", publish(keys[10 + round_])),
                ("pause", state(ListingState.PAUSED)),
            )
            failures += [r.error for r in pair if r.error is not None]
            if not overlap.overlapped:
                missed.append(overlap.diagnosis)
            await set_listing_state(acme, listing.id, ListingState.ACTIVE, db=writer)
        offers = await Offer.objects.using(writer).filter(listing_id=listing.id).all()
        index = (
            await OfferIndex.objects.using(writer).filter(listing_id=listing.id).all()
        )
        check(
            "ten publishes in concurrent pairs and three racing a pause — each "
            "pair seen in flight at once, both writers' own backends waiting "
            "behind the held listing lock — all succeed, and the index holds "
            "exactly the listing's thirteen offers",
            failures == []
            and missed == []
            and len(offers) == 13
            and sorted(i.offer_id for i in index) == sorted(o.id for o in offers),
            f"{failures!r} missed {missed} offers {len(offers)} index {len(index)}",
        )

        # A publish waits for the listing's lock rather than rebuilding
        # around a transaction that holds it.
        (gated,), overlap = await _behind(
            locker, writer, on_listing, ("publish", publish(keys[13]))
        )
        check(
            "a publish waits on the listing's row lock another transaction holds "
            "(its own backend seen behind the holder), and completes once it "
            "commits",
            overlap.overlapped and gated.error is None and gated.result is not None,
            f"{overlap} {gated.error!r}",
        )

        # A state change that read the listing before a retirement committed
        # does not undo the retirement.
        async def retire() -> Listing:
            return await set_listing_state(
                acme, listing.id, ListingState.RETIRED, db=locker
            )

        (activate,), overlap = await _behind(
            locker,
            writer,
            on_listing,
            ("activate", state(ListingState.ACTIVE)),
            then=retire,
        )
        outcome = activate.error
        after = await Listing.objects.using(writer).filter(id=listing.id).first()
        routed = (
            await OfferIndex.objects.using(writer).filter(listing_id=listing.id).all()
        )
        check(
            "a state change racing a retirement is refused under the lock, and "
            "the listing stays retired with nothing routed",
            overlap.overlapped
            and isinstance(outcome, PublishRefused)
            and after.state is ListingState.RETIRED
            and routed == [],
            f"{overlap} {outcome!r} {after.state}",
        )
    finally:
        await writer.disconnect()
        await locker.disconnect()


# ── Settlement races: real concurrent transactions on one request ───────────

RACE_ROUNDS = 3
"""Requests raced per scenario — each a fresh request, so every round starts
from the same state and either writer may win it."""

# The globex llama card every race request is sold on: 0.70 in / 0.95 out per
# million tokens, no window, so the amount a usage owes is fixed.
_GLOBEX_IN = Decimal("0.70")
_GLOBEX_OUT = Decimal("0.95")


def _globex_owes(tokens_in: int, tokens_out: int) -> Decimal:
    return (tokens_in * _GLOBEX_IN + tokens_out * _GLOBEX_OUT) / MILLION


def race_requests(base: str) -> list[str]:
    """``3 × RACE_ROUNDS`` fresh initech requests sold on globex's llama
    offer (1,000 tokens declared), accepted over HTTP and not yet reported:
    the in-process races settle them."""
    print("\n── requests for the settlement races ──")
    cara = sign_in(base, "cara")
    key = mint_key(cara, "initech", "races")
    return [
        _accepted_uid(_accept(base, key, 1_000, 500, ["globex"]), f"race request {i}")
        for i in range(3 * RACE_ROUNDS)
    ]


async def _no_enqueue(_request_id: int) -> None:
    """The races rate in process, after the writers; nothing is queued."""
    return None


@dataclass(frozen=True, slots=True)
class _Settled:
    """One raced request as its writers left it."""

    request: InferenceRequest
    records: list[UsageRecord]
    ratings: list[Rating]
    entries: list[LedgerEntry]

    def current_rating(self) -> Rating | None:
        """The rating no other rating replaced — the one in force."""
        replaced = {r.replaces_id for r in self.ratings}
        live = [r for r in self.ratings if r.id not in replaced]
        return live[0] if len(live) == 1 else None

    def linear(self) -> bool:
        """Each usage record rated at most once, each rating replaced at most
        once, one rating in force."""
        records = [r.usage_record_id for r in self.ratings]
        replaced = [r.replaces_id for r in self.ratings if r.replaces_id is not None]
        return (
            len(set(records)) == len(records)
            and len(set(replaced)) == len(replaced)
            and self.current_rating() is not None
        )


async def _settled(db: Database, uid: str) -> _Settled:
    request = await InferenceRequest.objects.using(db).filter(uid=uid).first()
    return _Settled(
        request,
        await UsageRecord.objects.using(db)
        .filter(request_id=request.id)
        .order_by("id")
        .all(),
        await Rating.objects.using(db)
        .filter(request_id=request.id)
        .order_by("id")
        .all(),
        await LedgerEntry.objects.using(db).filter(request_id=request.id).all(),
    )


async def _held_race(
    locker: Database, db: Database, request_id: int, *works: _Work
) -> tuple[list[Writer[_RaceResult]], bool]:
    """Race ``works`` behind the request's row lock (the lock every
    settlement verb takes first, a trailer's ingest too) through the shared
    harness (:func:`_behind`): the writers, finished, and whether each was
    seen — by its own backend pid — waiting on the holder at once."""
    writers, overlap = await _behind(
        locker,
        db,
        _request_lock(request_id),
        *((f"writer {n}", work) for n, work in enumerate(works)),
    )
    return writers, overlap.overlapped


async def race_checks(uids: list[str]) -> None:
    """The three settlement races the audit found untested, each run on real
    concurrent transactions (the A2-9 writers: two threads, one connection
    each) that are both open at once — a third connection holds the
    request's lock until both are seen waiting on it — each round from a
    fresh request, and each judged by its outcome: one winner, the ledger
    balanced, the right usage priced, never by which writer went first."""
    print("\n── settlement races ──")
    db = Database(DB_URL, max_size=4)
    locker = Database(DB_URL, max_size=2)
    await db.connect()
    await locker.connect()
    engine = MeterEngine(db)
    try:
        globex = await Provider.objects.using(db).filter(slug="globex").first()
        rounds = [uids[i * RACE_ROUNDS : (i + 1) * RACE_ROUNDS] for i in range(3)]

        def trailer(uid: str, tokens_out: int) -> _Work:
            async def work() -> Ingested:
                return await ingest_usage(
                    uid,
                    UsageReport(
                        UsageSource.STREAM_TRAILER,
                        {"tokens_in": 1_000, "tokens_out": tokens_out},
                    ),
                    enqueue_rating=_no_enqueue,
                    db=db,
                )

            return work

        def report(uid: str, generation: str, tokens_out: int) -> _Work:
            async def work() -> ReportTaken:
                return await ingest_provider_report(
                    globex,
                    ProviderReport(
                        uid, generation, {"tokens_in": 1_000, "tokens_out": tokens_out}
                    ),
                    enqueue_rating=_no_enqueue,
                    engine=engine,
                    db=db,
                )

            return work

        def rater(request_id: int) -> _Work:
            async def work() -> RatingOutcome:
                return await rate_request(request_id, db=db)

            return work

        def accept(issue_uid: str) -> _Work:
            async def work() -> IssueView:
                return await accept_issue(
                    issue_uid,
                    by=None,
                    note="race",
                    enqueue_rating=_no_enqueue,
                    engine=engine,
                    db=db,
                )

            return work

        await _trailer_vs_report(db, locker, rounds[0], trailer, report)
        await _double_acceptance(db, locker, rounds[1], report, accept)
        await _rater_vs_report(db, locker, rounds[2], trailer, report, rater)
    finally:
        await locker.disconnect()
        await db.disconnect()


async def _trailer_vs_report(
    db: Database,
    locker: Database,
    uids: list[str],
    trailer: Callable[[str, int], _Work],
    report: Callable[[str, str, int], _Work],
) -> None:
    """The router's trailer and the provider's report, each under the
    request's lock, arrive at once. Whichever commits first, the
    provider's report is the request's final usage, the trailer is never
    final, and the one rating after them prices the report."""
    failures: list[str] = []
    for uid in uids:
        request = await InferenceRequest.objects.using(db).filter(uid=uid).first()
        pair, overlapped = await _held_race(
            locker, db, request.id, trailer(uid, 100), report(uid, f"race-{uid}", 200)
        )
        errors = [r.error for r in pair if r.error is not None]
        await rate_request(request.id, db=db)
        again = await rate_request(request.id, db=db)
        state = await _settled(db, uid)
        final = [r for r in state.records if r.finality is UsageFinality.FINAL]
        current = state.current_rating()
        if not (
            overlapped
            and errors == []
            and not again.written
            and len(final) == 1
            and final[0].source is UsageSource.PROVIDER_REPORT
            and all(
                r.finality in (UsageFinality.SUPERSEDED, UsageFinality.PROVISIONAL)
                for r in state.records
                if r.source is UsageSource.STREAM_TRAILER
            )
            and len(state.ratings) == 1
            and current is not None
            and current.usage_record_id == final[0].id
            and balance(state.entries).balanced
            and account_net(state.entries, LedgerAccount.CUSTOMER_RECEIVABLE)
            == _globex_owes(1_000, 200)
        ):
            failures.append(
                f"{uid}: overlapped={overlapped} errors {errors!r} again {again} records "
                f"{[(r.source.value, r.finality.value) for r in state.records]} "
                f"ratings {[(r.id, r.usage_record_id) for r in state.ratings]}"
            )
    check(
        f"a trailer racing a provider report ({len(uids)} rounds): the report "
        "is the one final usage, the trailer never is, one rating prices the "
        "report and the request balances",
        failures == [],
        "; ".join(failures),
    )


async def _double_acceptance(
    db: Database,
    locker: Database,
    uids: list[str],
    report: Callable[[str, str, int], _Work],
    accept: Callable[[str], _Work],
) -> None:
    """Two operators accept one open issue at once. One acceptance writes the
    adjustment and the ``accepted`` state; the other is refused
    (``IssueClosed``) under the request's lock and writes nothing; the
    re-rating reverses the old lines and prices the adjustment."""
    failures: list[str] = []
    for uid in uids:
        first = report(uid, f"first-{uid}", 100)
        taken = await first()
        request = await InferenceRequest.objects.using(db).filter(uid=uid).first()
        await rate_request(request.id, db=db)
        late = await report(uid, f"late-{uid}", 300)()
        if not (
            isinstance(taken, ReportTaken)
            and isinstance(late, ReportTaken)
            and late.outcome is ReportOutcome.ISSUE_OPENED
            and late.issue is not None
        ):
            failures.append(f"{uid}: no issue opened: {late!r}")
            continue
        pair, overlapped = await _held_race(
            locker, db, request.id, accept(late.issue.uid), accept(late.issue.uid)
        )
        won = [r for r in pair if isinstance(r.result, IssueView)]
        lost = [r for r in pair if isinstance(r.error, IssueClosed)]
        await rate_request(request.id, db=db)
        state = await _settled(db, uid)
        adjustments = [r for r in state.records if r.source is UsageSource.ADJUSTMENT]
        states = (
            await IssueStateInterval.objects.using(db)
            .filter(issue_id=late.issue.id)
            .order_by("id")
            .all()
        )
        current = state.current_rating()
        if not (
            overlapped
            and len(won) == 1
            and len(lost) == 1
            and len(adjustments) == 1
            and adjustments[0].finality is UsageFinality.FINAL
            and [s.state for s in states] == [IssueState.OPEN, IssueState.ACCEPTED]
            and states[0].valid_until is not None
            and states[1].valid_until is None
            and state.linear()
            and len(state.ratings) == 2
            and current is not None
            and current.usage_record_id == adjustments[0].id
            and balance(state.entries).balanced
            and account_net(state.entries, LedgerAccount.CUSTOMER_RECEIVABLE)
            == _globex_owes(1_000, 300)
        ):
            failures.append(
                f"{uid}: overlapped={overlapped} won {len(won)} lost {[repr(r.error) for r in pair]} "
                f"adjustments {len(adjustments)} states "
                f"{[s.state.value for s in states]} ratings "
                f"{[(r.id, r.usage_record_id, r.replaces_id) for r in state.ratings]}"
            )
    check(
        f"two acceptances of one issue at once ({len(uids)} rounds): one wins, "
        "the other is refused 'not open', one adjustment, one re-rating to it, "
        "the request balanced",
        failures == [],
        "; ".join(failures),
    )


async def _rater_vs_report(
    db: Database,
    locker: Database,
    uids: list[str],
    trailer: Callable[[str, int], _Work],
    report: Callable[[str, str, int], _Work],
    rater: Callable[[int], _Work],
) -> None:
    """The rater runs while the provider's report arrives. If the rater
    wins it rates the trailer and the report's re-rating reverses it; if the
    report wins the rater prices the report. Either way, after the next
    rating the report is priced once, the chain is linear and the request
    balances at every commit (the journal trigger refuses anything else)."""
    failures: list[str] = []
    for uid in uids:
        await trailer(uid, 100)()
        request = await InferenceRequest.objects.using(db).filter(uid=uid).first()
        pair, overlapped = await _held_race(
            locker, db, request.id, rater(request.id), report(uid, f"rater-{uid}", 400)
        )
        errors = [r.error for r in pair if r.error is not None]
        await rate_request(request.id, db=db)
        state = await _settled(db, uid)
        final = [r for r in state.records if r.finality is UsageFinality.FINAL]
        current = state.current_rating()
        if not (
            overlapped
            and errors == []
            and len(final) == 1
            and final[0].source is UsageSource.PROVIDER_REPORT
            and state.linear()
            and len(state.ratings) in (1, 2)
            and current is not None
            and current.usage_record_id == final[0].id
            and balance(state.entries).balanced
            and account_net(state.entries, LedgerAccount.CUSTOMER_RECEIVABLE)
            == _globex_owes(1_000, 400)
        ):
            failures.append(
                f"{uid}: overlapped={overlapped} errors {errors!r} records "
                f"{[(r.source.value, r.finality.value) for r in state.records]} "
                f"ratings {[(r.id, r.usage_record_id, r.replaces_id) for r in state.ratings]}"
            )
    check(
        f"the rater racing a provider report ({len(uids)} rounds): the report is "
        "priced once whoever wins, the rating chain is linear, the request "
        "balances",
        failures == [],
        "; ".join(failures),
    )


# ── The service's doctor checks (A2-8) ──────────────────────────────────────


def _one(results: list[CheckResult]) -> CheckResult:
    return (
        results[0] if len(results) == 1 else CheckResult("", "", CheckStatus.SKIP, "")
    )


async def _open_a_late_issue(uid: str) -> None:
    """A second provider report of a request whose usage is final: a late
    report, an open issue the doctor sees."""
    db = Database(DB_URL, max_size=1)
    await db.connect()
    try:
        globex = await Provider.objects.using(db).filter(slug="globex").first()
        await ingest_provider_report(
            globex,
            ProviderReport(
                uid, f"doctor-{uid}", {"tokens_in": 1_000, "tokens_out": 50}
            ),
            enqueue_rating=_no_enqueue,
            engine=MeterEngine(db),
            db=db,
        )
    finally:
        await db.disconnect()


async def _unbalanced_line(request_uid: str, add: bool) -> None:
    """Write (``add``) or remove one one-sided ledger line of a request with
    the table's own triggers off — what a restore or a replica session does,
    the only way an unbalanced group reaches the table now."""
    db = Database(DB_URL, max_size=1)
    await db.connect()
    try:
        request = (
            await InferenceRequest.objects.using(db).filter(uid=request_uid).first()
        )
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
                    "rate_card_price_id, contract_id, 'doctor-probe', quantity, "
                    "unit_price, amount, currency, account, side, role, "
                    "party_org_id, customer_org_id, provider_org_id, "
                    "period_start, adjustment, created_at, updated_at FROM "
                    "mkt_ledger_entries WHERE request_id = $1 ORDER BY id LIMIT 1",
                    request.id,
                )
            else:
                await db.execute(
                    "DELETE FROM mkt_ledger_entries WHERE request_id = $1 AND "
                    "metric_code = 'doctor-probe'",
                    request.id,
                )
            await db.execute("ALTER TABLE mkt_ledger_entries ENABLE TRIGGER USER")
    finally:
        await db.disconnect()


def doctor_tour(race_uids: list[str]) -> None:
    """A2-8: the service's doctor checks read the run's database. The ledger
    balances; a line written with the triggers off is a FAIL naming its
    request; an open issue is counted, and one open past three days is a
    WARN; usage past its deadline is a WARN only once the finalize job has
    had its grace. ``hyper doctor --app services.marketplace.app:app``
    reports all four (the batch check included)."""
    print("\n── doctor checks (A2-8) ──")
    ctx = DoctorContext(database_url=DB_URL)
    check(
        "ledger_balance passes on the ledger every tour and race wrote",
        _one(ledger_balance(ctx)).status is CheckStatus.PASS,
        str(ledger_balance(ctx)),
    )
    probe = race_uids[0]
    asyncio.run(_unbalanced_line(probe, add=True))
    try:
        failed = _one(ledger_balance(ctx))
    finally:
        asyncio.run(_unbalanced_line(probe, add=False))
    check(
        "a one-sided line written with the triggers off is a FAIL naming its "
        "request and the net",
        failed.status is CheckStatus.FAIL
        and failed.metric_value == "1"
        and "net" in failed.detail,
        f"{failed}",
    )
    asyncio.run(_open_a_late_issue(probe))
    fresh = _one(open_issues(ctx))
    check(
        "an open late-report issue is counted, and not a finding while fresh",
        # Exactly the one this tour opened: every earlier tour settles the
        # issues it opens, and a fresh one is no finding (PASS, not WARN).
        fresh.status is CheckStatus.PASS
        and "(late_report 1)" in fresh.message
        and fresh.metric_value == "1",
        f"{fresh}",
    )
    now_backlog = _one(finalize_backlog_check(ctx))
    with shifted_wall_clock() as clock:
        clock.advance(DEFAULT_REPORT_DEADLINE + FINALIZE_GRACE + timedelta(minutes=1))
        overdue = _one(finalize_backlog_check(ctx))
        clock.advance(ISSUE_STALE)
        stale = _one(open_issues(ctx))
    check(
        "the finalize backlog is no finding now, and a WARN once due usage has "
        "waited past the grace",
        now_backlog.status is CheckStatus.PASS
        and overdue.status is CheckStatus.WARN
        and int(overdue.metric_value or "0") > 0,
        f"now {now_backlog} overdue {overdue}",
    )
    check(
        "an issue open past three days is a WARN",
        stale.status is CheckStatus.WARN and "longer than 3 days" in stale.message,
        f"{stale}",
    )
    env = {**os.environ, "HYPER_DATABASE_URL": DB_URL}
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "hyperdjango.cli",
            "doctor",
            "--app",
            "services.marketplace.app:app",
            "--category",
            DOCTOR_CATEGORY,
            "--json",
        ],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=DOCTOR_TIMEOUT_SECONDS,
    )
    start = proc.stdout.find("{")
    try:
        report = parse_json_object(proc.stdout[max(start, 0) :])
    except E2EContractError as exc:
        check(
            "hyper doctor --json answers a JSON report",
            False,
            f"exit={proc.returncode} {exc}\n{proc.stderr[-1500:]}",
        )
        return
    found = {
        field(chk, "name", str): field(chk, "status", str)
        for category in objs(report, "categories")
        if field(category, "name", str) == DOCTOR_CATEGORY
        for chk in objs(category, "checks")
    }
    check(
        "hyper doctor --app services.marketplace.app:app runs the service's fourteen "
        "money, traffic and catalog checks, its six analytics checks, its eight "
        "routing and spot checks, its eleven order-book checks (five for the book, three for its FIRM bids, three for its market watches) and its federation check on its database (stuck_batches: nothing is past its "
        "window; no period is closed, so every closed one reconciles; the rater "
        "keeps up; no route decision was dropped)",
        set(found)
        == {
            "ledger_balance",
            "finalize_backlog",
            "open_issues",
            "stuck_batches",
            "listings_in_review",
            "credit_over_limit",
            "credit_holds",
            "credit_receivable_drift",
            "quota_pressure",
            "capacity_inventory",
            "settlement_reconciliation",
            "settlement_close_due",
            "remap_backlog",
            "rating_backlog",
            "analytics_lag",
            "analytics_gaps",
            "timing_writer_drops",
            "attribution_quality",
            "public_k_config",
            "rollup_cardinality",
            "synthetic_probes",
            "deployment_policy_missing",
            "attestation_expiring",
            "perf_board_stale",
            "routing_policy_excludes_all",
            "route_refusal_ratio",
            "route_decision_drops",
            "spot_signals",
            "index_mask_beyond_registry",
            "book_fold_lag",
            "book_snapshot_age",
            "book_bid_expiry",
            "book_bids_suspended",
            "book_bids_unjudged",
            "book_firm_holds",
            "book_bid_churn",
            "book_fill_refused",
            "book_watch_held_overdue",
            "book_watch_principal",
            "book_watch_ledger",
            "irx_peer_identity",
            "irx_signing_key",
            "irx_import_lag",
            "irx_quarantined",
            "irx_peer_credit",
            "irx_reconcile_findings",
            "irx_receipts",
            "irx_payable_drift",
        }
        and found["route_decision_drops"] == "pass"
        # No probe plan in force: nothing to probe.
        and found["synthetic_probes"] == "pass"
        # The offer index and the attribute registry agree.
        and found["index_mask_beyond_registry"] == "pass"
        # A watch holding a notice past its due time, a watch whose principal
        # lost standing, a ledger past its keep: none, from the database.
        and found["book_watch_held_overdue"] == "pass"
        and found["book_watch_principal"] == "pass"
        and found["book_watch_ledger"] == "pass"
        # No live peer (none proposed), not a router: every federation check
        # passes, and every payable balance equals its lines.
        and all(
            found[name] == "pass"
            for name in (
                "irx_peer_identity",
                "irx_signing_key",
                "irx_import_lag",
                "irx_quarantined",
                "irx_peer_credit",
                "irx_reconcile_findings",
                "irx_receipts",
                "irx_payable_drift",
            )
        )
        # Every FIRM bid's hold is open exactly while it rests; no
        # organization churns its bids — from the database.
        and found["book_bids_unjudged"] == "pass"
        and found["book_firm_holds"] == "pass"
        and found["book_bid_churn"] == "pass"
        # No resting FIRM bid refused by the sale step after step.
        and found["book_fill_refused"] == "pass"
        # The book job runs in the served process; answered from the database.
        and found["book_snapshot_age"] == "pass"
        # No bid event after a bid's valid_until: must be zero, from the
        # database.
        and found["book_bid_expiry"] == "pass"
        # Answered from the database, telemetry off: never a SKIP.
        and found["perf_board_stale"] == "pass"
        and found["ledger_balance"] == "pass"
        and found["credit_over_limit"] == "pass"
        and found["credit_holds"] == "pass"
        # Every organization's kept receivable equals its journals' lines.
        and found["credit_receivable_drift"] == "pass"
        and found["remap_backlog"] == "pass"
        and found["rating_backlog"] == "pass"
        and found["stuck_batches"] == "pass"
        and found["listings_in_review"] == "pass"
        and found["settlement_reconciliation"] == "pass",
        f"exit={proc.returncode} {found}\n{proc.stdout[-1500:]}\n{proc.stderr[-1500:]}",
    )


# ── Step 4: predicates, access, the metric catalog, the quarantine ───────────


type _RequestBody = dict[str, str | int | list[str] | dict[str, str]]


def _accept_body(base: str, key: str, body: _RequestBody) -> E2EResponse:
    return Session(base).post("/api/v1/requests", body, headers=bearer(key))


def _trailer(
    router: Session, uid: str, metrics: dict[str, int], facts: dict[str, str]
) -> E2EResponse:
    return router.post(
        f"/api/v1/requests/{uid}/usage",
        {"source": "stream_trailer", "metrics": metrics, "facts": facts},
    )


def _rated_net(base: str, key: str, uid: str) -> Decimal:
    view = _wait_rated(base, key, uid, 1)
    return Decimal(field(view, "net", str))


def _predicate_id(s: Session, code: str) -> int:
    found = [
        field(p, "id", int)
        for p in objs(s.get("/api/predicates").expect(200), "predicates")
        if field(p, "code", str) == code
    ]
    return found[0] if found else 0


def _accepted_uid(r: E2EResponse, what: str) -> str:
    check(f"{what} is accepted (201)", r.status == 201, f"{r.status} {r.body[:300]}")
    return field(r.expect(201), "id", str)


def filtered_output_tour(base: str) -> None:
    """Fixture 5: a content_filter output predicate — the completion costs
    nothing when the trailer says the output was filtered, and the prompt is
    still billed on one card and not on another, as each card says."""
    print("\n── output predicates (fixture 5) ──")
    cara = sign_in(base, "cara")
    pat = sign_in(base, "pat")
    rudy = sign_in(base, "rudy")
    key = mint_key(cara, "initech", "policy")
    order = {
        "model": LLAMA,
        "mode": "realtime",
        "tier": "standard",
        "tokens_in": 1_000,
        "max_tokens_out": 500,
        "allow_providers": ["globex"],
    }
    usage = {"tokens_in": 1_000, "tokens_out": 500}

    # Variant 1 — globex's seeded card: completion free when filtered, the
    # prompt still billed.
    r = _accept_body(base, key, order)
    filtered = _accepted_uid(r, "a request on globex's filtered-output card")
    accepted = r.expect(201)
    card = obj(accepted, "rate_card")
    check(
        "the card carries the content-filter override beside its base prices",
        {
            (field(p, "dimension", str), field(p, "predicate", str))
            for p in objs(card, "prices")
        }
        == {
            ("tokens_in", "any"),
            ("tokens_out", "any"),
            ("tokens_out", "content-filter"),
        },
        str(card)[:400],
    )
    priced_at = field(accepted, "priced_at", str)
    unfiltered = _accepted_uid(_accept_body(base, key, order), "a second request")
    _trailer(rudy, filtered, usage, {"finish_reason": "content_filter"})
    _trailer(rudy, unfiltered, usage, {"finish_reason": "stop"})
    filtered_view = _wait_rated(base, key, filtered, 1)
    check(
        "a filtered completion is billed nothing and the prompt still is "
        "(0.0007 = 1,000 × 0.70 / 1M)",
        Decimal(field(filtered_view, "net", str)) == Decimal("0.0007")
        and [
            Decimal(field(line, "amount", str))
            for line in objs(filtered_view, "ledger")
            if field(line, "metric_code", str) == "tokens_out"
        ]
        == [Decimal(0)],
        str(arr(filtered_view, "ledger"))[:500],
    )
    check(
        "the same usage unfiltered is billed both (0.001175), exactly the "
        "quote: an output-phase price never reaches a quote",
        _rated_net(base, key, unfiltered) == Decimal("0.001175")
        and _quote_amount(cara, priced_at, "globex", 1_000, 500) == Decimal("0.001175"),
        "",
    )

    # A2-20: finish_reason is the router's to assert. Globex's own report of
    # the filtered request says "stop"; that fact is quarantined, the report's
    # numbers become the usage, and the price still follows the router's
    # content_filter — the completion stays free.
    gil = sign_in(base, "gil")
    globex_key = mint_key(gil, "globex-gpu", "billing-facts")
    r = Session(base).post(
        "/api/provider/reports",
        {
            "request_id": filtered,
            "generation_id": "globex-filtered-1",
            "metrics": usage,
            "facts": {"finish_reason": "stop"},
        },
        headers=bearer(globex_key),
    )
    check(
        "a provider's report of a router-only fact is taken with that fact "
        "quarantined (201)",
        field(r.expect(201), "outcome", str) == "superseded"
        and strs(r.expect(201), "unmapped") == ["finish_reason"],
        f"{r.status} {r.body[:300]}",
    )
    reported = _wait_rated(base, key, filtered, 2)
    check(
        "the re-rating still prices the router's content_filter: the "
        "completion stays free (0.0007)",
        Decimal(field(reported, "net", str)) == Decimal("0.0007"),
        f"{field(reported, 'net', str)}",
    )

    # Variant 2 — a card where a filtered request bills the prompt at zero too.
    content_filter = _predicate_id(pat, "content-filter")
    check("the platform's content-filter predicate is visible", content_filter > 0)
    r = pat.post(
        "/api/provider/listings",
        {
            "model": LLAMA,
            "display_name": "Llama (filter-free)",
            "provider_ref": "filtered",
        },
    )
    listing = field(r.expect(201), "id", int)
    _on_sale(pat, listing)
    free_when_filtered = {
        **_card("filter-free", None, "0.40", "0.80"),
        "overrides": [
            {
                "predicate_id": content_filter,
                "metric": dimension,
                "amount": "0",
            }
            for dimension in ("tokens_in", "tokens_out")
        ],
    }
    offer = {
        "listing_id": listing,
        "mode": "realtime",
        "tier": "flex",
        "cards": [free_when_filtered],
    }
    r = pat.post("/api/provider/offers", {**offer, "predicate_id": content_filter})
    check(
        "an output-phase predicate cannot key an offer (400): an offer is "
        "chosen before there is any output",
        is_unified(r, 400) and "output" in detail(r),
        f"{r.status} {r.body[:200]}",
    )
    bad_override = {
        **free_when_filtered,
        "overrides": [
            {"predicate_id": content_filter, "metric": "images_in", "amount": "0"}
        ],
    }
    r = pat.post("/api/provider/offers", {**offer, "cards": [bad_override]})
    check(
        "an override of a dimension the card does not price is refused 400",
        is_unified(r, 400),
        f"{r.status} {r.body[:200]}",
    )
    surcharge = {
        **free_when_filtered,
        "overrides": [
            {
                "predicate_id": content_filter,
                "metric": "tokens_out",
                "amount": "5.00",
            }
        ],
    }
    r = pat.post("/api/provider/offers", {**offer, "cards": [surcharge]})
    check(
        "an output-phase customer price above the card's base — which no quote "
        "would show — is refused 400 (A2-21)",
        is_unified(r, 400) and "never raise" in detail(r),
        f"{r.status} {r.body[:200]}",
    )
    r = pat.post("/api/provider/offers", offer)
    check(
        "acme publishes a card free when filtered (201)",
        r.status == 201,
        f"{r.status} {r.body[:300]}",
    )
    flex = {**order, "tier": "flex", "allow_providers": ["acme"]}
    filtered2 = _accepted_uid(_accept_body(base, key, flex), "a flex request")
    unfiltered2 = _accepted_uid(_accept_body(base, key, flex), "a second flex request")
    _trailer(rudy, filtered2, usage, {"finish_reason": "content_filter"})
    _trailer(rudy, unfiltered2, usage, {"finish_reason": "length"})
    check(
        "on this card a filtered request is not billed at all (the prompt free too)",
        _rated_net(base, key, filtered2) == Decimal(0),
        "",
    )
    check(
        "and the unfiltered one is billed both (0.0008)",
        _rated_net(base, key, unfiltered2) == Decimal("0.0008"),
        "",
    )


def currency_tour(base: str) -> None:
    """A2-5: prices in two currencies are never compared. Globex publishes a
    flex llama offer in EUR whose numbers are below acme's USD flex card. A
    buyer billed in USD is quoted and routed only among USD offers (acme); a
    buyer billed in EUR only among EUR offers (globex); and a statement totals
    each currency on its own."""
    print("\n── currencies (A2-5) ──")
    gil = sign_in(base, "gil")
    cara = sign_in(base, "cara")
    rudy = sign_in(base, "rudy")
    key = mint_key(cara, "initech", "currencies")
    listings = objs(gil.get(f"/api/listings?model={LLAMA}").expect(200), "results")
    globex_llama = next(
        (
            field(x, "id", int)
            for x in listings
            if field(x, "provider", str) == "globex"
        ),
        0,
    )
    r = gil.post(
        "/api/provider/offers",
        {
            "listing_id": globex_llama,
            "mode": "realtime",
            "tier": "flex",
            "cards": [{**_card("euro", None, "0.05", "0.05"), "currency": "EUR"}],
        },
    )
    check("globex publishes a flex offer priced in EUR (201)", r.status == 201)
    ask = {"model": LLAMA, "tier": "flex", "tokens_in": MILLION, "tokens_out": MILLION}
    usd = cara.post("/api/quote", ask).expect(200)
    eur = cara.post("/api/quote", {**ask, "currency": "EUR"}).expect(200)
    check(
        "a USD quote holds only USD lines (acme), an EUR quote only EUR (globex)",
        _currencies(usd) == [("acme", "USD")]
        and _currencies(eur) == [("globex", "EUR")],
        f"{arr(usd, 'lines')} / {arr(eur, 'lines')}",
    )
    r = _accept_body(
        base,
        key,
        {"model": LLAMA, "tier": "flex", "tokens_in": 1_000, "max_tokens_out": 10},
    )
    check(
        "a USD buyer is routed to the USD offer even though the EUR numbers are lower",
        field(r.expect(201), "provider", str) == "acme"
        and field(r.expect(201), "currency", str) == "USD",
        f"{r.status} {r.body[:300]}",
    )
    r = _accept_body(
        base,
        key,
        {
            "model": LLAMA,
            "tier": "flex",
            "tokens_in": 1_000,
            "max_tokens_out": 10,
            "currency": "EUR",
        },
    )
    euro = _accepted_uid(r, "an EUR buyer's request")
    check(
        "an EUR buyer is routed to the EUR offer",
        field(r.expect(201), "provider", str) == "globex"
        and field(r.expect(201), "currency", str) == "EUR",
        r.body[:300],
    )
    r = cara.post("/api/quote", {**ask, "currency": "XAU"})
    check(
        "a currency the marketplace does not price in is refused 400",
        is_unified(r, 400),
        r.body[:200],
    )
    _report(rudy, euro, "stream_trailer", 1_000, 10)
    view = _wait_rated(base, key, euro, 1)
    statement = cara.get("/api/statement").expect(200)
    # A2-28: the statement pages by request; the pages together are the
    # whole statement, and every page carries the same totals.
    pages: list[JSONObject] = []
    cursor: str | None = ""
    while len(pages) <= len(arr(statement, "results")):
        query = urllib.parse.urlencode(
            {"limit": 2, **({"cursor": cursor} if cursor else {})}
        )
        page = cara.get(f"/api/statement?{query}").expect(200)
        pages.append(page)
        cursor = nullable(page, "next_cursor", str)
        if cursor is None:
            break
    walked = [
        field(row, "request_id", str) for page in pages for row in objs(page, "results")
    ]
    check(
        "the statement's pages of two, walked by `next_cursor`, are exactly the "
        "whole statement in order, each with the whole statement's totals",
        walked == [field(row, "request_id", str) for row in objs(statement, "results")]
        and len(pages) > 1
        and all(len(arr(page, "results")) <= 2 for page in pages)
        and all(obj(page, "totals") == obj(statement, "totals") for page in pages),
        f"{len(pages)} pages {walked}",
    )
    totals = obj(statement, "totals")
    check(
        "the statement totals each currency on its own: EUR is exactly the one "
        "EUR request, and USD is its own total",
        set(totals) == {"EUR", "USD"}
        and Decimal(field(totals, "EUR", str)) == Decimal(field(view, "net", str))
        and Decimal(field(totals, "EUR", str)) == Decimal("0.0000505")
        and not has(statement, "total"),
        str(totals),
    )


def access_tour(base: str) -> None:
    """Access rules on the one matcher: globex's priority mistral offer is
    private to umbrella — initech is told nothing is on sale, umbrella is
    served."""
    print("\n── access rules ──")
    cara = sign_in(base, "cara")
    uma = sign_in(base, "uma")
    cara_key = mint_key(cara, "initech", "private")
    uma_key = mint_key(uma, "umbrella", "private")
    order = {
        "model": MISTRAL,
        "mode": "realtime",
        "tier": "priority",
        "tokens_in": 100,
        "max_tokens_out": 10,
    }
    r = _accept_body(base, cara_key, order)
    check(
        "a customer outside the offer's allow list is told nothing is on sale "
        "(409): an offer it may not know of is never named in a refusal",
        is_unified(r, 409) and not has(r.object(), "errors"),
        f"{r.status} {r.body[:300]}",
    )
    r = _accept_body(base, uma_key, order)
    check(
        "the allow-listed customer is served by the private offer (201)",
        field(r.expect(201), "provider", str) == "globex",
        f"{r.status} {r.body[:300]}",
    )
    quote = {
        "model": MISTRAL,
        "mode": "realtime",
        "tier": "priority",
        "tokens_in": 100,
        "tokens_out": 10,
    }
    uma_quote = uma.post("/api/quote", quote).expect(200)
    check(
        "the private offer is in the allow-listed customer's quote and not in "
        "the other's",
        _providers(uma_quote) == ["globex"]
        and arr(cara.post("/api/quote", quote).expect(200), "lines") == [],
        str(arr(uma_quote, "lines"))[:200],
    )


def offer_predicate_tour(base: str, now: datetime) -> None:
    """The offer key carries its input predicate: a second offer of the same
    listing, mode and tier under another predicate is on sale beside the first
    and serves exactly the requests that declare its fact."""
    print("\n── offer predicates ──")
    pat = sign_in(base, "pat")
    cara = sign_in(base, "cara")
    r = pat.post(
        "/api/provider/predicates",
        {
            "code": "acme-high-effort",
            "phase": "input",
            "attributes": {"finish_reason": ["stop"]},
        },
    )
    check(
        "an input predicate on an output fact is refused 400",
        is_unified(r, 400) and "finish_reason" in detail(r),
        f"{r.status} {r.body[:200]}",
    )
    r = pat.post(
        "/api/provider/predicates",
        {
            "code": "acme-high-effort",
            "phase": "input",
            "attributes": {"reasoning_effort": ["high"]},
        },
    )
    check("acme writes an input predicate (201)", r.status == 201, r.body[:200])
    effort = field(r.expect(201), "id", int)
    listing = field(pat.get("/api/provider").expect(200), "listings.0.id", int)
    offer = {
        "listing_id": listing,
        "mode": "realtime",
        "tier": "standard",
        "predicate_id": effort,
        "cards": [_card("high-effort", None, "5.00", "5.00")],
    }
    r = pat.post("/api/provider/offers", offer)
    check(
        "a second offer of the same listing, mode and tier under another "
        "predicate is on sale beside the first (201)",
        r.status == 201,
        f"{r.status} {r.body[:300]}",
    )
    r = pat.post("/api/provider/offers", offer)
    check("the same key and predicate again is a 409", is_unified(r, 409))
    at = (now + timedelta(minutes=5)).isoformat()
    ask = {"model": LLAMA, "at": at, "tokens_in": MILLION, "tokens_out": MILLION}
    high = _line(
        cara.post(
            "/api/quote", {**ask, "attributes": {"reasoning_effort": "high"}}
        ).expect(200),
        "acme",
    )
    plain = _line(cara.post("/api/quote", ask).expect(200), "acme")
    check(
        "a request declaring reasoning_effort=high is sold the high-effort "
        "offer (10.00 for 1M / 1M); one that does not, the any offer",
        high is not None
        and plain is not None
        and field(high, "predicate", str) == "acme-high-effort"
        and _amount(high) == Decimal("10.00")
        and field(plain, "predicate", str) == "any",
        f"{high} / {plain}"[:400],
    )
    r = cara.post("/api/quote", {**ask, "attributes": {"moon_phase": "full"}})
    check(
        "a declared fact the metric catalog does not know is refused 400",
        is_unified(r, 400),
        r.body[:200],
    )
    codes = {
        field(m, "code", str)
        for m in objs(cara.get("/api/metrics").expect(200), "metrics")
    }
    check(
        "the metric catalog lists the priced meters and the matchable facts",
        {"tokens_in", "tokens_out", "finish_reason", "reasoning_effort"} <= codes,
        str(sorted(codes)),
    )


def declaration_tour(base: str) -> None:
    """A2-3: a declaration chooses the offer, the measurement prices it. Acme
    sells short prompts (under 1,000 input tokens) on their own offer, whose
    card surcharges input from 100,000 tokens on. A customer declares 10
    tokens, is routed to the short-prompt offer, and sends 200,000: the rater
    prices the measured 200,000 at the surcharge (not the declared 10 at the
    base), and the operator is told the offer was bought on a declaration the
    request did not keep."""
    print("\n── declared vs measured (A2-3) ──")
    pat = sign_in(base, "pat")
    cara = sign_in(base, "cara")
    rudy = sign_in(base, "rudy")
    admin = sign_in(base, "admin", ADMIN_PASSWORD)
    key = mint_key(cara, "initech", "declared")
    short = pat.post(
        "/api/provider/predicates",
        {"code": "acme-short-prompts", "tokens_in_until": 1_000, "priority": 5},
    )
    long_context = pat.post(
        "/api/provider/predicates",
        {"code": "acme-long-context", "tokens_in_from": 100_000},
    )
    check(
        "acme writes a short-prompt and a long-context predicate (201)",
        short.status == 201 and long_context.status == 201,
        f"{short.body[:200]} {long_context.body[:200]}",
    )
    listing = field(pat.get("/api/provider").expect(200), "listings.0.id", int)
    r = pat.post(
        "/api/provider/offers",
        {
            "listing_id": listing,
            "mode": "realtime",
            "tier": "standard",
            "predicate_id": field(short.expect(201), "id", int),
            "cards": [
                {
                    **_card("short", None, "0.10", "0.10"),
                    "overrides": [
                        {
                            "predicate_id": field(long_context.expect(201), "id", int),
                            "metric": "tokens_in",
                            "amount": "9.00",
                        }
                    ],
                }
            ],
        },
    )
    check("acme publishes the short-prompt offer (201)", r.status == 201, r.body[:300])
    r = _accept(base, key, 10, 10, ["acme"])
    uid = _accepted_uid(r, "a request declaring 10 input tokens")
    check(
        "the declaration chooses the short-prompt offer",
        field(r.expect(201), "predicate", str) == "acme-short-prompts",
        r.body[:300],
    )
    _report(rudy, uid, "stream_trailer", 200_000, 10)
    view = _wait_rated(base, key, uid, 1)
    check(
        "the measured 200,000 input tokens are priced at the card's long-context "
        "surcharge (1.800001 = 200,000 × 9.00 / 1M + 10 × 0.10 / 1M), not the "
        "declared 10 at the base price",
        Decimal(field(view, "net", str)) == Decimal("1.800001"),
        f"{field(view, 'net', str)} {arr(view, 'ledger')}",
    )
    issue = _wait_issue(admin, uid)
    check(
        "the operator is told the offer was bought on a declaration the request "
        "did not keep (declaration_mismatch, declared 10, measured 200000)",
        field(issue, "kind", str) == "declaration_mismatch"
        and field(issue, "state", str) == "open"
        and "declared 10" in field(issue, "detail", str)
        and "measured 200000" in field(issue, "detail", str),
        str(issue)[:400],
    )
    r = admin.post(f"/api/issues/{field(issue, 'id', str)}/accept", {"note": "noted"})
    after = _request_view(base, key, uid)
    check(
        "accepting it records the finding and re-rates nothing",
        field(r.expect(200), "state", str) == "accepted"
        and len(arr(after, "ratings")) == 1
        and field(after, "net", str) == field(view, "net", str),
        f"{r.status} {r.body[:200]}",
    )


async def _catalog_full() -> CatalogFull | None:
    """Acme adds a pricing window with its cap set to what it holds already
    (the cap read at the call, the constant patched for the probe)."""
    db = Database(DB_URL, max_size=1)
    await db.connect()
    try:
        acme = await Provider.objects.using(db).filter(slug="acme").first()
        held = await PricingWindow.objects.using(db).filter(provider_id=acme.id).count()
        with patch.object(market_module, "MAX_WINDOWS_PER_PROVIDER", held):
            try:
                await create_window(
                    acme,
                    "one too many",
                    "UTC",
                    spans_from_spec(
                        SpanSpec(start="09:00", end="10:00", days=("mon",))
                    ),
                    db=db,
                )
            except CatalogFull as exc:
                return exc
        return None
    finally:
        await db.disconnect()


def hostile_input_tour(base: str) -> None:
    """A2-18: every number a request carries is bounded by what can be
    stored, and every span by what can exist — a hostile value is a 400 (or
    the 404 of a row that cannot exist), never a database error surfacing as
    a 500."""
    print("\n── hostile input (A2-18) ──")
    cara = sign_in(base, "cara")
    pat = sign_in(base, "pat")
    rudy = sign_in(base, "rudy")
    admin = sign_in(base, "admin", ADMIN_PASSWORD)
    key = mint_key(cara, "initech", "hostile")
    uid = _accepted_uid(_accept(base, key, 10, 10, ["acme"]), "a request")
    huge = 3_000_000_000
    listing = field(pat.get("/api/provider").expect(200), "listings.0.id", int)
    cases: list[tuple[str, E2EResponse, int]] = [
        (
            "a usage quantity past what a count column holds",
            _trailer(rudy, uid, {"tokens_in": huge}, {}),
            400,
        ),
        (
            "an unknown code's quantity past it too",
            _trailer(rudy, uid, {"widget_tokens": huge}, {}),
            400,
        ),
        (
            "a predicate token bound past it",
            pat.post(
                "/api/provider/predicates",
                {"code": "acme-huge", "tokens_in_from": huge},
            ),
            400,
        ),
        (
            "an offer whose span ends before it starts (an end in the past, no start)",
            pat.post(
                "/api/provider/offers",
                {
                    "listing_id": listing,
                    "mode": "batch",
                    "tier": "realtime",
                    "valid_until": (utc_now() - timedelta(days=1)).isoformat(),
                    "cards": [_card("past", None, "0.10", "0.10")],
                },
            ),
            400,
        ),
        (
            "a window span naming more days than a week has",
            pat.post(
                "/api/provider/windows",
                {
                    "name": "every-day-twice",
                    "zone": "UTC",
                    "spans": [{"days": ["mon"] * 8, "start": "09:00", "end": "10:00"}],
                },
            ),
            400,
        ),
        (
            "an instant that names no zone",
            cara.post(
                "/api/quote",
                {
                    "model": LLAMA,
                    "at": "2026-10-06T16:59:00",
                    "tokens_in": 1,
                    "tokens_out": 1,
                },
            ),
            400,
        ),
        (
            "an offer id past any row id",
            cara.get(f"/api/offers/{huge * 10}"),
            404,
        ),
        (
            "a listing id past any row id",
            pat.post(
                "/api/provider/offers",
                {
                    "listing_id": huge,
                    "mode": "batch",
                    "tier": "realtime",
                    "cards": [_card("nowhere", None, "0.10", "0.10")],
                },
            ),
            400,
        ),
        (
            "a contract party past any row id",
            admin.post(
                "/api/contracts",
                {"kind": "provider", "take_bps": 100, "provider_id": huge},
            ),
            400,
        ),
    ]
    for what, r, status in cases:
        check(
            f"{what} is refused {status} with the unified body",
            is_unified(r, status),
            f"{r.status} {r.body[:200]}",
        )
    # A customer list is ids, never looked up: one naming no organization is
    # taken exactly as one naming an existing one, so a publish is no
    # enumeration oracle; only an id that cannot be a row id is refused.
    initech_id = field(cara.get("/api/me").expect(200), "org_id", int)
    listed = [
        pat.post(
            "/api/provider/predicates",
            {"code": f"acme-probe-{n}", "customer_allow": [org_id]},
        )
        for n, org_id in enumerate((987_654, initech_id))
    ]
    check(
        "a customer list naming an id no organization has is taken (201) as "
        "one naming an organization that exists — which ids exist is not the "
        "publisher's to learn",
        [x.status for x in listed] == [201, 201],
        str([(x.status, x.body[:160]) for x in listed]),
    )
    r = pat.post(
        "/api/provider/predicates",
        {"code": "acme-probe-x", "customer_allow": [0]},
    )
    check(
        "an id that cannot be a row id is refused 400 without naming it",
        is_unified(r, 400) and "customer list" in r.body,
        f"{r.status} {r.body[:200]}",
    )
    r = pat.post(
        "/api/provider/predicates",
        {
            "code": "acme-many-values",
            "attributes": {"finish_reason": [f"v{i}" for i in range(65)]},
            "phase": "output",
        },
    )
    check(
        "a predicate attribute matching more than 64 values is refused 400",
        is_unified(r, 400) and "at most 64" in r.body,
        f"{r.status} {r.body[:200]}",
    )
    full = asyncio.run(_catalog_full())
    check(
        "a provider at its cap of pricing windows is refused by name "
        "(CatalogFull, 409) — its catalog reads are bounded by the caps",
        isinstance(full, CatalogFull) and "pricing windows" in str(full),
        repr(full),
    )
    # A2-24: a predicate code is the owner's own. Acme and globex each take
    # "own-code" (another provider's use of a code is neither refused nor
    # disclosed); acme taking it twice is refused by its own key.
    gil = sign_in(base, "gil")
    acme_first = pat.post("/api/provider/predicates", {"code": "own-code"})
    globex_same = gil.post("/api/provider/predicates", {"code": "own-code"})
    acme_again = pat.post("/api/provider/predicates", {"code": "own-code"})
    check(
        "two providers each own a predicate code of the same name (201, 201), "
        "and one provider taking its own code twice is refused 400",
        field(acme_first.expect(201), "id", int)
        != field(globex_same.expect(201), "id", int)
        and is_unified(acme_again, 400)
        and "already has" in detail(acme_again),
        f"{acme_first.status} {globex_same.status} {acme_again.status} "
        f"{acme_again.body[:200]}",
    )


def quarantine_tour(base: str) -> None:
    """Fixture 8: an unknown metric code is quarantined — the report is taken,
    the known meters rate, and the operator sees the code; never dropped."""
    print("\n── unknown metrics (fixture 8) ──")
    cara = sign_in(base, "cara")
    rudy = sign_in(base, "rudy")
    admin = sign_in(base, "admin", ADMIN_PASSWORD)
    key = mint_key(cara, "initech", "quarantine")
    r = _accept(base, key, 100, 50, ["acme"])
    uid = _accepted_uid(r, "a request")
    priced_at = field(r.expect(201), "priced_at", str)
    metrics = {"tokens_in": 100, "tokens_out": 50, "widget_tokens": 5}
    facts = {"moon_phase": "full"}
    r = _trailer(rudy, uid, metrics, facts)
    check(
        "a trailer with unknown codes is taken (201) and names what it quarantined",
        strs(r.expect(201), "unmapped") == ["moon_phase", "widget_tokens"],
        f"{r.status} {r.body[:300]}",
    )
    check(
        "the known meters still rate: the net is the quote for 100 / 50",
        _rated_net(base, key, uid) == _quote_amount(cara, priced_at, "acme", 100, 50),
        "",
    )
    r = _trailer(rudy, uid, metrics, facts)
    check(
        "the same report again is a duplicate (200)",
        field(r.expect(200), "duplicate", bool) is True,
        f"{r.status} {r.body[:200]}",
    )
    r = admin.get("/api/unmapped")
    rows = objs(r.expect(200), "unmapped")
    mine = sorted(
        (
            field(x, "metric_code", str),
            nullable(x, "quantity", int),
            field(x, "value", str),
        )
        for x in rows
        if field(x, "request_id", str) == uid
    )
    check(
        "the operator sees each quarantined code once, with what was reported",
        mine == [("moon_phase", None, "full"), ("widget_tokens", 5, "")],
        f"{r.status} {mine}",
    )
    check(
        "the seeded example is in the quarantine too (widget_tokens 42)",
        any(
            field(x, "metric_code", str) == "widget_tokens"
            and nullable(x, "quantity", int) == 42
            for x in rows
        ),
        "",
    )
    check(
        "a customer cannot read the quarantine (403)",
        is_unified(cara.get("/api/unmapped"), 403),
    )
    # A2-22: a known code sent as the wrong kind, or an input fact reported
    # after the call, is quarantined with its reason — the report is taken and
    # its known meters rate; only a malformed body is refused.
    r = _accept(base, key, 100, 50, ["acme"])
    other = _accepted_uid(r, "a second request")
    other_at = field(r.expect(201), "priced_at", str)
    odd_metrics = {"tokens_in": 100, "tokens_out": 50, "finish_reason": 1}
    odd_facts = {"reasoning_tokens": "5", "reasoning_effort": "high"}
    r = _trailer(rudy, other, odd_metrics, odd_facts)
    check(
        "a trailer with a fact sent as a quantity, a quantity sent as a fact and "
        "an input fact is taken (201), all three quarantined",
        strs(r.expect(201), "unmapped")
        == ["finish_reason", "reasoning_effort", "reasoning_tokens"],
        f"{r.status} {r.body[:300]}",
    )
    check(
        "and its known meters rate to the quote for 100 / 50",
        _rated_net(base, key, other) == _quote_amount(cara, other_at, "acme", 100, 50),
        "",
    )
    reasons = {
        field(x, "metric_code", str): field(x, "reason", str)
        for x in objs(admin.get("/api/unmapped").expect(200), "unmapped")
        if field(x, "request_id", str) == other
    }
    check(
        "the operator sees why each was quarantined",
        reasons
        == {
            "finish_reason": "wrong_kind",
            "reasoning_tokens": "wrong_kind",
            "reasoning_effort": "input_fact",
        },
        str(reasons),
    )
    r = _trailer(rudy, other, odd_metrics, odd_facts)
    check(
        "the same odd report again is a duplicate (200)",
        field(r.expect(200), "duplicate", bool) is True,
        f"{r.status} {r.body[:200]}",
    )
    r = _trailer(rudy, other, {"t" * 101: 1}, {})
    check(
        "a code too long to be a metric code is a malformed body, refused 400",
        is_unified(r, 400),
        r.body[:200],
    )

    # A2-23: a replay is compared with the report as SENT. A code quarantined
    # as unknown, then added to the catalog, is still the same report.
    third = _accepted_uid(_accept(base, key, 100, 50, ["acme"]), "a third request")
    sent = {"tokens_in": 100, "tokens_out": 50, "cosmic_tokens": 7}
    r = _trailer(rudy, third, sent, {})
    check(
        "a trailer with an unknown code is taken (201)",
        strs(r.expect(201), "unmapped") == ["cosmic_tokens"],
        r.body[:200],
    )
    asyncio.run(_add_metric("cosmic_tokens"))
    r = _trailer(rudy, third, sent, {})
    check(
        "replayed after the code joined the catalog, it is still the same "
        "report (200, duplicate), not a 409",
        field(r.expect(200), "duplicate", bool) is True,
        f"{r.status} {r.body[:200]}",
    )


async def _add_metric(code: str) -> None:
    """The operator adds a quantity code to the metric catalog (the catalog
    is extended in the database today; the admin is read-only on it)."""
    db = Database(DB_URL, max_size=1)
    await db.connect()
    try:
        await MetricDefinition(
            code=code,
            direction=MetricDirection.OUTPUT,
            kind=MetricKind.QUANTITY,
            unit="tokens",
            billable=False,
        ).save(db=db)
    finally:
        await db.disconnect()


async def built_object_checks(now: datetime) -> None:
    """A1-8 in process: the windows, choices and cards a quote reads are built
    once and reused by identity; repeated quotes are identical; 16:59 / 17:01
    New York still choose peak / off-peak from the cached choice."""
    print("\n── built once ──")
    db = Database(DB_URL, max_size=2)
    await db.connect()
    try:
        llama = await CatalogModel.objects.using(db).filter(slug=LLAMA).first()
        mode = await FulfillmentMode.objects.using(db).filter(code="realtime").first()
        tier = await ServiceTier.objects.using(db).filter(code="standard").first()
        initech = await Organization.objects.using(db).filter(slug="initech").first()

        async def quote(at: datetime) -> Quote:
            return await quote_offers(
                llama,
                mode,
                tier,
                at,
                tokens_in=MILLION,
                tokens_out=MILLION,
                customer_org_id=initech.id,
                currency="USD",
                db=db,
            )

        before, after = _next_weekday_at(now, 16, 59), _next_weekday_at(now, 17, 1)
        first, second = await quote(before), await quote(before)
        check(
            "two quotes at one instant are identical, line for line, and read "
            "the same card objects",
            [line.to_json({}) for line in first.lines]
            == [line.to_json({}) for line in second.lines]
            and all(
                a.card is b.card for a, b in zip(first.lines, second.lines, strict=True)
            ),
            "",
        )
        windowed = [line for line in first.lines if line.card.window is not None]
        offer_id = windowed[0].offer_id if windowed else 0
        one = (await load_offer_cards([offer_id], db))[offer_id]
        two = (await load_offer_cards([offer_id], db))[offer_id]
        window_ids = {
            c.card.window_id for c in one.cards if c.card.window_id is not None
        }
        windows = await built_windows(window_ids, db)
        check(
            "an offer's cards, their windows and its windowed choice are built "
            "once and reused by identity",
            one is two
            and one.choice is not None
            and one.choice is two.choice
            and len(window_ids) == 2
            and all(
                windows[c.card.window_id] is c.window
                for c in one.cards
                if c.card.window_id is not None
            )
            and await load_card(one.cards[0].card.id, db) is one.cards[0],
            "",
        )
        peak, off_peak = one.card_at(before), one.card_at(after)
        later = [
            line.card.card.name
            for line in (await quote(after)).lines
            if line.offer_id == offer_id
        ]
        check(
            "from the cached choice, 16:59 ET is peak and 17:01 ET off-peak",
            peak is not None
            and peak.card.name == "peak"
            and off_peak is not None
            and off_peak.card.name == "off-peak"
            and later == ["off-peak"],
            f"{later}",
        )
        check(
            "the caches hold what they built and refused nothing",
            all(s.size > 0 and s.overflowed == 0 for s in built_object_stats()),
            str(built_object_stats()),
        )
        await _closed_offers_are_not_kept(db)
    finally:
        await db.disconnect()


def _offer_cards_kept() -> int:
    return next(
        s.size for s in built_object_stats() if s.name == "marketplace.offer_cards"
    )


async def _closed_offers_are_not_kept(db: Database) -> None:
    """A2-10: the offer-card cache is sized for the live set, and a slot is
    never freed — so an offer that has ended is never stored there (its cards
    go on a small evicting LRU of their own). Loading every ended offer (the globex launch offer, the one
    the provider tour closed, any other) serves their cards and does not grow
    the cache; a live offer is kept once and read back by identity."""
    # Churn: three offers published and closed at once on a fresh listing —
    # the shape that used to fill the cache with slots nothing reads again.
    acme = await Provider.objects.using(db).filter(slug="acme").first()
    mistral = await CatalogModel.objects.using(db).filter(slug=MISTRAL).first()
    churn = Listing(
        provider_id=acme.id,
        model_id=mistral.id,
        display_name="churn",
        provider_ref="churn",
        state=ListingState.ACTIVE,
    )
    await churn.save(db=db)
    card = CardSpec("churn", "USD", _per_million_tokens("1.00", "1.00"))
    for mode, tier in (
        ("realtime", "flex"),
        ("realtime", "priority"),
        ("batch", "flex"),
    ):
        offer = await publish_offer(
            acme, OfferSpec(churn.id, mode, tier, (card,)), by=None, db=db
        )
        await close_offer(acme, offer.id, at=None, by=None, reason="churn", db=db)
    ended = (
        await Offer.objects.using(db)
        .filter(valid_until__isnull=False, valid_until__lte=utc_now())
        .order_by("id")
        .all()
    )
    live = (
        await Offer.objects.using(db)
        .filter(Q(valid_until__isnull=True) | Q(valid_until__gt=utc_now()))
        .order_by("id")
        .all()
    )
    kept = _offer_cards_kept()
    first = await load_offer_cards([o.id for o in ended], db)
    again = await load_offer_cards([o.id for o in ended], db)
    check(
        "loading the cards of every ended offer, twice, serves them — the "
        "second time the same built objects, from the small ended-offer LRU — "
        "and does not grow the live offer-card cache",
        len(ended) >= 4
        and set(first) == {o.id for o in ended}
        and all(first[i] is again[i] for i in first)
        and _offer_cards_kept() == kept,
        f"ended {[o.id for o in ended]} kept {kept} → {_offer_cards_kept()}",
    )
    loaded = await load_offer_cards([o.id for o in live], db)
    grown = _offer_cards_kept()
    reread = await load_offer_cards([o.id for o in live], db)
    check(
        "a live offer's cards are kept once and read back by identity",
        set(loaded) == {o.id for o in live}
        and grown >= kept
        and grown <= kept + len(live)
        and all(loaded[i] is reread[i] for i in loaded)
        and _offer_cards_kept() == grown,
        f"live {len(live)} kept {kept} → {grown} → {_offer_cards_kept()}",
    )


def one_matcher_checks(now: datetime) -> None:
    """Hard rule 3 — one matcher. The same predicate guards an offer and
    overrides a price on its card; changing the predicate moves both."""
    print("\n── one matcher ──")
    customer, listing = 7, 11
    facts = RequestFacts(
        now, customer, 1, 1, 1, 1_000, {"reasoning_effort": "high"}, settled=False
    )
    card = RateCard(id=501, offer_id=601, name="c", currency="USD", window_id=None)

    def price(
        row_id: int, dimension: str, amount: str, predicate_id: int
    ) -> RateCardPrice:
        return RateCardPrice(
            id=row_id,
            rate_card_id=card.id,
            meter=USAGE_METER,
            dimension=dimension,
            amount=Decimal(amount),
            per=Decimal(MILLION),
            unit="tokens",
            party=PriceParty.CUSTOMER,
            predicate_id=predicate_id,
        )

    anything = compile_predicate(
        Predicate(id=1, code="any", phase=PredicatePhase.EITHER), None
    )

    def decide(values: list[str]) -> tuple[bool, Decimal]:
        vip = compile_predicate(
            Predicate(
                id=2,
                code="vip-effort",
                phase=PredicatePhase.INPUT,
                attributes={"reasoning_effort": values},
                customer_allow=[customer],
            ),
            None,
        )
        loaded = loaded_card(
            card,
            [
                price(1, "tokens_in", "1.00", 1),
                price(2, "tokens_out", "1.00", 1),
                price(3, "tokens_in", "0.50", 2),
            ],
            None,
            {1: anything, 2: vip},
        )
        verdict = decide_access(
            [CompiledRule(AccessEffect.ALLOW, vip)], facts, listing, 0
        )
        cost = loaded.select(facts, listing, 0).customer.cost(
            [(USAGE_METER, "tokens_in", Decimal(MILLION))]
        )
        return verdict.allowed, cost.amount

    matched, unmatched = decide(["high"]), decide(["low"])
    check(
        "one predicate decides access and price together: matching, the "
        "customer may buy and the override prices (0.50)",
        matched == (True, Decimal("0.50")),
        str(matched),
    )
    check(
        "changed so it no longer matches, access is refused and the base price "
        "applies (1.00) — the same matcher moved both",
        unmatched == (False, Decimal("1.00")),
        str(unmatched),
    )


# ── M4b: one disclosure rule ─────────────────────────────────────────────────


def _mistral_offers(s: Session, tier: str) -> list[JSONObject]:
    r = s.get(f"/api/offers?model={MISTRAL}&mode=realtime&tier={tier}")
    check(f"the {tier} mistral offer list answers 200", r.status == 200, r.body[:200])
    return objs(r.expect(200), "offers")


def disclosure_tour(base: str) -> None:
    """One disclosure rule for the offer list, one offer, the quote and the
    refusals: a member sees an offer its organization could buy for some
    request, and a provider sees its own. Globex's priority mistral offer is
    private to umbrella."""
    print("\n── disclosure (M4b) ──")
    cara = sign_in(base, "cara")
    uma = sign_in(base, "uma")
    gil = sign_in(base, "gil")
    pat = sign_in(base, "pat")
    seen_by_uma = _mistral_offers(uma, "priority")
    check(
        "the allow-listed customer sees the private offer",
        [field(o, "provider", str) for o in seen_by_uma] == ["globex"],
        str(seen_by_uma)[:300],
    )
    offer_id = field(seen_by_uma[0], "id", int)
    check(
        "a customer outside its allow list does not see it listed",
        _mistral_offers(cara, "priority") == [],
        "",
    )
    check(
        "the provider sees its own private offer",
        _ids(_mistral_offers(gil, "priority")) == [offer_id],
        "",
    )
    check(
        "another provider does not",
        _mistral_offers(pat, "priority") == [],
        "",
    )
    r = cara.get(f"/api/offers/{offer_id}")
    check(
        "the hidden offer read by id is a 404, the answer for no offer at all",
        is_unified(r, 404),
        f"{r.status} {r.body[:200]}",
    )
    check(
        "the allow-listed customer and the provider read it by id (200)",
        uma.get(f"/api/offers/{offer_id}").status == 200
        and gil.get(f"/api/offers/{offer_id}").status == 200,
        "",
    )

    # A deny rule with a condition other than the customer says which
    # requests, not who: the offer stays listed and the one request it
    # refuses carries its reason code.
    r = gil.post(
        "/api/provider/predicates",
        {"code": "globex-huge-prompts", "tokens_in_from": 100_000},
    )
    check("globex writes a token-range predicate (201)", r.status == 201, r.body)
    r = gil.post(
        f"/api/provider/offers/{offer_id}/access",
        {"predicate_id": field(r.expect(201), "id", int), "effect": "deny"},
    )
    check("globex denies huge prompts on the offer (201)", r.status == 201, r.body)
    uma_key = mint_key(uma, "umbrella", "disclosure")
    order = {
        "model": MISTRAL,
        "mode": "realtime",
        "tier": "priority",
        "tokens_in": 200_000,
        "max_tokens_out": 10,
    }
    r = _accept_body(base, uma_key, order)
    check(
        "a request the conditional deny matches is refused 403 with the reason "
        "code denied_by_rule",
        is_unified(r, 403) and strs(r.object(), "errors.access") == ["denied_by_rule"],
        f"{r.status} {r.body[:300]}",
    )
    check(
        "and the offer is still listed to the customer: a request of it can "
        "still buy the offer",
        _ids(_mistral_offers(uma, "priority")) == [offer_id],
        "",
    )
    check(
        "a small request is still served by it (201)",
        _accept_body(base, uma_key, {**order, "tokens_in": 100}).status == 201,
        "",
    )

    # A2-11: an offer on a draft listing (not yet launched) is its provider's
    # to read, and a 404 for everyone else — offer ids are sequential.
    r = pat.post(
        "/api/provider/listings",
        {"model": LLAMA, "display_name": "unlaunched", "provider_ref": "unlaunched"},
    )
    draft_listing = field(r.expect(201), "id", int)
    r = pat.post(
        "/api/provider/offers",
        {
            "listing_id": draft_listing,
            "mode": "realtime",
            "tier": "standard",
            "cards": [_card("secret", None, "0.01", "0.02")],
        },
    )
    check("acme publishes an offer on a draft listing (201)", r.status == 201)
    unlaunched = field(r.expect(201), "id", int)
    check(
        "the draft listing's offer is a 404 to every other organization, a "
        "customer and a competing provider alike",
        is_unified(cara.get(f"/api/offers/{unlaunched}"), 404)
        and is_unified(uma.get(f"/api/offers/{unlaunched}"), 404)
        and is_unified(gil.get(f"/api/offers/{unlaunched}"), 404),
        "",
    )
    own = pat.get(f"/api/offers/{unlaunched}").expect(200)
    shown = uma.get(f"/api/offers/{offer_id}").expect(200)
    check(
        "its provider reads it with its close fields; another organization "
        "reading a routable offer is not shown who closed it or why",
        field(own, "id", int) == unlaunched
        and has(own, "reason")
        and field(shown, "id", int) == offer_id
        and not has(shown, "reason")
        and not has(shown, "ended_at"),
        f"{own} / {shown}",
    )

    # The listing list follows the same rule: a listing whose every offer is
    # private to another customer is not listed to the rest.
    r = pat.post(
        "/api/provider/listings",
        {"model": LLAMA, "display_name": "umbrella only", "provider_ref": "umb-only"},
    )
    private_listing = field(r.expect(201), "id", int)
    _on_sale(pat, private_listing)
    r = pat.post(
        "/api/provider/offers",
        {
            "listing_id": private_listing,
            "mode": "realtime",
            "tier": "standard",
            "cards": [_card("umbrella", None, "0.01", "0.02")],
        },
    )
    private_offer = field(r.expect(201), "id", int)
    umbrella_id = field(uma.get("/api/me").expect(200), "org_id", int)
    r = pat.post(
        "/api/provider/predicates",
        {"code": "umbrella-only-listing", "customer_allow": [umbrella_id]},
    )
    r = pat.post(
        f"/api/provider/offers/{private_offer}/access",
        {"predicate_id": field(r.expect(201), "id", int), "effect": "allow"},
    )
    check("acme makes its new llama listing's one offer umbrella's", r.status == 201)

    def listed(s: Session) -> set[int]:
        return {
            field(x, "id", int)
            for x in objs(s.get(f"/api/listings?model={LLAMA}").expect(200), "results")
        }

    check(
        "/api/listings shows the listing to umbrella (its offer is disclosed "
        "to it) and to acme (its own), and not to initech or globex",
        private_listing in listed(uma)
        and private_listing in listed(pat)
        and private_listing not in listed(cara)
        and private_listing not in listed(gil),
        f"{private_listing} uma {listed(uma)} cara {listed(cara)}",
    )


# ── M5: provider reports, the deadline, finality, issues ─────────────────────


def _provider_report(
    base: str, key: str, uid: str, generation: str, metrics: dict[str, int]
) -> E2EResponse:
    return Session(base).post(
        "/api/provider/reports",
        {"request_id": uid, "generation_id": generation, "metrics": metrics},
        headers=bearer(key),
    )


def _usage(s: Session) -> JSONObject:
    r = s.get("/api/usage")
    check("the usage page answers 200", r.status == 200, f"{r.status} {r.body[:200]}")
    return obj(r.expect(200), "usage")


def _worked_example(base: str, key: str, rudy: Session, tin: int, tout: int) -> str:
    """A request of the key's organization on globex's mistral listing (the
    550 bps listing contract), its trailer reported and rated."""
    r = _accept(base, key, tin, tout, ["globex"], model=MISTRAL)
    uid = _accepted_uid(r, "a request on globex's mistral listing")
    r = _trailer(
        rudy, uid, {"tokens_in": tin, "tokens_out": tout, "reasoning_tokens": 0}, {}
    )
    check("its trailer is taken (201)", r.status == 201, r.body[:200])
    _wait_rated(base, key, uid, 1)
    return uid


def settlement_clock_tour(base: str) -> dict[str, str]:
    """Fixture 2 — trailer then report with different reasoning counts: one
    reversal bundle, the report wins; the report's authority and
    idempotency; the usage page counts final usage once."""
    print("\n── provider reports (fixture 2) ──")
    uma = sign_in(base, "uma")
    gil = sign_in(base, "gil")
    pat = sign_in(base, "pat")
    cara = sign_in(base, "cara")
    rudy = sign_in(base, "rudy")
    key = mint_key(uma, "umbrella", "settlement-clock")
    globex_key = mint_key(gil, "globex-gpu", "billing-system")
    acme_key = mint_key(pat, "acme-inference", "billing-system")
    cara_key = mint_key(cara, "initech", "not-a-provider")

    # The worked example's trailer: 10,000 prompt, 2,800 output tokens in all
    # (tokens_out is the platform's sum: 800 completion + 2,000 reasoning),
    # and two tool calls this card does not sell.
    r = _accept(base, key, 10_000, 3_200, ["globex"], model=MISTRAL)
    uid = _accepted_uid(r, "the fixture-2 request")
    due = field(r.expect(201), "priced_at", str)
    r = _trailer(
        rudy,
        uid,
        {
            "tokens_in": 10_000,
            "tokens_out": 2_800,
            "reasoning_tokens": 2_000,
            "tool_calls": 2,
        },
        {},
    )
    check("the trailer is taken (201)", r.status == 201, r.body[:200])
    first = _wait_rated(base, key, uid, 1)
    check(
        "the trailer rates to exactly 0.072 and is provisional until the "
        "deadline the contract set (24 hours after accept)",
        Decimal(field(first, "net", str)) == Decimal("0.072")
        and [field(u, "finality", str) for u in objs(first, "usage")] == ["provisional"]
        and datetime.fromisoformat(field(first, "snapshot.report_due_at", str))
        == datetime.fromisoformat(due) + timedelta(hours=24),
        str(first)[:400],
    )
    check(
        "the usage page counts nothing before the usage is final",
        field(_usage(uma), "tokens_in", float) == 0,
        "",
    )

    # The provider's report: 2,400 reasoning tokens, not 2,000 (3,200 output
    # tokens in all), and three tool calls.
    report = {
        "tokens_in": 10_000,
        "tokens_out": 3_200,
        "reasoning_tokens": 2_400,
        "tool_calls": 3,
    }
    r = _provider_report(base, acme_key, uid, "acme-1", report)
    check(
        "a report of another provider's sale is the 404 of a request that "
        "does not exist",
        is_unified(r, 404) and "does not exist" in detail(r),
        f"{r.status} {r.body[:200]}",
    )
    r = _provider_report(base, cara_key, uid, "initech-1", report)
    check(
        "a customer's key cannot report usage (403)",
        is_unified(r, 403),
        f"{r.status} {r.body[:200]}",
    )
    r = _provider_report(
        base, globex_key, uid, "globex-router-metric", {"request_duration": 5}
    )
    check(
        "a provider cannot report what the router measures — the request's "
        "wall time (400, by name)",
        is_unified(r, 400)
        and "request_duration" in detail(r)
        and "router" in detail(r),
        f"{r.status} {r.body[:200]}",
    )
    r = _provider_report(base, globex_key, uid, "globex-gen-1", report)
    taken = r.expect(201)
    check(
        "globex's report is taken before the deadline: final, and the trailer "
        "is superseded (201, outcome superseded)",
        field(taken, "outcome", str) == "superseded"
        and field(taken, "finality", str) == "final",
        f"{r.status} {r.body[:300]}",
    )
    r = _provider_report(base, globex_key, uid, "globex-gen-1", report)
    check(
        "the same report again is idempotent (200, duplicate, same record)",
        field(r.expect(200), "duplicate", bool) is True
        and field(r.expect(200), "usage_record_id", int)
        == field(taken, "usage_record_id", int),
        f"{r.status} {r.body[:200]}",
    )
    r = _provider_report(
        base, globex_key, uid, "globex-gen-1", {**report, "reasoning_tokens": 9}
    )
    check(
        "the same generation id with different numbers is a 409",
        is_unified(r, 409),
        f"{r.status} {r.body[:200]}",
    )
    # A2-15: the instant a report names buckets the usage page, so it must
    # fall inside the request's life.
    years_ahead = (utc_now() + timedelta(days=3 * 365)).isoformat()
    before_accept = (datetime.fromisoformat(due) - timedelta(days=1)).isoformat()
    r = Session(base).post(
        "/api/provider/reports",
        {
            "request_id": uid,
            "generation_id": "globex-future",
            "metrics": report,
            "occurred_at": years_ahead,
        },
        headers=bearer(globex_key),
    )
    check(
        "a provider report dated years ahead is refused 400",
        is_unified(r, 400) and "occurred_at" in detail(r),
        f"{r.status} {r.body[:200]}",
    )
    r = rudy.post(
        f"/api/v1/requests/{uid}/usage",
        {
            "source": "router_estimate",
            "metrics": {"tokens_in": 1},
            "occurred_at": before_accept,
        },
    )
    check(
        "router usage dated before the request was accepted is refused 400",
        is_unified(r, 400) and "occurred_at" in detail(r),
        f"{r.status} {r.body[:200]}",
    )
    view = _wait_rated(base, key, uid, 2)
    ratings = objs(view, "ratings")
    second = field(ratings[1], "id", int) if len(ratings) == 2 else 0
    ledger = objs(view, "ledger")
    reversals = [x for x in ledger if nullable(x, "reverses", int) is not None]
    fresh = [
        x
        for x in ledger
        if field(x, "rating_id", int) == second and nullable(x, "reverses", int) is None
    ]
    check(
        "the report re-rates in ONE reversal bundle: the second rating "
        "replaces the first, reverses both receivable lines and writes two new",
        len(ratings) == 2
        and nullable(ratings[1], "replaces", int) == field(ratings[0], "id", int)
        and len(reversals) == 2
        and all(field(x, "rating_id", int) == second for x in reversals)
        and all(field(x, "side", str) == "credit" for x in reversals)
        and len(fresh) == 2,
        str(ledger)[:600],
    )
    check(
        "the tool calls the usage carried — billable, priced by no card yet — "
        "are named on the request, never silently free (A2-16); the reasoning "
        "tokens are not: they are part of tokens_out, which the card prices",
        strs(view, "unpriced") == ["tool_calls"]
        and strs(first, "unpriced") == ["tool_calls"],
        f"{arr(view, 'unpriced')} {arr(first, 'unpriced')}",
    )
    check(
        "the report wins: the customer owes exactly 0.078 (0.03 + 3,200 × "
        "15 / 1M) and the trailer is superseded",
        Decimal(field(view, "net", str)) == Decimal("0.078")
        and [
            (field(u, "source", str), field(u, "finality", str))
            for u in objs(view, "usage")
        ]
        == [("stream_trailer", "superseded"), ("provider_report", "final")],
        f"{field(view, 'net', str)} {arr(view, 'usage')}",
    )
    owed = _statement(gil, "/api/provider/statement")[uid]
    check(
        "globex is owed exactly 0.07371 (0.078 less the 5.5 % take)",
        Decimal(field(owed, "net", str)) == Decimal("0.07371"),
        str(owed)[:300],
    )
    usage = _usage(uma)
    check(
        "the usage page counts the final usage once: 10,000 in, 3,200 out, one request",
        field(usage, "tokens_in", float) == 10_000
        and field(usage, "tokens_out", float) == 3_200
        and field(usage, "requests", float) == 1,
        str(usage),
    )

    # Two initech requests for the finalize job's isolation (A2-1), due before
    # the rest: one whose meter write the job's engine will refuse, one whose
    # member will have left the organization when it is settled.
    poisoned = _worked_example(base, cara_key, rudy, 100, 10)
    departed = _worked_example(base, cara_key, rudy, 200, 20)
    # Two more requests for the deadline: one whose report comes late
    # (fixture 3), one the finalize job settles at its deadline.
    late = _worked_example(base, key, rudy, 10_000, 2_800)
    job = _worked_example(base, key, rudy, 1_000, 100)
    # A2-14: a generation id names one request's report. The same id on
    # another request — even with the same numbers — is a collision, refused
    # by name, never answered as a duplicate of the first.
    r = _provider_report(base, globex_key, late, "globex-gen-1", report)
    check(
        "a generation id already reported for another request is refused 409, "
        "naming the collision, and writes nothing",
        is_unified(r, 409)
        and "another request" in detail(r)
        and [
            field(u, "source", str)
            for u in objs(_request_view(base, key, late), "usage")
        ]
        == ["stream_trailer"],
        f"{r.status} {r.body[:300]}",
    )
    return {
        "fixture2": uid,
        "late": late,
        "job": job,
        "key": key,
        "poisoned": poisoned,
        "departed": departed,
    }


async def _request_rows(
    db: Database, uid: str
) -> tuple[InferenceRequest, RequestSnapshot, list[UsageRecord], list[LedgerEntry]]:
    request = await InferenceRequest.objects.using(db).filter(uid=uid).first()
    snapshot = (
        await RequestSnapshot.objects.using(db).filter(request_id=request.id).first()
    )
    records = (
        await UsageRecord.objects.using(db)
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
    return request, snapshot, records, lines


class _PoisonedEngine(MeterEngine):
    """A meter engine whose write of one idempotency key fails — the one
    request the finalize job cannot settle, standing in for any failure of a
    single request's transaction."""

    def __init__(self, db: Database, poisoned_key: str) -> None:
        MeterEngine.__init__(self, db)
        self.poisoned_key = poisoned_key

    async def record(
        self,
        meter_name: str,
        account_id: str,
        dimensions: dict[str, MeterValue],
        tenant: TenantRef | None = None,
        idempotency_key: str | None = None,
        recorded_at: datetime | None = None,
    ) -> int | None:
        if idempotency_key == self.poisoned_key:
            raise RuntimeError(f"the meter write of {idempotency_key} fails")
        return await MeterEngine.record(
            self,
            meter_name,
            account_id,
            dimensions,
            tenant=tenant,
            idempotency_key=idempotency_key,
            recorded_at=recorded_at,
        )


async def _due_request_ids(db: Database, at: datetime) -> set[int]:
    """The requests the finalize job must settle at ``at``: billable usage
    past its deadline and still provisional, read straight from the table."""
    rows = (
        await UsageRecord.objects.using(db)
        .filter(
            finality=UsageFinality.PROVISIONAL,
            report_due_at__lte=at,
            source__in=list(SOURCE_RANK),
        )
        .all()
    )
    return {r.request_id for r in rows}


async def _no_rating(request_id: int) -> None:
    """An enqueue the late-report path must never call."""
    raise AssertionError(f"a late report enqueued a rating of request {request_id}")


async def deadline_checks(clock_uids: dict[str, str]) -> dict[str, str]:
    """The settlement clock in process, with the platform's wall clock moved
    (never slept on): the finalize job flips provisional to final exactly at
    the deadline; fixture 3 — a report after it opens an issue and the
    customer's lines do not move; the fixture-2 bundle's three parties."""
    print("\n── the deadline (fixture 3) ──")
    db = Database(DB_URL, max_size=2)
    await db.connect()
    engine = MeterEngine(db)
    try:
        request, _snap, _records, entries = await _request_rows(
            db, clock_uids["fixture2"]
        )
        bundle = [e for e in entries if e.reverses_id is not None]
        check(
            "fixture 2 in the ledger: six lines reversed in one rating, the "
            "request balanced, receivable 0.078 = payable 0.07371 + platform "
            "revenue 0.00429",
            len(bundle) == 6
            and len({e.rating_id for e in bundle}) == 1
            and balance(entries).balanced
            and account_net(entries, LedgerAccount.CUSTOMER_RECEIVABLE)
            == Decimal("0.078")
            and account_net(entries, LedgerAccount.PROVIDER_PAYABLE)
            == Decimal("0.07371")
            and account_net(entries, LedgerAccount.PLATFORM_REVENUE)
            == Decimal("0.00429"),
            str([(e.account.value, e.side.value, e.amount) for e in entries]),
        )

        job_request, job_snapshot, _, _ = await _request_rows(db, clock_uids["job"])
        late_request, _late_snapshot, _, late_lines = await _request_rows(
            db, clock_uids["late"]
        )
        poisoned, _, _, _ = await _request_rows(db, clock_uids["poisoned"])
        departed, departed_snapshot, _, _ = await _request_rows(
            db, clock_uids["departed"]
        )
        due = job_snapshot.report_due_at
        with shifted_wall_clock() as clock:
            # The instant both initech requests are due and the job's request
            # (accepted after them) is not yet.
            clock.advance_past(
                departed_snapshot.report_due_at - timedelta(microseconds=1)
            )
            # A2-4: a run whose time budget is spent after its first batch
            # settles that batch and says more are due.
            instant = utc_now()
            first_two = sorted(await _due_request_ids(db, instant))[:2]
            spent = await finalize_due_usage(
                engine=engine, db=db, at=instant, batch=2, budget=timedelta(0)
            )
            check(
                "a run out of budget stops after one batch and says more are due",
                spent.more and list(spent.settled) == first_two and spent.failed == (),
                f"{spent} first two due {first_two}",
            )
            # A2-1: the member who sent one request leaves the organization
            # (its metering account is deactivated, as leaving does), and the
            # job's engine refuses the meter write of another.
            await deactivate_member_account(
                departed_snapshot.user_id, departed_snapshot.org_id, db=db
            )
            expected = await _due_request_ids(db, instant)
            # A2-4: batches of three, read until one comes back short — the
            # whole due set in one run, not one batch per tick.
            before = await finalize_due_usage(
                engine=_PoisonedEngine(db, f"{poisoned.uid}:final"),
                db=db,
                at=instant,
                batch=3,
            )
            _, _, held, _ = await _request_rows(db, clock_uids["job"])
            _, _, stuck, _ = await _request_rows(db, clock_uids["poisoned"])
            departed_event = (
                await MeterEvent.objects.using(db)
                .filter(idempotency_key=f"{departed.uid}:final")
                .first()
            )
            check(
                "the request whose meter write fails is counted as failed, kept "
                "provisional, and every other due request is settled after it — "
                "exactly the due set",
                before.failed == (poisoned.id,)
                and not before.more
                and len(expected) > 3
                and set(before.settled) == expected - {poisoned.id}
                and poisoned.id in expected
                and departed.id in before.settled
                and [r.finality for r in stuck] == [UsageFinality.PROVISIONAL],
                f"{before} expected {sorted(expected)}",
            )
            poisoned_due = (
                await RequestSnapshot.objects.using(db)
                .filter(request_id=poisoned.id)
                .first()
            ).report_due_at
            check(
                "the backlog the run leaves is exactly the one request it could "
                "not settle, aged from its deadline",
                BACKLOG.due == 1 and BACKLOG.oldest_due_at == poisoned_due,
                f"{BACKLOG}",
            )
            check(
                "the departed member's usage is counted on the organization's "
                "account, where the organization's rules put it",
                departed_event is not None
                and departed_event.account_id == org_account(departed_snapshot.org_id),
                str(departed_event),
            )
            check(
                "before the deadline the finalize job leaves the trailer provisional",
                before.at < due
                and job_request.id not in expected
                and [r.finality for r in held] == [UsageFinality.PROVISIONAL],
                f"{before} {[r.finality for r in held]}",
            )
            await provision_member_account(
                departed_snapshot.user_id, departed_snapshot.org_id, db=db
            )
            clock.advance_past(due - timedelta(microseconds=1))
            instant = utc_now()
            expected = await _due_request_ids(db, instant)
            at = await finalize_due_usage(engine=engine, db=db, at=instant)
            _, _, settled, _ = await _request_rows(db, clock_uids["job"])
            check(
                "at the deadline the finalize job makes it final — and the "
                "request it could not settle before, on this run",
                at.at >= due
                and set(at.settled) == expected
                and {job_request.id, poisoned.id} <= expected
                and at.failed == ()
                and [r.finality for r in settled] == [UsageFinality.FINAL],
                f"{at} expected {sorted(expected)} {[r.finality for r in settled]}",
            )
            check(
                "the late request's trailer was made final by one of those runs, "
                "before its provider reports",
                late_request.id in {*before.settled, *at.settled},
                f"{before.settled} {at.settled}",
            )
            again = await finalize_due_usage(engine=engine, db=db)
            check(
                "run again, it finds nothing left to finalize",
                again.finalized == 0 and again.failed == (),
                str(again),
            )

            # Fixture 3: globex reports the late request after its deadline.
            globex = await Provider.objects.using(db).filter(slug="globex").first()
            taken = await ingest_provider_report(
                globex,
                ProviderReport(
                    late_request.uid,
                    "globex-late-1",
                    {"tokens_in": 10_000, "tokens_out": 3_000},
                ),
                enqueue_rating=_no_rating,
                engine=engine,
                db=db,
            )
            duplicate = await ingest_provider_report(
                globex,
                ProviderReport(
                    late_request.uid,
                    "globex-late-1",
                    {"tokens_in": 10_000, "tokens_out": 3_000},
                ),
                enqueue_rating=_no_rating,
                engine=engine,
                db=db,
            )
            second = await ingest_provider_report(
                globex,
                ProviderReport(job_request.uid, "globex-late-2", {"tokens_in": 1}),
                enqueue_rating=_no_rating,
                engine=engine,
                db=db,
            )
        rerun = await rate_request(late_request.id, db=db)
        _, _, late_records, late_after = await _request_rows(db, clock_uids["late"])
        check(
            "a report after the deadline opens an issue and re-rates nothing: "
            "the report is disputed, the trailer stays final",
            taken.outcome is ReportOutcome.ISSUE_OPENED
            and taken.issue is not None
            and taken.record.finality is UsageFinality.DISPUTED
            and [(r.source, r.finality) for r in late_records]
            == [
                (UsageSource.STREAM_TRAILER, UsageFinality.FINAL),
                (UsageSource.PROVIDER_REPORT, UsageFinality.DISPUTED),
            ],
            f"{taken.outcome} {[(r.source, r.finality) for r in late_records]}",
        )
        check(
            "the customer's lines are unchanged until the issue is accepted "
            "(the rater run again writes nothing)",
            not rerun.written
            and [e.id for e in late_after] == [e.id for e in late_lines]
            and account_net(late_after, LedgerAccount.CUSTOMER_RECEIVABLE)
            == Decimal("0.072"),
            f"{rerun} {len(late_after)}",
        )
        check(
            "the late report again is a duplicate and opens no second issue",
            duplicate.outcome is ReportOutcome.DUPLICATE
            and duplicate.record.id == taken.record.id,
            str(duplicate.outcome),
        )
        check(
            "a report on usage the job made final opens an issue too",
            second.outcome is ReportOutcome.ISSUE_OPENED and second.issue is not None,
            str(second.outcome),
        )
        return {
            "accept": "" if taken.issue is None else taken.issue.uid,
            "reject": "" if second.issue is None else second.issue.uid,
        }
    finally:
        await db.disconnect()


def issue_tour(
    runner: AppRunner, clock_uids: dict[str, str], issues: dict[str, str]
) -> None:
    """Fixture 3, the decision: the operator accepts the late report's issue
    (the request is re-rated in one bundle and balances) and rejects the
    other (its lines stay); neither party may decide."""
    print("\n── issues ──")
    base = runner.url()
    key = clock_uids["key"]
    uma = sign_in(base, "uma")
    gil = sign_in(base, "gil")
    admin = sign_in(base, "admin", ADMIN_PASSWORD)
    late = clock_uids["late"]
    view = _request_view(base, key, late)
    check(
        "the customer sees the open issue on its request, still owing 0.072",
        [field(i, "state", str) for i in objs(view, "issues")] == ["open"]
        and Decimal(field(view, "net", str)) == Decimal("0.072"),
        str(arr(view, "issues")),
    )
    accept = f"/api/issues/{issues['accept']}/accept"
    for who, session in (("the customer", uma), ("the provider", gil)):
        r = session.post(accept, {"note": "mine"})
        check(
            f"{who} cannot decide an issue (403)",
            is_unified(r, 403),
            f"{r.status} {r.body[:200]}",
        )
    queue = {
        field(i, "id", str): i
        for i in objs(admin.get("/api/issues").expect(200), "issues")
    }
    check(
        "the operator's queue holds both issues, open, opened by the provider",
        issues["accept"] in queue
        and issues["reject"] in queue
        and {
            field(queue[issues["accept"]], "state", str),
            field(queue[issues["reject"]], "state", str),
        }
        == {"open"}
        and field(queue[issues["accept"]], "opened_by", str) == "provider",
        str(queue)[:400],
    )
    # Both issues were opened in process on the clock moved past their
    # deadlines; the server decides them on that same clock (one deployment
    # has one clock: on the real one its decision would start before the open
    # state, and the issue's ledger refuses time going backwards).
    opened = max(
        datetime.fromisoformat(field(queue[uid], "history.0.from", str))
        for uid in (issues["accept"], issues["reject"])
    )
    with shifted_wall_clock(runner) as clock:
        clock.advance_past(opened)
        r = admin.post(accept, {"note": "the provider's numbers are right"})
        decided = r.expect(200)
        check(
            "the operator accepts: the history is open → accepted, naming who "
            "and the adjustment it wrote",
            [field(h, "state", str) for h in objs(decided, "history")]
            == ["open", "accepted"]
            and nullable(decided, "history.1.set_by", int) is not None
            and nullable(decided, "history.1.adjustment_record_id", int) is not None
            and nullable(decided, "history.0.until", str) is not None,
            f"{r.status} {r.body[:400]}",
        )
        rerated = _wait_rated(base, key, late, 2)
        ratings = objs(rerated, "ratings")
        check(
            "acceptance re-rates in one bundle: the customer owes exactly 0.075 "
            "(0.03 + 3,000 × 15 / 1M), the adjustment final and all else "
            "superseded",
            len(ratings) == 2
            and nullable(ratings[1], "replaces", int) == field(ratings[0], "id", int)
            and Decimal(field(rerated, "net", str)) == Decimal("0.075")
            and [
                (field(u, "source", str), field(u, "finality", str))
                for u in objs(rerated, "usage")
            ]
            == [
                ("stream_trailer", "superseded"),
                ("provider_report", "superseded"),
                ("adjustment", "final"),
            ],
            f"{field(rerated, 'net', str)} {arr(rerated, 'usage')}",
        )
        check(
            "an issue is decided once (409)",
            is_unified(admin.post(accept, {"note": "again"}), 409),
            "",
        )
        job = clock_uids["job"]
        before = _request_view(base, key, job)
        r = admin.post(f"/api/issues/{issues['reject']}/reject", {"note": "no"})
        after = _request_view(base, key, job)
        check(
            "the operator rejects the other: the report is superseded and the "
            "lines stay as they were",
            field(r.expect(200), "state", str) == "rejected"
            and arr(after, "ledger") == arr(before, "ledger")
            and [field(u, "finality", str) for u in objs(after, "usage")]
            == ["final", "superseded"],
            f"{r.status} {arr(after, 'usage')}",
        )
    usage = _usage(uma)
    check(
        "the usage page counted each request once, when it became final, and "
        "follows the accepted issue (the late report's 3,000 out over the "
        "trailer's 2,800: +200, a signed correction): 21,000 in, 6,300 out, "
        "three requests",
        field(usage, "tokens_in", float) == 21_000
        and field(usage, "tokens_out", float) == 6_300
        and field(usage, "requests", float) == 3,
        str(usage),
    )


def _set_provider_state(s: Session, provider_id: int, state: str) -> E2EResponse:
    """Move a provider's state through the operator's verb."""
    return s.post(f"/api/providers/{provider_id}/state", {"state": state})


def _index_providers(s: Session) -> set[str]:
    """The providers the routing index sells llama from, now."""
    return {field(o, "provider", str) for o in _index(s, utc_now())}


def provider_state_tour(base: str) -> int:
    """A2-26: a provider's state moves only through the operator's verb,
    which re-routes every listing of the provider in the same transaction;
    the ORM's generic writers and the admin cannot move it. Answers acme's
    provider id, paused — the next tour settles under the pause."""
    print("\n── the operator pauses a provider (A2-26) ──")
    admin = sign_in(base, "admin", ADMIN_PASSWORD)
    pat = sign_in(base, "pat")
    cara = sign_in(base, "cara")
    acme_id = field(pat.get("/api/provider").expect(200), "id", int)
    check(
        "acme is routed before the pause",
        "acme" in _index_providers(cara),
        str(_index_providers(cara)),
    )
    r = _set_provider_state(pat, acme_id, "active")
    check(
        "a provider's own publisher cannot move its state (403): it is the "
        "operator's permission",
        is_unified(r, 403),
        f"{r.status} {r.body[:200]}",
    )
    r = _set_provider_state(admin, acme_id, "resting")
    check(
        "an unknown state is refused 400, naming the valid ones",
        is_unified(r, 400) and "paused" in detail(r),
        f"{r.status} {r.body[:200]}",
    )
    r = _set_provider_state(admin, 999_999, "paused")
    check(
        "a provider that does not exist is 404",
        is_unified(r, 404),
        f"{r.status} {r.body[:200]}",
    )
    r = _set_provider_state(admin, acme_id, "paused")
    check(
        "the operator pauses acme (200) and its offers leave the routing index "
        "in the same transaction",
        field(r.expect(200), "state", str) == "paused"
        and "acme" not in _index_providers(cara)
        and field(pat.get("/api/provider").expect(200), "state", str) == "paused",
        f"{r.status} {r.body[:200]} {_index_providers(cara)}",
    )
    return acme_id


def paused_provider_tour(base: str, acme_id: int) -> None:
    """A2-13: settlement runs on the settlement clock, not the catalog's. A
    paused provider cannot publish, but still reports the usage of a request
    it already sold (before the deadline, so it becomes the request's) and
    still reads what it is owed. The operator reinstates it after, and its
    offers are routed again."""
    print("\n── a paused provider settles (A2-13) ──")
    admin = sign_in(base, "admin", ADMIN_PASSWORD)
    cara = sign_in(base, "cara")
    pat = sign_in(base, "pat")
    rudy = sign_in(base, "rudy")
    key = mint_key(cara, "initech", "paused-provider")
    acme_key = mint_key(pat, "acme-inference", "billing-paused")
    # Sold while acme is active, settled while it is paused.
    r = _set_provider_state(admin, acme_id, "active")
    check("the operator reinstates acme (200)", r.status == 200, r.body[:200])
    uid = _accepted_uid(_accept(base, key, 500, 50, ["acme"]), "an acme request")
    _report(rudy, uid, "stream_trailer", 500, 50)
    _wait_rated(base, key, uid, 1)
    r = _set_provider_state(admin, acme_id, "paused")
    check("the operator pauses acme again (200)", r.status == 200, r.body[:200])
    try:
        listing = field(pat.get("/api/provider").expect(200), "listings.0.id", int)
        r = pat.post(
            "/api/provider/offers",
            {
                "listing_id": listing,
                "mode": "batch",
                "tier": "flex",
                "cards": [_card("paused", None, "0.10", "0.10")],
            },
        )
        check(
            "a paused provider cannot put anything on sale (403)",
            is_unified(r, 403) and "paused" in detail(r),
            f"{r.status} {r.body[:200]}",
        )
        r = _provider_report(
            base, acme_key, uid, "acme-paused-1", {"tokens_in": 500, "tokens_out": 60}
        )
        check(
            "a paused provider still reports a request it sold, before the "
            "deadline (201, superseded)",
            field(r.expect(201), "outcome", str) == "superseded",
            f"{r.status} {r.body[:200]}",
        )
        _wait_rated(base, key, uid, 2)
        owed = _statement(pat, "/api/provider/statement")
        check(
            "a paused provider still reads its payable, the request on it",
            uid in owed,
            str(sorted(owed))[:200],
        )
    finally:
        r = _set_provider_state(admin, acme_id, "active")
    check(
        "the operator reinstates acme and its offers are routed again",
        r.status == 200 and "acme" in _index_providers(cara),
        f"{r.status} {_index_providers(cara)}",
    )


def _wait_issue(admin: Session, uid: str) -> JSONObject:
    """The operator's view of the first issue on request ``uid``, once the
    durable rating queue has opened it; an E2EContractError naming the
    request when none opens within the bound."""
    deadline = time_mod.monotonic() + RATING_WAIT_SECONDS

    def found() -> JSONObject | None:
        rows = objs(admin.get("/api/issues").expect(200), "issues")
        return next((i for i in rows if nullable(i, "request_id", str) == uid), None)

    issue = found()
    while issue is None and time_mod.monotonic() < deadline:
        time_mod.sleep(0.1)
        issue = found()
    if issue is None:
        raise E2EContractError(
            f"issues[request_id={uid}]", "object", "missing", "GET /api/issues"
        )
    return issue


async def unratable_checks(base: str) -> None:
    """A2-2 on the production path. A second writer puts acme's llama listing
    under spread terms around the sign verb that refuses them (its cards
    state no provider prices): accept refuses the sale (409). A request whose
    snapshot froze those terms anyway (a second writer again) gets its trailer
    from the router; the durable rater refuses it, and instead of retrying
    into a dead letter and the queue's circuit it opens an ``unratable``
    issue for the operator — the task succeeds, nothing is rated, and the
    issue is written off by rejecting it (accepting it has nothing to rate)."""
    print("\n── unratable sales (A2-2) ──")
    cara = sign_in(base, "cara")
    rudy = sign_in(base, "rudy")
    admin = sign_in(base, "admin", ADMIN_PASSWORD)
    key = mint_key(cara, "initech", "unratable")
    db = Database(DB_URL, max_size=2)
    await db.connect()
    try:
        acme = await Provider.objects.using(db).filter(slug="acme").first()
        llama = await CatalogModel.objects.using(db).filter(slug=LLAMA).first()
        listing = (
            await Listing.objects.using(db)
            .filter(provider_id=acme.id, model_id=llama.id, provider_ref="")
            .first()
        )
        spread = await Contract.replace(
            {"scope": contract_scope(ContractKind.LISTING, listing_id=listing.id)},
            valid_until=None,
            by=None,
            reason="superseded",
            db=db,
            kind=ContractKind.LISTING,
            listing_id=listing.id,
            take_bps=None,
            report_deadline=DEFAULT_REPORT_DEADLINE,
        )
        r = _accept(base, key, 100, 10, ["acme"])
        check(
            "accept refuses a sale its terms cannot rate (409), naming why",
            is_unified(r, 409) and "cannot be rated" in detail(r),
            f"{r.status} {r.body[:300]}",
        )
        initech = await Organization.objects.using(db).filter(slug="initech").first()
        template = (
            await RequestSnapshot.objects.using(db)
            .filter(listing_id=listing.id, org_id=initech.id)
            .order_by("id")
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
        r = _report(rudy, request.uid, "stream_trailer", 100, 10)
        check("the router's trailer is taken (201)", r.status == 201, r.body[:200])
        issue = _wait_issue(admin, request.uid)
        check(
            "the rater's refusal is held as an unratable issue for the operator, "
            "opened by the platform",
            field(issue, "kind", str) == "unratable"
            and field(issue, "opened_by", str) == "platform"
            and field(issue, "state", str) == "open"
            and "provider" in field(issue, "detail", str),
            str(issue)[:400],
        )
        tasks = await rating_jobs(db)
        ratings = await Rating.objects.using(db).filter(request_id=request.id).all()
        check(
            "no rating task was retried or dead-lettered, and nothing was rated",
            tasks != [] and troubled_rating_jobs(tasks) == [] and ratings == [],
            str(sorted({t.state for t in tasks})),
        )
        r = admin.post(f"/api/issues/{field(issue, 'id', str)}/accept", {"note": "no"})
        check(
            "an unratable issue has nothing to accept (409)",
            is_unified(r, 409),
            f"{r.status} {r.body[:200]}",
        )
        r = admin.post(
            f"/api/issues/{field(issue, 'id', str)}/reject", {"note": "write off"}
        )
        check(
            "the operator writes it off by rejecting it",
            field(r.expect(200), "state", str) == "rejected",
            f"{r.status} {r.body[:200]}",
        )
    finally:
        await db.disconnect()


def _series(text: str, name: str, labels: dict[str, str]) -> float | None:
    """One sample of a Prometheus exposition, by metric name and exact label
    set; None when the combination was never written."""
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


def _scrape_until(
    scraper: Session, name: str, labels: dict[str, str], want: float
) -> str:
    """The /metrics text once ``name{labels}`` reads ``want`` — the served
    exposition is refreshed by the telemetry drain thread, so the test waits
    for its tick, never sleeping past it. ``scraper`` is the operator's
    session (/metrics is the operator's read)."""
    deadline = time_mod.monotonic() + METRICS_WAIT_SECONDS
    text = scraper.get("/metrics").body
    while _series(text, name, labels) != want and time_mod.monotonic() < deadline:
        time_mod.sleep(0.05)
        text = scraper.get("/metrics").body
    return text


def metrics_tour(base: str) -> None:
    """A2-8: the service's counters, as the server exports them. The tours
    above drove each verb a known number of times over HTTP; the issue
    decisions are exact (one accepted, one rejected), the rest are present
    and counted."""
    print("\n── metrics ──")
    text = _scrape_until(
        sign_in(base, "admin", ADMIN_PASSWORD),
        "hyperdjango_marketplace_issues_total",
        {"kind": "unratable", "decision": "rejected"},
        1.0,
    )
    issues = "hyperdjango_marketplace_issues_total"
    exact = (
        (issues, {"kind": "late_report", "decision": "accepted"}, 1.0),
        (issues, {"kind": "late_report", "decision": "rejected"}, 1.0),
        (issues, {"kind": "unratable", "decision": "open"}, 1.0),
        (issues, {"kind": "unratable", "decision": "rejected"}, 1.0),
        ("hyperdjango_marketplace_accepts_total", {"result": "unratable"}, 1.0),
        ("hyperdjango_marketplace_ratings_total", {"result": "refused"}, 1.0),
        (issues, {"kind": "declaration_mismatch", "decision": "open"}, 1.0),
        (issues, {"kind": "declaration_mismatch", "decision": "accepted"}, 1.0),
        # One report of the fact as a quantity + the quantity as a fact, one
        # provider report of a router-only fact.
        ("hyperdjango_marketplace_unmapped_codes_total", {"reason": "wrong_kind"}, 2.0),
        ("hyperdjango_marketplace_unmapped_codes_total", {"reason": "input_fact"}, 1.0),
        (
            "hyperdjango_marketplace_unmapped_codes_total",
            {"reason": "not_reporter"},
            1.0,
        ),
    )
    for name, labels, want in exact:
        got = _series(text, name, labels)
        check(f"{name}{labels} is exactly {want}", got == want, str(got))
    present = (
        ("hyperdjango_marketplace_accepts_total", {"result": "accepted"}),
        ("hyperdjango_marketplace_accepts_total", {"result": "no_offer"}),
        ("hyperdjango_marketplace_accepts_total", {"result": "access_denied"}),
        ("hyperdjango_marketplace_access_refusals_total", {"reason": "denied_by_rule"}),
        ("hyperdjango_marketplace_ratings_total", {"result": "written"}),
        ("hyperdjango_marketplace_ratings_total", {"result": "held"}),
        ("hyperdjango_marketplace_unmapped_codes_total", {"reason": "unknown"}),
        ("hyperdjango_marketplace_provider_reports_total", {"outcome": "superseded"}),
        ("hyperdjango_marketplace_provider_reports_total", {"outcome": "duplicate"}),
        ("hyperdjango_marketplace_usage_metered_total", {"account": "member"}),
        ("hyperdjango_marketplace_unpriced_billable_total", {}),
    )
    for name, labels in present:
        got = _series(text, name, labels)
        check(f"{name}{labels} is counted", got is not None and got > 0, str(got))


def main() -> bool:
    print("=" * 64)
    print("marketplace — catalog, offers in time, windowed cards, RBAC")
    print("=" * 64)
    # The setup subprocess gets this process's whole environment (the runner's
    # seed passwords, PATH for `uv`) with the isolated database named; the
    # server gets the database on top of what AppRunner already passes.
    env = {"HYPER_DATABASE_URL": DB_URL}
    try:
        hyper_setup(APP, seed=SEED, drop=True, env={**os.environ, **env})
    except HyperSetupError as exc:
        print(exc)
        check("database set up and seeded", False, str(exc)[:500])
        return finish()
    check("database set up and seeded", True)
    asyncio.run(_journal_balanced("after the seed"))
    now = utc_now()
    # The server exports its counters (A2-8), published by a drain tick well
    # inside the test's scrape wait.
    server_env = {
        **env,
        "HYPER_TELEMETRY_ENABLED": "1",
        "HYPER_TELEMETRY_DRAIN_INTERVAL_SECONDS": "0.05",
        # The scrape is 503 past STALE_INTERVALS drain intervals (default 5:
        # 0.25 s here, a busy runner's pause); 1000 is 50 s, as for hypermanager.
        "HYPER_TELEMETRY_DRAIN_STALE_INTERVALS": "1000",
    }
    with AppRunner(
        APP,
        port=PORT,
        readiness_path="/health",
        env=server_env,
        follows_clock=True,
    ) as runner:
        base = runner.url()
        readiness_tour(base)
        customer_tour(base, now)
        ids = provider_tour(base, now)
        traffic = traffic_tour(base)
        settlement = settlement_tour(base)
        filtered_output_tour(base)
        currency_tour(base)
        access_tour(base)
        offer_predicate_tour(base, now)
        declaration_tour(base)
        quarantine_tour(base)
        hostile_input_tour(base)
        disclosure_tour(base)
        clock_uids = settlement_clock_tour(base)
        issues = asyncio.run(deadline_checks(clock_uids))
        issue_tour(runner, clock_uids, issues)
        acme_id = provider_state_tour(base)
        paused_provider_tour(base, acme_id)
        asyncio.run(unratable_checks(base))
        metrics_tour(base)
        race_uids = race_requests(base)
    asyncio.run(database_refuses_overlap(ids["listing_id"], now))
    asyncio.run(built_object_checks(now))
    one_matcher_checks(now)
    asyncio.run(ledger_checks(traffic, settlement))
    asyncio.run(database_refuses_ledger_edits(traffic["uid"]))
    asyncio.run(concurrency_checks())
    asyncio.run(race_checks(race_uids))
    doctor_tour(race_uids)
    asyncio.run(_journal_balanced("after every tour and race"))
    return finish()


if __name__ == "__main__":
    run_main(main)
