"""Seed data for the Marketplace — a catalog, two providers, two customers.

Every row is written through the ORM and every offer through the service's own
publish verb (``market.publish_offer``), so a seeded offer is exactly one a
provider could have published: interval-ledger row, rate cards, prices, routing
index row, one transaction.

    catalog      tiers flex/standard/priority/realtime, modes
                 realtime/priority/reserved/batch (the sync ones answer within
                 10 minutes; reserved sells reserved capacity), five models
    metrics      the metric catalog — every quantity a platform metric
                 (hyperdjango.metrics_catalog), none special: requests,
                 uncached_tokens_in + cached_tokens_in +
                 cache_write_tokens_in = tokens_in (every input token),
                 content_tokens_out + reasoning_tokens = tokens_out, tokens,
                 characters_in/out, audio_in/out_duration, request_duration
                 (the router's measured wall time), gpu_time, images_in/out,
                 web_search, tool_calls — and the matchable facts
                 (finish_reason, reasoning_effort …)
    predicates   "any" (every base price), the platform's "content-filter"
                 (output phase: finish_reason = content_filter)
    attributes   the attribute registry: region groups us/eu/eea/asia,
                 regions us-east, us-west (US), eu-west (IE), eu-north (SE),
                 ap-northeast (JP), ap-southeast (SG); certifications soc2,
                 iso27001, hipaa; request parameters (tools, json_schema …);
                 two declared deployment policies — acme's Llama in us-east
                 trains on nothing and keeps nothing (SOC 2), globex's
                 Mistral in eu-west keeps prompts 30 days and trains unless
                 the customer opts out
    acme         provider (org "acme-inference", owner pat, publisher, reporter)
                   llama-3.1-70b realtime/standard, on sale from the seed on:
                   a PEAK card for weekdays 09:00–17:00 New York time and an
                   OFF-PEAK card for every other minute of the week;
                   deepseek-r1 realtime/standard: uncached input 0.55, the
                   visible completion 2.19 and the reasoning 2.19 per
                   million tokens, cached input 0.14 (provider list 0.50,
                   2.00, 2.00, 0.12) — input priced by its parts, never
                   tokens_in beside them;
                   kokoro-82m realtime/standard (text to speech): characters
                   in at 0.015 per 1K, each request rounded UP to a whole
                   thousand; audio out at 0.006 per MINUTE, billed per
                   started SECOND
    globex       provider (org "globex-gpu", owner gil, publisher, reporter)
                   llama-3.1-70b realtime/standard: an offer that ran from 60
                   to 30 days ago, then its replacement from 30 days ago on,
                   whose completion is free when the output was filtered
                   mistral-large realtime/standard, on sale from the seed on:
                   customer 3 / 15 per million, provider list 2.70 / 13.50;
                   mistral-large realtime/priority, PRIVATE to umbrella (an
                   allow rule on predicate "globex-umbrella-only");
                   mistral-large batch/standard — a second offer of the
                   listing in the batch mode, its own card at half the
                   realtime prices (1.50 / 7.50, provider list 1.35 / 6.75);
                   mistral-large reserved/standard on the eu-west deployment,
                   which declares 4 seats: 2.00 / 10.00 per million and 0.50
                   per seat-hour (provider list 0.45) — reserved capacity;
                   deepseek-r1 realtime/priority: content 2.00 and reasoning
                   1.00 per million (two output prices), uncached input 0.50, cached
                   input 0.10 (provider list 0.45, 0.09, 1.80, 0.90);
                   llama-3.1-405b realtime/standard priced by GPU-second:
                   request_duration (router-measured) at 0.0012 per second,
                   billed in started 100 ms, at least 1 s a request
                   (provider list 0.0010)
    contracts    platform default 1500 bps; acme 1000 bps; globex 800 bps;
                 globex's mistral listing 550 bps (the worked example)
    initech      customer (org "initech", owner cara, buyer) — browses, quotes,
                 mints keys that send requests; one seeded request whose
                 trailer carried an unknown code (widget_tokens), quarantined;
                 ana, its analyst (the analyst role: reads the organization's
                 analytics, nothing else)
    umbrella     customer (org "umbrella", owner uma, buyer) — the one
                 organization globex's private offer admits
    rudy         the platform router's account (group market_router,
                 permission usage.ingest) — reports usage

Idempotent: a second run finds the catalog and stops.

Usage:
    uv run hyper setup --app services.marketplace.app:app --drop \
        --seed services.marketplace.seed:run
"""

from datetime import time, timedelta
from decimal import Decimal

