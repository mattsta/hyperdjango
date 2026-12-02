"""
Marketplace — an LLM inference marketplace: one catalog, many providers, offers in time.

Steps 1–9 of the marketplace architecture (step 9, settlement:
issues, periods, dual statements, reserves — services.marketplace.settlement). Step 1: the catalog, the
listings providers publish onto it, the offers that make a listing buyable,
the rate cards that price an offer, and the routing index a router reads.
Customers buy a catalog model in a fulfillment mode and a service tier; they
never buy a provider. Steps 2 and 3 (below the endpoint list): requests,
their frozen snapshots, usage, contracts and the balanced three-party ledger;
step 4: the metric catalog, phased predicates (one matcher for offers, access
and prices) and the quarantine of unknown metric codes.

Who is who is the platform's, not this service's:

  - people are platform accounts (``hyper_users``), signing in through
    ``hyperdjango.auth.signin``;
  - the parties are ORGANIZATIONS (``install_organizations``): an organization
    named by a :class:`~services.marketplace.models.Provider` row sells, every
    other organization buys;
  - the right to publish is the ``publisher`` organization role and the
    ``offer.publish`` permission it carries, checked by the guard
    (``Require.org_permission``) — and a publisher acts only on its own
    organization's listings.

What an offer is, is the platform's too: an
:class:`~hyperdjango.intervals.IntervalLedgerMixin` row keyed by
``(listing, mode, tier, predicate)``, so the database refuses two offers of one
key that share an instant; a price exists only on a rate card attached to an offer; a
card may be chosen by the wall clock of a weekly window in a named zone
(:mod:`hyperdjango.windows`); a card is a uniform list of per-metric prices,
each in any unit of the metric's dimension (:mod:`hyperdjango.units`,
:mod:`hyperdjango.metrics_catalog` — no metric is special, tokens included);
and a quote is exact ``Decimal`` pricing (:mod:`hyperdjango.pricing`).

Run (setup + seed + serve on the registry's port):
    uv run hyper service run marketplace

Endpoints:
    POST /api/auth/login                         → Sign in (username + password)
    POST /api/auth/logout                        → Drop the session
    GET  /api/me                                 → Who, which organization, provider or not
    GET  /api/catalog                            → Models, fulfillment modes, service tiers
    GET  /api/listings?model=                    → Active listings (of one model)
    GET  /api/offers?model=&mode=&tier=&at=      → The offer index: live offers at an instant
    GET  /api/offers/{id}                        → One offer, its span and its rate cards
    POST /api/quote                              → Price declared tokens against live offers
    GET  /api/provider                           → The acting provider, its listings and windows
    POST /api/provider/listings                  → List a catalog model (publisher)
    POST /api/provider/listings/{id}/state      → draft ⇄ in_review, active ⇄ paused, → retired
    GET  /api/listings/review                    → The listings in review (operator)
    POST /api/listings/{id}/review               → Approve, or reject with a reason (operator)
    POST /api/provider/listings/{id}/deployments → Where a listing runs
    POST /api/provider/windows                   → A named weekly window in an IANA zone
    POST /api/provider/window-days[/end]         → Dated exceptions of windows on a date (publisher)
    POST /api/provider/offers                    → Publish an offer with its rate cards
    POST /api/provider/offers/{id}/close         → Take an offer off sale from an instant
    POST /api/provider/offers/{id}/access        → Guard an offer with an access rule (publisher)
    POST /api/provider/offers/{id}/access/{rule}/close → End an access rule (publisher)
    POST /api/provider/offers/{id}/spot-policy[/end] → A spot policy on an offer, or end it (publisher)
    GET  /api/provider/offers/{id}/spot          → Its spot policy, current tick, announced increases
    POST /api/provider/offers/{id}/spot          → Push one spot ask; POST /api/provider/spot pushes ≤ 500
    POST /api/provider/predicates                → A predicate for offers, prices, access (publisher)
    GET  /api/predicates                         → The predicates the organization may use
    GET  /api/metrics                            → The metric catalog
    GET  /api/unmapped                           → Quarantined unknown metric codes (operator)
    POST /api/v1/requests                        → Accept: route to a live offer, freeze it (buyer key;
                                                   X-Route-Explain: 1 adds the route explained)
    POST /api/v1/route/explain                   → What an accept of this body would be routed to, and why
    GET  /api/v1/requests/{uid}/route            → A past request's route decision, disclosure-filtered
    POST /api/v1/requests/{uid}/fallback         → Router: the next candidate of the frozen route, a new request
    GET  /api/v1/requests/{uid}                  → A request's snapshot, usage, holds and receivable lines
    POST /api/v1/requests/{uid}/usage            → Router usage report (estimate / trailer + attempt timing)
    POST /api/v1/requests/{uid}/attempts         → Router: an attempt that produced no usage, timed
    POST /api/v1/requests/{uid}/cancel           → Router: the request was cancelled in flight
    POST /api/v1/requests/{uid}/fail             → Router: the request failed in flight, nothing to fall back to
    GET  /api/v1/apps                            → The organization's client applications and bound keys
    POST /api/v1/apps                            → Register a client application (clientapp.manage)
    POST /api/v1/apps/{slug}/rename|retire       → Rename or retire one
    POST /api/v1/apps/{slug}/keys                → Bind a key to it; POST /api/v1/apps/unbind ends one
    GET  /api/statement                          → The organization's receivable, by request
    GET  /api/provider/statement                 → The provider's payable, by request (publisher)
    GET  /api/provider/contracts                 → The terms it settles under, read-only (publisher)
    POST /api/provider/reports                   → A provider's own usage report (reporter key)
    GET  /api/usage                              → This month's final usage of the organization
    GET  /api/issues                             → Issues and their state history (operator)
    POST /api/issues/{uid}/accept                → Accept an issue: re-rate its request (operator)
    POST /api/issues/{uid}/reject                → Reject an issue: the lines stay (operator)
    POST /api/contracts                          → Sign a contract version (operator)
    POST /api/v1/batches                         → Submit a batch on a batch-mode offer (buyer key)
    GET  /api/v1/batches                         → The organization's batches, state derived
    GET  /api/v1/batches/{uid}                   → One batch: items, their states and bills
    GET  /api/quotas                             → The organization's grants (limits as read now) and pools
    POST /api/quotas                             → Put a plan in force for a scope (operator)
    POST /api/quotas/{id}/end                    → End a grant now (operator)
    GET  /api/quota-plans                        → The quota plans
    POST /api/quota-plans                        → Make a named set of limits (operator)
    POST /api/provider/deployments/{id}/capacity → Declare a deployment's seats (publisher)
    GET  /api/provider/deployments/{id}/capacity → Seats declared, reserved and free (publisher)
    POST /api/v1/reservations                    → Reserve seats on an offer for a term, billed (buyer key)
    GET  /api/v1/reservations                    → The organization's reservations and their bills
    POST /api/v1/reservations/{uid}/cancel       → Cancel now; the unused term after its kept hours given back (buyer)
    POST /api/v1/issues                          → Open an issue on the organization's own sale
    GET  /api/v1/issues[/{uid}]                  → The organization's issues (as customer or provider)
    POST /api/v1/issues/{uid}/answer|withdraw    → The counterparty answers; the opener withdraws
    GET  /api/statements[/{uid}]                 → The organization's statements of closed periods
    POST /api/settlement/close                   → Close a period: dual statements, reserves (operator)
    GET  /api/settlement/periods                 → The closed periods and their accounts (operator)
    GET  /api/settlement/periods/{period}/{cur}  → One closed period, reconciled now (operator)
    GET  /api/v1/requests                        → The organization's latest requests
    POST /v1/chat/completions                    → The reference gateway: OpenAI-compatible,
                                                   accepted, dialled, measured, reported
                                                   (services.marketplace.gateway)
    GET  /v1/models                              → What the organization may buy now
    GET  /login, POST /login, POST /logout       → The platform's sign-in pages (browser)
    GET  /portal/…                               → The provider and customer portal (step 10)
    GET  /health, /ready, /docs/, /admin/

Step 10 — the portal: server-rendered pages on the same tables, org-scoped.
Every page renders the document the matching JSON route answers (it calls
that route's handler, guard and all, or the one service function the route
calls), and every form is read into that route's body model and handed to
the same handler — so a page shows exactly what the API would, the
disclosure rule is the API's, and a form can express only what the verbs
accept. Publishers see their listings, deployments and capacity, offers and
cards (publish, close, guard), the promotions they fund and their payable;
every member sees quotes, requests, batches, the receivable, quotas and
reservations, the issues about its sales (answer / withdraw offered by the
decider rules), its statements per period and currency; an owner or admin
manages the webhook endpoints.

Step 2 — traffic: an organization key with ``inference.accept`` (the
``buyer`` role) accepts a request, which freezes the offer, its rate card and
the contract in force on an append-only snapshot; the router reports usage
(estimate, then the stream trailer), idempotent by a natural key; the rater
runs on a durable queue, off the ingest path. An estimate is only HELD (never
a ledger line); billable usage is priced by the FROZEN card — a re-rating
reverses, never edits.

Step 3 — three parties on every dollar: each rating debits the customer's
receivable and credits the provider's payable and the platform's revenue by
the frozen contract's take (or the card's provider prices, under spread
pricing), and the rater refuses to commit a set whose debits and credits
differ.

Step 4 — phased predicates: an offer is keyed by an input predicate, an
access rule is a predicate with an effect (deny wins; allow rules make an offer
private, a refusal carries a reason code), and a price row sits under a
predicate — an output-phase one (``finish_reason = content_filter``) applies
only when the rater prices the trailer. One matcher decides all three. Usage
codes resolve against the metric catalog; an unknown one is quarantined
(``/api/unmapped``) and the known meters still rate. What an organization is
shown follows one disclosure rule: an offer is listed, priced and named in a
refusal only to its own provider and to a customer some request of which
could buy it.

Step 5 — the settlement clock: the trailer is provisional; the provider's own
report (a ``reporter`` key, its own listings only) supersedes it before the
deadline frozen at accept (the contract's ``report_deadline``) and the rater
reverses and replaces the lines in one rating; a scheduled job makes the usage
final at the deadline and meters it for the organization's usage page; a
report after it opens an issue, and the customer's lines move only when the
operator accepts it (``services.marketplace.reports``).

Step 6 — batch jobs: a batch is submitted against a batch-mode offer (a
second offer of the listing, in the ``batch`` mode, with its own card — no
discount flag); every item is a request frozen at submission on the one offer
that serves them all, completes through the same usage paths, or expires at
the job's window billed nothing; the job's state is derived from its items.
Batch items are counted against the batch quota pool, never the realtime one
(``services.marketplace.batch``, ``services.marketplace.quotas``).

Step 7 — quota plans, scoped grants and reserved concurrency: the operator
makes named plans (in flight, requests and tokens per minute, requests per
day) and puts one in force for an organization's pool, narrowed to one of its
keys, a listing or an offer; every accept and batch submission is admitted
against every grant covering it in one decision, and refused 429 at the most
specific full bucket — a sub-key's while its organization still has budget —
with the IETF ``RateLimit`` headers. A provider declares a deployment's seats;
a customer reserves some on an offer in the ``reserved`` mode for a term —
paid concurrency, priced on the offer's card (a seat-hour line, not a token
surcharge), billed balanced at purchase, and the database never lets
reservations hold more seats than the deployment declared. A request answered
in the call that the router never reports fails at its mode's deadline,
billed nothing, and frees its place (``services.marketplace.capacity``,
``services.marketplace.traffic``).
"""

import enum
import sys
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

from hyperdjango import HTTPException, HyperApp, Response, messages
from hyperdjango.admin import HyperAdmin
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.auth.signin import (
    AccountTemplates,
    SignInBody,
    mount_account_routes,
    sign_in,
    sign_out,
)
from hyperdjango.body import read_body
from hyperdjango.civil import utc_instant
from hyperdjango.clock import utc_now
from hyperdjango.conf import DEFAULTS, SettingDefinition, get_setting, register_setting
from hyperdjango.database import Database, get_db
from hyperdjango.enums import Enum
from hyperdjango.exceptions import refusal_of
from hyperdjango.expressions import Count, Exists, OuterRef, Q
from hyperdjango.guard import Require, guard
from hyperdjango.htmx import is_htmx, vary_on_htmx
from hyperdjango.jobs import Job
from hyperdjango.jobs.queue import JobQueue
from hyperdjango.keyset import keyset_page
from hyperdjango.limits import bounded_int
from hyperdjango.messages import MessageMiddleware
from hyperdjango.metering import DimensionSpec, MeterEngine
from hyperdjango.models import row_id_ceiling
from hyperdjango.openapi import mount_docs
from hyperdjango.orgs import (
    Organization,
    OrgPolicy,
    OrgPrincipal,
    OrgShape,
    Plan,
    PlanRegistry,
    SignupMode,
    install_organizations,
    register_org_role,
    request_has_org_perm,
    request_org_roles,
    require_org_id,
)
from hyperdjango.orgs.keys import OrgAPIKey
from hyperdjango.orgs.roles import PERM_ORG_CHANGE
from hyperdjango.orgs.usage import usage_report
from hyperdjango.pricing import quantity
from hyperdjango.retention import add_retention_sweep
from hyperdjango.services_registry import get_service
from hyperdjango.services_runner import app_database_url
from hyperdjango.telemetry import configure_from_settings
from hyperdjango.types import JSONValue
from hyperdjango.units import Granularity, GranularityScope, Rounding, UnitError
from hyperdjango.validation.core import BaseModel
from hyperdjango.validation.core import Field as VField
from hyperdjango.web_stack import WebProfile, use_web_stack
from hyperdjango.webhooks import (
    EndpointSubscription,
    WebhookDelivery,
    WebhookEndpoint,
    create_endpoint,
    delete_endpoint,
    deliveries_for,
    endpoint_subscriptions,
    endpoints_for,
    install_webhooks,
    redeliver,
    rotate_secret,
    set_endpoint_active,
)
from hyperdjango.windows import MINUTES_PER_DAY
from services.marketplace.accept import (
    RequestOrder,
    accept_request,
    bid_json,
    quote_route,
)
from services.marketplace.analytics import (
    ITL_B64_MAX,
    MAX_ATTEMPT_NO,
    MAX_US,
    TIMINGS,
    AttemptFields,
    attempt_report,
    timing_json,
)
from services.marketplace.analytics_checks import install_analytics_checks
from services.marketplace.analytics_customer import (
    ANALYST_ROLE,
    PERM_VIEW_ANALYTICS,
    install_customer_analytics,
)
from services.marketplace.analytics_internal import install_internal_analytics
from services.marketplace.analytics_provider import install_provider_analytics
from services.marketplace.analytics_public import install_public_analytics
from services.marketplace.attribute_bits import region_code, registry_covering
from services.marketplace.attributes import lapse_attestations
from services.marketplace.attributes_api import install_attribute_routes
from services.marketplace.batch import (
    MAX_BATCH_ITEMS,
    MAX_CUSTOM_ID,
    BatchItemSpec,
    BatchOrder,
    expire_due_items,
    org_job,
    org_jobs,
    submit_batch,
)
from services.marketplace.bids import header_bid, with_header_bid
from services.marketplace.bids_api import PERM_CEILINGS, install_bid_routes
from services.marketplace.book import install_book
from services.marketplace.book_admin import register_book_admin
from services.marketplace.book_api import (
    BidBody,
    WatchBody,
    install_book_routes,
    instruments_json,
    principal_actor,
    request_principal,
    spec_of,
)
from services.marketplace.book_bids import (
    BidRefused,
    bids_of,
    cancel_bid,
    install_bid_signals,
    open_bid,
)
from services.marketplace.book_checks import install_book_checks
from services.marketplace.book_operator_api import install_book_operator_routes
from services.marketplace.book_stream import install_watch_streams
from services.marketplace.book_terms import Principal
from services.marketplace.book_watch import (
    DEFAULT_INTERVAL_SECONDS,
    MAX_INTERVAL_SECONDS,
    MIN_INTERVAL_SECONDS,
    WatchRefused,
    WatchSpec,
    admit_watch_verb,
    channel_of,
    end_watch,
    install_watch_signals,
    open_watch,
    parse_what,
    watches_json,
    watches_of,
)
from services.marketplace.candidates import seed_of
from services.marketplace.capacity import (
    MAX_SEATS,
    MAX_TERM_HOURS,
    ReservationOrder,
    cancel_reservation,
    capacity_view,
    capacity_views,
    declare_capacity,
    org_reservations,
    owned_deployment,
    reserve,
)
from services.marketplace.checks import (
    DOCTOR_CATEGORY,
    capacity_inventory,
    credit_holds,
    credit_over_limit,
    credit_receivable_drift,
    finalize_backlog_check,
    ledger_balance,
    listings_in_review,
    open_issues,
    quota_pressure,
    rating_backlog_check,
    remap_backlog_check,
    settlement_close_due,
    settlement_reconciliation,
    stuck_batches,
)
from services.marketplace.client_app_attribution import (
    CLIENT_APP_HEADER,
    REFERER_HEADERS,
)
from services.marketplace.client_apps import (
    ClientAppSpec,
    app_json,
    app_slugs,
    bind_key,
    org_apps,
    register_app,
    rename_app,
    retire_app,
    unbind_key,
)
from services.marketplace.contracts import (
    MAX_REPORT_DEADLINE,
    MIN_REPORT_DEADLINE,
    ContractSpec,
    provider_terms,
    sign_contract,
)
from services.marketplace.credit import (
    MAX_REF,
    PERM_MANAGE_CREDIT,
    credit_currency,
    credit_history,
    db_now,
    exposure,
    exposure_json,
    hold_json,
    open_holds,
    record_payment,
    reverse_payment,
    set_credit_limit,
)
from services.marketplace.fallback import fall_back
from services.marketplace.federation.api import install_federation_routes
from services.marketplace.federation.checks import IRX_CHECKS
from services.marketplace.federation.export import run_exports
from services.marketplace.federation.forwarding import prune_inbound
from services.marketplace.federation.imports import pull_one, run_imports
from services.marketplace.federation.peers import refresh_due
from services.marketplace.federation.receipts import (
    RECEIPTS_PATH,
    push_final_receipts,
)
from services.marketplace.federation.statements import reconcile_last_closed
from services.marketplace.federation.wake import WAKE_PATH, send_wakes
from services.marketplace.gateway import install_gateway
from services.marketplace.issues import (
    PARTY_KINDS,
    Actor,
    SubjectRef,
    answer_issue,
    escalate_overdue,
    issue_views,
    moves_for,
    open_party_issue,
    org_issue,
    org_issues,
    withdraw_issue,
)
from services.marketplace.market import (
    END_OF_DAY,
    MAX_DEPLOYMENTS_PER_PROVIDER,
    MAX_LISTINGS_PER_PROVIDER,
    MAX_PREDICATES_PER_PROVIDER,
    OFFER_SPAN,
    PROVIDER_MOVES,
    USAGE_METER,
    CardSpec,
    DaySpec,
    MarketNotFound,
    MetricPrice,
    OfferSpec,
    OverrideSpec,
    SpanSpec,
    access_rules_of,
    billing_currency,
    catalog_model,
    catalog_room,
    close_access,
    close_offer,
    create_window,
    day_span,
    disclosed_to,
    end_window_days,
    fulfillment_mode,
    grant_access,
    latest_reviews,
    live_offers,
    load_card,
    load_offer_cards,
    owned_listing,
    parse_amount,
    provider_for_org,
    publish_offer,
    review_listing,
    rules_in_force,
    service_tier,
    set_listing_state,
    set_provider_state,
    set_window_days,
    spans_from_spec,
    upcoming_days,
)
from services.marketplace.models import (
    DEFAULT_REPORT_DEADLINE,
    QUANTITY_MAX,
    AccessEffect,
    AccessRule,
    Attempt,
    AttemptTiming,
    AttributeBit,
    BatchJob,
    BatchJobItem,
    BidKind,
    CapacitySeat,
    CatalogModel,
    ClientApp,
    Contract,
    ContractKind,
    DayKind,
    Deployment,
    DeploymentPolicy,
    FulfillmentMode,
    FundedBy,
    InferenceRequest,
    Instrument,
    IssueKind,
    IssueStateInterval,
    IssueSubject,
    KeyAppBinding,
    LedgerAccount,
    LedgerEntry,
    Listing,
    ListingReview,
    ListingState,
    MeteredUsage,
    MetricDefinition,
    MetricDirection,
    MetricKind,
    MetricMapping,
    MetricRemap,
    Modifier,
    ModifierKind,
    Offer,
    OfferIndex,
    PerfRollup,
    Predicate,
    PredicatePhase,
    PriceParty,
    PricingWindow,
    Provider,
    ProviderState,
    Quantization,
    QuotaGrant,
    QuotaPlan,
    RateCard,
    RateCardPrice,
    Rating,
    Region,
    RegionGroup,
    RequestSnapshot,
    Reservation,
    ReservationEntry,
    ReservedSeat,
    RoutingPolicy,
    ServiceTier,
    SettlementEntry,
    SettlementPeriod,
    SpendCeiling,
    Statement,
    StatementLine,
    TakeBase,
    UnmappedMetric,
    UsageFinality,
    UsageHold,
    UsageIssue,
    UsageMetric,
    UsageRecord,
    UsageSource,
    WatchChannel,
    WindowDay,
    WindowSpan,
    WriterDrop,
)
from services.marketplace.notifications import MARKETPLACE_EVENTS, org_owner
from services.marketplace.perf_board import install_perf_board
from services.marketplace.periods import parse_period
from services.marketplace.policy import (
    NewMetric,
    PredicateSpec,
    check_declared,
    check_declared_quantities,
    create_predicate,
    map_metric,
    may_disclose,
    metric_adapter,
)
from services.marketplace.price_locks import MAX_LOCK_CHARS, lock_lines
from services.marketplace.probes import run_probes
from services.marketplace.probes_api import install_probe_routes
from services.marketplace.promotions import (
    MAX_PRIORITY,
    PLATFORM_OWNER,
    ModifierSpec,
    end_promotion,
    fund_platform_promotion,
    fund_provider_promotion,
    promotion_json,
    promotions_of,
    provider_owner,
)
from services.marketplace.quotas import (
    GrantSpec,
    PlanSpec,
    create_plan,
    end_grant,
    grant_plan,
    grant_views,
    pool_usage,
    prune_quota_minutes,
)
from services.marketplace.rating import (
    STATEMENT_PAGE,
    STATEMENT_PAGE_MAX,
    current_usage,
    net_receivable,
    statement,
    unpriced_billable,
)
from services.marketplace.reports import (
    Acceptance,
    ProviderReport,
    ReportOutcome,
    accept_issue,
    finalize_due_usage,
    ingest_provider_report,
    rate_or_hold,
    reject_issue,
    remap_requests,
)
from services.marketplace.rollups import install_lag_readings, run_rollup
from services.marketplace.route_decisions import DECISIONS
from services.marketplace.route_explain import (
    SEED_TEXT,
    explain_decision,
    explain_route,
    explanation_of,
)
from services.marketplace.router_reports import (
    failure_class,
    report_attempt,
    report_cancel,
    report_failure,
    report_trailer,
)
from services.marketplace.routing import (
    USED_PARAMETERS_MAX,
    ProviderPolicyBody,
    parse_policy,
)
from services.marketplace.routing_api import PERM_ROUTING, install_routing_routes
from services.marketplace.routing_checks import install_routing_checks
from services.marketplace.settlement import (
    close_period,
    closed_periods,
    org_statement,
    org_statements,
    period_json,
    reconcile,
    statement_summary,
)
from services.marketplace.spot_api import install_spot_routes
from services.marketplace.spot_ask import spot_json
from services.marketplace.spot_jobs import run_spot_jobs
from services.marketplace.spot_market import compact_days
from services.marketplace.spot_market_api import install_spot_market_routes
from services.marketplace.spot_notify import announce_ticks, install_price_moves
from services.marketplace.traffic import (
    INGESTIBLE_SOURCES,
    PERM_ACCEPT,
    UsageReport,
    fail_timed_out,
)

DEFAULTS["DATABASE_URL"] = app_database_url("marketplace")

# ── Roles ────────────────────────────────────────────────────────────────────
#
# Publishing is a permission carried by an organization role, never a flag on
# an account: a provider's owner grants ``publisher`` to the people who manage
# its catalog, and the guard checks the permission inside the organization the
# request acts for. Registered before the installation, whose startup creates
# the role's group and grants its permission.

QUOTE_LINES_MAX = 50
"""The most offers one quote answer carries, cheapest first; ``count`` says
how many are on sale in all."""

PROVIDER_OFFERS_MAX = 200
"""The most offers ``GET /api/provider`` lists, newest first. Its listings,
deployments and windows are bounded by the per-provider caps
(:data:`~services.marketplace.market.MAX_LISTINGS_PER_PROVIDER` and its
siblings), enforced when each is added."""

PREDICATES_PAGE = 1024
"""The most predicates ``GET /api/predicates`` lists: a provider's own (at
most :data:`~services.marketplace.market.MAX_PREDICATES_PER_PROVIDER`) and
the platform's."""

REQUESTS_PAGE = 100
"""The most requests ``GET /api/v1/requests`` lists, newest first."""

PUBLISHER_ROLE = "publisher"
PERM_PUBLISH = "offer.publish"

register_org_role(PUBLISHER_ROLE, rank=30, permissions=(PERM_PUBLISH,))

# Buying is a permission too: a customer organization's owner grants ``buyer``
# to the members (and so the keys they mint) that may send inference requests
# the organization pays for. A key acts with its creator's authority, so a key
# minted by a member without the role is refused 403 at accept.
BUYER_ROLE = "buyer"

# Opening an issue — disputing a sale, a batch or a line of a statement — is
# a permission the buying and the reporting roles carry: the people who spend
# the organization's money and the people who state what it sold.
PERM_DISPUTE = "issue.open"

# Registering the organization's client applications and binding its keys
# to them decides how its traffic is attributed: the buying role's, the
# people who mint the keys that send it.
PERM_MANAGE_APPS = "clientapp.manage"

# Reading the organization's own analytics (services.marketplace.
# analytics_customer) is the buying role's — the people who spend the money
# see what it bought — and the analyst role's, which carries nothing else.
register_org_role(
    BUYER_ROLE,
    rank=25,
    permissions=(
        PERM_ACCEPT,
        PERM_DISPUTE,
        PERM_MANAGE_APPS,
        PERM_VIEW_ANALYTICS,
        PERM_ROUTING,
    ),
)
register_org_role(ANALYST_ROLE, rank=15, permissions=(PERM_VIEW_ANALYTICS,))

# How much a principal may bid (services.marketplace.bids: the spend ceilings
# per role, key and app) is the organization's spend authority, set by its
# billing administrators — a role of its own, conferred by an admin or owner.
BILLING_ADMIN_ROLE = "billing_admin"
register_org_role(BILLING_ADMIN_ROLE, rank=40, permissions=(PERM_CEILINGS,))

# A provider's own usage numbers come from its billing system, through a key
# minted by a member holding ``reporter`` in the PROVIDER's organization: the
# permission says the organization may report, and the ingest verb holds it to
# requests sold on its own listings (another provider's request is the 404 of
# one that does not exist).
REPORTER_ROLE = "reporter"
PERM_REPORT = "usage.report"

register_org_role(REPORTER_ROLE, rank=20, permissions=(PERM_REPORT, PERM_DISPUTE))

# Usage is reported by the platform's router, never by a customer or a
# provider key: a platform permission, held through the ``market_router``
# group by the router's account (the seed makes it). A key carries no
# platform-global permission, so no key passes this.
ROUTER_GROUP = "market_router"
PERM_INGEST = "usage.ingest"

# Contracts are the platform's terms, signed by the operator: a platform
# permission (the superuser holds every one), never an organization role — no
# provider or customer signs its own take.
PERM_SIGN = "contract.sign"

# A promotion the platform funds spends the platform's money: a platform
# permission (the superuser holds every one), never an organization role. A
# provider funds its own promotions with the publisher role.
PERM_FUND_PROMOTIONS = "promotion.fund"

# The quarantine of unknown metric codes is the operator's to read: a platform
# permission (the superuser holds every one), never an organization role.
PERM_REVIEW_METRICS = "metric.review"

# Mapping a quarantined code into the catalog re-rates every request whose
# usage carried it (on each one's frozen card): the operator's decision, a
# platform permission apart from reading the quarantine.
PERM_MAP_METRICS = "metric.map"

# An issue (a provider report that came after a request's usage was final) is
# decided by the operator: accepting it re-rates the request, so it is a
# platform permission, never an organization role — neither party decides its
# own dispute.
PERM_RESOLVE_ISSUES = "issue.resolve"