from hyperdjango.auth import seed_password
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import User
from hyperdjango.civil import Weekday
from hyperdjango.clock import utc_now
from hyperdjango.conf import get_setting
from hyperdjango.database import get_db
from hyperdjango.logging import logger
from hyperdjango.metrics_catalog import MeasuredBy, metric_of
from hyperdjango.orgs import Organization
from hyperdjango.units import Granularity, Rounding
from hyperdjango.windows import WeeklySpan
from services.marketplace.accept import RequestOrder, accept_request
from services.marketplace.analytics_customer import ANALYST_ROLE
from services.marketplace.analytics_internal import PERM_INSPECT_ANALYTICS
from services.marketplace.app import (
    BILLING_ADMIN_ROLE,
    BUYER_ROLE,
    PERM_CLOSE_PERIODS,
    PERM_GRANT_QUOTA,
    PERM_INGEST,
    PERM_MANAGE_CREDIT,
    PERM_MAP_METRICS,
    PERM_PROVIDER_STATE,
    PERM_READ_METRICS,
    PERM_RESOLVE_ISSUES,
    PERM_REVIEW_LISTINGS,
    PERM_REVIEW_METRICS,
    PERM_SIGN,
    PUBLISHER_ROLE,
    REPORTER_ROLE,
    ROUTER_GROUP,
    app,
    enqueue_rating,
    orgs,
)
from services.marketplace.attributes import (
    PolicySpec,
    declare_policy,
    define_region,
    define_region_group,
    ensure_attribute_registry,
    register_certification,
    register_parameter,
)
from services.marketplace.attributes_api import PERM_ATTEST, PERM_REGISTRY
from services.marketplace.book_operator import (
    PERM_CANCEL_ANY,
    PERM_HALT,
    PERM_REPLAY,
    PERM_SUSPEND_ORG,
)
from services.marketplace.capacity import declare_capacity
from services.marketplace.contracts import ContractSpec, sign_contract
from services.marketplace.gateway import SEED_BASE_URL
from services.marketplace.market import (
    PER_MILLION,
    CardSpec,
    MetricPrice,
    OfferSpec,
    OverrideSpec,
    create_window,
    grant_access,
    publish_offer,
)
from services.marketplace.models import (
    AccessEffect,
    CatalogModel,
    Continent,
    ContractKind,
    Deployment,
    FulfillmentMode,
    LatencyClass,
    Listing,
    ListingState,
    MetricAssertor,
    MetricDefinition,
    MetricDirection,
    MetricKind,
    Modality,
    Moderation,
    PredicatePhase,
    PromptRetention,
    Provider,
    Quantization,
    Region,
    ServiceTier,
    TrainingUse,
    UsageSource,
)
from services.marketplace.policy import PredicateSpec, create_predicate
from services.marketplace.probes_api import PERM_PROBES
from services.marketplace.reports import rate_or_hold
from services.marketplace.routing import parse_policy
from services.marketplace.spot_market_api import PERM_SPOT_SUSPEND
from services.marketplace.traffic import UsageReport, ingest_usage

NEW_YORK = "America/New_York"
WEEKDAYS = (
    Weekday.MONDAY,
    Weekday.TUESDAY,
    Weekday.WEDNESDAY,
    Weekday.THURSDAY,
    Weekday.FRIDAY,
)
PEAK_START = time(9)
PEAK_END = time(17)

ANSWER_DEADLINE = timedelta(minutes=10)
"""How long a request answered in the call may run unreported before it
fails as timed out and frees its place in flight."""

RESERVED_SEATS = 4
"""How many requests globex's mistral deployment serves at once — the
inventory its reserved offer sells."""

LLAMA = "meta-llama/llama-3.1-70b"
MISTRAL = "mistralai/mistral-large"
REASONER = "deepseek/deepseek-r1"
SPEECH = "hexgrad/kokoro-82m"
HEAVY = "meta-llama/llama-3.1-405b"


def per_million(
    metric: str, amount: str, provider_amount: str | None = None
) -> MetricPrice:
    """``metric`` at ``amount`` per million tokens (and the provider's own
    list beside it, when given) — a token price like any other metric's."""
    return MetricPrice(
        metric,
        Decimal(amount),
        PER_MILLION,
        "tokens",
        provider_amount=None if provider_amount is None else Decimal(provider_amount),
    )


def token_prices(
    tokens_in: str,
    tokens_out: str,
    provider_in: str | None = None,
    provider_out: str | None = None,
) -> tuple[MetricPrice, ...]:
    """Input and output tokens per million — a card that prices all output
    (``tokens_out``: content and reasoning alike) at one price."""
    return (
        per_million("tokens_in", tokens_in, provider_in),
        per_million("tokens_out", tokens_out, provider_out),
    )


# (code, rank, description)
TIERS = (
    ("flex", 10, "Best-effort / economy"),
    ("standard", 20, "Default interactive"),
    ("priority", 30, "Preferential queue"),
    ("realtime", 40, "Hard latency target"),
)


async def run(db=None) -> None:
    """Create the demonstration marketplace, or report that it already exists.

    Inside the application's lifespan, so the organization tables and roles,
    the meters and the pool the server has are the ones the seed writes into.
    """
    async with app.lifespan():
        await _seed(db)


async def _seed(db) -> None:
    if db is None:
        db = get_db()

    if await ServiceTier.objects.filter(code="standard").first() is not None:
        logger.info("  marketplace: already seeded")
        return

    checker = PermissionChecker(db)
    await checker.ensure_tables()
    # The HyperAdmin account: the operator who owns the catalog. A member of no
    # organization — it neither sells nor buys.
    operator = await checker.ensure_admin_user()

    modes = await _catalog()
    await _metrics()
    await _attributes(db)
    llama = await CatalogModel.objects.filter(slug=LLAMA).first()
    mistral = await CatalogModel.objects.filter(slug=MISTRAL).first()

    acme = await _provider(checker, "pat", "acme-inference", "Acme Inference", "acme")
    globex = await _provider(checker, "gil", "globex-gpu", "Globex GPU Cloud", "globex")
    initech, cara = await _customer(checker, "cara", "initech", "Initech")
    umbrella, _ = await _customer(checker, "uma", "umbrella", "Umbrella Corp")
    await _router(checker, "rudy")
    # One member per organization role on its own, so each role's view of
    # the portal is somebody's: globex's billing clerk reports usage and
    # answers issues, acme's catalog manager publishes, initech's engineer
    # buys. Added by the operator (the seed provisions the demonstration).
    await _member(checker, operator, "rex", "globex-gpu", REPORTER_ROLE)
    await _member(checker, operator, "pia", "acme-inference", PUBLISHER_ROLE)
    await _member(checker, operator, "bea", "initech", BUYER_ROLE)
    await _member(checker, operator, "ana", "initech", ANALYST_ROLE)
    # A platform predicate every provider may price under: the output was
    # filtered. Output phase — decided by the trailer, never at accept.
    content_filter = await create_predicate(
        PredicateSpec(
            code="content-filter",
            phase=PredicatePhase.OUTPUT,
            attributes={"finish_reason": ("content_filter",)},
            description="The completion was withheld by a content filter",
        ),
        owner_provider_id=None,
        window_owner_id=None,
        db=db,
    )

    now = utc_now()

    # Acme: one offer, two cards chosen by the New York wall clock.
    acme_llama = await _listing(acme, llama.id, "Llama 3.1 70B (fp8)", "us-east", "fp8")
    peak, _ = await create_window(
        acme,
        "ny-peak",
        NEW_YORK,
        WeeklySpan.every(WEEKDAYS, PEAK_START, PEAK_END),
        db=db,
    )
    off_peak, _ = await create_window(
        acme,
        "ny-off-peak",
        NEW_YORK,
        (
            # Monday to Thursday evenings, through the next morning…
            *WeeklySpan.every(WEEKDAYS[:4], PEAK_END, PEAK_START),
            # …and Friday evening through Monday morning.
            WeeklySpan(Weekday.FRIDAY, PEAK_END, Weekday.MONDAY, PEAK_START),
        ),
        db=db,
    )
    acme_us_east = await Deployment.objects.filter(listing_id=acme_llama.id).first()
    await publish_offer(
        acme,
        OfferSpec(
            listing_id=acme_llama.id,
            mode="realtime",
            tier="standard",
            deployment_id=acme_us_east.id,
            cards=(
                CardSpec("peak", "USD", token_prices("0.90", "1.20"), peak.id),
                CardSpec("off-peak", "USD", token_prices("0.45", "0.60"), off_peak.id),
            ),
            valid_from=now,
        ),
        by=None,
        db=db,
    )

    # Acme also serves a reasoning model. Its card prices the output by its
    # parts — the visible completion (content_tokens_out) and the reasoning —
    # never tokens_out beside them (tokens_out IS content plus reasoning, so
    # both would bill the reasoning twice; publish refuses it), and the input
    # the same way: tokens_in is every input token, cached ones included, so
    # the card prices its parts — the uncached input, and cached input tokens
    # at a quarter of its price — never tokens_in beside them. Every other
    # billable metric (tool calls, images …) is not sold on this card.
    reasoner = await CatalogModel.objects.filter(slug=REASONER).first()
    acme_reasoner = await _listing(
        acme, reasoner.id, "DeepSeek R1 (fp8)", "us-east", "fp8"
    )
    await publish_offer(
        acme,
        OfferSpec(
            listing_id=acme_reasoner.id,
            mode="realtime",
            tier="standard",
            cards=(
                CardSpec(
                    "reasoning",
                    "USD",
                    (
                        per_million("uncached_tokens_in", "0.55", "0.50"),
                        per_million("content_tokens_out", "2.19", "2.00"),
                        per_million("reasoning_tokens", "2.19", "2.00"),
                        per_million("cached_tokens_in", "0.14", "0.12"),
                    ),
                ),
            ),
            valid_from=now,
        ),
        by=None,
        db=db,
    )

    # Acme's voice listing: text in, speech out. Characters are priced per
    # thousand, a request's characters rounded UP to a whole thousand (a
    # 1,001-character prompt bills 2K); generated audio is priced per MINUTE
    # and billed per started SECOND (2.5 s bills 3 s = 0.05 min).
    speech = await CatalogModel.objects.filter(slug=SPEECH).first()
    acme_speech = await _listing(acme, speech.id, "Kokoro 82M", "us-east", "fp16")
    await publish_offer(
        acme,
        OfferSpec(
            listing_id=acme_speech.id,
            mode="realtime",
            tier="standard",
            cards=(
                CardSpec(
                    "voice",
                    "USD",
                    (
                        MetricPrice(
                            "characters_in",
                            Decimal("0.015"),
                            Decimal(1),
                            "K_characters",
                            Granularity(Decimal(1), "K_characters"),
                        ),
                        MetricPrice(
                            "audio_out_duration",
                            Decimal("0.006"),
                            Decimal(1),
                            "min",
                            Granularity(Decimal(1), "s"),
                        ),
                    ),
                ),
            ),
            valid_from=now,
        ),
        by=None,
        db=db,
    )

    # Globex: a llama offer that has already run its course and its
    # replacement, handed off at one instant — the history stays on the ledger.
    globex_llama = await _listing(
        globex, llama.id, "Llama 3.1 70B (bf16)", "eu-west", "bf16"
    )
    handoff = now - timedelta(days=30)
    await publish_offer(
        globex,
        OfferSpec(
            listing_id=globex_llama.id,
            mode="realtime",
            tier="standard",
            cards=(CardSpec("launch", "USD", token_prices("0.80", "1.10")),),
            valid_from=now - timedelta(days=60),
            valid_until=handoff,
        ),
        by=None,
        db=db,
    )
    await publish_offer(
        globex,
        OfferSpec(
            listing_id=globex_llama.id,
            mode="realtime",
            tier="standard",
            # Filtered output is not billed: the completion is free when the
            # trailer says content_filter; the prompt is still billed.
            cards=(
                CardSpec(
                    "standard",
                    "USD",
                    token_prices("0.70", "0.95"),
                    overrides=(
                        OverrideSpec(content_filter.id, "tokens_out", Decimal(0)),
                    ),
                ),
            ),
            valid_from=handoff,
        ),
        by=None,
        db=db,
    )
    globex_mistral = await _listing(
        globex, mistral.id, "Mistral Large", "eu-west", "bf16"
    )
    # The architecture's worked example: the customer pays 3 / 15 per million
    # in / out, the provider lists 2.70 / 13.50, under a 550 bps listing take.
    await publish_offer(
        globex,
        OfferSpec(
            listing_id=globex_mistral.id,
            mode="realtime",
            tier="standard",
            cards=(
                CardSpec(
                    "standard", "USD", token_prices("3.00", "15.00", "2.70", "13.50")
                ),
            ),
            valid_from=now,
        ),
        by=None,
        db=db,
    )

    # The same listing sold in batch: a SECOND offer, in the batch mode, with
    # its own card at half the realtime prices (the provider's list halved
    # too). No discount flag anywhere — what a batch item costs is this card.
    await publish_offer(
        globex,
        OfferSpec(
            listing_id=globex_mistral.id,
            mode="batch",
            tier="standard",
            cards=(
                CardSpec("batch", "USD", token_prices("1.50", "7.50", "1.35", "6.75")),
            ),
            valid_from=now,
        ),
        by=None,
        db=db,
    )

    # The same listing's reserved capacity: a third offer, in the reserved
    # mode, on the listing's deployment, whose card prices a seat-hour — what
    # one of the deployment's declared seats costs held for an hour — beside
    # its token prices. The deployment declares how many requests it serves
    # at once; reservations are sold from those seats and never past them.
    mistral_eu = await Deployment.objects.filter(listing_id=globex_mistral.id).first()
    await publish_offer(
        globex,
        OfferSpec(
            listing_id=globex_mistral.id,
            mode="reserved",
            tier="standard",
            deployment_id=mistral_eu.id,
            cards=(
                CardSpec(
                    "reserved",
                    "USD",
                    token_prices("2.00", "10.00", "1.80", "9.00"),
                    seat_hour=Decimal("0.50"),
                    provider_seat_hour=Decimal("0.45"),
                ),
            ),
            valid_from=now,
        ),
        by=None,
        db=db,
    )
    await declare_capacity(globex, mistral_eu.id, RESERVED_SEATS, db=db)

    # Globex's reasoning offer, in the priority tier: the visible completion
    # and the reasoning at DIFFERENT prices (reasoning half the content
    # price), and cached input tokens at a fifth of the uncached input's.
    globex_reasoner = await _listing(
        globex, reasoner.id, "DeepSeek R1 (bf16)", "eu-west", "bf16"
    )
    await publish_offer(
        globex,
        OfferSpec(
            listing_id=globex_reasoner.id,
            mode="realtime",
            tier="priority",
            cards=(
                CardSpec(
                    "split-output",
                    "USD",
                    (
                        per_million("uncached_tokens_in", "0.50", "0.45"),
                        per_million("cached_tokens_in", "0.10", "0.09"),
                        per_million("content_tokens_out", "2.00", "1.80"),
                        per_million("reasoning_tokens", "1.00", "0.90"),
                    ),
                ),
            ),
            valid_from=now,
        ),
        by=None,
        db=db,
    )

    # Globex's heavy model is priced by accelerator time the way a GPU-second
    # is sold: the request's wall time AS THE ROUTER MEASURED IT
    # (request_duration — a provider may not report it), per second, billed
    # in started tenths of a second with a one-second minimum per request.
    heavy = await CatalogModel.objects.filter(slug=HEAVY).first()
    globex_heavy = await _listing(
        globex, heavy.id, "Llama 3.1 405B (fp8, 8×H100)", "eu-west", "fp8"
    )
    await publish_offer(
        globex,
        OfferSpec(
            listing_id=globex_heavy.id,
            mode="realtime",
            tier="standard",
            cards=(
                CardSpec(
                    "gpu-seconds",
                    "USD",
                    (
                        MetricPrice(
                            "request_duration",
                            Decimal("0.0012"),
                            Decimal(1),
                            "s",
                            Granularity(Decimal(100), "ms", Decimal(1000), Rounding.UP),
                            provider_amount=Decimal("0.0010"),
                        ),
                    ),
                ),
            ),
            valid_from=now,
        ),
        by=None,
        db=db,
    )

    # The platform's terms: a default for every sale, a take per provider, and
    # a listing contract that overrides globex's take on mistral.
    for spec in (
        ContractSpec(ContractKind.PLATFORM_DEFAULT, 1500),
        ContractSpec(ContractKind.PROVIDER, 1000, provider_id=acme.id),
        ContractSpec(ContractKind.PROVIDER, 800, provider_id=globex.id),
        ContractSpec(ContractKind.LISTING, 550, listing_id=globex_mistral.id),
    ):
        await sign_contract(spec, by=None, db=db)
    model_name, codename = PERM_SIGN.split(".")
    await checker.create_permission(codename, model_name, "Sign platform contracts")
    model_name, codename = PERM_REVIEW_METRICS.split(".")
    await checker.create_permission(
        codename, model_name, "Review unmapped metric codes"
    )
    model_name, codename = PERM_MAP_METRICS.split(".")
    await checker.create_permission(
        codename, model_name, "Map a quarantined metric code into the catalog"
    )
    model_name, codename = PERM_RESOLVE_ISSUES.split(".")
    await checker.create_permission(codename, model_name, "Decide usage issues")
    model_name, codename = PERM_PROVIDER_STATE.split(".")
    await checker.create_permission(
        codename, model_name, "Pause, suspend or reinstate a provider"
    )
    model_name, codename = PERM_REVIEW_LISTINGS.split(".")
    await checker.create_permission(
        codename, model_name, "Approve or reject a listing in review"
    )
    model_name, codename = PERM_GRANT_QUOTA.split(".")
    await checker.create_permission(
        codename, model_name, "Grant an organization a quota pool limit"
    )
    model_name, codename = PERM_MANAGE_CREDIT.split(".")
    await checker.create_permission(
        codename,
        model_name,
        "Set an organization's credit limit and record its payments",
    )
    model_name, codename = PERM_CLOSE_PERIODS.split(".")
    await checker.create_permission(
        codename, model_name, "Close a settlement period and issue its statements"
    )
    model_name, codename = PERM_READ_METRICS.split(".")
    await checker.create_permission(
        codename, model_name, "Read the marketplace's /metrics exposition"
    )
    model_name, codename = PERM_INSPECT_ANALYTICS.split(".")
    await checker.create_permission(
        codename,
        model_name,
        "Read every organization's analytics health: lag, attribution, claims",
    )
    for perm, what in (
        (PERM_HALT, "Halt and resume an order book"),
        (PERM_CANCEL_ANY, "Read and cancel any organization's bids"),
        (PERM_REPLAY, "Replay and verify a book; fold an organization's bids again"),
        (PERM_SUSPEND_ORG, "Suspend an organization from the book"),
    ):
        model_name, codename = perm.split(".")
        await checker.create_permission(codename, model_name, what)
    model_name, codename = PERM_SPOT_SUSPEND.split(".")
    await checker.create_permission(
        codename,
        model_name,
        "Suspend an offer's spot price, and lift the suspension",
    )
    model_name, codename = PERM_PROBES.split(".")
    await checker.create_permission(
        codename, model_name, "Probe deployments with synthetic requests"
    )
    model_name, codename = PERM_REGISTRY.split(".")
    await checker.create_permission(
        codename, model_name, "Extend the attribute registry: regions, groups, codes"
    )
    model_name, codename = PERM_ATTEST.split(".")
    await checker.create_permission(
        codename, model_name, "Attest a deployment's claim with evidence"
    )

    # A private offer: globex sells mistral in the priority tier to umbrella
    # only — an allow rule whose predicate lists the one customer, decided by
    # the same matcher that picks prices.
    private = await publish_offer(
        globex,
        OfferSpec(
            listing_id=globex_mistral.id,
            mode="realtime",
            tier="priority",
            cards=(CardSpec("reserved", "USD", token_prices("2.50", "12.00")),),
            valid_from=now,
        ),
        by=None,
        db=db,
    )
    umbrella_only = await create_predicate(
        PredicateSpec(
            code="globex-umbrella-only",
            customer_allow=(umbrella,),
            description="Umbrella's negotiated priority capacity",
        ),
        owner_provider_id=globex.id,
        window_owner_id=globex.id,
        db=db,
    )
    await grant_access(
        globex, private.id, umbrella_only.id, AccessEffect.ALLOW, by=None, db=db
    )

    # What two deployments promise: acme's Llama in us-east trains on
    # nothing and keeps nothing; globex's Mistral in eu-west keeps prompts
    # 30 days and trains unless the customer opts out.
    await _policies(acme, acme_us_east.id, globex, globex_mistral.id, db)

    # A quarantined metric: a trailer carrying a code the catalog does not
    # know. It is kept in the unmapped table and the known meters still rate.
    # Pinned to acme, so the demonstration's request lands on the same offer
    # whenever the seed runs. Neither the default sort (a seeded draw) nor
    # `sort: price` would: acme's Llama has a weekday PEAK card, so which
    # provider is cheapest depends on the hour the seed runs.
    order = RequestOrder(
        LLAMA,
        "realtime",
        "standard",
        800,
        200,
        provider=parse_policy({"only": ["acme"]}),
    )
    accepted = await accept_request(
        order, org_id=initech, user_id=cara, key_id=None, db=db
    )
    await ingest_usage(
        accepted.request.uid,
        UsageReport(
            UsageSource.STREAM_TRAILER,
            {"tokens_in": 800, "tokens_out": 150, "widget_tokens": 42},
            {"finish_reason": "stop"},
        ),
        enqueue_rating=enqueue_rating,
        db=db,
    )
    # The seed's data is complete when `hyper setup` returns. The rating the
    # report enqueued is on the durable rating queue, and the setup process's
    # drain is bounded: under load it can leave it for the next process to
    # run, so a reader of the seeded ledger (and of the analytics the rollup
    # folds from it) raced the served app's queue. The rater is idempotent —
    # rated here, the queued task finds it rated and does nothing.
    await rate_or_hold(accepted.request.id, db=db)

    logger.success(
        "marketplace seeded — providers acme and globex, customers initech and "
        "umbrella, "
        "{modes} fulfillment modes. See the seed_password log lines for "
        "credentials.",
        modes=modes,
    )