# Pausing, suspending or reinstating a provider takes every one of its offers
# off (or back onto) the routes: the operator's decision, a platform
# permission, never an organization role — no provider moves its own state.
PERM_PROVIDER_STATE = "provider.state"

# A listing goes on sale when the operator approves it (a provider submits
# its draft for review and never activates it itself): a platform
# permission, never an organization role.
PERM_REVIEW_LISTINGS = "listing.review"

# Closing a settlement period issues every party's statement for it and
# moves the providers' dispute reserves: the operator's, a platform
# permission — no party closes its own books.
PERM_CLOSE_PERIODS = "settlement.close"

# How much of a quota pool an organization may hold in flight is the
# operator's grant: a platform permission, never an organization role — no
# customer raises its own limit.
PERM_GRANT_QUOTA = "quota.grant"

# The service's /metrics exposition counts what is sold, refused and disputed
# across every organization: the operator's read, a platform permission.
PERM_READ_METRICS = "telemetry.read"

# One organization per account, joined by invitation: a person acts for the
# provider or the customer that employs them, never for both, so a publisher's
# active organization is never a customer's by accident.
POLICY = OrgPolicy.preset(
    OrgShape.for_membership("single"),
    signup=SignupMode.INVITE,
    personal_org=False,
    require_org=False,
)

# One plan for every organization in step 1: seats unlimited, no metered cap.
# What a customer pays is priced by the offers' rate cards, never by a plan;
# how much it may use at once is a quota plan the operator grants
# (services.marketplace.quotas), not an organization plan.
PLANS = PlanRegistry()
PLANS.register(
    Plan(name="marketplace", seats=0, entitlements=frozenset()), default=True
)

# ── App ──────────────────────────────────────────────────────────────────────

_APP_DIR = Path(__file__).resolve().parent

app = HyperApp(
    title="Marketplace",
    database=get_setting("DATABASE_URL"),
    templates=str(_APP_DIR / "templates"),
    static=str(_APP_DIR / "static"),
    debug=get_setting("DEBUG"),
)

# The browser profile: a session-cookie write carries the CSRF token (a portal
# form's ``_csrf_token`` field, a script's header); a machine caller presenting
# only its organization key is not checked. A peer router's wake is no
# session write: it is a JWS the peer signed, which a cross-site forger cannot
# make, so its one path is exempt by name.
auth = SessionAuth.from_settings()
use_web_stack(
    app,
    WebProfile.BROWSER,
    session=auth,
    csrf_exempt_paths=frozenset({WAKE_PATH, RECEIPTS_PATH}),
)

admin = HyperAdmin(app, prefix="/admin", title="Marketplace Admin")

# The service's counters and gauges (services.marketplace.observability) join
# the platform's at /metrics when TELEMETRY_ENABLED is set — the operator's
# read (PERM_READ_METRICS): the business counters say how much is sold,
# refused and disputed, which is no customer's or provider's to read.
_telemetry = configure_from_settings(app)
_scrape = None if _telemetry is None else _telemetry.prometheus_sink
if _scrape is not None:
    # The platform's one /metrics: the scrape token, or a signed-in operator
    # holding the metrics permission (an account, or its key).
    app.mount_metrics(_scrape.handler, permission=PERM_READ_METRICS)


engine = MeterEngine(app.db)

orgs = install_organizations(
    app,
    policy=POLICY,
    plans=PLANS,
    api_key_model=OrgAPIKey,
    meter_engine=engine,
    admin=admin,
    routes_prefix="/api",
)

# The portal's flash messages: a form's outcome shown on the page it lands on,
# spent by the page that shows it. Inside every identity establisher (the
# session, and the organization-key reader the installation registered).
app.use(MessageMiddleware())


async def catalog_dimensions() -> tuple[DimensionSpec, ...]:
    """The usage meter's dimensions: every quantity of the metric catalog
    that a customer may be shown (not the router's internal processing),
    each its platform adapter's dimension (a counter of the metric's
    canonical quantity), by code."""
    rows = (
        await MetricDefinition.objects.filter(kind=MetricKind.QUANTITY)
        .order_by("code")
        .all()
    )
    return tuple(
        metric_adapter(m).dimension_spec()
        for m in rows
        if m.direction is not MetricDirection.INTERNAL
    )


@app.on_startup
async def _declare_meters() -> None:
    """Declare the marketplace's usage meter, whose dimensions are the
    catalog's quantities — input and output tokens among them, like every
    other metric — declared here from the catalog as it stands, and added on
    the record path for a code the catalog gains later
    (``MeterEngine.add_dimensions``)."""
    await engine.define_meter(
        USAGE_METER,
        list(await catalog_dimensions()),
        description="Marketplace usage, every catalog metric, per customer "
        "organization",
    )


# Rating runs off the ingest path, on a job queue whose rows are in
# PostgreSQL: the job row is written in the ingest transaction (the client
# enqueues on the caller's transaction), so usage that committed always has
# its rating coming, across restarts and processes. The rater is idempotent
# (a rating per usage record), so a retried or reclaimed job writes once --
# Job.idempotent's default. The workers run in this process, and so do the
# monitor's sweeps that recover a job another process was running when it died.
RATING_QUEUE = JobQueue(app.db, name="marketplace.rating")
#: Attempts per rating job before it is dead-lettered.
RATING_MAX_ATTEMPTS = 5


class RateRequest(Job):
    """Rate one request's current usage against its frozen card. A refusal
    the frozen terms will always give is held as an issue for the operator
    (:func:`~services.marketplace.reports.rate_or_hold`) and the job
    succeeds; only a transient failure is retried."""

    async def task(self, request_id: int) -> None:
        await rate_or_hold(request_id, db=app.db)


# Webhook deliveries (a batch job's settlement, announced to the customer's
# endpoints) are attempts on a queue of their own, so a slow receiver never
# holds up rating; the outbox row and its job commit with the settlement.
WEBHOOK_QUEUE = JobQueue(app.db, name="marketplace.webhooks")
install_webhooks(WEBHOOK_QUEUE)
# spot.price_moved is judged after each tick commits, from the tick table:
# its idle workers fold the ticks since the watermark every few seconds.
install_price_moves(WEBHOOK_QUEUE)


async def enqueue_rating(request_id: int) -> None:
    """Enqueue the rater for ``request_id`` in the caller's transaction."""
    await RATING_QUEUE.enqueue(
        RateRequest,
        tenant=None,
        max_attempts=RATING_MAX_ATTEMPTS,
        request_id=request_id,
    )


class RemapIncomplete(RuntimeError):
    """A run of a mapping's re-rating left requests it could not decide; the
    task is retried (every decided request is decided once, so a retry
    reaches only the rest)."""


class RemapMetric(Job):
    """Re-rate the requests a metric mapping reaches, on their frozen cards
    (:func:`~services.marketplace.reports.remap_requests`), from ``after``
    on. A run that spent its budget hands the rest to a continuation; one
    that could not decide a request raises, so the queue retries it."""

    async def task(self, mapping_id: int, after: int) -> None:
        run = await remap_requests(
            mapping_id,
            after=after,
            enqueue_rating=enqueue_rating,
            engine=engine,
            db=app.db,
        )
        if run.after is not None:
            await _enqueue_remap_from(mapping_id, run.after)
        if run.failed:
            raise RemapIncomplete(
                f"mapping {mapping_id}: {len(run.failed)} request(s) not decided yet"
            )


async def _enqueue_remap_from(mapping_id: int, after: int) -> None:
    await RATING_QUEUE.enqueue(
        RemapMetric,
        tenant=None,
        max_attempts=RATING_MAX_ATTEMPTS,
        mapping_id=mapping_id,
        after=after,
    )


async def enqueue_remap(mapping_id: int) -> None:
    """Enqueue a mapping's re-rating in the caller's transaction (the one
    that makes the mapping)."""
    await _enqueue_remap_from(mapping_id, 0)


async def finalize_sweep() -> int:
    """The settlement clock's job: expire every batch item whose window ended
    with no usage and fail every request answered in the call that was never
    reported by its deadline (both billed nothing, their places in flight
    freed), then make final the usage of every request whose report deadline
    has passed; the number of requests finalized."""
    await expire_due_items(db=app.db)
    await fail_timed_out(db=app.db)
    run = await finalize_due_usage(engine=engine, db=app.db)
    # The issues' SLA timer rides the same tick: an issue no one answered by
    # its deadline goes to the operator.
    await escalate_overdue(db=app.db)
    # A day window reads a grant's minute counts of the last day only.
    await prune_quota_minutes(utc_now(), app.db)
    return run.finalized


# The market's sweeps: schedules on this job queue, each a row in
# jorb_schedule fired once per tick across every server process, each firing
# a durable job. A schedule's name is its identity,
# so it is literal. The finalize job runs every minute.
_SWEEPS = JobQueue(app.db, name="marketplace.sweeps")
_SWEEPS.schedule(finalize_sweep, cron="* * * * *", name="marketplace.finalize_usage")


async def analytics_rollup() -> None:
    """Fold the attempt facts and ledger lines not folded yet into the
    analytics rollups (:mod:`services.marketplace.rollups`)."""
    await run_rollup(app.db)


# The rollup job is another minute's schedule (once per minute cluster-wide;
# its transactions also serialise on the rollup table's key), and one
# retention sweep expires what every declared table no longer keeps — the
# attempt facts after 35 days, rollup rows per bucket.
_SWEEPS.schedule(
    analytics_rollup, cron="* * * * *", name="marketplace.analytics_rollup"
)
add_retention_sweep(_SWEEPS)


async def spot_ticks() -> int:
    """Post the ticks schedule and formula offers call for now
    (:func:`~services.marketplace.spot_jobs.run_spot_jobs`); how many."""
    return (await run_spot_jobs(app.db)).posted


# Schedule and formula spot prices are a minute's schedule too: once per minute
# across every process, each offer's tick decided and posted under its own
# spot lock (a retried or doubled run posts nothing twice — keys are the
# instant or period the tick is for).
_SWEEPS.schedule(spot_ticks, cron="* * * * *", name="marketplace.spot_ticks")


IRX_JOBS = "MARKETPLACE_IRX_JOBS"
register_setting(
    SettingDefinition(
        name=IRX_JOBS,
        type=bool,
        default=True,
        description="whether this process runs the federation's scheduled "
        "passes (exports, imports, receipts, identities, reconcile) and pulls "
        "a peer on its wake; off where those runs are driven elsewhere — a "
        "dedicated process, or a test that drives each step itself",
    )
)
# Read once at import: the schedule below is built from it.
_IRX_JOBS_ON = bool(get_setting(IRX_JOBS))


async def irx_identities() -> int:
    """Fetch and verify again every peer's identity grown older than
    ``IRX_IDENTITY_MAX_AGE_SECONDS`` (:func:`~services.marketplace.
    federation.peers.refresh_due`); how many."""
    return await refresh_due(app.db)


# Peers' identity documents are refreshed on their schedule: rotations
# and revocations a peer publishes reach this router within the max age.
if _IRX_JOBS_ON:
    _SWEEPS.schedule(
        irx_identities, cron="*/5 * * * *", name="marketplace.irx_identities"
    )


async def irx_exports() -> int:
    """Diff every feed in force against what it carries and append the
    upserts and withdrawals (:func:`~services.marketplace.federation.
    export.run_exports`), then wake the readers of the feeds that moved
    (:func:`~services.marketplace.federation.wake.send_wakes`); how many
    entries."""
    run = await run_exports(app.db)
    await send_wakes(run.moved, app.db)
    return run.upserts + run.withdrawals


# The export is a minute's schedule too: each feed's ledger is written under
# the feed's own lock, so a doubled run writes nothing twice.
if _IRX_JOBS_ON:
    _SWEEPS.schedule(irx_exports, cron="* * * * *", name="marketplace.irx_exports")


async def irx_imports() -> int:
    """Take every imported peer's feed past its cursor and expire imports
    past their end (:func:`~services.marketplace.federation.imports.
    run_imports`); how many events."""
    await prune_inbound(app.db)
    return (await run_imports(app.db)).events


# Each peer's events are taken under the peer's lock, cursor and import in
# one transaction: a doubled run takes nothing twice.
if _IRX_JOBS_ON:
    _SWEEPS.schedule(irx_imports, cron="* * * * *", name="marketplace.irx_imports")


class IrxPull(Job):
    """One peer's feed pulled now — a wake's (:func:`~services.marketplace.
    federation.imports.pull_one`); how many events. Queued by a peer's wake;
    the pull takes the peer's lock per event, so a wake's pull and the
    minute's never take one event twice."""

    async def task(self, peer_id: int) -> int:
        return await pull_one(peer_id, app.db)


async def queue_irx_pull(peer_id: int) -> bool:
    """Queue a pull of ``peer_id`` (a wake's); whether one was — none where
    the federation's runs are driven elsewhere (:data:`IRX_JOBS`)."""
    if not _IRX_JOBS_ON:
        return False
    await _SWEEPS.enqueue(IrxPull, tenant=None, peer_id=peer_id)
    return True


async def irx_receipts() -> int:
    """Push a final usage receipt to every peer whose forwarded request's
    final usage differs from what it was sent
    (:func:`~services.marketplace.federation.receipts.push_final_receipts`)."""
    return await push_final_receipts(app.db)


# Each push records what the peer received: a doubled run sends nothing twice.
if _IRX_JOBS_ON:
    _SWEEPS.schedule(irx_receipts, cron="* * * * *", name="marketplace.irx_receipts")


async def irx_reconcile() -> int:
    """Reconcile the latest closed period with every peer imported from
    (:func:`~services.marketplace.federation.statements.
    reconcile_last_closed`); how many periods were."""
    return await reconcile_last_closed(app.db)


# A reconciliation replaces the period's findings whole: a doubled run
# writes the same findings.
if _IRX_JOBS_ON:
    _SWEEPS.schedule(irx_reconcile, cron="30 4 * * *", name="marketplace.irx_reconcile")


async def irx_exports_full() -> int:
    """The hourly full export pass — every feed, every model — the safety
    net under the change-driven one; how many entries."""
    run = await run_exports(app.db, full=True)
    return run.upserts + run.withdrawals


if _IRX_JOBS_ON:
    _SWEEPS.schedule(
        irx_exports_full, cron="17 * * * *", name="marketplace.irx_exports_full"
    )


async def spot_price_moves() -> int:
    """Fold the ticks committed since the price-moved watermark into
    ``spot.price_moved`` events (:func:`~services.marketplace.spot_notify.
    announce_ticks`) — the backstop of the webhook queue's idle fold; how
    many."""
    return (await announce_ticks(app.db)).emitted


_SWEEPS.schedule(
    spot_price_moves, cron="* * * * *", name="marketplace.spot_price_moves"
)


async def spot_daily() -> int:
    """Summarise ended days of spot asks per offer
    (:func:`~services.marketplace.spot_market.compact_days`); how many."""
    return (await compact_days(app.db)).written


# The daily spot summaries (kept 3 years, the public history of a posted
# price) are written from the ticks long before the ticks' 90-day sweep.
_SWEEPS.schedule(spot_daily, cron="* * * * *", name="marketplace.spot_daily")


async def attestation_lapse() -> int:
    """Replace every deployment policy whose verified claims lapsed by the
    same promise attested self, re-routing its listing
    (:func:`~services.marketplace.attributes.lapse_attestations`); how many."""
    return len((await lapse_attestations(app.db)).lapsed)


# A verified claim lapses at its instant, and routes as lapsed from that
# instant: each index row carries its lapse instant and the mask it lapses to
# (attribute_bits.row_mask). This sweep then records the lapse in the policy
# ledger (a new self-attested interval) and rebuilds the rows — a tidy-up,
# not something routing waits on.
_SWEEPS.schedule(
    attestation_lapse, cron="* * * * *", name="marketplace.attestation_lapse"
)


# The queues the market's work runs on, started with the app and reported
# on /ready under each queue's name, its halves as <queue>.workers and
# <queue>.housekeeping: a dead worker set rates, delivers and sweeps nothing,
# and a stopped housekeeping thread closes no settlement period, while every
# other probe stays green.
RATING_QUEUE.install(app)
WEBHOOK_QUEUE.install(app)
_SWEEPS.install(app)

# The attempt rows the router's timing blocks become: buffered on the request
# path, written by this process's own periodic flush (every process flushes
# what it buffered — never a tick claimed across processes), drained at
# shutdown.
TIMINGS.install(app)

# Every accept's route decision, the same way: appended on the request path,
# written by this process's own periodic flush, drained at shutdown.
DECISIONS.install(app)

# Every serving process routes, so every process keeps its own perf board,
# rebuilt from the market's minute cells every 15 s (one query).
install_perf_board(app, app.db)

# Every serving process runs the order book's job (services.marketplace.book):
# woken by LISTEN on the book's inputs channel, a poll every second as the
# backstop; two processes stepping one instrument serialize on its lock and
# the second stands down.
install_book(app, app.db)

# Every serving process LISTENs for market-watch stream notices and wakes the
# streams it serves (services.marketplace.book_stream): the ledger is the
# truth, the NOTIFY only a wake, and every heartbeat reads the ledger too.
install_watch_streams(app)

# A watch outlives the authority that placed it unless something says otherwise:
# the same lifecycle signals end the watches whose principal no longer stands
# (services.marketplace.book_watch.settle_watches; the book step asks the same
# question of every watch it is about to notify, as the backstop).
install_watch_signals()

# A resting bid outlives the authority that placed it unless something says
# otherwise: a key revoked, a membership ended or its roles changed, the
# organization taken out of service settle the organization's bids at once
# (services.marketplace.book_bids.settle_org; the job's judgement asks the
# same question of every bid it judges, as the backstop).
install_bid_signals()

# Every serving process reads the analytics lag from the job's cursors, so the
# gauge is true wherever a scrape lands (the job itself runs on one process a
# tick).
install_lag_readings(app, app.db)


# ── Bodies ───────────────────────────────────────────────────────────────────


class QuoteBody(BaseModel):
    model: str = VField(min_length=1, max_length=200)
    mode: str = VField(default="realtime", max_length=32)
    tier: str = VField(default="standard", max_length=32)
    at: datetime | None = None
    tokens_in: int = VField(ge=0, le=10_000_000)
    tokens_out: int = VField(ge=0, le=10_000_000)
    # Declared input facts (a matchable input metric code → its value): what
    # an offer's predicate, an access rule or an input price override may
    # match on.
    attributes: dict[str, str] = VField(default_factory=dict, max_length=32)
    # The buyer's billing currency: only offers priced in it are quoted.
    currency: str = VField(default="USD", min_length=3, max_length=3)
    # Declared input quantities beyond the token pair (a catalog quantity
    # known at accept — ``image_input``: 2): priced where the card sells them.
    quantities: dict[str, int] = VField(default_factory=dict, max_length=16)
    # The request's own routing policy (services.marketplace.routing's
    # language, OpenRouter's ``provider`` object) and the parameters its body
    # would use: the quote shows what an accept of it would be routed to.
    provider: dict[str, JSONValue] | None = None
    used_parameters: list[str] = VField(
        default_factory=list, max_length=USED_PARAMETERS_MAX
    )
    # A price lock beside every line priced at a spot ask: its price
    # guaranteed to this organization (and key) for the offer's lock TTL
    # (services.marketplace.price_locks). Only for a quote of now.
    lock: bool = False


class ListingBody(BaseModel):
    model: str = VField(min_length=1, max_length=200)
    display_name: str = VField(default="", max_length=200)
    provider_ref: str = VField(default="", max_length=200)


class ListingStateBody(BaseModel):
    """A provider's move of its listing, and — for a step of its review
    (submitted, withdrawn) — a note the operator reads."""

    state: str = VField(min_length=1, max_length=16)
    reason: str = VField(default="", max_length=500)


class ListingReviewBody(BaseModel):
    """The operator's decision on a listing in review: ``approve`` or
    ``reject`` — a rejection says why."""

    decision: str = VField(min_length=1, max_length=16)
    reason: str = VField(default="", max_length=500)


class ProviderStateBody(BaseModel):
    """The operator's move of a provider: active, paused or suspended."""

    state: str = VField(min_length=1, max_length=16)


class DeploymentBody(BaseModel):
    """Where a listing runs: a registered region's code (``GET
    /api/v1/regions``), the quantization it serves in (``unknown`` when not
    said) and its base URL."""

    region: str = VField(min_length=1, max_length=64)
    quantization: str = VField(default=Quantization.UNKNOWN.value, max_length=32)
    base_url: str = VField(default="", max_length=500)


class SpanBody(BaseModel):
    """A span of the local week: ``start_day start → end_day end``, or the same
    ``start → end`` on each of ``days`` (an end at or before the start ends the
    next day)."""

    days: list[str] = VField(default_factory=list, max_length=7)
    start_day: str = VField(default="", max_length=16)
    end_day: str = VField(default="", max_length=16)
    start: str = VField(min_length=4, max_length=5)
    end: str = VField(min_length=4, max_length=5)


class WindowBody(BaseModel):
    name: str = VField(min_length=1, max_length=100)
    zone: str = VField(min_length=1, max_length=64)
    spans: list[SpanBody] = VField(min_length=1, max_length=64)


class DaySpanBody(BaseModel):
    """A span of one local date's wall clock, ``HH:MM`` to ``HH:MM`` (``24:00``
    is the midnight that ends the date)."""

    start: str = VField(min_length=4, max_length=5)
    end: str = VField(min_length=4, max_length=5)


class WindowDayBody(BaseModel):
    """One window's exception on the date: ``closed`` (no spans), ``open_extra``
    (spans on top of its weekly pattern) or ``replace`` (exactly these
    spans)."""

    window_id: int = VField(ge=1, le=row_id_ceiling(PricingWindow))
    kind: str = VField(min_length=1, max_length=16)
    spans: list[DaySpanBody] = VField(default_factory=list, max_length=96)


class WindowDaysBody(BaseModel):
    """Dated exceptions on one local date (``YYYY-MM-DD``, in each window's
    zone), for one or more of the provider's windows together."""

    local_date: str = VField(min_length=10, max_length=10)
    windows: list[WindowDayBody] = VField(min_length=1, max_length=8)


class WindowDaysEndBody(BaseModel):
    """End the exceptions of these windows on one local date, together."""

    local_date: str = VField(min_length=10, max_length=10)
    window_ids: list[int] = VField(min_length=1, max_length=8)
    reason: str = VField(default="", max_length=500)


class OverrideBody(BaseModel):
    """A price under a predicate other than ``any``: where the predicate
    matches, it replaces the card's base price of ``metric`` for ``party`` —
    ``amount`` per ``per`` of the base price's unit, with its granularity
    (``per`` left out is the base price's own)."""

    predicate_id: int = VField(ge=1, le=row_id_ceiling(Predicate))
    metric: str = VField(min_length=1, max_length=100)
    amount: str = VField(min_length=1, max_length=64)
    per: int | None = VField(default=None, ge=1, le=1_000_000_000)
    party: str = VField(default="customer", max_length=16)


class GranularityBody(BaseModel):
    """How a request's measured quantity becomes a billable one before it is
    priced: whole ``increment`` s of ``unit`` (the price's unit when empty),
    rounded ``up`` (every started increment), ``down``, ``half_even`` or
    ``none``, never below ``minimum`` for a request that used any."""

    increment: str = VField(default="1", min_length=1, max_length=64)
    unit: str = VField(default="", max_length=32)
    minimum: str = VField(default="0", min_length=1, max_length=64)
    rounding: str = VField(default=Rounding.UP.value, max_length=16)


class MetricPriceBody(BaseModel):
    """One metric a card sells: ``amount`` per ``per`` ``unit`` for the
    customer (``"0"`` sells it free, stated; ``unit`` any registered unit of
    the metric's dimension — ``M_tokens``, ``min``, ``K_characters`` — the
    metric's canonical unit when empty), its ``granularity``, and — when the
    card states the provider's own list for it — ``provider_amount`` per the
    same."""

    metric: str = VField(min_length=1, max_length=100)
    amount: str = VField(min_length=1, max_length=64)
    per: int = VField(default=1, ge=1, le=1_000_000_000)
    unit: str = VField(default="", max_length=32)
    granularity: GranularityBody | None = None
    provider_amount: str = VField(default="", max_length=64)


class CardBody(BaseModel):
    name: str = VField(min_length=1, max_length=100)
    currency: str = VField(default="USD", min_length=3, max_length=3)
    window_id: int | None = VField(default=None, ge=1, le=row_id_ceiling(PricingWindow))
    # The metrics the card sells — input and output tokens like any other; a
    # billable metric a card does not name is not sold on it.
    prices: list[MetricPriceBody] = VField(min_length=1, max_length=32)
    overrides: list[OverrideBody] = VField(default_factory=list, max_length=16)
    # The price of one seat of the offer's deployment for one hour — on every
    # card of an offer in a mode that sells reserved capacity, on no other;
    # the provider's own seat-hour price beside it, under spread pricing.
    seat_hour: str = VField(default="", max_length=64)
    provider_seat_hour: str = VField(default="", max_length=64)


class OfferBody(BaseModel):
    listing_id: int = VField(ge=1, le=row_id_ceiling(Listing))
    mode: str = VField(min_length=1, max_length=32)
    tier: str = VField(min_length=1, max_length=32)
    # The offer's input predicate; none = ``any`` (every request for the key).
    predicate_id: int | None = VField(default=None, ge=1, le=row_id_ceiling(Predicate))
    deployment_id: int | None = VField(
        default=None, ge=1, le=row_id_ceiling(Deployment)
    )
    valid_from: datetime | None = None
    valid_until: datetime | None = None
    cards: list[CardBody] = VField(min_length=1, max_length=16)


class PredicateBody(BaseModel):
    """A predicate as its owner writes it: ``attributes`` maps a matchable
    metric code to the values it matches; the customer lists are
    organization ids; every field left out does not constrain."""

    code: str = VField(min_length=1, max_length=100)
    phase: str = VField(default="input", max_length=16)
    listing_id: int | None = VField(default=None, ge=1, le=row_id_ceiling(Listing))
    model: str = VField(default="", max_length=200)
    mode: str = VField(default="", max_length=32)
    tier: str = VField(default="", max_length=32)
    window_id: int | None = VField(default=None, ge=1, le=row_id_ceiling(PricingWindow))
    tokens_in_from: int | None = VField(default=None, ge=0, le=QUANTITY_MAX)
    tokens_in_until: int | None = VField(default=None, ge=0, le=QUANTITY_MAX)
    attributes: dict[str, list[str]] = VField(default_factory=dict, max_length=16)
    customer_allow: list[int] = VField(default_factory=list, max_length=256)
    customer_deny: list[int] = VField(default_factory=list, max_length=256)
    priority: int = VField(default=0, ge=-1000, le=1000)
    description: str = VField(default="", max_length=300)


class AccessBody(BaseModel):
    """An access rule for one offer: a predicate and what a match does."""

    predicate_id: int = VField(ge=1, le=row_id_ceiling(Predicate))
    effect: str = VField(default="allow", max_length=16)


class CloseBody(BaseModel):
    at: datetime | None = None
    reason: str = VField(default="", max_length=500)


class EndBody(BaseModel):
    """Why something that holds now ends now (recorded on the interval)."""

    reason: str = VField(default="", max_length=500)


class AcceptBody(BaseModel):
    """A request for inference: a catalog model, mode and tier, the input the
    caller declares, and the providers it will be routed to (empty = any)."""

    model: str = VField(min_length=1, max_length=200)
    mode: str = VField(default="realtime", max_length=32)
    tier: str = VField(default="standard", max_length=32)
    tokens_in: int = VField(ge=0, le=10_000_000)
    # The most output tokens; left out, a per-request bid derives on each
    # candidate the most its budget pays for (answered as ``max_tokens_out``,
    # sent upstream as ``max_tokens``) — without a bid, none are reserved.
    max_tokens_out: int | None = VField(default=None, ge=0, le=10_000_000)
    allow_providers: list[str] = VField(default_factory=list, max_length=16)
    attributes: dict[str, str] = VField(default_factory=dict, max_length=32)
    # The currency the organization is billed in: the request is routed only
    # to offers priced in it (prices in two currencies are never compared).
    currency: str = VField(default="USD", min_length=3, max_length=3)
    # Declared input quantities beyond the token pair (``image_input``: 2):
    # quoted where the card sells them, frozen on the snapshot as declared.
    quantities: dict[str, int] = VField(default_factory=dict, max_length=16)
    # The request's own routing policy — OpenRouter's ``provider`` object and
    # the marketplace's fields (services.marketplace.routing), folded onto the
    # organization's, app's and key's: it may narrow them, never widen — and
    # the parameters the request body uses (``require_parameters``).
    provider: dict[str, JSONValue] | None = None
    used_parameters: list[str] = VField(
        default_factory=list, max_length=USED_PARAMETERS_MAX
    )
    # A price lock a quote (``lock: true``) returned: the request is for its
    # offer at its locked spot price, refused 409 ``price_lock_invalid`` when
    # it cannot be honoured (services.marketplace.price_locks).
    price_lock: str | None = VField(default=None, max_length=MAX_LOCK_CHARS)