# The metric catalog. A QUANTITY is a metric of the platform's metric catalog
# (its adapter says what it counts, its canonical unit, who measures it and
# the sums it is part of — tokens_out is content_tokens_out +
# reasoning_tokens, tokens_in is uncached_tokens_in + cached_tokens_in +
# cache_write_tokens_in, tokens is tokens_in + tokens_out); here it is given when
# it is known, whether a card may price it and whether a predicate may name
# it. No quantity is special: every card prices exactly the ones it names. A
# FACT is (code, direction, kind, matchable). The marketplace's own adapters
# (web_search, tool_calls) are registered by
# services.marketplace.metric_adapters.
_IN, _OUT, _EITHER = (
    MetricDirection.INPUT,
    MetricDirection.OUTPUT,
    MetricDirection.EITHER,
)
QUANTITIES: tuple[tuple[str, MetricDirection, bool], ...] = (
    ("requests", _IN, False),
    ("tokens_in", _IN, True),
    ("uncached_tokens_in", _IN, False),
    ("cached_tokens_in", _EITHER, False),
    ("cache_write_tokens_in", _EITHER, False),
    ("content_tokens_out", _OUT, False),
    ("reasoning_tokens", _OUT, False),
    ("tokens_out", _OUT, False),
    ("tokens", _OUT, False),
    ("characters_in", _IN, False),
    ("characters_out", _OUT, False),
    ("audio_in_duration", _IN, False),
    ("audio_out_duration", _OUT, False),
    ("request_duration", _OUT, False),
    ("gpu_time", _OUT, False),
    ("images_in", _IN, True),
    ("images_out", _OUT, False),
    ("web_search", _EITHER, True),
    ("tool_calls", _OUT, False),
)
"""(code, when it is known, matchable) — every one billable."""

FACTS: tuple[tuple[str, MetricDirection, MetricKind], ...] = (
    ("tools_enabled", _IN, MetricKind.FLAG),
    ("vision_enabled", _IN, MetricKind.FLAG),
    ("reasoning_effort", _IN, MetricKind.ENUM),
    ("context_length", _IN, MetricKind.BAND),
    ("finish_reason", _OUT, MetricKind.ENUM),
    ("safety_verdict", _OUT, MetricKind.ENUM),
)
"""(code, when it is known, kind) — every one matchable, none billable."""


# Facts only the router may state: it observed the call, and a price depends
# on them (content-filtered output is free), so a provider's report of them
# is quarantined and the router's value is the one priced.
ROUTER_ASSERTED: frozenset[str] = frozenset({"finish_reason", "safety_verdict"})


async def _metrics() -> None:
    """The metric catalog, one row per code: each quantity in its platform
    adapter's reporting unit, stated as the router's when the router is who
    measures it (the rule a report is held to is the adapter's)."""
    for code, direction, matchable in QUANTITIES:
        adapter = metric_of(code)
        await MetricDefinition(
            code=code,
            direction=direction,
            kind=MetricKind.QUANTITY,
            unit=adapter.unit,
            billable=True,
            matchable=matchable,
            asserted_by=MetricAssertor.ROUTER
            if adapter.measured_by is MeasuredBy.ROUTER
            else MetricAssertor.EITHER,
            description=adapter.description,
        ).save()
    for code, direction, kind in FACTS:
        await MetricDefinition(
            code=code,
            direction=direction,
            kind=kind,
            billable=False,
            matchable=True,
            asserted_by=MetricAssertor.ROUTER
            if code in ROUTER_ASSERTED
            else MetricAssertor.EITHER,
        ).save()