class ExplainBody(AcceptBody):
    """An accept's body, explained instead of accepted — and, optionally,
    the sort ``seed`` to draw the default sort from (16 hex digits, as a
    route decision and ``X-Route-Explain`` report it): a past accept's seed
    reproduces its order exactly; none shows the price order."""

    seed: str | None = VField(default=None, min_length=16, max_length=16)


class BatchItemBody(BaseModel):
    """One item of a batch: the caller's id for it and the input it declares."""

    custom_id: str = VField(min_length=1, max_length=MAX_CUSTOM_ID)
    tokens_in: int = VField(ge=0, le=10_000_000)
    max_tokens_out: int = VField(default=0, ge=0, le=10_000_000)
    # Declared input quantities beyond the token pair, as an accept declares
    # them (``images_in``: 2): quoted and frozen on the item's snapshot.
    quantities: dict[str, int] = VField(default_factory=dict, max_length=16)


class BatchBody(BaseModel):
    """A batch: a catalog model in a batch mode and a tier, its items, the
    input facts every item declares, the providers it will be routed to
    (empty = any) and the currency it is billed in."""

    model: str = VField(min_length=1, max_length=200)
    mode: str = VField(default="batch", max_length=32)
    tier: str = VField(default="standard", max_length=32)
    items: list[BatchItemBody] = VField(min_length=1, max_length=MAX_BATCH_ITEMS)
    allow_providers: list[str] = VField(default_factory=list, max_length=16)
    attributes: dict[str, str] = VField(default_factory=dict, max_length=32)
    currency: str = VField(default="USD", min_length=3, max_length=3)
    # The batch's own routing policy and the parameters its items' bodies use —
    # as an accept's (``AcceptBody.provider`` / ``used_parameters``).
    provider: dict[str, JSONValue] | None = None
    used_parameters: list[str] = VField(
        default_factory=list, max_length=USED_PARAMETERS_MAX
    )


class QuotaPlanBody(BaseModel):
    """A quota plan: its name and at least one limit (``null`` = no limit of
    that kind)."""

    name: str = VField(min_length=1, max_length=64)
    max_in_flight: int | None = VField(default=None, ge=0, le=QUANTITY_MAX)
    requests_per_minute: int | None = VField(default=None, ge=0, le=QUANTITY_MAX)
    tokens_per_minute: int | None = VField(default=None, ge=0, le=QUANTITY_MAX)
    requests_per_day: int | None = VField(default=None, ge=0, le=QUANTITY_MAX)


class QuotaGrantBody(BaseModel):
    """A quota grant: the organization, the plan put in force, a mode (the
    grant is for the pool it draws from) and what it narrows to — one of the
    organization's keys, one listing, one offer (none = the whole pool)."""

    org_id: int = VField(ge=1, le=row_id_ceiling(Organization))
    plan: str = VField(min_length=1, max_length=64)
    mode: str = VField(min_length=1, max_length=32)
    key_id: int | None = VField(default=None, ge=1, le=row_id_ceiling(OrgAPIKey))
    listing_id: int | None = VField(default=None, ge=1, le=row_id_ceiling(Listing))
    offer_id: int | None = VField(default=None, ge=1, le=row_id_ceiling(Offer))


class CapacityBody(BaseModel):
    """How many requests a deployment serves at once (only ever grows)."""

    seats: int = VField(ge=1, le=MAX_SEATS)


class ReservationBody(BaseModel):
    """A reservation: the offer (in the catalog key it is sold under), how
    many seats of its deployment, for how many whole hours from now, billed in
    ``currency`` — and, optionally, the seat-hour price the caller expects
    (a decimal string; 409 when the price in force at the start differs)."""

    model: str = VField(min_length=1, max_length=200)
    mode: str = VField(default="reserved", max_length=32)
    tier: str = VField(default="standard", max_length=32)
    offer_id: int = VField(ge=1, le=row_id_ceiling(Offer))
    seats: int = VField(ge=1, le=MAX_SEATS)
    hours: int = VField(ge=1, le=MAX_TERM_HOURS)
    currency: str = VField(default="USD", min_length=3, max_length=3)
    seat_hour_price: str | None = VField(default=None, max_length=64)


class ContractBody(BaseModel):
    """A contract version: its kind, the parties the kind names, the take in
    basis points (null = spread pricing) and when it starts (now)."""

    kind: str = VField(min_length=1, max_length=32)
    take_bps: int | None = VField(default=None, ge=0, le=10_000)
    provider_id: int | None = VField(default=None, ge=1, le=row_id_ceiling(Provider))
    listing_id: int | None = VField(default=None, ge=1, le=row_id_ceiling(Listing))
    customer_org_id: int | None = VField(
        default=None, ge=1, le=row_id_ceiling(Organization)
    )
    valid_from: datetime | None = None
    # How long after accept a provider report still supersedes provisional
    # usage; the platform's default (24 hours) when left out.
    report_deadline_seconds: int | None = VField(
        default=None,
        ge=int(MIN_REPORT_DEADLINE.total_seconds()),
        le=int(MAX_REPORT_DEADLINE.total_seconds()),
    )
    # What the take is a share of: "list" or "discounted" (the default).
    take_base: str = VField(default=TakeBase.DISCOUNTED.value, max_length=16)
    # A discount the terms give the customer, each share funded by its party.
    provider_funding_bps: int = VField(default=0, ge=0, le=10_000)
    platform_funding_bps: int = VField(default=0, ge=0, le=10_000)
    # The dispute reserve: this share of what the provider is owed under the
    # contract in a settlement period is held back at the period's close.
    reserve_bps: int = VField(default=0, ge=0, le=10_000)
    # Whether the provider honours capped bids under these terms (a capped
    # request's excess over its bid is a line the provider funds); offers
    # under terms without it are never candidates for a capped bid.
    honours_bid_cap: bool = False


class PromotionBody(BaseModel):
    """A promotion: a code, a percent (``percent_bps``) or a fixed
    ``amount`` per ``per`` ``unit`` of ``dimension`` — a billable catalog
    metric, ``unit`` any registered unit of its dimension (its canonical unit
    when empty); a percent one naming no dimension discounts every metric the
    sale's card sells — its scope (an offer, a listing and/or a customer
    organization), an optional predicate, whether it stacks, and its span
    (``valid_from`` now, ``valid_until`` open)."""

    code: str = VField(min_length=1, max_length=64)
    kind: str = VField(min_length=1, max_length=16)
    percent_bps: int | None = VField(default=None, ge=1, le=10_000)
    amount: str | None = VField(default=None, max_length=40)
    per: int = VField(default=1, ge=1, le=1_000_000_000)
    unit: str = VField(default="", max_length=32)
    dimension: str | None = VField(default=None, max_length=100)
    offer_id: int | None = VField(default=None, ge=1, le=row_id_ceiling(Offer))
    listing_id: int | None = VField(default=None, ge=1, le=row_id_ceiling(Listing))
    customer_org_id: int | None = VField(
        default=None, ge=1, le=row_id_ceiling(Organization)
    )
    predicate_id: int | None = VField(default=None, ge=1, le=row_id_ceiling(Predicate))
    exclusive: bool = False
    priority: int = VField(default=0, ge=-MAX_PRIORITY, le=MAX_PRIORITY)
    valid_from: datetime | None = None
    valid_until: datetime | None = None
    description: str = VField(default="", max_length=300)


class WebhookBody(BaseModel):
    """A webhook endpoint the organization registers: the URL events are
    POSTed to and the event types it wants (empty = every one the marketplace
    announces)."""

    url: str = VField(min_length=1, max_length=2048)
    event_types: list[str] = VField(default_factory=list, max_length=16)
    description: str = VField(default="", max_length=200)


class WebhookActiveBody(BaseModel):
    """Switch a webhook endpoint on or off."""

    active: bool


class ProviderReportBody(BaseModel):
    """A provider's own report of one request's usage, from its billing
    system: ``generation_id`` is its id for the report (the idempotency key);
    ``metrics`` (each in its metric's reporting unit, or the unit ``units``
    names for it) and ``facts`` by metric code, as the router reports them."""

    request_id: str = VField(min_length=1, max_length=40)
    generation_id: str = VField(min_length=1, max_length=150)
    metrics: dict[str, int] = VField(default_factory=dict, max_length=64)
    units: dict[str, str] = VField(default_factory=dict, max_length=64)
    facts: dict[str, str] = VField(default_factory=dict, max_length=64)
    occurred_at: datetime | None = None


class IssueDecisionBody(BaseModel):
    """Why the operator decided an issue as it did — and, for an acceptance,
    what it does: ``metrics`` (corrected usage of a request, re-rated) and/or
    ``credit`` (an exact amount, funded by ``funded_by``: ``platform`` or
    ``provider``)."""

    note: str = VField(default="", max_length=500)
    metrics: dict[str, int] | None = VField(default=None, max_length=32)
    units: dict[str, str] = VField(default_factory=dict, max_length=32)
    credit: str | None = VField(default=None, max_length=60)
    funded_by: str = VField(default=FundedBy.PLATFORM.value, max_length=16)


class NewMetricBody(BaseModel):
    """A quarantined code added to the catalog as a quantity of its own."""

    direction: str = VField(min_length=1, max_length=16)
    unit: str = VField(min_length=1, max_length=32)
    billable: bool = True
    description: str = VField(default="", max_length=300)


class MetricMapBody(BaseModel):
    """The operator's mapping of a quarantined quantity code into the
    catalog: ``metric_code`` — the catalog metric it means — or ``define`` —
    the code as a metric of its own; one of the two."""

    code: str = VField(min_length=1, max_length=100)
    metric_code: str | None = VField(default=None, max_length=100)
    define: NewMetricBody | None = None
    note: str = VField(default="", max_length=500)


class IssueOpenBody(BaseModel):
    """An issue a party opens: what it is about (``subject`` = ``request``,
    ``job`` or ``statement_line``, and its ``id`` — a request's or job's id,
    a statement line's number), its ``kind``, what is wrong, and the credit
    asked for (an exact amount, optional)."""

    subject: str = VField(min_length=1, max_length=20)
    id: str = VField(min_length=1, max_length=64)
    kind: str = VField(min_length=1, max_length=32)
    detail: str = VField(min_length=1, max_length=500)
    amount_claimed: str | None = VField(default=None, max_length=60)


class IssueNoteBody(BaseModel):
    """An answer to an issue, or why it is withdrawn."""

    note: str = VField(default="", max_length=500)


class PeriodCloseBody(BaseModel):
    """A settlement period to close: ``period`` as ``YYYY-MM`` and its
    ``currency``."""

    period: str = VField(min_length=7, max_length=7)
    currency: str = VField(default="USD", min_length=3, max_length=3)


class AttemptTimingBody(BaseModel):
    """How one dispatch attempt performed, as the router measured it on its
    own monotonic clock: durations in integer microseconds, each bounded by
    an hour (services.marketplace.analytics). ``itl`` is the attempt's
    inter-token gaps as a base64 exponential histogram (hyperdjango.sketch
    LATENCY_US), streamed attempts only."""

    attempt_no: int = VField(ge=1, le=MAX_ATTEMPT_NO)
    outcome: str = VField(min_length=1, max_length=16)
    error_class: str = VField(default="none", max_length=32)
    upstream_status: int | None = VField(default=None, ge=100, le=599)
    streamed: bool = False
    queue_us: int = VField(ge=0, le=MAX_US)
    route_us: int = VField(ge=0, le=MAX_US)
    ttfb_us: int | None = VField(default=None, ge=0, le=MAX_US)
    ttft_us: int | None = VField(default=None, ge=0, le=MAX_US)
    ttft_content_us: int | None = VField(default=None, ge=0, le=MAX_US)
    e2e_us: int | None = VField(default=None, ge=0, le=MAX_US)
    client_e2e_us: int | None = VField(default=None, ge=0, le=MAX_US)
    client_cancelled: bool = False
    itl: str | None = VField(default=None, max_length=ITL_B64_MAX)
    provider_claimed_ttft_us: int | None = VField(default=None, ge=0, le=MAX_US)


class CancelRequestBody(BaseModel):
    """The router's report that a request was cancelled, and — optionally —
    the timing of the attempt that was cancelled (its ``outcome`` is
    ``cancelled``, its ``error_class`` ``client_cancel``)."""

    attempt: AttemptTimingBody | None = None


class FailRequestBody(BaseModel):
    """The router's report that a request failed in flight with nothing to
    fall back to: the error class it failed by (the request's
    ``error_code``) and — optionally — the failed attempt's timing (its
    ``error_class`` the same, its ``outcome`` not ``succeeded``)."""

    error_class: str = VField(min_length=1, max_length=32)
    attempt: AttemptTimingBody | None = None


class UsageBody(BaseModel):
    """One usage report from the router: an estimate or the stream trailer.
    ``metrics`` are quantities by metric code — each in its metric's
    reporting unit (``request_duration`` in ms, audio in s), or in the unit
    ``units`` names for it (``{"audio_out_duration": "ms"}``) — ``facts``
    output facts (``finish_reason``…) by metric code; codes the metric
    catalog does not know are quarantined, never refused. A trailer may
    carry the attempt's ``attempt`` timing block — telemetry, never part of
    the report's idempotency."""

    source: str = VField(min_length=1, max_length=32)
    metrics: dict[str, int] = VField(default_factory=dict, max_length=64)
    units: dict[str, str] = VField(default_factory=dict, max_length=64)
    facts: dict[str, str] = VField(default_factory=dict, max_length=64)
    occurred_at: datetime | None = None
    attempt: AttemptTimingBody | None = None


class ClientAppBody(BaseModel):
    """An application of the organization: the slug requests name it by
    (``X-Client-App``), its display name, its https origin (matched against
    a browser request's Referer; empty for none) and whether a public
    leaderboard may show it by name."""

    slug: str = VField(min_length=1, max_length=64)
    display_name: str = VField(min_length=1, max_length=120)
    origin: str = VField(default="", max_length=255)
    public: bool = False


class ClientAppRenameBody(BaseModel):
    display_name: str = VField(min_length=1, max_length=120)


class KeyBindingBody(BaseModel):
    """An organization key, by the id the organization's key API names it
    with (``/api/orgs/{slug}/keys``)."""

    key: int = VField(ge=1, le=row_id_ceiling(OrgAPIKey))


# ── Helpers ──────────────────────────────────────────────────────────────────


def _aware(value: datetime | None, what: str) -> datetime | None:
    """An instant as the caller sent it, as the platform's UTC instant
    (:func:`hyperdjango.civil.utc_instant`, the one owner of instants) —
    refused 400, by its message, when it names no zone or falls outside the
    calendar."""
    if value is None:
        return None
    try:
        return utc_instant(value, what)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


def _instant(request) -> datetime:
    """The ``at`` query parameter as an instant, or now."""
    raw = request.query("at")
    if not raw:
        return utc_now()
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        raise HTTPException(400, "at must be an ISO 8601 instant") from None
    aware = _aware(parsed, "at")
    return aware if aware is not None else utc_now()


async def _acting_provider(*, selling: bool = True) -> Provider:
    """The provider the request's organization is — or a 403. ``selling``
    False for settling what was already sold (a paused or suspended provider
    still reports usage and reads its payable, and its own catalog)."""
    return await provider_for_org(require_org_id(), selling=selling)


def _row_id(value: int, model: type, what: str) -> int:
    """A row id from the path, or the 404 of a row that cannot exist: an id
    past what ``model``'s key holds names nothing (the database would refuse
    the comparison as out of range)."""
    if not 0 < value <= row_id_ceiling(model):
        raise HTTPException(404, f"{what} {value} does not exist")
    return value


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


def _offer_json(
    offer: Offer | OfferIndex, cards: list[dict[str, JSONValue]]
) -> dict[str, JSONValue]:
    offer_id = offer.id if isinstance(offer, Offer) else offer.offer_id
    return {
        "id": offer_id,
        "listing_id": offer.listing_id,
        "mode_id": offer.mode_id,
        "tier_id": offer.tier_id,
        "predicate_id": offer.predicate_id,
        "deployment_id": offer.deployment_id,
        "valid_from": _iso(offer.valid_from),
        "valid_until": _iso(offer.valid_until),
        "cards": cards,
    }


async def _viewer_provider_id() -> int | None:
    """The provider the acting organization is, if it is one."""
    provider = await Provider.objects.filter(org_id=require_org_id()).first()
    return None if provider is None else provider.id


async def _disclosed(rows: list[OfferIndex], at: datetime) -> list[OfferIndex]:
    """The index rows the acting organization may know of at ``at`` — the one
    disclosure rule over the access rules in force then."""
    if not rows:
        return rows
    rules = await rules_in_force([row.offer_id for row in rows], at)
    org_id = require_org_id()
    viewer = await _viewer_provider_id()
    return [
        row
        for row in rows
        if disclosed_to(rules.get(row.offer_id, ()), org_id, row.provider_id, viewer)
    ]


async def _provider_slugs(ids: set[int]) -> dict[int, str]:
    if not ids:
        return {}
    rows = await Provider.objects.filter(id__in=sorted(ids)).all()
    return {p.id: p.slug for p in rows}


def _optional_amount(label: str, raw: str) -> Decimal | None:
    """An amount the body may leave empty."""
    return parse_amount(label, raw) if raw else None


def _override(body: OverrideBody) -> OverrideSpec:
    """An override body as the publish verb's spec, its party and amount
    refused by name."""
    try:
        party = PriceParty(body.party)
    except ValueError:
        valid = ", ".join(p.value for p in PriceParty)
        raise HTTPException(400, f"party must be one of {valid}") from None
    return OverrideSpec(
        predicate_id=body.predicate_id,
        metric=body.metric,
        amount=parse_amount("override amount", body.amount),
        party=party,
        per=None if body.per is None else Decimal(body.per),
    )


def _granularity(label: str, body: GranularityBody | None) -> Granularity | None:
    """A price's granularity body as the platform's
    :class:`~hyperdjango.units.Granularity` — per use (each request) — its
    amounts exact and its rounding refused by name."""
    if body is None:
        return None
    try:
        return Granularity(
            parse_amount(f"{label} granularity increment", body.increment),
            body.unit,
            parse_amount(f"{label} granularity minimum", body.minimum),
            _enum_value(Rounding, body.rounding, f"{label} granularity rounding"),
            GranularityScope.USE,
        )
    except UnitError as exc:
        raise HTTPException(400, f"{label}: {exc}") from None


def _metric_price(body: MetricPriceBody) -> MetricPrice:
    """A card's price of one metric as the publish verb's spec, its amounts
    parsed exactly."""
    label = f"metric {body.metric}"
    return MetricPrice(
        metric=body.metric,
        amount=parse_amount(f"{label} amount", body.amount),
        per=Decimal(body.per),
        unit=body.unit,
        granularity=_granularity(label, body.granularity),
        provider_amount=_optional_amount(
            f"{label} provider_amount", body.provider_amount
        ),
    )


def _enum_value[E: "enum.Enum"](kind: type[E], raw: str, what: str) -> E:
    """``raw`` as a member of ``kind``, or a 400 naming the valid values."""
    try:
        return kind(raw)
    except ValueError:
        valid = ", ".join(str(member.value) for member in kind)
        raise HTTPException(400, f"{what} must be one of {valid}") from None


def _user_id(request) -> int:
    """The acting account — a session's person, or the member who minted a key."""
    return request.user.id


def _app_headers(request) -> tuple[str, str]:
    """The call's ``X-Client-App`` header and its Referer (the OpenRouter
    ``HTTP-Referer`` first), as sent — hostile, resolved by
    :mod:`services.marketplace.client_app_attribution` and never stored."""
    headers = request.headers
    referer = ""
    for name in REFERER_HEADERS:
        referer = headers.get(name, "")
        if referer:
            break
    return headers.get(CLIENT_APP_HEADER, ""), referer


def _attempt_fields(body: AttemptTimingBody) -> AttemptFields:
    return AttemptFields(
        attempt_no=body.attempt_no,
        outcome=body.outcome,
        queue_us=body.queue_us,
        route_us=body.route_us,
        error_class=body.error_class,
        upstream_status=body.upstream_status,
        streamed=body.streamed,
        ttfb_us=body.ttfb_us,
        ttft_us=body.ttft_us,
        ttft_content_us=body.ttft_content_us,
        e2e_us=body.e2e_us,
        client_e2e_us=body.client_e2e_us,
        client_cancelled=body.client_cancelled,
        itl=body.itl,
        provider_claimed_ttft_us=body.provider_claimed_ttft_us,
    )


# ── Auth ─────────────────────────────────────────────────────────────────────


@app.post("/api/auth/login")
async def api_login(request, creds: SignInBody):
    """Sign in; the session carries the account's one organization and its roles."""
    result = await sign_in(request, creds.username, creds.password, auth=auth)
    if not result.ok:
        return result.refusal()
    return result.apply(
        Response.json(
            {
                "id": result.user.id,
                "username": result.user.username,
                "org_id": request.user.org_id,
            }
        )
    )


@app.post("/api/auth/logout")
async def api_logout(request):
    """Drop the session."""
    signed_out = await sign_out(request, auth=auth)
    return signed_out.apply(Response.json({"ok": True}))


@app.get("/api/me")
@guard(Require.org_member())
async def api_me(request):
    """Who this is, which organization it acts for, and whether that sells."""
    org_id = require_org_id()
    record = await Organization.objects.filter(id=org_id).first()
    provider = await Provider.objects.filter(org_id=org_id).first()
    return {
        "user_id": request.user.id,
        "org_id": org_id,
        "org": None if record is None else record.slug,
        "org_roles": sorted(request_org_roles(request)),
        "provider": None
        if provider is None
        else {
            "id": provider.id,
            "slug": provider.slug,
            "state": provider.state.value,
        },
    }


# ── Catalog (every organization) ─────────────────────────────────────────────


@app.get("/api/catalog")
@guard(Require.org_member())
async def api_catalog(request):
    """What the marketplace sells: models, fulfillment modes, service tiers."""
    models = await CatalogModel.objects.order_by("slug").all()
    modes = await FulfillmentMode.objects.order_by("id").all()
    tiers = await ServiceTier.objects.order_by("rank").all()
    return {
        "models": [
            {
                "slug": m.slug,
                "family": m.family,
                "modality": m.modality.value,
                "context_window": m.context_window,
                "max_output": m.max_output,
            }
            for m in models
        ],
        "modes": [
            {
                "code": m.code,
                "latency_class": m.latency_class.value,
                "default_sla_seconds": None
                if m.default_sla is None
                else int(m.default_sla.total_seconds()),
            }
            for m in modes
        ],
        "tiers": [
            {"code": t.code, "rank": t.rank, "description": t.description}
            for t in tiers
        ],
    }


@app.get("/api/listings")
@guard(Require.org_member())
async def api_listings(request):
    """The active listings the acting organization may know of, optionally of
    one catalog model, by id — keyset-paged (``?cursor=`` the ``next_cursor``
    of the page before, at most :data:`LISTINGS_PAGE` read a page; the
    listings under ``results``).

    The one disclosure rule, as :func:`api_offers` applies it: a listing is
    shown when one of its offers on sale now is disclosed to the
    organization (:func:`_disclosed`), or when it is the organization's own.
    A listing whose every offer is private to other customers is not, so a
    page may hold fewer than it read and still have a next one. A cursor
    that is not this listing's is refused (``CursorRefused``, 400)."""
    cursor = request.query("cursor") or None
    qs = Listing.objects.filter(state=ListingState.ACTIVE)
    slug = request.query("model")
    if slug:
        qs = qs.filter(model_id=(await catalog_model(slug)).id)
    read = await keyset_page(qs, ordering="id", cursor=cursor, limit=LISTINGS_PAGE)
    page = read.items
    now = utc_now()
    rows = (
        await OfferIndex.objects.filter(listing_id__in=[x.id for x in page])
        .filter(OFFER_SPAN.contains(now))
        .all()
        if page
        else []
    )
    visible = {row.listing_id for row in await _disclosed(rows, now)}
    viewer = await _viewer_provider_id()
    listings = [x for x in page if x.provider_id == viewer or x.id in visible]
    slugs = await _provider_slugs({listing.provider_id for listing in listings})
    return {
        "results": [
            {
                "id": listing.id,
                "provider": slugs.get(listing.provider_id, ""),
                "model_id": listing.model_id,
                "display_name": listing.display_name,
            }
            for listing in listings
        ],
        "next_cursor": read.next_cursor,
    }


LISTINGS_PAGE = 200
"""The most listings one page of ``/api/listings`` reads."""


@app.get("/api/offers")
@guard(Require.org_member())
async def api_offers(request):
    """The offer index: the offers for a model, mode and tier on sale at ``at``.

    ``at`` defaults to now. Only routable offers appear — an active listing of
    an active provider — and only those whose span contains the instant. And
    only the offers the acting organization may know of (the one disclosure
    rule, :func:`~services.marketplace.market.disclosed_to`): its own offers
    when it is a provider, and every offer some request of its could buy — a
    private offer whose allow rules do not name it is not listed, as a quote
    never prices it and an accept never reports it.
    """
    slug = request.query("model")
    if not slug:
        raise HTTPException(400, "model is required")
    at = _instant(request)
    model = await catalog_model(slug)
    mode = await fulfillment_mode(request.query("mode") or "realtime")
    tier = await service_tier(request.query("tier") or "standard")
    rows = await _disclosed(await live_offers(model, mode, tier, at), at)
    cards = await load_offer_cards([row.offer_id for row in rows])
    slugs = await _provider_slugs({row.provider_id for row in rows})
    offers = []
    for row in rows:
        entry = _offer_json(
            row,
            [c.to_json() for c in cards[row.offer_id].cards]
            if row.offer_id in cards
            else [],
        )
        entry["provider"] = slugs.get(row.provider_id, "")
        offers.append(entry)
    return {
        "at": at.isoformat(),
        "model": model.slug,
        "mode": mode.code,
        "tier": tier.code,
        "offers": offers,
    }


@app.get("/api/offers/{offer_id:int}")
@guard(Require.org_member())
async def api_offer(request, offer_id: int):
    """One offer: its span and its rate cards, and — to its own provider —
    who ended it and why.

    Its provider reads any of its offers. Anyone else reads an offer only
    while it is routable (its listing and provider active, the offer in the
    routing index) and the access rules in force now admit some request of
    the organization — a draft listing's offer, a paused listing's, or a
    private offer that does not name it is a 404, the same answer as an offer
    that does not exist (offer ids are sequential, so an existence answer
    would let any member enumerate unlaunched offers and their prices)."""
    offer = await Offer.objects.filter(id=_row_id(offer_id, Offer, "offer")).first()
    listing = (
        None
        if offer is None
        else await Listing.objects.filter(id=offer.listing_id).first()
    )
    if offer is None or listing is None:
        raise HTTPException(404, f"offer {offer_id} does not exist")
    own = listing.provider_id == await _viewer_provider_id()
    if not own:
        routable = await OfferIndex.objects.filter(offer_id=offer.id).first()
        rules = await rules_in_force([offer.id], utc_now())
        if routable is None or not may_disclose(
            rules.get(offer.id, ()), require_org_id()
        ):
            raise HTTPException(404, f"offer {offer_id} does not exist")
    cards = await load_offer_cards([offer.id])
    payload = _offer_json(
        offer,
        [c.to_json() for c in cards[offer.id].cards] if offer.id in cards else [],
    )
    if own:
        payload["ended_at"] = _iso(offer.ended_at)
        payload["reason"] = offer.reason
    return payload