async def _catalog() -> int:
    """The platform taxonomy: tiers, fulfillment modes, models."""
    for code, rank, description in TIERS:
        await ServiceTier(code=code, rank=rank, description=description).save()
    realtime = FulfillmentMode(
        code="realtime", latency_class=LatencyClass.SYNC, default_sla=ANSWER_DEADLINE
    )
    await realtime.save()
    await FulfillmentMode(
        code="priority",
        latency_class=LatencyClass.SYNC,
        default_sla=ANSWER_DEADLINE,
        shares_quota_with_id=realtime.id,
    ).save()
    # Reserved capacity: a request in this mode is routed only to an offer
    # the organization holds a reservation on, and its seats are the limit.
    await FulfillmentMode(
        code="reserved",
        latency_class=LatencyClass.SYNC,
        default_sla=ANSWER_DEADLINE,
        requires_reservation=True,
    ).save()
    await FulfillmentMode(
        code="batch",
        latency_class=LatencyClass.ASYNC,
        default_sla=timedelta(hours=24),
    ).save()
    await CatalogModel(
        slug=LLAMA,
        family="llama-3.1",
        modality=Modality.TEXT,
        context_window=131_072,
        max_output=8_192,
    ).save()
    await CatalogModel(
        slug=MISTRAL,
        family="mistral-large",
        modality=Modality.TEXT,
        context_window=128_000,
        max_output=8_192,
    ).save()
    await CatalogModel(
        slug=REASONER,
        family="deepseek-r1",
        modality=Modality.TEXT,
        context_window=128_000,
        max_output=32_768,
    ).save()
    await CatalogModel(
        slug=SPEECH,
        family="kokoro",
        modality=Modality.AUDIO,
        context_window=4_096,
        max_output=0,
    ).save()
    await CatalogModel(
        slug=HEAVY,
        family="llama-3.1",
        modality=Modality.TEXT,
        context_window=131_072,
        max_output=8_192,
    ).save()
    return 4