@app.post("/api/quote")
@guard(Require.org_member())
async def api_quote(request, body: QuoteBody):
    """Price declared token counts against the live offers the routing policy allows.

    In the order the policy's sort gives; with no ``sort`` (the default) the
    net price order, cheapest first — accept draws the default sort per
    request instead (inverse-square in the net price, from the request's
    seed), so a quote's first line is the likeliest, not the certain, route.

    The input phase of pricing: the offer index at ``at`` (now by default),
    each offer's card in force at that instant — a windowed card by the wall
    clock of its zone — and the exact cost of the declared tokens under it:
    ``cost`` the list, ``net`` what this customer would pay after the
    discounts the sale would carry (its contract's funded terms, the
    promotions in scope). Only the offers the organization's routing policy
    (with its app's and key's, and the body's own ``provider`` object) lets
    it be routed to are quoted, in the order its sort gives — ``net`` for
    the default sort, whose inverse-square draw is made per request at
    accept (``sort`` names the order).
    """
    if body.lock and body.at is not None:
        raise HTTPException(400, "lock: a price lock is quoted at now, never at `at`")
    at = _aware(body.at, "at") or utc_now()
    attributes = dict(body.attributes)
    quantities = dict(body.quantities)
    await check_declared(attributes)
    await check_declared_quantities(quantities)
    user = request.user
    org_id = require_org_id()
    key_id = user.key_id if isinstance(user, OrgPrincipal) else None
    db = get_db()
    client_app, referer = _app_headers(request)
    screened, route = await quote_route(
        RequestOrder(
            model=body.model,
            mode=body.mode,
            tier=body.tier,
            tokens_in=body.tokens_in,
            max_tokens_out=body.tokens_out,
            attributes=attributes,
            currency=body.currency,
            quantities=quantities,
            client_app=client_app,
            referer=referer,
            provider=_request_policy(request, body.provider),
            used_parameters=tuple(body.used_parameters),
            roles=request_org_roles(request),
        ),
        at,
        org_id=org_id,
        key_id=key_id,
        db=db,
    )
    # The first QUOTE_LINES_MAX candidates, and how many there are in all.
    lines = [c.line for c in route.candidates[:QUOTE_LINES_MAX]]
    slugs = await _provider_slugs({line.provider_id for line in lines})
    locks = (
        await lock_lines(lines, org_id=org_id, key_id=key_id, db=db)
        if body.lock
        else {}
    )
    answered: list[JSONValue] = []
    for line in lines:
        shown = line.to_json(slugs)
        lock = locks.get(line.offer_id)
        if body.lock:
            shown["price_lock"] = None if lock is None else lock.to_json()
        answered.append(shown)
    return {
        "at": at.isoformat(),
        "model": body.model,
        "mode": body.mode,
        "tier": body.tier,
        "currency": body.currency,
        "tokens_in": body.tokens_in,
        "tokens_out": body.tokens_out,
        "attributes": attributes,
        "quantities": quantities,
        "sort": route.sort,
        "count": len(route.candidates),
        "excluded_by_policy": len(screened.by_policy),
        "lines": answered,
    }


# ── Provider (publishers of a provider organization) ────────────────────────

_PUBLISHER = (Require.org_member(), Require.org_permission(PERM_PUBLISH))


@app.get("/api/provider")
@guard(*_PUBLISHER)
async def api_provider(request):
    """The acting provider: its listings, deployments and windows."""
    provider = await _acting_provider(selling=False)
    listings = (
        await Listing.objects.filter(provider_id=provider.id).order_by("id").all()
    )
    deployments = await Deployment.objects.filter(
        listing_id__in=[listing.id for listing in listings]
    ).all()
    registry = await registry_covering((), get_db(), {d.region_id for d in deployments})
    windows = await PricingWindow.objects.filter(provider_id=provider.id).all()
    offers = (
        await Offer.objects.filter(listing_id__in=[listing.id for listing in listings])
        .order_by("-id")
        .limit(PROVIDER_OFFERS_MAX)
        .all()
        if listings
        else []
    )
    cards = await load_offer_cards([offer.id for offer in offers])
    modes = {m.id: m.code for m in await FulfillmentMode.objects.all()}
    tiers = {t.id: t.code for t in await ServiceTier.objects.all()}
    now = utc_now()
    rules = await access_rules_of([offer.id for offer in offers], now)
    reviews = await latest_reviews([listing.id for listing in listings])
    days = await upcoming_days({w.id: w.zone for w in windows})
    predicates = (
        {
            p.id: p.code
            for p in await Predicate.objects.filter(
                id__in=sorted(
                    {offer.predicate_id for offer in offers}
                    | {r.predicate_id for held in rules.values() for r in held}
                )
            ).all()
        }
        if offers
        else {}
    )
    return {
        "id": provider.id,
        "slug": provider.slug,
        "state": provider.state.value,
        # Every offer of its listings, newest first — on sale, scheduled and
        # ended — each with who ended it and why, and the cards it sells
        # under (an ended offer's cards are served, never kept).
        "offers": [
            {
                **_offer_json(
                    offer,
                    [c.to_json() for c in cards[offer.id].cards]
                    if offer.id in cards
                    else [],
                ),
                "mode": modes.get(offer.mode_id, ""),
                "tier": tiers.get(offer.tier_id, ""),
                "predicate": predicates.get(offer.predicate_id, ""),
                "ended_at": _iso(offer.ended_at),
                "reason": offer.reason,
                "open": offer.valid_until is None or offer.valid_until > now,
                # The access rules in force or yet to start: what its
                # provider may still close.
                "access": [
                    {
                        **_rule_json(rule),
                        "predicate": predicates.get(rule.predicate_id, ""),
                    }
                    for rule in rules.get(offer.id, [])
                ],
            }
            for offer in offers
        ],
        "listings": [
            {
                "id": listing.id,
                "model_id": listing.model_id,
                "state": listing.state.value,
                # The states its provider may move it to now; going on sale
                # is the operator's review.
                "moves": sorted(s.value for s in PROVIDER_MOVES[listing.state]),
                "review": _review_json(reviews.get(listing.id)),
                "display_name": listing.display_name,
                "deployments": [
                    {
                        "id": d.id,
                        "region": registry.region_code_of(d.region_id),
                        "quantization": d.quantization.value,
                    }
                    for d in deployments
                    if d.listing_id == listing.id
                ],
            }
            for listing in listings
        ],
        # Each window with its dated exceptions still to come (the ones its
        # provider may still end).
        "windows": [
            {
                "id": w.id,
                "name": w.name,
                "zone": w.zone,
                "days": [_day_json(row) for row in days.get(w.id, [])],
            }
            for w in windows
        ],
    }


@app.post("/api/provider/listings")
@guard(*_PUBLISHER)
async def api_listing_create(request, body: ListingBody):
    """List a catalog model under the acting provider, as a draft."""
    provider = await _acting_provider()
    model = await catalog_model(body.model)
    taken = await Listing.objects.filter(
        provider_id=provider.id, model_id=model.id, provider_ref=body.provider_ref
    ).first()
    if taken is not None:
        raise HTTPException(
            409,
            f"listing {taken.id} already lists {model.slug!r} under provider_ref "
            f"{body.provider_ref!r}",
        )
    db = get_db()
    async with db.transaction():
        await catalog_room(
            provider.id,
            "listings",
            Listing.objects.filter(provider_id=provider.id),
            MAX_LISTINGS_PER_PROVIDER,
            db,
        )
        listing = Listing(
            provider_id=provider.id,
            model_id=model.id,
            display_name=body.display_name,
            provider_ref=body.provider_ref,
        )
        await listing.save(db=db)
    return Response.json({"id": listing.id, "state": listing.state.value}, status=201)


@app.post("/api/provider/listings/{listing_id:int}/state")
@guard(*_PUBLISHER)
async def api_listing_state(request, listing_id: int, body: ListingStateBody):
    """Move one of the acting provider's listings — submit a draft for review
    (``in_review``, with a note) or withdraw it, pause or resume one on sale,
    retire one — and re-route it. Going on sale is the operator's review
    (``POST /api/listings/{id}/review``): a move to ``active`` from a draft
    or from review is refused 400, and so is any move out of ``retired``."""
    try:
        state = ListingState(body.state)
    except ValueError:
        valid = ", ".join(s.value for s in ListingState)
        raise HTTPException(400, f"state must be one of {valid}") from None
    provider = await _acting_provider()
    listing = await set_listing_state(
        provider,
        _row_id(listing_id, Listing, "listing"),
        state,
        by=_user_id(request),
        reason=body.reason,
        db=get_db(),
    )
    return {"id": listing.id, "state": listing.state.value}


class ReviewDecision(Enum):
    """What the operator decides of a listing in review."""

    APPROVE = "approve"
    REJECT = "reject"


@app.get("/api/listings/review")
@guard(Require.authenticated(), Require.permission(PERM_REVIEW_LISTINGS))
async def api_listing_reviews(request):
    """The listings waiting on the operator's review, oldest submission first:
    each with its provider, model, what it is called, and the provider's
    note — and how many offers it would put on sale."""
    listings = (
        await Listing.objects.filter(state=ListingState.IN_REVIEW)
        .order_by("id")
        .limit(REVIEW_QUEUE_PAGE)
        .all()
    )
    ids = [listing.id for listing in listings]
    reviews = await latest_reviews(ids)
    slugs = await _provider_slugs({listing.provider_id for listing in listings})
    models = (
        {
            m.id: m.slug
            for m in await CatalogModel.objects.filter(
                id__in=sorted({listing.model_id for listing in listings})
            ).all()
        }
        if listings
        else {}
    )
    offers: dict[int, int] = {}
    if ids:
        rows = (
            await Offer.objects.filter(listing_id__in=ids)
            .filter(Q(valid_until__isnull=True) | Q(valid_until__gt=utc_now()))
            .values("listing_id")
            .annotate(offers=Count("id"))
            .all()
        )
        offers = {row["listing_id"]: row["offers"] for row in rows}
    return {
        "listings": [
            {
                "id": listing.id,
                "provider": slugs.get(listing.provider_id, ""),
                "model": models.get(listing.model_id, ""),
                "display_name": listing.display_name,
                "provider_ref": listing.provider_ref,
                "offers": offers.get(listing.id, 0),
                "review": _review_json(reviews.get(listing.id)),
            }
            for listing in sorted(
                listings,
                key=lambda x: (reviews[x.id].id if x.id in reviews else 0, x.id),
            )
        ]
    }


REVIEW_QUEUE_PAGE = 500
"""The most listings one read of the review queue answers."""


@app.post("/api/listings/{listing_id:int}/review")
@guard(Require.authenticated(), Require.permission(PERM_REVIEW_LISTINGS))
async def api_listing_review(request, listing_id: int, body: ListingReviewBody):
    """Approve a listing in review (it goes on sale: ``active``, its offers
    routed) or reject it with a reason (back to its provider as a draft) —
    the operator's. 404 for a listing that does not exist; 400 for one not in
    review, a decision that is neither, or a rejection without a reason."""
    decision = _enum_value(ReviewDecision, body.decision, "decision")
    listing = await review_listing(
        _row_id(listing_id, Listing, "listing"),
        approve=decision is ReviewDecision.APPROVE,
        reason=body.reason,
        by=_user_id(request),
        db=get_db(),
    )
    return {"id": listing.id, "state": listing.state.value}


def _review_json(review: ListingReview | None) -> dict[str, JSONValue] | None:
    """A listing's latest review step as a provider and the operator read it."""
    if review is None:
        return None
    return {
        "action": review.action.value,
        "reason": review.reason,
        "at": _iso(review.created_at),
    }


@app.post("/api/provider/listings/{listing_id:int}/deployments")
@guard(*_PUBLISHER)
async def api_deployment_create(request, listing_id: int, body: DeploymentBody):
    """Record where one of the acting provider's listings runs: a registered
    region (an unknown code is a 400 naming it) and a quantization."""
    provider = await _acting_provider()
    db = get_db()
    listing = await owned_listing(provider, _row_id(listing_id, Listing, "listing"), db)
    quantization = _enum_value(Quantization, body.quantization, "quantization")
    region = (await registry_covering((region_code(body.region),), db)).region(
        body.region
    )
    async with db.transaction():
        await catalog_room(
            provider.id,
            "deployments",
            Deployment.objects.filter(
                listing_id__in=list(
                    await Listing.objects.using(db)
                    .filter(provider_id=provider.id)
                    .values_list("id", flat=True)
                    .all()
                )
            ),
            MAX_DEPLOYMENTS_PER_PROVIDER,
            db,
        )
        deployment = Deployment(
            listing_id=listing.id,
            region_id=region.id,
            quantization=quantization,
            base_url=body.base_url,
        )
        await deployment.save(db=db)
    return Response.json(
        {
            "id": deployment.id,
            "region": region.code,
            "quantization": quantization.value,
        },
        status=201,
    )


@app.post("/api/provider/windows")
@guard(*_PUBLISHER)
async def api_window_create(request, body: WindowBody):
    """A named weekly window in an IANA zone, for time-of-week rate cards."""
    provider = await _acting_provider()
    spans = [
        span
        for written in body.spans
        for span in spans_from_spec(
            SpanSpec(
                start=written.start,
                end=written.end,
                days=tuple(written.days),
                start_day=written.start_day,
                end_day=written.end_day,
            )
        )
    ]
    window, built = await create_window(
        provider, body.name, body.zone, spans, db=get_db()
    )
    return Response.json(
        {
            "id": window.id,
            "name": window.name,
            "zone": window.zone,
            "minutes_per_week": built.length_minutes,
            "spans": [str(span) for span in built.spans],
        },
        status=201,
    )


def _local_date(raw: str) -> date:
    """A written local date, ``YYYY-MM-DD``, or a 400 naming it."""
    try:
        return date.fromisoformat(raw)
    except ValueError:
        raise HTTPException(400, f"{raw!r} is not a date (YYYY-MM-DD)") from None


def _day_json(row: WindowDay) -> dict[str, JSONValue]:
    """A dated exception as its provider reads it: the date, what it does,
    its spans as written, and when it was set and ended."""
    pairs = row.minutes
    return {
        "id": row.id,
        "window_id": row.window_id,
        "local_date": row.local_date.isoformat(),
        "kind": row.kind.value,
        "spans": [
            {
                "start": f"{pairs[i] // 60:02d}:{pairs[i] % 60:02d}",
                "end": END_OF_DAY
                if pairs[i + 1] == MINUTES_PER_DAY
                else f"{pairs[i + 1] // 60:02d}:{pairs[i + 1] % 60:02d}",
            }
            for i in range(0, len(pairs), 2)
        ],
        "valid_from": _iso(row.valid_from),
        "ended_at": _iso(row.ended_at),
        "reason": row.reason,
    }


@app.post("/api/provider/window-days")
@guard(*_PUBLISHER)
async def api_window_days(request, body: WindowDaysBody):
    """Put dated exceptions in force on one local date for one or more of the
    acting provider's windows, together (a holiday: the peak window closed,
    the off-peak one open all day). The date must not have begun in a
    window's zone; every offer whose cards the windows choose must still
    have exactly one price at every minute of it (400 naming the offer
    otherwise); 404 for a window that is not the provider's; 409 for a
    window with one on the date already (end it first)."""
    provider = await _acting_provider()
    rows = await set_window_days(
        provider,
        _local_date(body.local_date),
        [
            DaySpec(
                window_id=spec.window_id,
                kind=_enum_value(DayKind, spec.kind, "kind"),
                spans=tuple(day_span(s.start, s.end) for s in spec.spans),
            )
            for spec in body.windows
        ],
        by=_user_id(request),
        db=get_db(),
    )
    return Response.json({"days": [_day_json(row) for row in rows]}, status=201)


@app.post("/api/provider/window-days/end")
@guard(*_PUBLISHER)
async def api_window_days_end(request, body: WindowDaysEndBody):
    """End the exceptions of the acting provider's windows on one local date,
    together, before it begins — the windows read their weekly pattern on it
    again (end a pair of partitioning windows together; one alone would
    leave an offer overlapping or unpriced: 400)."""
    provider = await _acting_provider()
    rows = await end_window_days(
        provider,
        _local_date(body.local_date),
        list(body.window_ids),
        by=_user_id(request),
        reason=body.reason,
        db=get_db(),
    )
    return {"days": [_day_json(row) for row in rows]}


@app.post("/api/provider/offers")
@guard(*_PUBLISHER)
async def api_offer_publish(request, body: OfferBody):
    """Publish an offer on one of the acting provider's listings.

    Refused 400 when the cards leave an instant unpriced or name another
    provider's window, 404 when the listing does not exist or is another
    provider's (one answer, in the same words), and 409 —
    by the interval ledger — when another offer of the same listing, mode and
    tier is on sale at any instant of the span asked for. An offer starts now
    or later: what was on sale in the past is not rewritten.
    """
    provider = await _acting_provider()
    now = utc_now()
    valid_from = _aware(body.valid_from, "valid_from")
    valid_until = _aware(body.valid_until, "valid_until")
    if valid_from is not None and valid_from < now:
        raise HTTPException(400, "valid_from may not be in the past")
    spec = OfferSpec(
        listing_id=body.listing_id,
        mode=body.mode,
        tier=body.tier,
        deployment_id=body.deployment_id,
        predicate_id=body.predicate_id,
        valid_from=valid_from,
        valid_until=valid_until,
        cards=tuple(
            CardSpec(
                name=card.name,
                currency=card.currency,
                window_id=card.window_id,
                prices=tuple(_metric_price(p) for p in card.prices),
                overrides=tuple(_override(o) for o in card.overrides),
                seat_hour=_optional_amount("seat_hour", card.seat_hour),
                provider_seat_hour=_optional_amount(
                    "provider_seat_hour", card.provider_seat_hour
                ),
            )
            for card in body.cards
        ),
    )
    offer = await publish_offer(provider, spec, by=_user_id(request), db=get_db())
    cards = await load_offer_cards([offer.id])
    return Response.json(
        _offer_json(offer, [c.to_json() for c in cards[offer.id].cards]), status=201
    )


@app.post("/api/provider/offers/{offer_id:int}/close")
@guard(*_PUBLISHER)
async def api_offer_close(request, offer_id: int, body: CloseBody):
    """Take an offer off sale from ``at`` (now). An end in the past is refused:
    what was on sale then stays on the ledger as it was quoted."""
    provider = await _acting_provider()
    at = _aware(body.at, "at")
    if at is not None and at < utc_now():
        raise HTTPException(400, "at may not be in the past")
    offer = await close_offer(
        provider,
        _row_id(offer_id, Offer, "offer"),
        at=at,
        by=_user_id(request),
        reason=body.reason,
        db=get_db(),
    )
    return _offer_json(offer, [])


@app.post("/api/provider/predicates")
@guard(*_PUBLISHER)
async def api_predicate_create(request, body: PredicateBody):
    """A predicate the acting provider may put on its offers, cards and access
    rules. Refused 400 for an attribute the metric catalog does not let a
    predicate of that phase match on, a window that is not the provider's, an
    inverted token range, or a code this provider already uses (codes are
    per provider: another provider's are never refused or disclosed)."""
    provider = await _acting_provider()
    db = get_db()
    phase = _enum_value(PredicatePhase, body.phase, "phase")
    if body.listing_id is not None:
        await owned_listing(provider, body.listing_id, db)
    async with db.transaction():
        await catalog_room(
            provider.id,
            "predicates",
            Predicate.objects.filter(owner_provider_id=provider.id),
            MAX_PREDICATES_PER_PROVIDER,
            db,
        )
        predicate = await _provider_predicate(provider, phase, body, db)
    return Response.json(
        {"id": predicate.id, "code": predicate.code, "phase": predicate.phase.value},
        status=201,
    )


async def _provider_predicate(
    provider: Provider, phase: PredicatePhase, body: PredicateBody, db: Database
) -> Predicate:
    """The acting provider's predicate as its body states it."""
    return await create_predicate(
        PredicateSpec(
            code=body.code,
            phase=phase,
            listing_id=body.listing_id,
            model_id=(await catalog_model(body.model, db)).id if body.model else None,
            mode_id=(await fulfillment_mode(body.mode, db)).id if body.mode else None,
            tier_id=(await service_tier(body.tier, db)).id if body.tier else None,
            window_id=body.window_id,
            tokens_in_from=body.tokens_in_from,
            tokens_in_until=body.tokens_in_until,
            attributes={k: tuple(v) for k, v in body.attributes.items()},
            customer_allow=tuple(body.customer_allow),
            customer_deny=tuple(body.customer_deny),
            priority=body.priority,
            description=body.description,
        ),
        owner_provider_id=provider.id,
        window_owner_id=provider.id,
        db=db,
    )


@app.post("/api/provider/offers/{offer_id:int}/access")
@guard(*_PUBLISHER)
async def api_offer_access(request, offer_id: int, body: AccessBody):
    """Guard one of the acting provider's offers with an access rule, from now:
    a matching ``deny`` refuses; ``allow`` rules make the offer private to the
    requests they match. The predicate is decided by the same matcher that
    chooses prices."""
    provider = await _acting_provider()
    effect = _enum_value(AccessEffect, body.effect, "effect")
    rule = await grant_access(
        provider,
        _row_id(offer_id, Offer, "offer"),
        body.predicate_id,
        effect,
        by=_user_id(request),
        db=get_db(),
    )
    return Response.json(_rule_json(rule), status=201)


@app.post("/api/provider/offers/{offer_id:int}/access/{rule_id:int}/close")
@guard(*_PUBLISHER)
async def api_offer_access_close(request, offer_id: int, rule_id: int, body: CloseBody):
    """End one of the acting provider's access rules from ``at`` (now): from
    then the rule no longer allows or denies anything; what it decided before
    stays on the ledger. An end in the past is refused (a request accepted
    under the rule keeps what it was sold); 404 for a rule that is not the
    offer's or an offer that is another provider's; 400 for a rule not in
    force at that instant."""
    provider = await _acting_provider()
    at = _aware(body.at, "at")
    if at is not None and at < utc_now():
        raise HTTPException(400, "at may not be in the past")
    rule = await close_access(
        provider,
        _row_id(offer_id, Offer, "offer"),
        _row_id(rule_id, AccessRule, "access rule"),
        at=at,
        by=_user_id(request),
        reason=body.reason,
        db=get_db(),
    )
    return _rule_json(rule)


def _rule_json(rule: AccessRule) -> dict[str, JSONValue]:
    return {
        "id": rule.id,
        "offer_id": rule.offer_id,
        "predicate_id": rule.predicate_id,
        "effect": rule.effect.value,
        "valid_from": _iso(rule.valid_from),
        "valid_until": _iso(rule.valid_until),
        "ended_at": _iso(rule.ended_at),
        "reason": rule.reason,
    }


@app.get("/api/predicates")
@guard(Require.org_member())
async def api_predicates(request):
    """The predicates the acting organization may use: the platform's, and —
    for a provider — its own."""
    provider = await Provider.objects.filter(org_id=require_org_id()).first()
    visible = Q(owner_provider_id__isnull=True)
    if provider is not None:
        visible = visible | Q(owner_provider_id=provider.id)
    # A provider holds at most MAX_PREDICATES_PER_PROVIDER; the platform's
    # are the operator's few. The page bound is the two together.
    rows = (
        await Predicate.objects.filter(visible)
        .order_by("id")
        .limit(PREDICATES_PAGE)
        .all()
    )
    return {
        "predicates": [
            {
                "id": p.id,
                "code": p.code,
                "phase": p.phase.value,
                "owner": "platform" if p.owner_provider_id is None else "provider",
                "attributes": {k: list(v) for k, v in p.attributes.items()},
                "description": p.description,
            }
            for p in rows
        ]
    }


# ── Metrics (everyone) and the quarantine (the operator) ─────────────────────


@app.get("/api/metrics")
@guard(Require.org_member())
async def api_metrics(request):
    """The metric catalog: every code a usage report or a declared fact may
    carry, when it is known, and whether it is billable or matchable — and,
    for a quantity, the platform metric it is (``metric``: what it counts,
    its canonical unit, the units a price may be written in, who measures
    it and the sums it is a part of)."""
    metrics = await MetricDefinition.objects.order_by("code").all()
    return {
        "metrics": [
            {
                "code": m.code,
                "direction": m.direction.value,
                "kind": m.kind.value,
                "unit": m.unit,
                "billable": m.billable,
                "asserted_by": m.asserted_by.value,
                "matchable": m.matchable,
                "metric": metric_adapter(m).describe()
                if m.kind is MetricKind.QUANTITY
                else None,
            }
            for m in metrics
        ]
    }


@app.get("/api/unmapped")
@guard(Require.authenticated(), Require.permission(PERM_REVIEW_METRICS))
async def api_unmapped(request):
    """The quarantine: codes usage reports carried that the metric catalog
    does not know, newest first, with what was reported for each and the
    request it came with — for the operator to map or to answer.

    One row per code per record still standing: an adjustment carries the
    quarantine of the record it replaces, so the replaced (superseded)
    record's copy is not listed again — each quarantined quantity shows
    once, on the record that holds it now."""
    rows = (
        await UnmappedMetric.objects.exclude(
            Exists(
                UsageRecord.objects.filter(
                    id=OuterRef("usage_record_id"),
                    finality=UsageFinality.SUPERSEDED,
                )
            )
        )
        .order_by("-id")
        .limit(500)
        .all()
    )
    uids: dict[int, str] = {}
    mapped: dict[str, str] = {}
    if rows:
        requests = await InferenceRequest.objects.filter(
            id__in=sorted({r.request_id for r in rows})
        ).all()
        uids = {r.id: r.uid for r in requests}
        mappings = await MetricMapping.objects.filter(
            code__in=sorted({r.metric_code for r in rows})
        ).all()
        mapped = {m.code: m.metric_code for m in mappings}
    return {
        "unmapped": [
            {
                "id": r.id,
                "metric_code": r.metric_code,
                "quantity": r.quantity,
                # The unit the report named for the quantity ("" = none).
                "unit": r.unit,
                "value": r.value,
                "reason": r.reason.value,
                "request_id": uids.get(r.request_id, ""),
                "usage_record_id": r.usage_record_id,
                "reported_at": _iso(r.created_at),
                # The catalog metric the operator has since mapped the code
                # to (the code itself when it was defined), or null.
                "mapped_to": mapped.get(r.metric_code),
            }
            for r in rows
        ]
    }


def _mapping_json(
    mapping: MetricMapping, outcomes: dict[str, int]
) -> dict[str, JSONValue]:
    return {
        "id": mapping.id,
        "code": mapping.code,
        "metric_code": mapping.metric_code,
        "defined": mapping.defined,
        "note": mapping.note,
        "mapped_at": _iso(mapping.created_at),
        # What the mapping did to the requests that carried the code, so far
        # (its re-rating runs on the rating queue): rerated / unpriced /
        # duplicate / not_billed.
        "requests": dict(outcomes),
    }


@app.post("/api/metrics/map")
@guard(Require.authenticated(), Require.permission(PERM_MAP_METRICS))
async def api_metric_map(request, body: MetricMapBody):
    """Map a quarantined quantity code into the catalog — onto a metric the
    catalog knows (``metric_code``) or as one of its own (``define``) — and
    re-rate every request whose usage carried it, each on its FROZEN card:
    one that sells the metric gets a reversal bundle, one that does not keeps
    its lines (the mapping is recorded for it). 201 with the mapping; 400 for
    a code the catalog knows or never quarantined, a target that is not a
    quantity; 409 for a code mapped already."""
    define = None
    if body.define is not None:
        define = NewMetric(
            direction=_enum_value(
                MetricDirection, body.define.direction, "define.direction"
            ),
            unit=body.define.unit,
            billable=body.define.billable,
            description=body.define.description,
        )
    mapping = await map_metric(
        body.code,
        metric_code=body.metric_code,
        define=define,
        by=_user_id(request),
        note=body.note,
        enqueue_remap=enqueue_remap,
        db=get_db(),
    )
    return Response.json(_mapping_json(mapping, {}), status=201)


@app.get("/api/metrics/mappings")
@guard(Require.authenticated(), Require.permission(PERM_REVIEW_METRICS))
async def api_metric_mappings(request):
    """Every mapping of a quarantined code, newest first, with what it did
    to the requests that carried the code."""
    mappings = await MetricMapping.objects.order_by("-id").limit(500).all()
    outcomes: dict[int, dict[str, int]] = {m.id: {} for m in mappings}
    if mappings:
        rows = (
            await MetricRemap.objects.filter(mapping_id__in=sorted(outcomes))
            .values("mapping_id", "outcome")
            .annotate(requests=Count("id"))
            .all()
        )
        for row in rows:
            outcomes[row["mapping_id"]][row["outcome"]] = row["requests"]
    return {"mappings": [_mapping_json(m, outcomes[m.id]) for m in mappings]}


# ── Traffic (customer keys, the router) ──────────────────────────────────────

ROUTE_EXPLAIN_HEADER = "X-Route-Explain"
"""The request header (``1``) that adds the route explained to an accept's
answer."""


@app.post("/api/v1/requests")
@guard(Require.org_member(), Require.org_permission(PERM_ACCEPT))
async def api_accept(request, body: AcceptBody):
    """Accept an inference request: route it to a live offer and freeze it.

    Authenticate with an organization API key (``Authorization: Bearer …``) or
    a session; the organization it acts for pays. Refused 401 for a key that
    is not one, 403 when the acting member holds no ``inference.accept`` in
    the organization, 409 when no allowed offer is on sale now. The answer is
    the snapshot: the offer, listing, deployment and rate card this request
    is priced by, whatever happens to the offer later.
    """
    user = request.user
    org_id = require_org_id()
    db = get_db()
    accepted = await accept_request(
        _order_of(request, body),
        org_id=org_id,
        user_id=user.id,
        key_id=_key_id(request),
        db=db,
    )
    answer = accepted.to_json()
    if request.headers.get(ROUTE_EXPLAIN_HEADER, "") == "1":
        explained = await explanation_of(
            accepted.routed,
            seed_of(accepted.request.uid),
            org_id=org_id,
            chosen_offer_id=accepted.snapshot.offer_id,
            db=db,
        )
        answer["route"] = explained.to_json()
    return Response.json(answer, status=201)


def _key_id(request) -> int | None:
    """The API key the call was sent with (``None``: a session)."""
    user = request.user
    return user.key_id if isinstance(user, OrgPrincipal) else None


def _request_policy(
    request, raw: dict[str, JSONValue] | None
) -> ProviderPolicyBody | None:
    """The request's own routing policy: its body's ``provider`` object with
    the bid its ``X-Max-Price*`` headers state folded in (one source, each cap
    the lower — services.marketplace.bids), both read strictly."""
    return with_header_bid(
        None if raw is None else parse_policy(raw), header_bid(request.headers)
    )


def _order_of(request, body: AcceptBody) -> RequestOrder:
    """What an accept (or its explain) body asks for, with the call's
    application and bid headers and the acting principal's roles (whose
    spend ceilings bind its bid)."""
    client_app, referer = _app_headers(request)
    return RequestOrder(
        model=body.model,
        mode=body.mode,
        tier=body.tier,
        tokens_in=body.tokens_in,
        max_tokens_out=0 if body.max_tokens_out is None else body.max_tokens_out,
        allow_providers=tuple(body.allow_providers),
        attributes=dict(body.attributes),
        currency=body.currency,
        quantities=dict(body.quantities),
        client_app=client_app,
        referer=referer,
        provider=_request_policy(request, body.provider),
        used_parameters=tuple(body.used_parameters),
        max_tokens_stated=body.max_tokens_out is not None,
        roles=request_org_roles(request),
        price_lock=body.price_lock or "",
    )


@app.post("/api/v1/route/explain")
@guard(Require.org_member(), Require.org_permission(PERM_ACCEPT))
async def api_route_explain(request, body: ExplainBody):
    """Explain where an accept of this body would be routed, and why —
    nothing admitted, nothing recorded (services.marketplace.route_explain).

    Guarded as the accept is (``inference.accept``): it answers what an
    accept would, and shows the effective policy it would route under.
    The same pipeline, policy and sort as the accept; ``seed`` (a past
    accept's, exactly 16 lowercase hex digits) reproduces its default-sort
    draw. An offer the organization may not know of is never named nor
    counted. A body or policy an accept would refuse (400, 403, 409 naming
    the field) is refused the same way; a request that would find nothing
    to route to is explained, with the refusal it would answer.
    """
    seed: int | None = None
    if body.seed is not None:
        if not SEED_TEXT.fullmatch(body.seed):
            raise HTTPException(400, "seed is exactly 16 lowercase hex digits")
        seed = int(body.seed, 16)
    explained = await explain_route(
        _order_of(request, body),
        org_id=require_org_id(),
        key_id=_key_id(request),
        seed=seed,
        db=get_db(),
    )
    return explained.to_json()


@app.get("/api/v1/requests/{uid}/route")
@guard(Require.org_member())
async def api_request_route(request, uid: str):
    """A past request's route decision as the organization could read it
    when it was decided: its candidates, the exclusions it could know of
    (the others are absent), the policy key, the sort and its seed, and the
    fallback links. What was decided — a policy or an access rule changed
    since changes nothing. 404 for a request of another organization, or
    one whose decision the background writer has not written yet."""
    past = await explain_decision(uid, org_id=require_org_id(), db=get_db())
    return past.to_json()


@app.post("/api/v1/requests/{uid}/fallback")
@guard(Require.authenticated(), Require.permission(PERM_INGEST))
async def api_request_fallback(request, uid: str):
    """The router's attempt on a request failed: route it to the next
    candidate of its frozen route that is still on sale within its policy,
    as a NEW request linked to it (``parent``), admitted like an accept; the
    failed request is closed ``failed`` (``error_code: fallback``), its
    hold released (services.marketplace.fallback).

    201 with the new request; a replay answers 200 with the same one
    (``duplicate: true``) and writes nothing. 409 when the policy says
    ``allow_fallbacks: false``, the request is not in flight (or is a batch
    item), or no candidate is left; 429 when the next candidates' quotas refuse; 404 for one that does not
    exist."""
    fell = await fall_back(uid, db=get_db())
    return Response.json(fell.to_json(), status=200 if fell.duplicate else 201)


@app.get("/api/v1/requests")
@guard(Require.org_member())
async def api_requests(request):
    """The acting organization's latest requests, newest first — who is
    paying for them never reads another's. Each with its state and
    deadlines; ``GET /api/v1/requests/{uid}`` is the whole of one."""
    rows = (
        await InferenceRequest.objects.filter(org_id=require_org_id())
        .order_by("-created_at", "-id")
        .limit(REQUESTS_PAGE)
        .all()
    )
    return {
        "requests": [
            {
                "id": r.uid,
                "state": r.state.value,
                "listing_id": r.listing_id,
                "offer_id": r.offer_id,
                "accepted_at": _iso(r.created_at),
                "due_by": _iso(r.due_by),
                "timeout_at": _iso(r.timeout_at),
                "finished_at": _iso(r.finished_at),
                "error_code": r.error_code,
            }
            for r in rows
        ]
    }


@app.get("/api/v1/requests/{uid}")
@guard(Require.org_member())
async def api_request(request, uid: str):
    """One of the acting organization's requests: its frozen snapshot, the
    usage it reported, what an estimate holds, and its lines on the
    customer's receivable with their net. The provider's payable and the
    platform's take on the same request are not the customer's to read."""
    org_id = require_org_id()
    found = await InferenceRequest.objects.filter(uid=uid, org_id=org_id).first()
    if found is None:
        raise HTTPException(404, f"request {uid} does not exist")
    snapshot = await RequestSnapshot.objects.filter(request_id=found.id).first()
    records = await UsageRecord.objects.filter(request_id=found.id).order_by("id").all()
    metrics = (
        await UsageMetric.objects.filter(
            usage_record_id__in=[r.id for r in records]
        ).all()
        if records
        else []
    )
    ratings = await Rating.objects.filter(request_id=found.id).order_by("id").all()
    holds = await UsageHold.objects.filter(request_id=found.id).order_by("id").all()
    issues = await issue_views(
        await UsageIssue.objects.filter(request_id=found.id).order_by("id").all(),
        get_db(),
    )
    entries = (
        await LedgerEntry.objects.filter(
            request_id=found.id,
            account=LedgerAccount.CUSTOMER_RECEIVABLE,
            party_org_id=org_id,
        )
        .order_by("id")
        .all()
    )
    billed = current_usage(records)
    return {
        "id": found.uid,
        "state": found.state.value,
        # A batch item's window: it completes before then or expires, billed
        # nothing. None for a request answered in the call.
        "due_by": _iso(found.due_by),
        # A request answered in the call: when it fails as timed out, billed
        # nothing, if the router has not reported it. None for a batch item.
        "timeout_at": _iso(found.timeout_at),
        "error_code": found.error_code,
        # Billable metrics the usage carried that its frozen card does not
        # sell: recorded and rated at nothing, named here so it is never
        # silent (a metric the card sells at zero is priced, not listed).
        "unpriced": []
        if billed is None or snapshot is None
        else await unpriced_billable(
            {
                m.metric_code
                for m in metrics
                if m.usage_record_id == billed.id and m.quantity > 0
            },
            await load_card(snapshot.rate_card_id),
            get_db(),
        ),
        "snapshot": None
        if snapshot is None
        else {
            "offer_id": snapshot.offer_id,
            "listing_id": snapshot.listing_id,
            "deployment_id": snapshot.deployment_id,
            "rate_card_id": snapshot.rate_card_id,
            "contract_id": snapshot.contract_id,
            "currency": snapshot.currency,
            "priced_at": snapshot.priced_at.isoformat(),
            "report_due_at": snapshot.report_due_at.isoformat(),
            "declared": dict(snapshot.declared),
            "quoted": dict(snapshot.quoted),
            # The spot tick the sale was priced at, as frozen (None: the card).
            "spot": spot_json(snapshot),
            # The price lock the accept honoured and the per-request bid the
            # sale was routed under (None: none).
            "price_lock_id": snapshot.price_lock_id or None,
            "bid": bid_json(snapshot),
            # The organization's own application the request was attributed
            # to at accept (None: unattributed) — its own data, shown to it.
            "client_app": None
            if snapshot.client_app_id is None
            else (await app_slugs({snapshot.client_app_id}, get_db())).get(
                snapshot.client_app_id
            ),
        },
        "usage": [
            {
                "id": r.id,
                "source": r.source.value,
                "finality": r.finality.value,
                # Each metric's canonical quantity (seconds, tokens …) as
                # its exact decimal string.
                "metrics": {
                    m.metric_code: str(quantity(m.quantity))
                    for m in metrics
                    if m.usage_record_id == r.id
                },
            }
            for r in records
        ],
        "issues": [
            {
                "id": view.issue.uid,
                "kind": view.issue.kind.value,
                "state": view.state.value,
            }
            for view in issues
        ],
        "ratings": [
            {
                "id": r.id,
                "usage_record_id": r.usage_record_id,
                "replaces": r.replaces_id,
            }
            for r in ratings
        ],
        "holds": [
            {
                "id": h.id,
                "usage_record_id": h.usage_record_id,
                "amount": str(quantity(h.amount)),
                "currency": h.currency,
                "open": h.valid_until is None,
                "reason": h.reason,
            }
            for h in holds
        ],
        "ledger": [
            {
                "id": e.id,
                "rating_id": e.rating_id,
                "metric_code": e.metric_code,
                "quantity": str(quantity(e.quantity)),
                "unit_price": str(quantity(e.unit_price)),
                "amount": str(quantity(e.amount)),
                "account": e.account.value,
                "side": e.side.value,
                "reverses": e.reverses_id,
            }
            for e in entries
        ],
        "net": str(quantity(net_receivable(entries))),
    }


@app.post("/api/v1/requests/{uid}/usage")
@guard(Require.authenticated(), Require.permission(PERM_INGEST))
async def api_usage_ingest(request, uid: str, body: UsageBody):
    """Take one usage report from the router and enqueue the rater.

    Idempotent by the report's natural key: the same report twice answers
    200 with ``duplicate: true`` and writes nothing; the same key with
    different metrics is a 409. Rating runs on the durable queue, never here.

    A trailer may carry the attempt's timing block (``attempt``): validated
    before anything is taken (400 by name — a malformed value, or marks the
    stream's order makes impossible, or a ``request_duration`` the block's
    ``e2e_us`` contradicts), then buffered as the attempt's row once the
    usage is taken — an append, no database round trip. A replay buffers
    nothing again.
    """
    try:
        source = UsageSource(body.source)
    except ValueError:
        valid = ", ".join(sorted(s.value for s in INGESTIBLE_SOURCES))
        raise HTTPException(400, f"source must be one of {valid}") from None
    timing = (
        None if body.attempt is None else attempt_report(_attempt_fields(body.attempt))
    )
    taken = await report_trailer(
        uid,
        UsageReport(
            source=source,
            metrics=dict(body.metrics),
            facts=dict(body.facts),
            occurred_at=_aware(body.occurred_at, "occurred_at"),
            units=dict(body.units),
        ),
        timing,
        enqueue_rating=enqueue_rating,
        db=get_db(),
    )
    answer = taken.ingested.to_json()
    if taken.attempt is not None:
        answer["attempt"] = timing_json(taken.attempt)
    return Response.json(answer, status=201 if taken.ingested.created else 200)


# ── Client applications (the organization's own) ─────────────────────────────

_APP_MANAGER = (Require.org_member(), Require.org_permission(PERM_MANAGE_APPS))


@app.get("/api/v1/apps")
@guard(Require.org_member())
async def api_apps(request):
    """The acting organization's applications — the units its traffic is
    attributed to — each with the keys bound to it now (their ids). Another
    organization's are never listed, and no provider reads them."""
    return {"apps": await org_apps(require_org_id(), get_db())}


@app.post("/api/v1/apps")
@guard(*_APP_MANAGER)
async def api_app_register(request, body: ClientAppBody):
    """Register an application (``clientapp.manage``). 400 for a malformed
    slug, name or origin; 409 for a slug used before, an origin another
    active app has, or an organization at its cap."""
    registered = await register_app(
        require_org_id(),
        ClientAppSpec(body.slug, body.display_name, body.origin, body.public),
        by=_user_id(request),
        db=get_db(),
    )
    return Response.json(app_json(registered), status=201)


@app.post("/api/v1/apps/{slug}/rename")
@guard(*_APP_MANAGER)
async def api_app_rename(request, slug: str, body: ClientAppRenameBody):
    """A new display name for one of the organization's applications (its
    slug never changes)."""
    renamed = await rename_app(require_org_id(), slug, body.display_name, db=get_db())
    return app_json(renamed)


@app.post("/api/v1/apps/{slug}/retire")
@guard(*_APP_MANAGER)
async def api_app_retire(request, slug: str):
    """Retire an application: it attributes no new request and its key
    bindings end; the requests it was given keep it."""
    retired = await retire_app(
        require_org_id(), slug, by=_user_id(request), db=get_db()
    )
    return app_json(retired)


@app.post("/api/v1/apps/{slug}/keys")
@guard(*_APP_MANAGER)
async def api_app_bind(request, slug: str, body: KeyBindingBody):
    """Bind one of the organization's keys to the application from now:
    every request the key sends is the app's, whatever its headers say."""
    binding = await bind_key(
        require_org_id(),
        body.key,
        slug,
        by=_user_id(request),
        db=get_db(),
    )
    return Response.json(
        {
            "app": slug,
            "key": body.key,
            "valid_from": binding.valid_from.isoformat(),
        },
        status=201,
    )


@app.post("/api/v1/apps/unbind")
@guard(*_APP_MANAGER)
async def api_app_unbind(request, body: KeyBindingBody):
    """End a key's binding now; its requests are attributed by their
    headers again."""
    ended = await unbind_key(
        require_org_id(), body.key, by=_user_id(request), db=get_db()
    )
    return {"key": body.key, "ended": ended}


@app.post("/api/v1/requests/{uid}/attempts")
@guard(Require.authenticated(), Require.permission(PERM_INGEST))
async def api_attempt_ingest(request, uid: str, body: AttemptTimingBody):
    """Take one attempt that produced no usage — a connect failure, an
    upstream error before the first byte, a timeout, a client that went away
    — as the router measured it. The router's alone, like usage. Buffered
    (an append, no database round trip), idempotent by the request and the
    attempt number; 202 with the receipt. 400 by name for a malformed or
    contradictory block (a succeeded attempt is reported with its usage),
    404 for a request that does not exist."""
    row = await report_attempt(uid, attempt_report(_attempt_fields(body)), get_db())
    return Response.json(timing_json(row), status=202)


@app.post("/api/v1/requests/{uid}/cancel")
@guard(Require.authenticated(), Require.permission(PERM_INGEST))
async def api_request_cancel(request, uid: str, body: CancelRequestBody):
    """The router reports a request cancelled while in flight — the client
    went away or the call was given up (the router's alone, like usage).

    The request is ``cancelled`` and finished now: its place in flight in
    every quota is freed and an estimate's hold released. It is billed only
    what its usage measured — a trailer for the part that ran is still taken
    and rated; with none it is billed nothing. The cancelled attempt's timing
    (``attempt``, outcome ``cancelled``) is validated first (400 by name) and
    buffered once the cancel commits. A replay answers 200 ``duplicate:
    true`` and buffers nothing again; 409 for a request that ended otherwise
    or a batch item; 404 for one that does not exist."""
    timing = (
        None if body.attempt is None else attempt_report(_attempt_fields(body.attempt))
    )
    taken = await report_cancel(uid, timing, db=get_db())
    answer = taken.cancelled.to_json()
    if taken.attempt is not None:
        answer["attempt"] = timing_json(taken.attempt)
    return answer


@app.post("/api/v1/requests/{uid}/fail")
@guard(Require.authenticated(), Require.permission(PERM_INGEST))
async def api_request_fail(request, uid: str, body: FailRequestBody):
    """The router reports a request failed in flight with nothing to fall
    back to — its stream broke after the first byte, or every candidate
    after it was refused (the router's alone, like usage and cancel).

    The request is ``failed`` with ``error_code`` the body's
    ``error_class``, finished now: its place in flight in every quota is
    freed and an estimate's hold released; it is billed only what its usage
    measured (a trailer for the part that ran is still taken). The failed
    attempt's timing (``attempt``) is validated first and buffered once the
    failure commits. 400 by name for an error class that is no failure
    (``none``, ``client_cancel``) or an attempt that says otherwise; a
    replay answers 200 ``duplicate: true`` and buffers nothing again; 409
    for a request that ended otherwise or a batch item; 404 for one that
    does not exist."""
    error = failure_class(body.error_class)
    timing = (
        None if body.attempt is None else attempt_report(_attempt_fields(body.attempt))
    )
    taken = await report_failure(uid, error, timing, db=get_db())
    answer = taken.failed.to_json()
    if taken.attempt is not None:
        answer["attempt"] = timing_json(taken.attempt)
    return answer


# ── Batches (customer keys) and quota pools ──────────────────────────────────


@app.post("/api/v1/batches")
@guard(Require.org_member(), Require.org_permission(PERM_ACCEPT))
async def api_batch_submit(request, body: BatchBody):
    """Submit a batch: every item sold on the one batch-mode offer that serves
    them all, each a request frozen on its own snapshot, with a window of the
    mode's ``default_sla``.

    The same key and permission as an accept, and the same routing policy:
    the organization's, the attributed app's, the key's and the body's own
    ``provider`` object apply to every item. Refused 400 for a mode that is
    not a batch mode or duplicate ``custom_id``\\s; 403/409 as an accept is
    when the policy leaves an item no offer; 409 when no one offer serves
    every item; 429
    when the organization's batch quota pool cannot hold every item (the
    realtime pool is never spent by a batch). Items complete through the
    router's usage reports like any request; an item whose window ends with
    none expires, billed nothing.
    """
    user = request.user
    client_app, referer = _app_headers(request)
    view = await submit_batch(
        BatchOrder(
            model=body.model,
            mode=body.mode,
            tier=body.tier,
            items=tuple(
                BatchItemSpec(
                    i.custom_id, i.tokens_in, i.max_tokens_out, dict(i.quantities)
                )
                for i in body.items
            ),
            allow_providers=tuple(body.allow_providers),
            attributes=dict(body.attributes),
            currency=body.currency,
            client_app=client_app,
            referer=referer,
            provider=_request_policy(request, body.provider),
            used_parameters=tuple(body.used_parameters),
            roles=request_org_roles(request),
        ),
        org_id=require_org_id(),
        user_id=user.id,
        key_id=user.key_id if isinstance(user, OrgPrincipal) else None,
        db=get_db(),
    )
    return Response.json(view.to_json(), status=201)


@app.get("/api/v1/batches")
@guard(Require.org_member())
async def api_batches(request):
    """The acting organization's latest batches, newest first, each with its
    derived state."""
    views = await org_jobs(require_org_id(), get_db())
    return {"batches": [view.to_json() for view in views]}


@app.get("/api/v1/batches/{uid}")
@guard(Require.org_member())
async def api_batch(request, uid: str):
    """One of the acting organization's batches: its state (derived from its
    items, never stored), each item's state and what it was billed. Another
    organization's batch is a 404, the answer for one that does not exist."""
    view = await org_job(require_org_id(), uid, get_db())
    return view.to_json()


@app.get("/api/quotas")
@guard(Require.org_member())
async def api_quotas(request):
    """The acting organization's quotas: every grant in force (its plan, its
    scope and each limit as read now — allowed, used, remaining) and each
    pool's organization-wide in-flight limit (``null`` = none) and how many
    of its requests are in flight in it."""
    org_id = require_org_id()
    db = get_db()
    views = await grant_views(utc_now(), db, org_id)
    usages = await pool_usage(org_id, views, db)
    return {
        "grants": [view.to_json() for view in views],
        "pools": [usage.to_json() for usage in usages],
    }


@app.post("/api/quotas")
@guard(Require.authenticated(), Require.permission(PERM_GRANT_QUOTA))
async def api_quota_grant(request, body: QuotaGrantBody):
    """Put a plan in force for an organization's use of the pool ``mode``
    draws from — narrowed to one of its keys, a listing or an offer when
    named — from now (the operator's). The grant in force for the same scope
    ends where this begins."""
    grant = await grant_plan(
        GrantSpec(
            body.org_id,
            body.plan,
            body.mode,
            key_id=body.key_id,
            listing_id=body.listing_id,
            offer_id=body.offer_id,
        ),
        by=_user_id(request),
        db=get_db(),
    )
    return Response.json(_grant_json(grant), status=201)


class CreditLimitBody(BaseModel):
    """An organization's credit limit in one currency from now (a decimal
    string; null ends credit management there) and why."""

    currency: str = VField(default="USD", min_length=3, max_length=3)
    limit: str | None = VField(default=None, max_length=64)
    reason: str = VField(default="", max_length=200)


class PaymentBody(BaseModel):
    """Money received from an organization: amount (a decimal string), in
    ``currency``, named by the payment's own reference (idempotent)."""

    currency: str = VField(default="USD", min_length=3, max_length=3)
    amount: str = VField(min_length=1, max_length=64)
    reference: str = VField(min_length=1, max_length=MAX_REF)


@app.post("/api/credit/{org_id:int}/limit")
@guard(Require.authenticated(), Require.permission(PERM_MANAGE_CREDIT))
async def api_credit_limit(request, org_id: int, body: CreditLimitBody):
    """Set an organization's credit limit in a currency from now (the
    operator's): the limit in force ends where this begins, every limit kept
    with who set it and why; ``limit: null`` ends credit management there.
    The exposure as it now stands."""
    db = get_db()
    org = _row_id(org_id, Organization, "organization")
    await set_credit_limit(
        org,
        body.currency,
        None if body.limit is None else parse_amount("limit", body.limit),
        by=_user_id(request),
        reason=body.reason,
        db=db,
    )
    return exposure_json(await exposure(org, body.currency, await db_now(db), db))


@app.post("/api/credit/{org_id:int}/payments")
@guard(Require.authenticated(), Require.permission(PERM_MANAGE_CREDIT))
async def api_credit_payment(request, org_id: int, body: PaymentBody):
    """Record money received from an organization (the operator's): its
    receivable falls by it. Idempotent by ``reference``: 201 when recorded,
    200 when that reference was recorded already on the same terms, 409 when
    it was recorded on other terms (another organization, currency or
    amount). The exposure after."""
    db = get_db()
    org = _row_id(org_id, Organization, "organization")
    recorded = await record_payment(
        org,
        body.currency,
        parse_amount("amount", body.amount),
        body.reference,
        by=_user_id(request),
        db=db,
    )
    return Response.json(
        exposure_json(await exposure(org, body.currency, await db_now(db), db)),
        status=201 if recorded else 200,
    )


@app.post("/api/credit/payments/{reference}/reverse")
@guard(Require.authenticated(), Require.permission(PERM_MANAGE_CREDIT))
async def api_credit_payment_reverse(request, reference: str, body: EndBody):
    """Reverse a recorded payment (the operator's: a chargeback, a payment
    recorded by mistake): its organization's receivable goes back up by it,
    the payment kept with who reversed it and why. 404 for no such payment;
    409 for one reversed already. The organization's exposure after."""
    db = get_db()
    payment = await reverse_payment(
        reference, by=_user_id(request), reason=body.reason, db=db
    )
    return exposure_json(
        await exposure(payment.org_id, payment.currency, await db_now(db), db)
    )


@app.get("/api/credit/{org_id:int}/history")
@guard(Require.authenticated(), Require.permission(PERM_MANAGE_CREDIT))
async def api_credit_history(request, org_id: int):
    """An organization's credit history (the operator's audit): every limit
    it had with who set it and why, its payments (reversed ones included)
    and its authorization holds (ended ones included), newest first."""
    history = await credit_history(
        _row_id(org_id, Organization, "organization"), get_db()
    )
    return history.to_json()


@app.get("/api/credit/{org_id:int}")
@guard(Require.authenticated(), Require.permission(PERM_MANAGE_CREDIT))
async def api_credit_read(request, org_id: int):
    """An organization's credit (the operator's read): its exposure in
    ``currency`` (query, default USD) and its open authorization holds."""
    db = get_db()
    org = _row_id(org_id, Organization, "organization")
    return await _credit_json(org, request.query("currency", ""), db)


@app.get("/api/v1/credit")
@guard(Require.org_member())
async def api_my_credit(request):
    """The acting organization's own credit: its exposure in ``currency``
    (query, default USD) and its open authorization holds."""
    return await _credit_json(require_org_id(), request.query("currency", ""), get_db())


async def _credit_json(org: int, raw_currency: str, db) -> dict[str, JSONValue]:
    """An organization's credit in the currency ``raw_currency`` names
    (empty: USD; a code the currency authority does not know: 400)."""
    currency = credit_currency(raw_currency)
    return {
        **exposure_json(await exposure(org, currency, await db_now(db), db)),
        "holds": [hold_json(h) for h in await open_holds(org, db)],
    }


@app.post("/api/quotas/{grant_id:int}/end")
@guard(Require.authenticated(), Require.permission(PERM_GRANT_QUOTA))
async def api_quota_grant_end(request, grant_id: int, body: EndBody):
    """End a grant now (the operator's): from now no grant of its scope
    limits it — to stop an organization buying, put a plan of zeros in force
    instead. The grant stays on the ledger with who ended it and why. 404 for
    a grant that does not exist; 400 for one not in force now."""
    grant = await end_grant(
        _row_id(grant_id, QuotaGrant, "grant"),
        by=_user_id(request),
        reason=body.reason,
        db=get_db(),
    )
    return _grant_json(grant)


def _grant_json(grant: QuotaGrant) -> dict[str, JSONValue]:
    return {
        "id": grant.id,
        "org_id": grant.org_id,
        "plan_id": grant.plan_id,
        "pool_mode_id": grant.pool_mode_id,
        "key_id": grant.key_id,
        "listing_id": grant.listing_id,
        "offer_id": grant.offer_id,
        "valid_from": _iso(grant.valid_from),
        "valid_until": _iso(grant.valid_until),
        "ended_at": _iso(grant.ended_at),
        "reason": grant.reason,
    }


def _plan_json(plan: QuotaPlan) -> dict[str, JSONValue]:
    return {
        "id": plan.id,
        "name": plan.name,
        "max_in_flight": plan.max_in_flight,
        "requests_per_minute": plan.requests_per_minute,
        "tokens_per_minute": plan.tokens_per_minute,
        "requests_per_day": plan.requests_per_day,
    }


@app.get("/api/quota-plans")
@guard(
    Require.authenticated(),
    Require.any_of(Require.org_member(), Require.permission(PERM_GRANT_QUOTA)),
)
async def api_quota_plans(request):
    """Every quota plan: a name and its limits — for a member of an
    organization on the marketplace (plans are what a grant can put in force
    for it) and the operator who grants them; an account in no organization
    reads none."""
    plans = await QuotaPlan.objects.using(get_db()).order_by("id").all()
    return {"plans": [_plan_json(plan) for plan in plans]}


@app.post("/api/quota-plans")
@guard(Require.authenticated(), Require.permission(PERM_GRANT_QUOTA))
async def api_quota_plan_create(request, body: QuotaPlanBody):
    """Make a named set of limits (the operator's). A plan never changes; a
    new set of limits is a new name (409 for a taken one)."""
    plan = await create_plan(
        PlanSpec(
            body.name,
            max_in_flight=body.max_in_flight,
            requests_per_minute=body.requests_per_minute,
            tokens_per_minute=body.tokens_per_minute,
            requests_per_day=body.requests_per_day,
        ),
        by=_user_id(request),
        db=get_db(),
    )
    return Response.json(_plan_json(plan), status=201)