async def _provider(
    checker: PermissionChecker, username: str, org_slug: str, name: str, slug: str
) -> Provider:
    """A provider organization, its owner holding the publisher role (it
    publishes offers) and the reporter role (its keys send the provider's own
    usage reports), and the catalog row that makes the organization a seller."""
    owner = await checker.create_user(
        username, seed_password(username), email=f"{username}@{slug}.example"
    )
    # Signup is invitation-only, so creating an organization is a privilege —
    # a permission, never a boolean column.
    await checker.grant_user_perm(owner.id, "create", "organization")
    org = await orgs.create_org(owner, org_slug, name)
    await orgs.set_roles(owner, org, owner, ("owner", PUBLISHER_ROLE, REPORTER_ROLE))
    provider = Provider(org_id=org.id, slug=slug, display_name=name, timezone=NEW_YORK)
    await provider.save()
    logger.info(
        "  marketplace: provider {slug} (org {org}), publisher {user}",
        slug=slug,
        org=org_slug,
        user=username,
    )
    return provider


async def _customer(
    checker: PermissionChecker, username: str, org_slug: str, name: str
) -> tuple[int, int]:
    """A customer organization: an organization no provider row names. The
    organization's id and its owner's."""
    owner = await checker.create_user(
        username, seed_password(username), email=f"{username}@{org_slug}.example"
    )
    await checker.grant_user_perm(owner.id, "create", "organization")
    org = await orgs.create_org(owner, org_slug, name)
    # The owner buys: the ``buyer`` role carries ``inference.accept``, so the
    # keys the owner mints may send requests the organization pays for — and
    # holds the organization's spend authority (``billing_admin``: the spend
    # ceilings of its roles, keys and apps).
    await orgs.set_roles(owner, org, owner, ("owner", BUYER_ROLE, BILLING_ADMIN_ROLE))
    logger.info(
        "  marketplace: customer {org}, owner {user} (buyer)",
        org=org_slug,
        user=username,
    )
    return org.id, owner.id


async def _member(
    checker: PermissionChecker, operator: User, username: str, org_slug: str, role: str
) -> None:
    """An account in ``org_slug`` holding ``role`` and nothing else, the
    organization its default."""
    account = await checker.create_user(
        username, seed_password(username), email=f"{username}@{org_slug}.example"
    )
    org = await Organization.objects.filter(slug=org_slug).first()
    await orgs.add_member(operator, org, account, roles=(role,))
    await orgs.set_default(account, org)
    logger.info(
        "  marketplace: {user} in {org} ({role} only)",
        user=username,
        org=org_slug,
        role=role,
    )