# ── Reserved capacity ────────────────────────────────────────────────────────


@app.post("/api/provider/deployments/{deployment_id:int}/capacity")
@guard(Require.org_member(), Require.org_permission(PERM_PUBLISH))
async def api_capacity_declare(request, deployment_id: int, body: CapacityBody):
    """Declare how many requests one of the provider's deployments serves at
    once — the inventory reservations are sold from. It only grows."""
    provider = await _acting_provider()
    view = await declare_capacity(
        provider,
        _row_id(deployment_id, Deployment, "deployment"),
        body.seats,
        db=get_db(),
    )
    return Response.json(view.to_json(), status=201)


@app.get("/api/provider/deployments/{deployment_id:int}/capacity")
@guard(Require.org_member(), Require.org_permission(PERM_PUBLISH))
async def api_capacity(request, deployment_id: int):
    """One of the provider's deployments' inventory now: seats declared,
    reserved and free."""
    provider = await _acting_provider(selling=False)
    db = get_db()
    deployment = await owned_deployment(
        provider, _row_id(deployment_id, Deployment, "deployment"), db
    )
    return (await capacity_view(deployment.id, utc_now(), db)).to_json()


@app.post("/api/v1/reservations")
@guard(Require.org_member(), Require.org_permission(PERM_ACCEPT))
async def api_reserve(request, body: ReservationBody):
    """Reserve seats of an offer's deployment for a term: paid concurrency.

    The same key and permission as an accept. The seats are how many of the
    organization's requests on the offer may be in flight; the reservation is
    billed at purchase on the offer's card (seat-hours × its seat-hour price,
    split three ways by the contract in force, balanced). The term starts at
    the database's clock when the deployment is locked for it; a stated
    ``seat_hour_price`` must be the price in force then (409 otherwise). 409
    when the deployment has too few seats free for the whole term —
    reservations never oversubscribe what it declared. A cancel keeps the
    first hour."""
    view = await reserve(
        ReservationOrder(
            model=body.model,
            tier=body.tier,
            offer_id=body.offer_id,
            seats=body.seats,
            hours=body.hours,
            mode=body.mode,
            currency=body.currency,
            seat_hour_price=None
            if body.seat_hour_price is None
            else Fraction(parse_amount("seat_hour_price", body.seat_hour_price)),
        ),
        org_id=require_org_id(),
        user_id=request.user.id,
        db=get_db(),
    )
    return Response.json(view.to_json(), status=201)


@app.post("/api/v1/reservations/{uid}/cancel")
@guard(Require.org_member(), Require.org_permission(PERM_ACCEPT))
async def api_reservation_cancel(request, uid: str, body: EndBody):
    """Cancel one of the acting organization's reservations now (the key
    and permission that bought it): its seats return to the deployment from
    now and the unused share of its term after the hours kept at purchase
    (``non_refundable_until``) is given back — each line of its bill
    reversed at that exact share, balanced. What ran, and the kept hours,
    are kept. 404 for a
    reservation that is not the organization's; 409 for one ended or
    cancelled already."""
    view = await cancel_reservation(
        uid,
        org_id=require_org_id(),
        by=request.user.id,
        reason=body.reason,
        db=get_db(),
    )
    return view.to_json()


@app.get("/api/v1/reservations")
@guard(Require.org_member())
async def api_reservations(request):
    """The acting organization's reservations, newest first, with their bill."""
    views = await org_reservations(require_org_id(), get_db())
    return {"reservations": [view.to_json() for view in views]}


# ── Settlement: provider reports, usage, issues ──────────────────────────────


@app.post("/api/provider/reports")
@guard(Require.org_member(), Require.org_permission(PERM_REPORT))
async def api_provider_report(request, body: ProviderReportBody):
    """A provider's own report of one request's usage, from its billing system.

    Authenticate with the provider organization's key, minted by a member
    holding ``reporter``. Before the request's report deadline the report
    becomes the request's final usage and the rater reverses the trailer's
    lines and writes the report's (201, ``outcome: superseded``); after it the
    lines stay as they are and an issue is opened for the operator (201,
    ``outcome: issue_opened``). The same generation id again answers 200 with
    ``duplicate: true``; with different numbers 409. A request sold on another
    provider's listing is a 403. A paused or suspended provider still reports
    the requests it already sold.
    """
    provider = await _acting_provider(selling=False)
    taken = await ingest_provider_report(
        provider,
        ProviderReport(
            request_uid=body.request_id,
            generation_id=body.generation_id,
            metrics=dict(body.metrics),
            facts=dict(body.facts),
            occurred_at=_aware(body.occurred_at, "occurred_at"),
            units=dict(body.units),
        ),
        enqueue_rating=enqueue_rating,
        engine=engine,
        db=get_db(),
    )
    duplicate = taken.outcome is ReportOutcome.DUPLICATE
    return Response.json(taken.to_json(), status=200 if duplicate else 201)


@app.get("/api/usage")
@guard(Require.org_member())
async def api_usage(request):
    """This month's final usage of the acting organization, total and per
    member, per metric (requests, input and output tokens, reasoning tokens,
    seconds of audio …, each its canonical quantity) — counted once per
    request, when its usage became final (a provider report before the
    deadline, or the finalize job at it)."""
    org_id = require_org_id()
    dimensions = await catalog_dimensions()
    # A code the catalog gained since the meter was declared is a dimension
    # from now on (no statement once this engine has it).
    await engine.add_dimensions(USAGE_METER, dimensions)
    report = await usage_report(engine, org_id, USAGE_METER, dimensions)
    return report.to_json()


@app.get("/api/issues")
@guard(Require.authenticated(), Require.permission(PERM_RESOLVE_ISSUES))
async def api_issues(request):
    """Every issue, newest first, with its state history — the operator's
    queue."""
    rows = await UsageIssue.objects.order_by("-id").limit(500).all()
    return {
        "issues": [
            view.to_json(operator=True) for view in await issue_views(rows, get_db())
        ]
    }


def _credit(raw: str | None) -> Decimal | None:
    """A credit as the exact decimal written — refused 400 otherwise."""
    if raw is None:
        return None
    try:
        return parse_amount("credit", raw)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


def _acceptance(body: IssueDecisionBody) -> Acceptance:
    return Acceptance(
        metrics=None if body.metrics is None else dict(body.metrics),
        credit=_credit(body.credit),
        funded_by=_enum_value(FundedBy, body.funded_by, "funded_by"),
        units=dict(body.units),
    )


def _subject_ref(body: IssueOpenBody) -> SubjectRef:
    return SubjectRef(_enum_value(IssueSubject, body.subject, "subject"), body.id)


@app.post("/api/issues")
@guard(Require.authenticated(), Require.permission(PERM_RESOLVE_ISSUES))
async def api_platform_issue_open(request, body: IssueOpenBody):
    """The operator opens an issue on any request, job or statement line."""
    issue = await open_party_issue(
        _subject_ref(body),
        actor=Actor(None, _user_id(request)),
        kind=_enum_value(IssueKind, body.kind, "kind"),
        detail=body.detail,
        amount_claimed=_credit(body.amount_claimed),
        db=get_db(),
    )
    return Response.json(
        (await issue_views([issue], get_db()))[0].to_json(operator=True), status=201
    )


@app.post("/api/issues/{uid}/accept")
@guard(Require.authenticated(), Require.permission(PERM_RESOLVE_ISSUES))
async def api_issue_accept(request, uid: str, body: IssueDecisionBody):
    """Accept an unsettled issue. A late report's disputed usage becomes the
    request's (an adjustment record) and the rater reverses and replaces its
    lines, in the settlement period open when it runs; ``metrics`` re-rates a
    usage dispute to corrected usage; ``credit`` credits the opener, funded by
    ``funded_by``. 409 when the issue is already decided."""
    view = await accept_issue(
        uid,
        by=_user_id(request),
        note=body.note,
        enqueue_rating=enqueue_rating,
        engine=engine,
        effect=_acceptance(body),
        db=get_db(),
    )
    return view.to_json(operator=True)


@app.post("/api/issues/{uid}/reject")
@guard(Require.authenticated(), Require.permission(PERM_RESOLVE_ISSUES))
async def api_issue_reject(request, uid: str, body: IssueDecisionBody):
    """Reject an open issue: the disputed report is superseded and the
    request's lines stay. 409 when the issue is no longer open."""
    view = await reject_issue(uid, by=_user_id(request), note=body.note, db=get_db())
    return view.to_json(operator=True)


# ── Statements (both sides of the same lines) ────────────────────────────────


@app.get("/api/statement")
@guard(Require.org_member())
async def api_statement(request):
    """The acting organization's receivable: the lines it owes, by request,
    a page at a time (``?cursor=<the previous page's next_cursor>&limit=``,
    the requests under ``results``), with its totals per currency over every
    request."""
    cursor, limit = _statement_page(request)
    owed = await statement(
        require_org_id(),
        LedgerAccount.CUSTOMER_RECEIVABLE,
        db=get_db(),
        cursor=cursor,
        limit=limit,
    )
    return owed.to_json()


@app.get("/api/provider/statement")
@guard(*_PUBLISHER)
async def api_provider_statement(request):
    """The acting provider's payable: every line the platform owes it, by
    request — the same rated requests a customer's statement shows, the
    provider's side of them — a paused or suspended provider included."""
    provider = await _acting_provider(selling=False)
    cursor, limit = _statement_page(request)
    owed = await statement(
        provider.org_id,
        LedgerAccount.PROVIDER_PAYABLE,
        db=get_db(),
        cursor=cursor,
        limit=limit,
    )
    return owed.to_json()


def _statement_page(request) -> tuple[str | None, int]:
    """A statement page's ``?cursor=`` (a previous page's ``next_cursor``)
    and size, bounded (the cursor by ``decode_cursor``, which refuses one
    past ``CURSOR_MAX_LENGTH``)."""
    cursor = request.query("cursor") or None
    raw = request.query("limit")
    limit = (
        STATEMENT_PAGE
        if not raw
        else bounded_int(raw, name="limit", lo=1, hi=STATEMENT_PAGE_MAX)
    )
    return cursor, limit


# ── Issues the parties open, answer and withdraw ────────────────────────────


def _party(request) -> Actor:
    """The acting organization's member, as an issue's actor."""
    return Actor(require_org_id(), _user_id(request))


@app.post("/api/v1/issues")
@guard(Require.org_member(), Require.org_permission(PERM_DISPUTE))
async def api_issue_open(request, body: IssueOpenBody):
    """Open an issue on one of the organization's own sales: a request it
    bought or sold, a batch it submitted, a line of its statement. 404 for a
    subject that is not the organization's (the answer for one that does not
    exist); 400 for a kind it may not open or not on that subject; 409 once
    the subject's dispute window has closed. 201 with the issue; both parties
    are told (``issue.open``)."""
    issue = await open_party_issue(
        _subject_ref(body),
        actor=_party(request),
        kind=_enum_value(IssueKind, body.kind, "kind"),
        detail=body.detail,
        amount_claimed=_credit(body.amount_claimed),
        db=get_db(),
    )
    return Response.json(
        (await issue_views([issue], get_db()))[0].to_json(), status=201
    )


@app.get("/api/v1/issues")
@guard(Require.org_member())
async def api_org_issues(request):
    """The issues about the organization's own sales — as the customer or as
    the provider — newest first, with their histories. Nobody else's."""
    views = await org_issues(require_org_id(), get_db())
    return {"issues": [view.to_json() for view in views]}


@app.get("/api/v1/issues/{uid}")
@guard(Require.org_member())
async def api_org_issue(request, uid: str):
    """One issue about the organization's own sales; another's is a 404."""
    view = await org_issue(require_org_id(), uid, get_db())
    return view.to_json()


@app.post("/api/v1/issues/{uid}/answer")
@guard(Require.org_member(), Require.org_permission(PERM_DISPUTE))
async def api_issue_answer(request, uid: str, body: IssueNoteBody):
    """The counterparty answers an open issue (``open`` → ``answered``);
    403 for the opener, 409 once it is decided, 404 for an issue that is not
    the organization's."""
    await org_issue(require_org_id(), uid, get_db())
    view = await answer_issue(uid, _party(request), body.note, db=get_db())
    return view.to_json()


@app.post("/api/v1/issues/{uid}/withdraw")
@guard(Require.org_member(), Require.org_permission(PERM_DISPUTE))
async def api_issue_withdraw(request, uid: str, body: IssueNoteBody):
    """The opener withdraws an unsettled issue; 403 for the counterparty,
    409 once it is decided, 404 for an issue that is not the organization's."""
    await org_issue(require_org_id(), uid, get_db())
    view = await withdraw_issue(uid, _party(request), body.note, db=get_db())
    return view.to_json()


# ── Statements of closed periods, and the close ─────────────────────────────


@app.get("/api/statements")
@guard(Require.org_member())
async def api_statements(request):
    """The statements issued to the organization — its invoices and, for a
    provider, its settlements — newest period first. Nobody else's."""
    rows = await org_statements(require_org_id(), get_db())
    return {"statements": [statement_summary(s) for s in rows]}


@app.get("/api/statements/{uid}")
@guard(Require.org_member())
async def api_statement_issued(request, uid: str):
    """One statement issued to the organization, with its lines; another's
    is a 404."""
    found = await org_statement(require_org_id(), uid, get_db())
    return found.to_json()


@app.get("/api/settlement/periods")
@guard(Require.authenticated(), Require.permission(PERM_CLOSE_PERIODS))
async def api_settlement_periods(request):
    """The closed periods, newest first, each with its accounts — a list,
    never a recomputation: whether one still reconciles is read per period
    (``GET /api/settlement/periods/{period}/{currency}``)."""
    return {"periods": [period_json(p) for p in await closed_periods(get_db())]}


@app.get("/api/settlement/periods/{period}/{currency}")
@guard(Require.authenticated(), Require.permission(PERM_CLOSE_PERIODS))
async def api_settlement_period(request, period: str, currency: str):
    """One closed period with its accounts and whether its lines still
    reconcile to what its close issued (its books recomputed now). 404 for
    a period that is not closed; 400 for a label that is not ``YYYY-MM``."""
    try:
        start = parse_period(period)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    db = get_db()
    found = (
        await SettlementPeriod.objects.using(db)
        .filter(currency=currency[:3].upper(), period_start=start)
        .first()
    )
    if found is None:
        raise MarketNotFound(f"no closed {period[:7]} {currency[:3]} period")
    return {**period_json(found), "findings": await reconcile(found, db)}


@app.get("/api/settlement/statements/{uid}")
@guard(Require.authenticated(), Require.permission(PERM_CLOSE_PERIODS))
async def api_settlement_statement(request, uid: str):
    """Any statement, the platform's book included — the operator's."""
    found = await org_statement(None, uid, get_db())
    return found.to_json()


@app.post("/api/settlement/close")
@guard(Require.authenticated(), Require.permission(PERM_CLOSE_PERIODS))
async def api_settlement_close(request, body: PeriodCloseBody):
    """Close a settlement period of one currency: every party's statement
    issued from the period's lines, the providers' reserves held and
    released, all reconciled before it commits. 409 for a period that has
    not ended, one already closed, or one with an earlier period still open;
    400 for a period that is not ``YYYY-MM`` or a currency the marketplace
    does not price in."""
    try:
        period = parse_period(body.period)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    closed = await close_period(
        billing_currency(body.currency),
        period,
        by=_user_id(request),
        db=get_db(),
    )
    return Response.json(
        {
            **period_json(closed.period),
            "statements": [statement_summary(s) for s in closed.statements],
            "reserve": [
                {
                    "kind": m.kind.value,
                    "provider_org_id": m.provider_org_id,
                    "contract_id": m.contract_id,
                    "period": m.reserve_period.isoformat()[:7],
                    "amount": str(quantity(m.amount)),
                }
                for m in closed.moves
            ],
        },
        status=201,
    )


# ── Providers and contracts (the operator) ──────────────────────────────────


@app.post("/api/providers/{provider_id:int}/state")
@guard(Require.authenticated(), Require.permission(PERM_PROVIDER_STATE))
async def api_provider_state(request, provider_id: int, body: ProviderStateBody):
    """Pause, suspend or reinstate a provider and re-route every listing it
    has, in one transaction. A provider that is not active sells nothing new;
    what it already sold still settles. 404 for a provider that does not
    exist."""
    state = _enum_value(ProviderState, body.state, "state")
    provider = await set_provider_state(
        _row_id(provider_id, Provider, "provider"), state, db=get_db()
    )
    return {"id": provider.id, "slug": provider.slug, "state": provider.state.value}


@app.post("/api/contracts")
@guard(Require.authenticated(), Require.permission(PERM_SIGN))
async def api_contract_sign(request, body: ContractBody):
    """Sign a contract version for one scope, from ``valid_from`` (now).

    The scope's current version ends where this one begins; requests already
    accepted keep the version they froze. Refused 400 for a take outside
    0–10000 basis points, parties the kind does not name, or a start in the
    past; 404 for a party that does not exist; 409 when a later version of
    the scope is already signed.
    """
    try:
        kind = ContractKind(body.kind)
    except ValueError:
        valid = ", ".join(k.value for k in ContractKind)
        raise HTTPException(400, f"kind must be one of {valid}") from None
    contract = await sign_contract(
        ContractSpec(
            kind=kind,
            take_bps=body.take_bps,
            provider_id=body.provider_id,
            listing_id=body.listing_id,
            customer_org_id=body.customer_org_id,
            valid_from=_aware(body.valid_from, "valid_from"),
            report_deadline=DEFAULT_REPORT_DEADLINE
            if body.report_deadline_seconds is None
            else timedelta(seconds=body.report_deadline_seconds),
            take_base=_enum_value(TakeBase, body.take_base, "take_base"),
            provider_funding_bps=body.provider_funding_bps,
            platform_funding_bps=body.platform_funding_bps,
            reserve_bps=body.reserve_bps,
            honours_bid_cap=body.honours_bid_cap,
        ),
        by=_user_id(request),
        db=get_db(),
    )
    return Response.json(_contract_json(contract), status=201)


def _contract_json(contract: Contract) -> dict[str, JSONValue]:
    """A contract version's terms: the take, what it is a share of, the
    discounts it funds, the dispute reserve and the report deadline, and
    when it holds."""
    return {
        "id": contract.id,
        "scope": contract.scope,
        "kind": contract.kind.value,
        "listing_id": contract.listing_id,
        "take_bps": contract.take_bps,
        "take_base": contract.take_base.value,
        "provider_funding_bps": contract.provider_funding_bps,
        "platform_funding_bps": contract.platform_funding_bps,
        "reserve_bps": contract.reserve_bps,
        "honours_bid_cap": contract.honours_bid_cap,
        "report_deadline_seconds": int(contract.report_deadline.total_seconds()),
        "valid_from": _iso(contract.valid_from),
        "valid_until": _iso(contract.valid_until),
    }


@app.get("/api/provider/contracts")
@guard(*_PUBLISHER)
async def api_provider_contracts(request):
    """The terms the acting provider settles under — read-only (contracts are
    the operator's, ``contract.sign``): every version in force now or signed
    to start later whose scope reaches its sales — the platform default, its
    own, one of its listings', a customer rider on one of its listings (the
    customer named by its organization's slug: the provider is a party to
    those terms) — and, per listing, the version an ordinary sale is made
    under now. A paused or suspended provider still reads them: it still
    settles what it sold."""
    provider = await _acting_provider(selling=False)
    db = get_db()
    listings = (
        await Listing.objects.filter(provider_id=provider.id).order_by("id").all()
    )
    terms = await provider_terms(
        provider.id, [listing.id for listing in listings], utc_now(), db
    )
    riders = sorted(
        {c.customer_org_id for c in terms.contracts if c.customer_org_id is not None}
    )
    customers = (
        {o.id: o.slug for o in await Organization.objects.filter(id__in=riders).all()}
        if riders
        else {}
    )
    return {
        "at": terms.at.isoformat(),
        "contracts": [
            {
                **_contract_json(c),
                "customer": None
                if c.customer_org_id is None
                else customers.get(c.customer_org_id, ""),
                "in_force": c.valid_from <= terms.at,
            }
            for c in terms.contracts
        ],
        "listings": [
            {
                "id": listing.id,
                "display_name": listing.display_name,
                "state": listing.state.value,
                "contract_id": terms.governing.get(listing.id),
            }
            for listing in listings
        ],
    }


# ── Promotions ───────────────────────────────────────────────────────────────


def _promotion_spec(body: PromotionBody) -> ModifierSpec:
    """A promotion body as the verbs' spec."""
    kind = _enum_value(ModifierKind, body.kind, "kind")
    return ModifierSpec(
        code=body.code,
        kind=kind,
        percent_bps=body.percent_bps,
        amount=None if body.amount is None else parse_amount("amount", body.amount),
        per=Decimal(body.per),
        dimension=body.dimension,
        unit=body.unit,
        offer_id=None
        if body.offer_id is None
        else _row_id(body.offer_id, Offer, "offer"),
        listing_id=None
        if body.listing_id is None
        else _row_id(body.listing_id, Listing, "listing"),
        customer_org_id=body.customer_org_id,
        predicate_id=body.predicate_id,
        exclusive=body.exclusive,
        priority=body.priority,
        valid_from=_aware(body.valid_from, "valid_from"),
        valid_until=_aware(body.valid_until, "valid_until"),
        description=body.description,
    )


@app.post("/api/provider/promotions")
@guard(*_PUBLISHER)
async def api_provider_promotion(request, body: PromotionBody):
    """Publish a promotion the acting provider funds, on one of its own offers
    or listings (optionally for one customer): every discount it gives lowers
    what the provider is owed. Requests already accepted keep what they were
    sold under; one accepted while it is in force keeps it after it ends."""
    provider = await _acting_provider()
    row = await fund_provider_promotion(
        provider, _promotion_spec(body), by=_user_id(request), db=get_db()
    )
    return Response.json(promotion_json(row), status=201)


@app.get("/api/provider/promotions")
@guard(*_PUBLISHER)
async def api_provider_promotions(request):
    """The acting provider's promotions, every version, newest first."""
    provider = await _acting_provider(selling=False)
    rows = await promotions_of(provider_owner(provider.id), get_db())
    return {"promotions": [promotion_json(row) for row in rows]}


@app.post("/api/provider/promotions/{code}/end")
@guard(*_PUBLISHER)
async def api_provider_promotion_end(request, code: str):
    """End the acting provider's promotion ``code`` now."""
    provider = await _acting_provider(selling=False)
    row = await end_promotion(
        provider_owner(provider.id), code, by=_user_id(request), db=get_db()
    )
    return promotion_json(row)


@app.post("/api/promotions")
@guard(Require.authenticated(), Require.permission(PERM_FUND_PROMOTIONS))
async def api_platform_promotion(request, body: PromotionBody):
    """Publish a promotion the PLATFORM funds (the operator's): every discount
    it gives is a ``promo_expense`` line on the platform's book."""
    row = await fund_platform_promotion(
        _promotion_spec(body), by=_user_id(request), db=get_db()
    )
    return Response.json(promotion_json(row), status=201)


@app.get("/api/promotions")
@guard(Require.authenticated(), Require.permission(PERM_FUND_PROMOTIONS))
async def api_platform_promotions(request):
    """The platform's promotions, every version, newest first."""
    rows = await promotions_of(PLATFORM_OWNER, get_db())
    return {"promotions": [promotion_json(row) for row in rows]}


@app.post("/api/promotions/{code}/end")
@guard(Require.authenticated(), Require.permission(PERM_FUND_PROMOTIONS))
async def api_platform_promotion_end(request, code: str):
    """End the platform's promotion ``code`` now."""
    row = await end_promotion(PLATFORM_OWNER, code, by=_user_id(request), db=get_db())
    return promotion_json(row)


# ── Webhooks ─────────────────────────────────────────────────────────────────
#
# The organization's own endpoints (owner EntityRef("org", id)), through the
# platform's verbs: registering, rotating, pausing and removing one changes
# the organization, so it takes the organization-change permission (owner,
# admin). The events are the marketplace's (services.marketplace.notifications).

_ORG_ADMIN = (Require.org_member(), Require.org_permission(PERM_ORG_CHANGE))

_MARKETPLACE_EVENT_NAMES = frozenset(event.name for event in MARKETPLACE_EVENTS)


def _endpoint_json(
    endpoint: WebhookEndpoint, subscription: EndpointSubscription
) -> dict[str, JSONValue]:
    return {
        "id": endpoint.id,
        "url": endpoint.url,
        "description": endpoint.description,
        "event_types": list(subscription.event_types),
        "active": endpoint.is_active,
        "disabled_reason": endpoint.disabled_reason,
        "consecutive_failures": endpoint.consecutive_failures,
    }


@app.get("/api/webhooks")
@guard(*_ORG_ADMIN)
async def api_webhooks(request):
    """The organization's webhook endpoints, and the events it may subscribe
    to."""
    endpoints = await endpoints_for(org_owner(require_org_id()))
    subscriptions = await endpoint_subscriptions(endpoints)
    return {
        "events": [
            {"name": event.name, "label": event.label} for event in MARKETPLACE_EVENTS
        ],
        "endpoints": [_endpoint_json(e, subscriptions[e.id]) for e in endpoints],
    }


@app.post("/api/webhooks")
@guard(*_ORG_ADMIN)
async def api_webhook_create(request, body: WebhookBody):
    """Register an endpoint for the organization. The answer carries its
    signing secret — shown once, never again. Refused 400 for a URL the
    platform will not send to or an event the marketplace does not announce,
    409 past the per-organization endpoint limit. Never stored by a cache
    (the secret)."""
    return _no_store(Response.json(await _register_endpoint(body), status=201))


async def _register_endpoint(body: WebhookBody) -> dict[str, JSONValue]:
    """Register an endpoint for the acting organization (the route's and the
    portal's one verb, behind their ``organization.change`` guards): the
    endpoint, and its signing secret — shown once."""
    unknown = sorted(set(body.event_types) - _MARKETPLACE_EVENT_NAMES)
    if unknown:
        raise HTTPException(
            400,
            f"unknown event type(s) {', '.join(unknown)}; the marketplace "
            f"announces {', '.join(sorted(_MARKETPLACE_EVENT_NAMES))}",
        )
    created = await create_endpoint(
        org_owner(require_org_id()),
        body.url,
        event_types=body.event_types,
        description=body.description,
        db=get_db(),
    )
    return {
        **_endpoint_json(created.endpoint, created.subscription),
        "secret": created.secret,
    }


@app.post("/api/webhooks/{endpoint_id:int}/rotate")
@guard(*_ORG_ADMIN)
async def api_webhook_rotate(request, endpoint_id: int):
    """A new signing secret for the endpoint; the old one keeps signing beside
    it for the platform's overlap (24 hours). Never stored by a cache."""
    return _no_store(Response.json(await _rotate_endpoint(endpoint_id)))


async def _rotate_endpoint(endpoint_id: int) -> dict[str, JSONValue]:
    """Rotate the acting organization's endpoint's secret (the route's and
    the portal's one verb, behind their guards): the new secret."""
    secret = await rotate_secret(
        org_owner(require_org_id()), _row_id(endpoint_id, WebhookEndpoint, "endpoint")
    )
    return {"id": endpoint_id, "secret": secret}


@app.post("/api/webhooks/{endpoint_id:int}/active")
@guard(*_ORG_ADMIN)
async def api_webhook_active(request, endpoint_id: int, body: WebhookActiveBody):
    """Switch the endpoint on (its failure count cleared) or off (its
    deliveries not yet sent cancelled)."""
    await set_endpoint_active(
        org_owner(require_org_id()),
        _row_id(endpoint_id, WebhookEndpoint, "endpoint"),
        body.active,
    )
    return {"id": endpoint_id, "active": body.active}


@app.delete("/api/webhooks/{endpoint_id:int}")
@guard(*_ORG_ADMIN)
async def api_webhook_delete(request, endpoint_id: int):
    """Remove the endpoint, its deliveries and their attempts."""
    await delete_endpoint(
        org_owner(require_org_id()), _row_id(endpoint_id, WebhookEndpoint, "endpoint")
    )
    return {"id": endpoint_id, "deleted": True}


@app.get("/api/webhooks/{endpoint_id:int}/deliveries")
@guard(*_ORG_ADMIN)
async def api_webhook_deliveries(request, endpoint_id: int):
    """The endpoint's latest deliveries, newest first."""
    rows = await deliveries_for(
        org_owner(require_org_id()), _row_id(endpoint_id, WebhookEndpoint, "endpoint")
    )
    return {
        "deliveries": [
            {
                "id": row.id,
                "event_id": row.event_id,
                "event_type": row.event_type,
                "state": row.state.value,
                "attempts": row.attempts,
                "last_status": row.last_status,
            }
            for row in rows
        ]
    }