async def _router(checker: PermissionChecker, username: str) -> None:
    """The platform router's account: it reports usage (``usage.ingest``),
    through the ``market_router`` group. A member of no organization."""
    model_name, codename = PERM_INGEST.split(".")
    await checker.create_permission(codename, model_name, "Report request usage")
    group = await checker.create_group(ROUTER_GROUP)
    await checker.grant_group_perm(group.id, codename, model_name)
    router = await checker.create_user(
        username, seed_password(username), email=f"{username}@marketplace.example"
    )
    await checker.add_user_to_group(router.id, group.id)
    logger.info("  marketplace: router account {user}", user=username)


def seed_base_url(provider: str, region: str) -> str:
    """Where the seed says a deployment runs: the gateway's template
    (:data:`~services.marketplace.gateway.SEED_BASE_URL`) with the provider's
    slug and the region filled in — a test points it at a fake provider."""
    template: str = get_setting(SEED_BASE_URL)
    return template.replace("{provider}", provider).replace("{region}", region)


async def _listing(
    provider: Provider, model_id: int, display_name: str, region: str, quantization: str
) -> Listing:
    """An active listing with one deployment, in the registered region
    ``region``."""
    listing = Listing(
        provider_id=provider.id,
        model_id=model_id,
        display_name=display_name,
        state=ListingState.ACTIVE,
    )
    await listing.save()
    where = await Region.objects.filter(code=region).first()
    await Deployment(
        listing_id=listing.id,
        region_id=where.id,
        quantization=Quantization(quantization),
        base_url=seed_base_url(provider.slug, region),
    ).save()
    return listing


# The attribute registry: region groups, regions (code, country, continent,
# groups), certifications and request parameters a deployment may declare.
REGION_GROUPS: tuple[tuple[str, str], ...] = (
    ("us", "United States"),
    ("eu", "European Union"),
    ("eea", "European Economic Area"),
    ("asia", "Asia"),
)
REGIONS: tuple[tuple[str, str, Continent, tuple[str, ...]], ...] = (
    ("us-east", "US", Continent.NA, ("us",)),
    ("us-west", "US", Continent.NA, ("us",)),
    ("eu-west", "IE", Continent.EU, ("eu", "eea")),
    ("eu-north", "SE", Continent.EU, ("eu", "eea")),
    ("ap-northeast", "JP", Continent.AS, ("asia",)),
    ("ap-southeast", "SG", Continent.AS, ("asia",)),
)
CERTIFICATIONS: tuple[tuple[str, str], ...] = (
    ("soc2", "SOC 2 Type II"),
    ("iso27001", "ISO/IEC 27001"),
    ("hipaa", "HIPAA business associate agreement available"),
)
PARAMETERS: tuple[tuple[str, str], ...] = (
    ("tools", "Tool definitions"),
    ("tool_choice", "Forcing a tool"),
    ("json_schema", "Structured output against a JSON schema"),
    ("response_format", "Response format"),
    ("logprobs", "Token log probabilities"),
    ("seed", "Deterministic sampling seed"),
    ("stop", "Stop sequences"),
    ("temperature", "Sampling temperature"),
)


async def _attributes(db) -> None:
    """The attribute registry: its fixed codes, then the regions, groups,
    certifications and parameters above — each through the registry verb."""
    await ensure_attribute_registry(db)
    for code, description in REGION_GROUPS:
        await define_region_group(code, description, db=db)
    for code, country, continent, groups in REGIONS:
        await define_region(code, country, continent, groups, db=db)
    for code, description in CERTIFICATIONS:
        await register_certification(code, description, db=db)
    for code, description in PARAMETERS:
        await register_parameter(code, description, db=db)


async def _policies(
    acme: Provider, acme_deployment: int, globex: Provider, globex_listing: int, db
) -> None:
    """Two deployments' promises, declared through the provider's verb."""
    us_east = await Region.objects.filter(code="us-east").first()
    eu_west = await Region.objects.filter(code="eu-west").first()
    await declare_policy(
        acme,
        acme_deployment,
        PolicySpec(
            training_use=TrainingUse.NEVER,
            prompt_retention=PromptRetention.NONE,
            operator_jurisdiction="US",
            processing_region_ids=(us_east.id,),
            moderation=Moderation.PROVIDER,
            certifications=("soc2",),
            supported_parameters=("tools", "json_schema", "temperature"),
        ),
        by=None,
        db=db,
    )
    globex_deployment = await Deployment.objects.filter(
        listing_id=globex_listing
    ).first()
    await declare_policy(
        globex,
        globex_deployment.id,
        PolicySpec(
            training_use=TrainingUse.OPT_OUT,
            prompt_retention=PromptRetention.BOUNDED,
            retention_days=30,
            operator_jurisdiction="IE",
            processing_region_ids=(eu_west.id,),
            moderation=Moderation.NONE,
            supported_parameters=("temperature", "stop"),
        ),
        by=None,
        db=db,
    )