@app.post("/api/webhooks/deliveries/{delivery_id:int}/redeliver")
@guard(*_ORG_ADMIN)
async def api_webhook_redeliver(request, delivery_id: int):
    """Send a finished delivery again from its first attempt (while its
    endpoint is active); 404 for a delivery that is not the organization's or
    cannot be put back."""
    again = await redeliver(
        _row_id(delivery_id, WebhookDelivery, "delivery"),
        owner=org_owner(require_org_id()),
    )
    if not again:
        raise HTTPException(404, f"delivery {delivery_id} cannot be sent again")
    return {"id": delivery_id, "redelivered": True}


# ── The portal: server-rendered pages over the same verbs ───────────────────
#
# Every page is a template over the document the matching JSON route answers:
# the page handler calls that route's handler (its guard runs again, for the
# same request) or the one service function the route calls, and renders what
# comes back — there is no second query path, so a page can never show what
# the API would not, and the disclosure rule (another organization's object
# is the 404 of one that does not exist) is the API's own. Every form posts to
# a thin handler that reads the form into the JSON route's body model
# (``read_body``, the platform reader) and calls the same handler: the portal
# can express exactly what the verbs accept, nothing the rater cannot settle.
# A refusal becomes a flash message on the page the form came from; the CSRF
# middleware checks every form (the token is the ``_csrf_token`` field).

PORTAL = "/portal/"
LOGIN_PATH = "/login"

_PAGE = (Require.authenticated(redirect_url=LOGIN_PATH), Require.org_member())
_PUBLISHER_PAGE = (*_PAGE, Require.org_permission(PERM_PUBLISH))
_ORG_ADMIN_PAGE = (*_PAGE, Require.org_permission(PERM_ORG_CHANGE))


@app.context_processor
def _portal_nav(request) -> dict[str, bool]:
    """What the portal's navigation offers the signed-in member: the pages
    its organization roles open (the pages' guards decide again)."""
    user = request.user
    if user is None or not user.is_authenticated:
        return {
            "can_publish": False,
            "can_dispute": False,
            "can_admin_org": False,
            "can_review": False,
        }
    return {
        "can_publish": request_has_org_perm(request, PERM_PUBLISH),
        "can_dispute": request_has_org_perm(request, PERM_DISPUTE),
        "can_admin_org": request_has_org_perm(request, PERM_ORG_CHANGE),
        "can_review": user.has_perm(PERM_REVIEW_LISTINGS),
    }


def _page(request, template: str, context: dict[str, JSONValue], status: int = 200):
    """Render a portal page: the context processors' names (the user, the
    CSRF token the forms carry, flash messages, the navigation) under the
    handler's own. Never stored: every page shows one organization's data to
    one signed-in member — a webhook's signing secret among them — so no
    browser history and no shared cache keeps a copy."""
    return _no_store(app.render(template, context, status, request=request))


NO_STORE = "no-store, private, max-age=0"
"""The Cache-Control of every answer that carries a secret or one
organization's page."""


def _no_store(response: Response) -> Response:
    """``response`` marked never to be stored by any cache."""
    response.headers["Cache-Control"] = NO_STORE
    response.headers["Pragma"] = "no-cache"
    return response


def _refused(request, exc: Exception, back: str) -> Response:
    """A form's refusal as a flash message on the page it came from — the
    status and detail the JSON route would have answered, through the
    platform's one mapping (:func:`~hyperdjango.exceptions.refusal_of`). A
    server fault (5xx) is not a refusal and is raised on."""
    refusal = refusal_of(exc)
    if refusal is None:
        raise exc
    messages.error(request, f"Refused ({refusal.status}): {refusal.detail}")
    return Response.redirect(back, status=303)


async def _act(
    request, back: str, done: str, call: Callable[[], Awaitable[JSONValue | Response]]
) -> Response:
    """Run one form's verb and go back to ``back`` (303) with what happened."""
    try:
        await call()
    # A refusal of any kind (the guard's, the body's, the verb's) is shown to
    # the person who sent the form; it grants nothing, and _refused raises
    # anything the platform maps to a server fault.
    # blind-except: a refusal is routed to the page; _refused re-raises a fault.
    except Exception as exc:
        return _refused(request, exc, back)
    messages.success(request, done)
    return Response.redirect(back, status=303)


def _optional_id(raw: str, model: type, what: str) -> int | None:
    """A form's optional row id of ``model``: blank is none."""
    return (
        None if not raw else bounded_int(raw, name=what, lo=1, hi=row_id_ceiling(model))
    )


PORTAL_PRICE_ROWS = 4
"""How many metric prices the portal's publish form carries (a card with
more, windows, overrides or a granularity is published through
``POST /api/provider/offers``)."""


class PortalOfferForm(BaseModel):
    """The portal's publish form: one offer with one card priced every
    minute of the week — up to :data:`PORTAL_PRICE_ROWS` metric prices, each
    a metric, an amount per ``per`` of a unit of the metric's dimension, and
    optionally the provider's own amount (a windowed card set, overrides and
    granularity are published through ``POST /api/provider/offers``). Read
    into :class:`OfferBody` and published by the same handler. A row with no
    metric is left out; a card prices at least one."""

    listing_id: int = VField(ge=1, le=row_id_ceiling(Listing))
    mode: str = VField(min_length=1, max_length=32)
    tier: str = VField(min_length=1, max_length=32)
    predicate_id: str = VField(default="", max_length=20)
    deployment_id: str = VField(default="", max_length=20)
    card_name: str = VField(default="standard", min_length=1, max_length=100)
    currency: str = VField(default="USD", min_length=3, max_length=3)
    metric_1: str = VField(default="", max_length=100)
    amount_1: str = VField(default="", max_length=64)
    per_1: str = VField(default="", max_length=12)
    unit_1: str = VField(default="", max_length=32)
    provider_amount_1: str = VField(default="", max_length=64)
    metric_2: str = VField(default="", max_length=100)
    amount_2: str = VField(default="", max_length=64)
    per_2: str = VField(default="", max_length=12)
    unit_2: str = VField(default="", max_length=32)
    provider_amount_2: str = VField(default="", max_length=64)
    metric_3: str = VField(default="", max_length=100)
    amount_3: str = VField(default="", max_length=64)
    per_3: str = VField(default="", max_length=12)
    unit_3: str = VField(default="", max_length=32)
    provider_amount_3: str = VField(default="", max_length=64)
    metric_4: str = VField(default="", max_length=100)
    amount_4: str = VField(default="", max_length=64)
    per_4: str = VField(default="", max_length=12)
    unit_4: str = VField(default="", max_length=32)
    provider_amount_4: str = VField(default="", max_length=64)
    seat_hour: str = VField(default="", max_length=64)
    provider_seat_hour: str = VField(default="", max_length=64)

    def price_bodies(self) -> list[MetricPriceBody]:
        """The rows that name a metric, as the API's price bodies."""
        rows = (
            (
                self.metric_1,
                self.amount_1,
                self.per_1,
                self.unit_1,
                self.provider_amount_1,
            ),
            (
                self.metric_2,
                self.amount_2,
                self.per_2,
                self.unit_2,
                self.provider_amount_2,
            ),
            (
                self.metric_3,
                self.amount_3,
                self.per_3,
                self.unit_3,
                self.provider_amount_3,
            ),
            (
                self.metric_4,
                self.amount_4,
                self.per_4,
                self.unit_4,
                self.provider_amount_4,
            ),
        )
        return [
            MetricPriceBody(
                metric=metric,
                amount=amount,
                per=1
                if not per
                else bounded_int(per, name=f"per of {metric}", lo=1, hi=1_000_000_000),
                unit=unit,
                provider_amount=provider_amount,
            )
            for metric, amount, per, unit, provider_amount in rows
            if metric
        ]

    def offer_body(self) -> OfferBody:
        return OfferBody(
            listing_id=self.listing_id,
            mode=self.mode,
            tier=self.tier,
            predicate_id=_optional_id(self.predicate_id, Predicate, "predicate_id"),
            deployment_id=_optional_id(self.deployment_id, Deployment, "deployment_id"),
            cards=[
                CardBody(
                    name=self.card_name,
                    currency=self.currency,
                    prices=self.price_bodies(),
                    seat_hour=self.seat_hour,
                    provider_seat_hour=self.provider_seat_hour,
                )
            ],
        )


class PortalPromotionForm(BaseModel):
    """The portal's promotion form, read into :class:`PromotionBody`: a
    percent of every metric (or of one ``dimension``), or a fixed ``amount``
    per ``per`` ``unit`` of one, on one of the provider's offers or
    listings, from now."""

    code: str = VField(min_length=1, max_length=64)
    kind: str = VField(default="percent", min_length=1, max_length=16)
    percent_bps: str = VField(default="", max_length=6)
    amount: str = VField(default="", max_length=40)
    per: int = VField(default=1, ge=1, le=1_000_000_000)
    unit: str = VField(default="", max_length=32)
    dimension: str = VField(default="", max_length=100)
    offer_id: str = VField(default="", max_length=20)
    listing_id: str = VField(default="", max_length=20)
    description: str = VField(default="", max_length=300)

    def promotion_body(self) -> PromotionBody:
        return PromotionBody(
            code=self.code,
            kind=self.kind,
            percent_bps=None
            if not self.percent_bps
            else bounded_int(self.percent_bps, name="percent_bps", lo=1, hi=10_000),
            amount=self.amount or None,
            per=self.per,
            unit=self.unit,
            dimension=self.dimension or None,
            offer_id=_optional_id(self.offer_id, Offer, "offer_id"),
            listing_id=_optional_id(self.listing_id, Listing, "listing_id"),
            description=self.description,
        )


class PortalWindowDayForm(BaseModel):
    """The portal's form for a date's exceptions: one window — and
    optionally a second, set in the same decision (a holiday on a peak /
    off-peak pair) — each with its kind and its spans written
    ``HH:MM-HH:MM, HH:MM-HH:MM`` (``24:00`` ends the date). Read into
    :class:`WindowDaysBody`."""

    local_date: str = VField(min_length=10, max_length=10)
    window_id: int = VField(ge=1, le=row_id_ceiling(PricingWindow))
    kind: str = VField(min_length=1, max_length=16)
    spans: str = VField(default="", max_length=1000)
    window_id_2: str = VField(default="", max_length=20)
    kind_2: str = VField(default="", max_length=16)
    spans_2: str = VField(default="", max_length=1000)

    def days_body(self) -> WindowDaysBody:
        windows = [
            WindowDayBody(
                window_id=self.window_id,
                kind=self.kind,
                spans=_written_spans(self.spans),
            )
        ]
        second = _optional_id(self.window_id_2, PricingWindow, "window_id_2")
        if second is not None:
            windows.append(
                WindowDayBody(
                    window_id=second,
                    kind=self.kind_2,
                    spans=_written_spans(self.spans_2),
                )
            )
        return WindowDaysBody(local_date=self.local_date, windows=windows)


class PortalWindowDayEndForm(BaseModel):
    """The portal's form ending one window's exception on a date (and
    optionally a second's, together), read into :class:`WindowDaysEndBody`."""

    local_date: str = VField(min_length=10, max_length=10)
    window_id: int = VField(ge=1, le=row_id_ceiling(PricingWindow))
    window_id_2: str = VField(default="", max_length=20)
    reason: str = VField(default="", max_length=500)

    def end_body(self) -> WindowDaysEndBody:
        second = _optional_id(self.window_id_2, PricingWindow, "window_id_2")
        return WindowDaysEndBody(
            local_date=self.local_date,
            window_ids=[self.window_id] if second is None else [self.window_id, second],
            reason=self.reason,
        )


def _written_spans(text: str) -> list[DaySpanBody]:
    """``HH:MM-HH:MM, HH:MM-HH:MM`` as span bodies (blank: none), a span
    without its dash refused by name."""
    spans: list[DaySpanBody] = []
    for part in (p.strip() for p in text.split(",")):
        if not part:
            continue
        start, dash, end = part.partition("-")
        if not dash:
            raise HTTPException(400, f"span {part!r} is not HH:MM-HH:MM")
        spans.append(DaySpanBody(start=start.strip(), end=end.strip()))
    return spans


class PortalIssueForm(BaseModel):
    """The portal's form for opening an issue, read into
    :class:`IssueOpenBody` (a blank claim is none)."""

    subject: str = VField(min_length=1, max_length=20)
    id: str = VField(min_length=1, max_length=64)
    kind: str = VField(min_length=1, max_length=32)
    detail: str = VField(min_length=1, max_length=500)
    amount_claimed: str = VField(default="", max_length=60)

    def issue_body(self) -> IssueOpenBody:
        return IssueOpenBody(
            subject=self.subject,
            id=self.id,
            kind=self.kind,
            detail=self.detail,
            amount_claimed=self.amount_claimed or None,
        )


# The account pages are the platform's (sign in, sign out, change password),
# rendering this service's sign-in template; signup is by invitation, so there
# is no registration page. A signed-in browser goes to the portal.
mount_account_routes(
    app,
    auth=auth,
    templates=AccountTemplates(login="login.html"),
    json=False,
    prefix="",
    allow_register=False,
    redirect_to=PORTAL,
)


@app.get(PORTAL)
@guard(*_PAGE)
async def portal_home(request):
    """Who is signed in, for which organization, what it is, and the pages
    its roles open."""
    return _page(request, "portal/home.html", {"me": await api_me(request)})


# ── Provider pages (publisher) ───────────────────────────────────────────────


@app.get("/portal/provider")
@guard(*_PUBLISHER_PAGE)
async def portal_provider(request):
    """The provider's listings and their deployments, the reserved capacity
    each deployment declared, and the forms that move them."""
    provider = await api_provider(request)
    # The deployments api_provider answered are the provider's own: their
    # inventories in two grouped reads, not one guarded route call each.
    views = await capacity_views(
        [d["id"] for listing in provider["listings"] for d in listing["deployments"]],
        utc_now(),
        get_db(),
    )
    capacity = {d: view.to_json() for d, view in views.items()}
    return _page(
        request,
        "portal/provider.html",
        {
            "provider": provider,
            "capacity": capacity,
            "catalog": await api_catalog(request),
        },
    )


@app.get("/portal/provider/offers")
@guard(*_PUBLISHER_PAGE)
async def portal_offers(request):
    """The provider's offers — on sale, scheduled and ended — with the cards
    each sells under, and the forms that publish, close and guard one."""
    return _page(
        request,
        "portal/offers.html",
        {
            "provider": await api_provider(request),
            "catalog": await api_catalog(request),
            "predicates": (await api_predicates(request))["predicates"],
            "effects": [e.value for e in AccessEffect],
            "metrics": await _sellable_metrics(),
            "price_rows": list(range(1, PORTAL_PRICE_ROWS + 1)),
        },
    )


async def _sellable_metrics() -> list[dict[str, JSONValue]]:
    """The metrics a card may price — billable quantities of the catalog a
    customer is billed for — each with its canonical unit and every unit a
    price of it may be written in."""
    rows = (
        await MetricDefinition.objects.filter(kind=MetricKind.QUANTITY, billable=True)
        .order_by("code")
        .all()
    )
    found: list[dict[str, JSONValue]] = []
    for row in rows:
        if row.direction is MetricDirection.INTERNAL:
            continue
        described = metric_adapter(row).describe()
        found.append(
            {
                "code": row.code,
                "canonical_unit": described["canonical_unit"],
                "units": described["units"],
            }
        )
    return found


@app.get("/portal/provider/promotions")
@guard(*_PUBLISHER_PAGE)
async def portal_promotions(request):
    """The promotions the provider funds, every version, and the form that
    publishes one on its own offers or listings."""
    return _page(
        request,
        "portal/promotions.html",
        {
            "promotions": (await api_provider_promotions(request))["promotions"],
            "provider": await api_provider(request),
            "kinds": [k.value for k in ModifierKind],
        },
    )


@app.get("/portal/provider/contract")
@guard(*_PUBLISHER_PAGE)
async def portal_provider_contract(request):
    """The terms the provider settles under, read-only: every contract
    version reaching its sales and the one each listing sells under now."""
    return _page(
        request,
        "portal/contract.html",
        {"terms": await api_provider_contracts(request)},
    )


@app.get("/portal/provider/usage")
@guard(*_PUBLISHER_PAGE)
async def portal_provider_usage(request):
    """What the platform owes the provider, request by request (its payable
    lines, current usage priced), a page at a time, with totals per
    currency."""
    return _page(
        request,
        "portal/account.html",
        {
            "title": "Usage and payable",
            "account": await api_provider_statement(request),
            "page_path": "/portal/provider/usage",
        },
    )


@app.post("/portal/provider/listings")
@guard(*_PUBLISHER_PAGE)
async def portal_listing_create(request):
    async def call():
        return await api_listing_create(request, await read_body(request, ListingBody))

    return await _act(request, "/portal/provider", "Listing created (draft).", call)


@app.post("/portal/provider/listings/{listing_id:int}/state")
@guard(*_PUBLISHER_PAGE)
async def portal_listing_state(request, listing_id: int):
    async def call():
        body = await read_body(request, ListingStateBody)
        return await api_listing_state(request, listing_id, body)

    return await _act(request, "/portal/provider", "Listing state moved.", call)


@app.post("/portal/provider/listings/{listing_id:int}/deployments")
@guard(*_PUBLISHER_PAGE)
async def portal_deployment_create(request, listing_id: int):
    async def call():
        body = await read_body(request, DeploymentBody)
        return await api_deployment_create(request, listing_id, body)

    return await _act(request, "/portal/provider", "Deployment recorded.", call)


@app.post("/portal/provider/deployments/{deployment_id:int}/capacity")
@guard(*_PUBLISHER_PAGE)
async def portal_capacity_declare(request, deployment_id: int):
    async def call():
        body = await read_body(request, CapacityBody)
        return await api_capacity_declare(request, deployment_id, body)

    return await _act(request, "/portal/provider", "Capacity declared.", call)


@app.post("/portal/provider/window-days")
@guard(*_PUBLISHER_PAGE)
async def portal_window_days(request):
    async def call():
        form = await read_body(request, PortalWindowDayForm)
        return await api_window_days(request, form.days_body())

    return await _act(request, "/portal/provider", "Window exception set.", call)


@app.post("/portal/provider/window-days/end")
@guard(*_PUBLISHER_PAGE)
async def portal_window_days_end(request):
    async def call():
        form = await read_body(request, PortalWindowDayEndForm)
        return await api_window_days_end(request, form.end_body())

    return await _act(request, "/portal/provider", "Window exception ended.", call)


@app.post("/portal/provider/offers")
@guard(*_PUBLISHER_PAGE)
async def portal_offer_publish(request):
    async def call():
        form = await read_body(request, PortalOfferForm)
        return await api_offer_publish(request, form.offer_body())

    return await _act(request, "/portal/provider/offers", "Offer published.", call)


@app.post("/portal/provider/offers/{offer_id:int}/close")
@guard(*_PUBLISHER_PAGE)
async def portal_offer_close(request, offer_id: int):
    async def call():
        return await api_offer_close(
            request, offer_id, await read_body(request, CloseBody)
        )

    return await _act(request, "/portal/provider/offers", "Offer closed.", call)


@app.post("/portal/provider/offers/{offer_id:int}/access")
@guard(*_PUBLISHER_PAGE)
async def portal_offer_access(request, offer_id: int):
    async def call():
        return await api_offer_access(
            request, offer_id, await read_body(request, AccessBody)
        )

    return await _act(request, "/portal/provider/offers", "Access rule in force.", call)


@app.post("/portal/provider/offers/{offer_id:int}/access/{rule_id:int}/close")
@guard(*_PUBLISHER_PAGE)
async def portal_offer_access_close(request, offer_id: int, rule_id: int):
    async def call():
        return await api_offer_access_close(
            request, offer_id, rule_id, await read_body(request, CloseBody)
        )

    return await _act(request, "/portal/provider/offers", "Access rule ended.", call)


@app.post("/portal/provider/promotions")
@guard(*_PUBLISHER_PAGE)
async def portal_promotion_publish(request):
    async def call():
        form = await read_body(request, PortalPromotionForm)
        return await api_provider_promotion(request, form.promotion_body())

    return await _act(
        request, "/portal/provider/promotions", "Promotion published.", call
    )


@app.post("/portal/provider/promotions/{code}/end")
@guard(*_PUBLISHER_PAGE)
async def portal_promotion_end(request, code: str):
    async def call():
        return await api_provider_promotion_end(request, code)

    return await _act(request, "/portal/provider/promotions", "Promotion ended.", call)


# ── Operator pages (platform permissions, no organization) ──────────────────


@app.get("/portal/operator/reviews")
@guard(
    Require.authenticated(redirect_url=LOGIN_PATH),
    Require.permission(PERM_REVIEW_LISTINGS),
)
async def portal_reviews(request):
    """The listings waiting on the operator's review (the review queue's
    answer), each with the forms that approve it or reject it with a
    reason."""
    return _page(
        request,
        "portal/reviews.html",
        {"listings": (await api_listing_reviews(request))["listings"]},
    )


@app.post("/portal/operator/reviews/{listing_id:int}")
@guard(
    Require.authenticated(redirect_url=LOGIN_PATH),
    Require.permission(PERM_REVIEW_LISTINGS),
)
async def portal_review(request, listing_id: int):
    async def call():
        body = await read_body(request, ListingReviewBody)
        return await api_listing_review(request, listing_id, body)

    return await _act(request, "/portal/operator/reviews", "Review recorded.", call)


# ── Customer pages ───────────────────────────────────────────────────────────


@app.get("/portal/quote")
@guard(*_PAGE)
@vary_on_htmx
async def portal_quote(request):
    """Price declared tokens against the offers on sale now (the quote
    route's answer); htmx asks for the lines alone."""
    template = "portal/_quote_lines.html" if is_htmx(request) else "portal/quote.html"
    asked = {
        name: request.query(name) or default
        for name, default in (
            ("model", ""),
            ("mode", "realtime"),
            ("tier", "standard"),
            ("currency", "USD"),
            ("tokens_in", "1000"),
            ("tokens_out", "500"),
        )
    }
    context: dict[str, JSONValue] = {
        "asked": asked,
        "catalog": await api_catalog(request),
        "quote": None,
        "refusal": "",
    }
    if asked["model"]:
        try:
            body = QuoteBody(
                model=asked["model"],
                mode=asked["mode"],
                tier=asked["tier"],
                currency=asked["currency"],
                tokens_in=bounded_int(
                    asked["tokens_in"], name="tokens_in", lo=0, hi=10_000_000
                ),
                tokens_out=bounded_int(
                    asked["tokens_out"], name="tokens_out", lo=0, hi=10_000_000
                ),
            )
            context["quote"] = await api_quote(request, body)
        # The quote's refusal (an unknown model, a currency not priced in) is
        # shown beside the form; a server fault is raised on.
        # blind-except: a refusal is shown beside the form; a fault re-raised.
        except Exception as exc:
            refusal = refusal_of(exc)
            if refusal is None:
                raise
            context["refusal"] = refusal.detail
    return _page(request, template, context)


@app.get("/portal/requests")
@guard(*_PAGE)
async def portal_requests(request):
    """The organization's latest requests."""
    return _page(
        request,
        "portal/requests.html",
        {"requests": (await api_requests(request))["requests"]},
    )


@app.get("/portal/requests/{uid}")
@guard(*_PAGE)
async def portal_request(request, uid: str):
    """One of the organization's requests: its frozen snapshot, usage,
    holds, issues and its lines on the receivable (another organization's is
    a 404)."""
    return _page(request, "portal/request.html", {"r": await api_request(request, uid)})


@app.get("/portal/batches")
@guard(*_PAGE)
async def portal_batches(request):
    """The organization's latest batches, state derived from their items."""
    return _page(
        request,
        "portal/batches.html",
        {"batches": (await api_batches(request))["batches"]},
    )


@app.get("/portal/bids")
@guard(*_PAGE)
async def portal_bids(request):
    """The organization's bids in the order book, newest first — the page
    twin of ``GET /api/v1/book/bids`` — and the form placing one (the twin of
    ``POST /api/v1/book/bids``)."""
    db = get_db()
    return _page(
        request,
        "portal/bids.html",
        {
            "bids": await bids_of(require_org_id(), db),
            "instruments": (await instruments_json(db))["instruments"],
        },
    )


class PortalBidForm(BaseModel):
    """The portal's bid form: a CAPACITY bid (seats, min_fill, a seat-hour
    limit) or a RATE bid (a request shape and a cap per million output
    tokens), for ``valid_hours`` from now. Read into the API's own body."""

    instrument: int = VField(ge=1, le=row_id_ceiling(Instrument))
    kind: str = VField(default=BidKind.INDICATIVE.value, max_length=16)
    valid_hours: int = VField(default=24, ge=1, le=MAX_TERM_HOURS)
    seats: str = VField(default="", max_length=8)
    min_fill: str = VField(default="", max_length=8)
    seat_hour_limit: str = VField(default="", max_length=64)
    tokens_in: str = VField(default="", max_length=12)
    max_tokens_out: str = VField(default="", max_length=12)
    out_per_million: str = VField(default="", max_length=64)
    replaces: str = VField(default="", max_length=40)
    """A resting bid's id to amend: it is cancelled and this one placed, in
    one transaction (the API body's ``replaces``)."""


def _form_int(raw: str, name: str) -> int | None:
    """An optional whole number from a form field, or its 400 by name."""
    text = raw.strip()
    if not text:
        return None
    if not text.isascii() or not text.isdigit():
        raise BidRefused(f"{name}: a whole number", {"bid": [name]})
    return int(text)


def _bid_body(form: PortalBidForm, at: datetime) -> BidBody:
    """The portal's form as the API's bid body (one reader for both)."""
    out = form.out_per_million.strip()
    return BidBody(
        instrument=form.instrument,
        valid_until=at + timedelta(hours=form.valid_hours),
        kind=form.kind,
        seats=_form_int(form.seats, "seats"),
        min_fill=_form_int(form.min_fill, "min_fill"),
        seat_hour_limit=form.seat_hour_limit.strip() or None,
        tokens_in=_form_int(form.tokens_in, "tokens_in") or 0,
        max_tokens_out=_form_int(form.max_tokens_out, "max_tokens_out"),
        max_price=None
        if not out
        else {"per_metric": {"tokens_out": {"amount": out, "unit": "M_tokens"}}},
        replaces=form.replaces.strip() or None,
    )


@app.post("/portal/bids")
@guard(*_PAGE, Require.org_permission(PERM_ACCEPT))
async def portal_bid_place(request):
    async def call():
        db = get_db()
        form = await read_body(request, PortalBidForm)
        at = await db.query_val("SELECT clock_timestamp()")
        await open_bid(spec_of(_bid_body(form, at)), request_principal(request), db)

    return await _act(
        request,
        "/portal/bids",
        "Bid placed; the book judges it at its next step.",
        call,
    )


@app.post("/portal/bids/{uid}/cancel")
@guard(*_PAGE, Require.org_permission(PERM_ACCEPT))
async def portal_bid_cancel(request, uid: str):
    async def call():
        principal = request_principal(request)
        await cancel_bid(
            principal.org_id, uid, get_db(), actor=principal_actor(principal)
        )

    return await _act(request, "/portal/bids", "Bid cancelled.", call)


@app.get("/portal/watches")
@guard(*_PAGE)
async def portal_watches(request):
    """The organization's market watches, newest first — the page twin of
    ``GET /api/v1/market-watches`` — and the form placing one."""
    db = get_db()
    return _page(
        request,
        "portal/watches.html",
        {
            "watches": await watches_json(await watches_of(require_org_id(), db), db),
            "instruments": (await instruments_json(db))["instruments"],
        },
    )


class PortalWatchForm(BaseModel):
    """The portal's watch form: the ask crossing a price (``below`` /
    ``above``) or moving by basis points (``moved``), optionally only over
    named providers. Read into the API's own body."""

    instrument: int = VField(ge=1, le=row_id_ceiling(Instrument))
    metric: str = VField(min_length=1, max_length=100)
    clause: str = VField(min_length=1, max_length=16)
    value: str = VField(min_length=1, max_length=64)
    only: str = VField(default="", max_length=500)
    channel: str = VField(default=WatchChannel.WEBHOOK.value, max_length=16)
    min_interval_seconds: int = VField(
        default=DEFAULT_INTERVAL_SECONDS,
        ge=MIN_INTERVAL_SECONDS,
        le=MAX_INTERVAL_SECONDS,
    )


def _watch_body(form: PortalWatchForm) -> WatchBody:
    """The portal's form as the API's watch body (one reader for both)."""
    if form.clause in ("below", "above"):
        when: dict[str, JSONValue] = {
            "ask_crosses": {"direction": form.clause, "price": form.value.strip()}
        }
    elif form.clause == "moved":
        bps = _form_int(form.value, "value")
        when = {"ask_moved": {"bps": 0 if bps is None else bps}}
    else:
        raise WatchRefused("clause: below, above or moved", {"watch": ["clause"]})
    providers = [p.strip() for p in form.only.split(",") if p.strip()]
    return WatchBody(
        instrument=form.instrument,
        metric=form.metric,
        when=when,
        what={"only": providers} if providers else None,
        min_interval_seconds=form.min_interval_seconds,
        channel=form.channel,
    )


@app.post("/portal/watches")
@guard(*_PAGE)
async def portal_watch_place(request):
    async def call():
        db = get_db()
        body = _watch_body(await read_body(request, PortalWatchForm))
        principal = request_principal(request)
        await admit_watch_verb(principal.org_id)
        await open_watch(
            WatchSpec(
                instrument_id=body.instrument,
                metric=body.metric,
                when=body.when,
                what=parse_what(body.what),
                min_interval_seconds=body.min_interval_seconds,
                channel=channel_of(body.channel),
            ),
            Principal(principal.org_id, principal.user_id, principal.key_id),
            db,
        )

    return await _act(request, "/portal/watches", "Watch placed.", call)


@app.post("/portal/watches/{uid}/end")
@guard(*_PAGE)
async def portal_watch_end(request, uid: str):
    async def call():
        principal = request_principal(request)
        await admit_watch_verb(principal.org_id)
        await end_watch(
            principal.org_id, uid, get_db(), actor=principal_actor(principal)
        )

    return await _act(request, "/portal/watches", "Watch ended.", call)


@app.get("/portal/credit")
@guard(*_PAGE)
async def portal_credit(request):
    """The organization's credit in ``currency`` (query, default USD) — the
    page twin of ``GET /api/v1/credit``: its limit, what it owes, what is
    held for its FIRM bids, what is left, and each open hold."""
    return _page(
        request,
        "portal/credit.html",
        {
            "credit": await _credit_json(
                require_org_id(), request.query("currency", ""), get_db()
            )
        },
    )


@app.get("/portal/batches/{uid}")
@guard(*_PAGE)
async def portal_batch(request, uid: str):
    """One of the organization's batches, item by item (another's: 404)."""
    return _page(request, "portal/batch.html", {"job": await api_batch(request, uid)})


@app.get("/portal/quotas")
@guard(*_PAGE)
async def portal_quotas(request):
    """The organization's quota grants (each limit allowed / used /
    remaining now), its pools, and the concurrency it reserved."""
    return _page(
        request,
        "portal/quotas.html",
        {
            "quotas": await api_quotas(request),
            "reservations": (await api_reservations(request))["reservations"],
        },
    )


@app.post("/portal/reservations/{uid}/cancel")
@guard(*_PAGE, Require.org_permission(PERM_ACCEPT))
async def portal_reservation_cancel(request, uid: str):
    async def call():
        return await api_reservation_cancel(
            request, uid, await read_body(request, EndBody)
        )

    return await _act(
        request,
        "/portal/quotas",
        "Reservation cancelled; the unused term after its kept hours given back.",
        call,
    )


@app.get("/portal/account")
@guard(*_PAGE)
async def portal_account(request):
    """What the organization owes, request by request (its receivable
    lines), a page at a time, with totals per currency."""
    return _page(
        request,
        "portal/account.html",
        {
            "title": "Receivable",
            "account": await api_statement(request),
            "page_path": "/portal/account",
        },
    )


# ── Issues, statements, webhooks (every organization) ───────────────────────


@app.get("/portal/issues")
@guard(*_PAGE)
async def portal_issues(request):
    """The issues about the organization's own sales — opened by it, by its
    counterparty or by the platform — each with the moves the decider rules
    leave it (answer as the counterparty, withdraw as the opener), and the
    form that opens one."""
    org_id = require_org_id()
    actor = _party(request)
    may_move = request_has_org_perm(request, PERM_DISPUTE)
    views = await org_issues(org_id, get_db())
    return _page(
        request,
        "portal/issues.html",
        {
            "issues": [
                {
                    **view.to_json(),
                    "moves": [m.value for m in moves_for(view, actor)]
                    if may_move
                    else [],
                }
                for view in views
            ],
            "subjects": [s.value for s in IssueSubject],
            "kinds": sorted({k.value for kinds in PARTY_KINDS.values() for k in kinds}),
        },
    )


@app.get("/portal/issues/{uid}")
@guard(*_PAGE)
async def portal_issue(request, uid: str):
    """One issue about the organization's sales, with its history (another
    organization's is a 404)."""
    view = await org_issue(require_org_id(), uid, get_db())
    moves = (
        [m.value for m in moves_for(view, _party(request))]
        if request_has_org_perm(request, PERM_DISPUTE)
        else []
    )
    return _page(
        request, "portal/issue.html", {"issue": {**view.to_json(), "moves": moves}}
    )


@app.post("/portal/issues")
@guard(*_PAGE)
async def portal_issue_open(request):
    async def call():
        form = await read_body(request, PortalIssueForm)
        return await api_issue_open(request, form.issue_body())

    return await _act(request, "/portal/issues", "Issue opened.", call)


@app.post("/portal/issues/{uid}/answer")
@guard(*_PAGE)
async def portal_issue_answer(request, uid: str):
    async def call():
        return await api_issue_answer(
            request, uid, await read_body(request, IssueNoteBody)
        )

    return await _act(request, "/portal/issues", "Answered.", call)


@app.post("/portal/issues/{uid}/withdraw")
@guard(*_PAGE)
async def portal_issue_withdraw(request, uid: str):
    async def call():
        return await api_issue_withdraw(
            request, uid, await read_body(request, IssueNoteBody)
        )

    return await _act(request, "/portal/issues", "Withdrawn.", call)


@app.get("/portal/statements")
@guard(*_PAGE)
async def portal_statements(request):
    """The statements issued to the organization — invoices, and for a
    provider its settlements — per settlement period and currency, newest
    period first (the M9 close's own rows)."""
    groups: list[dict[str, JSONValue]] = []
    for summary in (await api_statements(request))["statements"]:
        key = (summary["period"], summary["currency"])
        if not groups or (groups[-1]["period"], groups[-1]["currency"]) != key:
            groups.append({"period": key[0], "currency": key[1], "statements": []})
        groups[-1]["statements"].append(summary)
    return _page(request, "portal/statements.html", {"groups": groups})


@app.get("/portal/statements/{uid}")
@guard(*_PAGE)
async def portal_statement(request, uid: str):
    """One statement issued to the organization, line by line (another
    organization's is a 404)."""
    return _page(
        request,
        "portal/statement.html",
        {"statement": await api_statement_issued(request, uid)},
    )


@app.get("/portal/webhooks")
@guard(*_ORG_ADMIN_PAGE)
async def portal_webhooks(request):
    """The organization's webhook endpoints, the events it may subscribe
    to, each endpoint's latest deliveries, and the forms that manage them."""
    hooks = await api_webhooks(request)
    deliveries = {
        e["id"]: (await api_webhook_deliveries(request, e["id"]))["deliveries"]
        for e in hooks["endpoints"]
    }
    return _page(
        request, "portal/webhooks.html", {"hooks": hooks, "deliveries": deliveries}
    )


@app.post("/portal/webhooks")
@guard(*_ORG_ADMIN_PAGE)
async def portal_webhook_create(request):
    """Register an endpoint; the page that answers shows its signing secret
    once (it is never shown again)."""
    try:
        payload = await _register_endpoint(await read_body(request, WebhookBody))
    # As _act: a refusal is shown on the webhooks page, a fault raised on.
    # blind-except: a refusal is routed to the page; _refused re-raises a fault.
    except Exception as exc:
        return _refused(request, exc, "/portal/webhooks")
    return _page(
        request,
        "portal/webhook_secret.html",
        {
            "endpoint_id": payload["id"],
            "url": payload["url"],
            "secret": payload["secret"],
        },
    )


@app.post("/portal/webhooks/{endpoint_id:int}/rotate")
@guard(*_ORG_ADMIN_PAGE)
async def portal_webhook_rotate(request, endpoint_id: int):
    """A new signing secret for the endpoint, shown once."""
    try:
        rotated = await _rotate_endpoint(endpoint_id)
    # As _act: a refusal is shown on the webhooks page, a fault raised on.
    # blind-except: a refusal is routed to the page; _refused re-raises a fault.
    except Exception as exc:
        return _refused(request, exc, "/portal/webhooks")
    return _page(
        request,
        "portal/webhook_secret.html",
        {"endpoint_id": rotated["id"], "url": "", "secret": rotated["secret"]},
    )


@app.post("/portal/webhooks/{endpoint_id:int}/active")
@guard(*_ORG_ADMIN_PAGE)
async def portal_webhook_active(request, endpoint_id: int):
    async def call():
        body = await read_body(request, WebhookActiveBody)
        return await api_webhook_active(request, endpoint_id, body)

    return await _act(request, "/portal/webhooks", "Endpoint switched.", call)


@app.post("/portal/webhooks/{endpoint_id:int}/delete")
@guard(*_ORG_ADMIN_PAGE)
async def portal_webhook_delete(request, endpoint_id: int):
    async def call():
        return await api_webhook_delete(request, endpoint_id)

    return await _act(request, "/portal/webhooks", "Endpoint removed.", call)


@app.get("/portal/apps")
@guard(*_PAGE)
async def portal_apps(request):
    """The organization's client applications and the keys bound to each;
    a member with ``clientapp.manage`` registers, renames, retires and binds
    them here (the forms post to the JSON routes' handlers)."""
    return _page(
        request,
        "portal/apps.html",
        {
            **(await api_apps(request)),
            "can_manage_apps": request_has_org_perm(request, PERM_MANAGE_APPS),
        },
    )


_APP_MANAGER_PAGE = (*_PAGE, Require.org_permission(PERM_MANAGE_APPS))


@app.post("/portal/apps")
@guard(*_APP_MANAGER_PAGE)
async def portal_app_register(request):
    async def call():
        return await api_app_register(request, await read_body(request, ClientAppBody))

    return await _act(request, "/portal/apps", "Application registered.", call)


@app.post("/portal/apps/{slug}/rename")
@guard(*_APP_MANAGER_PAGE)
async def portal_app_rename(request, slug: str):
    async def call():
        body = await read_body(request, ClientAppRenameBody)
        return await api_app_rename(request, slug, body)

    return await _act(request, "/portal/apps", "Application renamed.", call)


@app.post("/portal/apps/{slug}/retire")
@guard(*_APP_MANAGER_PAGE)
async def portal_app_retire(request, slug: str):
    async def call():
        return await api_app_retire(request, slug)

    return await _act(request, "/portal/apps", "Application retired.", call)


@app.post("/portal/apps/{slug}/keys")
@guard(*_APP_MANAGER_PAGE)
async def portal_app_bind(request, slug: str):
    async def call():
        body = await read_body(request, KeyBindingBody)
        return await api_app_bind(request, slug, body)

    return await _act(request, "/portal/apps", "Key bound.", call)


@app.post("/portal/apps/unbind")
@guard(*_APP_MANAGER_PAGE)
async def portal_app_unbind(request):
    async def call():
        return await api_app_unbind(request, await read_body(request, KeyBindingBody))

    return await _act(request, "/portal/apps", "Key unbound.", call)


# ── Analytics (the rollups' readers, each surface a module of its own) ───────


async def ingest_receipt(provider: Provider, report: ProviderReport) -> None:
    """A peer router's usage receipt, taken as its provider's report
    (:mod:`services.marketplace.federation.receipts`)."""
    await ingest_provider_report(
        provider, report, enqueue_rating=enqueue_rating, engine=engine, db=get_db()
    )


install_customer_analytics(app, _page, LOGIN_PATH)
install_attribute_routes(app, PERM_PUBLISH)
install_routing_routes(app)
install_bid_routes(app)
install_spot_routes(app, PERM_PUBLISH)
install_spot_market_routes(app)
install_book_operator_routes(app)
install_federation_routes(app, queue_irx_pull, ingest_receipt)
for _irx_name, _irx_check in IRX_CHECKS:
    app.doctor_check(DOCTOR_CATEGORY, _irx_name)(_irx_check)
register_book_admin(admin)
install_book_routes(app, PERM_PUBLISH, PERM_ACCEPT)


# The reference data-plane gateway (/v1/chat/completions, /v1/models): the
# accept, dispatch, measurement and reports above, as one OpenAI-compatible
# router (services.marketplace.gateway).
_GATEWAY = install_gateway(
    app,
    enqueue_rating=enqueue_rating,
    ingest_receipt=ingest_receipt,
    perm_accept=PERM_ACCEPT,
)


async def synthetic_probes() -> None:
    """Send the synthetic probes that are due through the gateway
    (:mod:`services.marketplace.probes`)."""
    await run_probes(_GATEWAY, app.db)


# Probes are a minute's schedule too: once a minute cluster-wide, each plan
# probed once per its cadence.
_SWEEPS.schedule(
    synthetic_probes, cron="* * * * *", name="marketplace.synthetic_probes"
)
install_probe_routes(app)
install_public_analytics(app)
install_provider_analytics(app, _page, LOGIN_PATH, PERM_PUBLISH)
install_internal_analytics(app)


# ── Health, docs, admin ──────────────────────────────────────────────────────


app.mount_health()


@app.get("/")
async def root(request):
    """A browser starts at the portal (which sends it to sign in first); the
    API is documented at ``/docs/``."""
    return Response.redirect(PORTAL)


mount_docs(app)

# The service's own doctor checks (services/marketplace/checks.py), run by
# `uv run hyper doctor --app services.marketplace.app:app`.
app.doctor_check(DOCTOR_CATEGORY, "ledger_balance")(ledger_balance)
app.doctor_check(DOCTOR_CATEGORY, "finalize_backlog")(finalize_backlog_check)
app.doctor_check(DOCTOR_CATEGORY, "open_issues")(open_issues)
app.doctor_check(DOCTOR_CATEGORY, "stuck_batches")(stuck_batches)
app.doctor_check(DOCTOR_CATEGORY, "listings_in_review")(listings_in_review)
app.doctor_check(DOCTOR_CATEGORY, "quota_pressure")(quota_pressure)
app.doctor_check(DOCTOR_CATEGORY, "credit_over_limit")(credit_over_limit)
app.doctor_check(DOCTOR_CATEGORY, "credit_holds")(credit_holds)
app.doctor_check(DOCTOR_CATEGORY, "credit_receivable_drift")(credit_receivable_drift)
app.doctor_check(DOCTOR_CATEGORY, "capacity_inventory")(capacity_inventory)
app.doctor_check(DOCTOR_CATEGORY, "settlement_reconciliation")(
    settlement_reconciliation
)
app.doctor_check(DOCTOR_CATEGORY, "settlement_close_due")(settlement_close_due)
app.doctor_check(DOCTOR_CATEGORY, "remap_backlog")(remap_backlog_check)
app.doctor_check(DOCTOR_CATEGORY, "rating_backlog")(rating_backlog_check)
install_analytics_checks(app)
install_routing_checks(app)
install_book_checks(app)

# The catalog is the operator's to edit. Everything with a write authority of
# its own is read-only here: an offer's span moves only through the interval
# ledger's verbs, cards, prices and windows are append-only, the index is
# derived, and a listing's or provider's state re-routes offers, which only
# the service's verbs do (a provider's through POST
# /api/providers/{id}/state, the operator's ``provider.state`` permission).
admin.register(ServiceTier, list_display=["id", "code", "rank", "description"])
admin.register(
    FulfillmentMode,
    list_display=["id", "code", "latency_class", "default_sla", "shares_quota_with_id"],
)
admin.register(
    CatalogModel,
    list_display=["id", "slug", "family", "modality", "context_window"],
    search_fields=["slug", "family"],
)


def _provider_fixed_once_stored(request, obj) -> list[str]:
    """A provider's organization is set when the operator makes it and never
    re-pointed: the requests it sold froze the organization its payable lines
    name, and a provider under another organization is a new provider."""
    return ["org_id"] if obj is not None else []


admin.register(
    Provider,
    list_display=["id", "slug", "display_name", "org_id", "state", "timezone"],
    readonly_fields=["state"],
    get_readonly_fields=_provider_fixed_once_stored,
    search_fields=["slug", "display_name"],
)


def _listing_fixed_once_stored(request, obj) -> list[str]:
    """A listing is never re-pointed at another provider or model — its
    offers, index rows and sold requests name it; a new listing is how a
    provider lists something else."""
    return ["provider_id", "model_id"] if obj is not None else []


admin.register(
    Listing,
    list_display=["id", "provider_id", "model_id", "state", "display_name"],
    list_filter=["state"],
    readonly_fields=["state"],
    get_readonly_fields=_listing_fixed_once_stored,
)
# A listing's review is written by the review verbs only, with the state
# move it records (POST /api/provider/listings/{id}/state, POST
# /api/listings/{id}/review).
# A window's dated exceptions are set and ended by the provider's verbs only
# (POST /api/provider/window-days[/end]), which check every offer they price.
admin.register(
    WindowDay,
    list_display=["id", "window_id", "local_date", "kind", "valid_until", "reason"],
    read_only=True,
)
admin.register(
    ListingReview,
    list_display=["id", "listing_id", "action", "reason", "by", "created_at"],
    list_filter=["action"],
    read_only=True,
)


def _deployment_fixed_once_stored(request, obj) -> list[str]:
    """A deployment stays its listing's — the offers and requests that name it
    name it as one of that listing's (the database holds it too)."""
    return ["listing_id", "region_id", "quantization"] if obj is not None else []


admin.register(
    Deployment,
    list_display=["id", "listing_id", "region_id", "quantization"],
    get_readonly_fields=_deployment_fixed_once_stored,
)
# The attribute registry and the promises and policies written by their
# verbs (services.marketplace.attributes, services.marketplace.routing):
# shown to the operator, never edited here.
for _registry_model, _columns in (
    (Region, ["id", "code", "country", "continent", "groups"]),
    (RegionGroup, ["id", "code", "description"]),
    (AttributeBit, ["id", "bit", "code", "description"]),
    (
        DeploymentPolicy,
        [
            "id",
            "deployment_id",
            "training_use",
            "prompt_retention",
            "valid_from",
            "valid_until",
        ],
    ),
    (
        RoutingPolicy,
        [
            "id",
            "org_id",
            "scope",
            "scope_ref",
            "generation",
            "valid_from",
            "valid_until",
        ],
    ),
    (
        SpendCeiling,
        [
            "id",
            "org_id",
            "scope",
            "role",
            "scope_ref",
            "valid_from",
            "valid_until",
        ],
    ),
):
    admin.register(_registry_model, list_display=_columns, read_only=True)
admin.register(
    Offer,
    list_display=[
        "id",
        "listing_id",
        "mode_id",
        "tier_id",
        "valid_from",
        "valid_until",
        "reason",
    ],
    read_only=True,
)
admin.register(
    RateCard,
    list_display=["id", "offer_id", "name", "currency", "window_id"],
    read_only=True,
)
admin.register(
    RateCardPrice,
    list_display=["id", "rate_card_id", "party", "dimension", "amount", "per", "unit"],
    read_only=True,
)
# Contracts are versioned in time by the sign verb only (a version is never
# edited: the requests that froze it keep what it says).
admin.register(
    Contract,
    list_display=[
        "id",
        "scope",
        "kind",
        "take_bps",
        "take_base",
        "provider_funding_bps",
        "platform_funding_bps",
        "valid_from",
        "valid_until",
        "reason",
    ],
    list_filter=["kind"],
    read_only=True,
)
# Promotions are published and ended by their funders' verbs only (a version
# is never edited: the requests that froze it keep what it says).
admin.register(
    Modifier,
    list_display=[
        "id",
        "owner",
        "code",
        "kind",
        "percent_bps",
        "amount",
        "funded_by",
        "listing_id",
        "customer_org_id",
        "valid_from",
        "valid_until",
    ],
    list_filter=["funded_by", "kind"],
    read_only=True,
)
admin.register(
    PricingWindow, list_display=["id", "provider_id", "name", "zone"], read_only=True
)
# The metric catalog and predicates are append-only (a meaning never changes
# under what was already decided with it); access rules move in time through
# the interval ledger's verbs; the quarantine is written by ingest.
admin.register(
    MetricDefinition,
    list_display=["id", "code", "direction", "kind", "billable", "matchable"],
    list_filter=["direction", "kind"],
    read_only=True,
)
admin.register(
    Predicate,
    list_display=["id", "code", "phase", "owner_provider_id", "priority"],
    list_filter=["phase"],
    read_only=True,
)
admin.register(
    AccessRule,
    list_display=[
        "id",
        "offer_id",
        "predicate_id",
        "effect",
        "valid_from",
        "valid_until",
    ],
    read_only=True,
)
admin.register(
    UnmappedMetric,
    list_display=["id", "metric_code", "quantity", "value", "request_id"],
    search_fields=["metric_code"],
    read_only=True,
)
# A mapping is the operator's verb (POST /api/metrics/map), made once and
# never changed; what it did to each request is written by its re-rating.
admin.register(
    MetricMapping,
    list_display=["id", "code", "metric_code", "defined", "mapped_by"],
    search_fields=["code", "metric_code"],
    read_only=True,
)
admin.register(
    MetricRemap,
    list_display=["id", "mapping_id", "request_id", "outcome", "adjustment_record_id"],
    list_filter=["outcome"],
    read_only=True,
)
admin.register(
    WindowSpan,
    list_display=["id", "window_id", "start_minute", "end_minute"],
    read_only=True,
)
admin.register(
    OfferIndex,
    list_display=[
        "id",
        "offer_id",
        "model_id",
        "mode_id",
        "tier_id",
        "provider_id",
        "valid_from",
        "valid_until",
    ],
    read_only=True,
)
# Traffic and the ledger: written by the accept and ingest verbs and the rater
# only; snapshots, usage metrics, ratings and ledger lines are append-only.
admin.register(
    InferenceRequest,
    list_display=["id", "uid", "org_id", "state", "due_by", "finished_at"],
    list_filter=["state"],
    read_only=True,
)
admin.register(
    RequestSnapshot,
    list_display=[
        "id",
        "request_id",
        "org_id",
        "offer_id",
        "rate_card_id",
        "priced_at",
    ],
    read_only=True,
)
admin.register(
    Attempt, list_display=["id", "request_id", "offer_id", "outcome"], read_only=True
)
# The router's timings of each attempt, buffered and appended; never edited.
admin.register(
    AttemptTiming,
    list_display=[
        "id",
        "idempotency_key",
        "outcome",
        "error_class",
        "streamed",
        "ttft_us",
        "e2e_us",
    ],
    list_filter=["outcome", "error_class"],
    read_only=True,
)
# Rows a serving process's attempt writer dropped at its bound, recorded by
# that process once a flush succeeded; the doctor reads them.
admin.register(
    WriterDrop,
    list_display=["id", "ledger", "rows", "last_dropped_at", "host", "pid"],
    read_only=True,
)
# The analytics rollups: written only by the rollup job, read by the surfaces.
admin.register(
    PerfRollup,
    list_display=[
        "id",
        "grain",
        "bucket",
        "bucket_start",
        "cell",
        "attempts",
        "amount_customer",
    ],
    list_filter=["grain", "bucket"],
    read_only=True,
)
# Client applications and key bindings are each organization's, through its
# own verbs (/api/v1/apps); the operator reads them.
admin.register(
    ClientApp,
    list_display=["id", "org_id", "slug", "display_name", "origin", "state"],
    list_filter=["state"],
    search_fields=["slug"],
    read_only=True,
)
admin.register(
    KeyAppBinding,
    list_display=["id", "key_id", "app_id", "valid_from", "valid_until"],
    read_only=True,
)
# Batches are submitted by the buyer's verb; their state is derived from
# their items' requests, never stored. Quota grants move in time through the
# operator's verb (POST /api/quotas).
admin.register(
    BatchJob,
    list_display=["id", "uid", "org_id", "offer_id", "item_count", "due_by"],
    read_only=True,
)
admin.register(
    BatchJobItem,
    list_display=["id", "job_id", "custom_id", "request_id"],
    read_only=True,
)
admin.register(
    QuotaPlan,
    list_display=[
        "id",
        "name",
        "max_in_flight",
        "requests_per_minute",
        "tokens_per_minute",
        "requests_per_day",
    ],
    read_only=True,
)
admin.register(
    QuotaGrant,
    list_display=[
        "id",
        "scope",
        "plan_id",
        "org_id",
        "pool_mode_id",
        "valid_from",
        "valid_until",
    ],
    read_only=True,
)
# Capacity is declared by the provider's verb and sold by the reservation
# verb (which bills it); seats and reservations never move in place.
admin.register(
    CapacitySeat, list_display=["id", "deployment_id", "seat_no"], read_only=True
)
admin.register(
    Reservation,
    list_display=[
        "id",
        "uid",
        "org_id",
        "offer_id",
        "deployment_id",
        "seats",
        "valid_from",
        "valid_until",
    ],
    read_only=True,
)
admin.register(
    ReservedSeat,
    list_display=["id", "seat_id", "reservation_id", "valid_from", "valid_until"],
    read_only=True,
)
admin.register(
    ReservationEntry,
    list_display=[
        "id",
        "reservation_id",
        "metric_code",
        "account",
        "party_org_id",
        "amount",
        "side",
    ],
    list_filter=["account"],
    read_only=True,
)
admin.register(
    UsageRecord,
    list_display=["id", "request_id", "source", "finality", "idempotency_key"],
    list_filter=["source", "finality"],
    read_only=True,
)
admin.register(
    UsageMetric,
    list_display=["id", "usage_record_id", "metric_code", "quantity"],
    read_only=True,
)
admin.register(
    UsageHold,
    list_display=[
        "id",
        "request_id",
        "org_id",
        "amount",
        "valid_from",
        "valid_until",
        "reason",
    ],
    read_only=True,
)
admin.register(
    MeteredUsage,
    list_display=[
        "id",
        "request_id",
        "idempotency_key",
        "account_id",
        "metrics",
    ],
    read_only=True,
)
admin.register(
    Rating,
    list_display=["id", "request_id", "usage_record_id", "rate_card_id", "replaces_id"],
    read_only=True,
)
# Issues are opened by the parties and the service's verbs and moved by one
# decider per move (services.marketplace.issues); their states move only on
# the interval ledger.
admin.register(
    UsageIssue,
    list_display=["id", "uid", "subject", "kind", "opened_by", "currency"],
    list_filter=["kind", "subject", "opened_by"],
    read_only=True,
)
admin.register(
    IssueStateInterval,
    list_display=[
        "id",
        "issue_id",
        "state",
        "decider",
        "set_by",
        "valid_from",
        "valid_until",
        "adjustment_record_id",
    ],
    list_filter=["state", "decider"],
    read_only=True,
)
admin.register(
    LedgerEntry,
    list_display=[
        "id",
        "request_id",
        "rating_id",
        "metric_code",
        "account",
        "role",
        "party_org_id",
        "amount",
        "side",
        "period_start",
        "reverses_id",
    ],
    list_filter=["account", "role"],
    read_only=True,
)
# Settlement: postings, closed periods and their statements are written by
# the close and the issue verbs only, and are append-only at the database.
admin.register(
    SettlementEntry,
    list_display=[
        "id",
        "posting",
        "kind",
        "account",
        "party_org_id",
        "amount",
        "side",
        "period_start",
        "reserve_period",
    ],
    list_filter=["kind", "account"],
    read_only=True,
)
admin.register(
    SettlementPeriod,
    list_display=[
        "id",
        "currency",
        "period_start",
        "closed_at",
        "receivable",
        "payable",
        "reserve",
        "revenue",
        "promo",
    ],
    read_only=True,
)
admin.register(
    Statement,
    list_display=["id", "uid", "view", "party_org_id", "period_start", "total"],
    list_filter=["view"],
    read_only=True,
)
admin.register(
    StatementLine,
    list_display=[
        "id",
        "statement_id",
        "category",
        "source",
        "metric_code",
        "adjustment",
        "memo",
        "amount",
    ],
    list_filter=["category"],
    read_only=True,
)


if __name__ == "__main__":
    _port = int(sys.argv[1]) if len(sys.argv) > 1 else get_service("marketplace").port
    app.run(port=_port)
