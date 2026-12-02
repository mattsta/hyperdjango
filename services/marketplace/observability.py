"""What the marketplace tells an operator: counters, gauges and log lines.

Every verb that decides money or access bumps one counter here, labelled by a
small enum the code declares — never by a request's value, a code a caller
sent or an organization — so no caller can grow a series (the platform caps a
vector, and the cap is not a design). The bump fires BEFORE the side effect it
counts, so a refusal is counted even when what follows it raises.

    accepts_total{result}           accepted / no_offer / access_denied /
                                    unratable / no_contract / quota_exhausted /
                                    not_reserved / refused_policy (the
                                    customer's routing policy left no offer,
                                    or excluded every reserved one) /
                                    refused_price (its max_price did)
    access_refusals_total{reason}   denied_by_rule / not_allowlisted
    ratings_total{result}           written / noop / held / refused / unbalanced
    unmapped_codes_total{reason}    codes quarantined, and why
    provider_reports_total{outcome} superseded / issue_opened / duplicate
    issues_total{kind,decision}     each state an issue entered (open /
                                    answered / escalated / accepted /
                                    rejected / withdrawn), per kind
    period_closes_total{result}     closed / refused / unreconciled
    reserve_postings_total{kind}    reserve_hold / reserve_applied /
                                    reserve_release
    issue_credits_total{funded_by}  platform / provider
    statements_issued_total{view}   customer_invoice / provider_settlement /
                                    platform_book
    listing_reviews_total{action}   submitted / withdrawn / approved /
                                    rejected
    usage_metered_total{account}    member / org (the member left) / unmetered
    finalize_total{result}          settled / failed
    unpriced_billable_total         billable usage its frozen card does not sell
                                    (recorded, rated at nothing)
    metric_mappings_total{kind}     quarantined codes mapped into the catalog:
                                    alias / defined
    remaps_total{outcome}           requests a mapping reached: rerated /
                                    unpriced / duplicate / not_billed
    finalize_backlog                due requests left after the last run
    finalize_oldest_due_seconds     how long the oldest due request has waited —
                                    sampled every drain tick from the instant the
                                    last run saw, so it keeps growing when the
                                    job stops running
    quota_refusals_total{scope,limit}
                                    the bucket that refused a sale: scope
                                    key / org / reservation, limit
                                    max_in_flight / requests_per_minute /
                                    tokens_per_minute / requests_per_day
    reservations_total{result}      reserved / capacity_exhausted /
                                    no_offer / access_denied / unratable /
                                    refused / cancelled
    requests_timed_out_total        requests answered in the call that never
                                    reported by their deadline: failed, billed
                                    nothing, their place in flight freed
    requests_cancelled_total        requests the router reported cancelled in
                                    flight: their place freed, billed only
                                    what their usage measured
    batch_jobs_total{result}        submitted / no_offer / access_denied /
                                    no_common_offer / quota_exhausted /
                                    unratable / no_contract
    batch_items_total{outcome}      completed / expired / failed (the expiry
                                    job could not settle it this run)
    timeout_failures_total          requests the timeout job could not settle
                                    in a run
    batch_overdue                   batch items past their window and still
                                    pending after the last expiry run
    batch_oldest_overdue_seconds    how long the oldest of them has waited,
                                    re-aged every drain tick
    client_app_attribution_total{source}
                                    accepted requests by what attributed
                                    them: binding / header / referer / none
    client_app_conflicts_total      a bound key's request whose header named
                                    another app (the binding wins)
    client_app_unregistered_total   a header naming no registered app
    attempts_total{outcome,error_class}
                                    attempts the router reported timings for
    timing_refused_total{reason}    timing blocks refused: malformed /
                                    contradiction / unknown_request
    rating_backlog                  billable usage with no rating yet at the
                                    last finalize run (the rating queue's lag)
    rating_oldest_wait_seconds      how long the oldest of it has waited,
                                    re-aged every drain tick
    analytics_folded_total{source}  rows the rollup job folded: timing / ledger
    analytics_collapsed_total{grain}
                                    contributions routed to an organization's
                                    "other" cell past the per-bucket cell cap
    analytics_lag_seconds{source}   age of the oldest row the rollup job has
                                    not folded, re-aged every drain tick. Read
                                    by EVERY serving process from the job's
                                    cursors (rollups.install_lag_readings,
                                    every LAG_READING_SECONDS, four indexed
                                    point reads), so a scrape of any process
                                    reads the true lag, not a 0 from a process
                                    that never ran the job (the ids it gave up
                                    on are hyperdjango_watermark_ids_skipped_total)
    analytics_rollup_cells_total{grain}
                                    rollup rows the job wrote, per grain
    attempt_ttft_seconds{mode_class,streamed}
                                    succeeded attempts' time to first token
    attempt_tpot_seconds{mode_class,streamed}
                                    their time per output token after the
                                    first — both histograms on the OpenTelemetry
                                    GenAI bucket boundaries, observed once per
                                    attempt when the job folds it (after its
                                    transaction commits), so each attempt is
                                    counted once across processes: they live on
                                    the process that ran the job's tick (sum
                                    them across processes; one process's
                                    series alone is a sample, not the market)

The names carry the ``hyperdjango_marketplace_`` prefix; they are exported at
``/metrics`` when ``TELEMETRY_ENABLED`` is set. An issue opened or decided is
logged at info, a request that cannot be rated at error, a request the
finalize job could not settle at warning.
"""

from dataclasses import dataclass
from datetime import datetime

from hyperdjango.clock import utc_now
from hyperdjango.enums import Enum
from hyperdjango.immortal import immortal, pin_class
from hyperdjango.telemetry.metrics import (
    Counter,
    CounterVec,
    Gauge,
    GaugeVec,
    HistogramVec,
    register_sampler,
)


class AcceptResult(Enum):
    """What one accept did."""

    ACCEPTED = "accepted"
    NO_OFFER = "no_offer"
    ACCESS_DENIED = "access_denied"
    UNRATABLE = "unratable"
    NO_CONTRACT = "no_contract"
    QUOTA_EXHAUSTED = "quota_exhausted"
    NOT_RESERVED = "not_reserved"
    REFUSED_POLICY = "refused_policy"
    REFUSED_PRICE = "refused_price"
    PRICE_LOCK_INVALID = "price_lock_invalid"
    OFFER_REF_INVALID = "offer_ref_invalid"
    PEER_CREDIT = "peer_credit"


class SpotLockResult(Enum):
    """What happened to one spot price lock: issued with a quote, honoured
    by an accept, or refused at accept — by why (the accept's
    ``price_lock_invalid`` reason)."""

    ISSUED = "issued"
    HONOURED = "honoured"
    MALFORMED = "malformed"
    FOREIGN = "foreign"
    EXPIRED = "expired"
    TICK = "tick"
    OFFER = "offer"


class BidCapResult(Enum):
    """A rating under a per-request bid: the usage within it, over it and
    capped (``enforcement = cap``), or over it and billed as measured
    (``route`` — the statement flags ``over_bid``)."""

    WITHIN = "within"
    CAPPED = "capped"
    OVER_BID = "over_bid"


class RatingResult(Enum):
    """What one run of the rater did."""

    WRITTEN = "written"
    NOOP = "noop"
    HELD = "held"
    REFUSED = "refused"
    UNBALANCED = "unbalanced"


class MeteredAccount(Enum):
    """Which account a request's final usage was counted against."""

    MEMBER = "member"
    ORG = "org"
    UNMETERED = "unmetered"


class FinalizeResult(Enum):
    """What the finalize job did with one due request."""

    SETTLED = "settled"
    FAILED = "failed"


class QuotaLimit(Enum):
    """A limit of a quota plan — and the one that refused a sale."""

    MAX_IN_FLIGHT = "max_in_flight"
    REQUESTS_PER_MINUTE = "requests_per_minute"
    TOKENS_PER_MINUTE = "tokens_per_minute"
    REQUESTS_PER_DAY = "requests_per_day"


class QuotaScopeLabel(Enum):
    """Whose budget a bucket is: one key's, the organization's, or a paid
    reservation's."""

    KEY = "key"
    ORG = "org"
    RESERVATION = "reservation"


class ReservationResult(Enum):
    """What one reservation request did."""

    RESERVED = "reserved"
    CAPACITY_EXHAUSTED = "capacity_exhausted"
    NO_OFFER = "no_offer"
    ACCESS_DENIED = "access_denied"
    UNRATABLE = "unratable"
    PRICE_MOVED = "price_moved"
    CREDIT_EXCEEDED = "credit_exceeded"
    REFUSED = "refused"
    CANCELLED = "cancelled"


class BatchJobResult(Enum):
    """What one batch submission did."""

    SUBMITTED = "submitted"
    NO_OFFER = "no_offer"
    ACCESS_DENIED = "access_denied"
    NO_COMMON_OFFER = "no_common_offer"
    REFUSED_POLICY = "refused_policy"
    REFUSED_PRICE = "refused_price"
    QUOTA_EXHAUSTED = "quota_exhausted"
    UNRATABLE = "unratable"
    NO_CONTRACT = "no_contract"


class CloseResult(Enum):
    """What one settlement period close did."""

    CLOSED = "closed"
    REFUSED = "refused"
    UNRECONCILED = "unreconciled"
    #: A statement of the close outlived MARKETPLACE_CLOSE_STATEMENT_TIMEOUT;
    #: nothing committed and the book's writers were released.
    TIMED_OUT = "timed_out"


class BatchItemOutcome(Enum):
    """How one batch item left the pending state: its usage completed it, or
    its window ended with none (billed nothing) — or, ``failed``, the expiry
    job could not settle it this run (it stays pending, tried again next
    tick)."""

    COMPLETED = "completed"
    EXPIRED = "expired"
    FAILED = "failed"


ACCEPTS = CounterVec(
    "hyperdjango_marketplace_accepts_total",
    "Inference requests asked to be accepted, by result.",
    ("result",),
)
SPOT_LOCKS = CounterVec(
    "hyperdjango_marketplace_spot_locks_total",
    "Spot price locks issued with quotes, honoured by accepts, or refused "
    "at accept, by result.",
    ("result",),
)
BID_CAPS = CounterVec(
    "hyperdjango_marketplace_bid_caps_total",
    "Ratings of requests under a per-request bid, by whether the usage came "
    "in within the bid, over it and capped (the provider funds the excess), "
    "or over it and billed as measured (a routing-only bid).",
    ("result",),
)
ACCESS_REFUSALS = CounterVec(
    "hyperdjango_marketplace_access_refusals_total",
    "Offers an access rule refused to an accept, by reason code.",
    ("reason",),
)
RATINGS = CounterVec(
    "hyperdjango_marketplace_ratings_total",
    "Runs of the rater, by result.",
    ("result",),
)
UNMAPPED_CODES = CounterVec(
    "hyperdjango_marketplace_unmapped_codes_total",
    "Usage codes quarantined instead of recorded, by why.",
    ("reason",),
)
PROVIDER_REPORTS = CounterVec(
    "hyperdjango_marketplace_provider_reports_total",
    "Provider usage reports taken, by what they did.",
    ("outcome",),
)
ISSUES = CounterVec(
    "hyperdjango_marketplace_issues_total",
    "Usage issues opened and decided, by kind and decision.",
    ("kind", "decision"),
)
USAGE_METERED = CounterVec(
    "hyperdjango_marketplace_usage_metered_total",
    "Requests whose final usage was counted on the usage page, by account.",
    ("account",),
)
FINALIZED = CounterVec(
    "hyperdjango_marketplace_finalize_total",
    "Due requests the finalize job handled, by result.",
    ("result",),
)
DISCOUNTS = CounterVec(
    "hyperdjango_marketplace_discount_lines_total",
    "Discount lines a rating wrote (the contract's funded terms or a "
    "promotion), by who funds them.",
    ("funded_by",),
)
WEBHOOK_EVENTS = CounterVec(
    "hyperdjango_marketplace_webhook_events_total",
    "Batch job completions announced to the customer's webhook endpoints, by "
    "the job's final state.",
    ("state",),
)
PERIOD_CLOSES = CounterVec(
    "hyperdjango_marketplace_period_closes_total",
    "Settlement period closes asked for, by result.",
    ("result",),
)
RESERVE_POSTINGS = CounterVec(
    "hyperdjango_marketplace_reserve_postings_total",
    "Dispute reserve postings a close wrote, by kind (hold, applied, release).",
    ("kind",),
)
ISSUE_CREDITS = CounterVec(
    "hyperdjango_marketplace_issue_credits_total",
    "Credits posted for accepted issues, by who funds them.",
    ("funded_by",),
)
STATEMENTS = CounterVec(
    "hyperdjango_marketplace_statements_issued_total",
    "Statements a period close issued, by view.",
    ("view",),
)
LISTING_REVIEWS = CounterVec(
    "hyperdjango_marketplace_listing_reviews_total",
    "Steps of listings' reviews, by action (submitted / withdrawn / approved "
    "/ rejected).",
    ("action",),
)


class MappingKind(Enum):
    """How a quarantined code was mapped into the catalog: onto a metric the
    catalog knows (``alias``), or defined as a metric of its own."""

    ALIAS = "alias"
    DEFINED = "defined"


METRIC_MAPPINGS = CounterVec(
    "hyperdjango_marketplace_metric_mappings_total",
    "Quarantined metric codes the operator mapped into the catalog, by kind.",
    ("kind",),
)
REMAPS = CounterVec(
    "hyperdjango_marketplace_remaps_total",
    "Requests a metric mapping reached, by what it did (rerated / unpriced / "
    "duplicate / not_billed).",
    ("outcome",),
)
UNPRICED_BILLABLE = Counter(
    "hyperdjango_marketplace_unpriced_billable_total",
    "Billable usage metrics rated on a card that prices nothing for them.",
)
FINALIZE_BACKLOG = Gauge(
    "hyperdjango_marketplace_finalize_backlog",
    "Requests past their report deadline and still provisional after the last "
    "finalize run.",
)
FINALIZE_OLDEST_DUE = Gauge(
    "hyperdjango_marketplace_finalize_oldest_due_seconds",
    "Seconds since the deadline of the oldest request still due at the last "
    "finalize run; 0 when none was.",
)
QUOTA_REFUSALS = CounterVec(
    "hyperdjango_marketplace_quota_refusals_total",
    "Accepts and batch submissions a quota bucket refused, by whose bucket and "
    "the limit hit.",
    ("scope", "limit"),
)
RESERVATIONS = CounterVec(
    "hyperdjango_marketplace_reservations_total",
    "Reservations of a deployment's capacity asked for, by result.",
    ("result",),
)
REQUESTS_TIMED_OUT = Counter(
    "hyperdjango_marketplace_requests_timed_out_total",
    "Requests answered in the call that never reported by their deadline: "
    "failed, billed nothing, their place in flight freed.",
)
REQUESTS_CANCELLED = Counter(
    "hyperdjango_marketplace_requests_cancelled_total",
    "Requests the router reported cancelled while in flight: their place in "
    "flight freed, billed only what their usage measured.",
)
REQUESTS_FAILED = CounterVec(
    "hyperdjango_marketplace_requests_failed_total",
    "Requests the router reported failed in flight with no candidate to fall "
    "back to (a stream broken after its first byte, every candidate refused): "
    "their place in flight freed, billed only what their usage measured — by "
    "the attempt's error class.",
    ("error_class",),
)
TIMEOUT_FAILURES = Counter(
    "hyperdjango_marketplace_timeout_failures_total",
    "Requests past their answer deadline the timeout job could not settle in "
    "a run (each stays pending and is tried again the next tick).",
)
BATCH_JOBS = CounterVec(
    "hyperdjango_marketplace_batch_jobs_total",
    "Batch jobs asked to be submitted, by result.",
    ("result",),
)
BATCH_ITEMS = CounterVec(
    "hyperdjango_marketplace_batch_items_total",
    "Batch items that left the pending state, by outcome.",
    ("outcome",),
)


class AttributionSource(Enum):
    """What attributed an accepted request to a client application."""

    BINDING = "binding"
    HEADER = "header"
    REFERER = "referer"
    NONE = "none"


# Every accept thread's resolution reads the class and its members.
pin_class(AttributionSource)
for _source in AttributionSource:
    immortal(_source)


CLIENT_APP_ATTRIBUTION = CounterVec(
    "hyperdjango_marketplace_client_app_attribution_total",
    "Accepted requests by what attributed them to a client application "
    "(none: unattributed).",
    ("source",),
)
CLIENT_APP_CONFLICTS = Counter(
    "hyperdjango_marketplace_client_app_conflicts_total",
    "Requests whose key is bound to one application and whose X-Client-App "
    "header named another (the binding wins).",
)
CLIENT_APP_UNREGISTERED = Counter(
    "hyperdjango_marketplace_client_app_unregistered_total",
    "Requests whose X-Client-App header named no registered application of "
    "the organization (never stored; the request is attributed otherwise).",
)


class TimingRefusal(Enum):
    """Why an attempt's timing block was refused."""

    MALFORMED = "malformed"
    CONTRADICTION = "contradiction"
    UNKNOWN_REQUEST = "unknown_request"


ATTEMPTS = CounterVec(
    "hyperdjango_marketplace_attempts_total",
    "Attempts the router reported timings for, by outcome and error class.",
    ("outcome", "error_class"),
)
TIMING_REFUSED = CounterVec(
    "hyperdjango_marketplace_timing_refused_total",
    "Attempt timing blocks refused, by why.",
    ("reason",),
)
BATCH_OVERDUE = Gauge(
    "hyperdjango_marketplace_batch_overdue",
    "Batch items past their window and still pending after the last expiry run.",
)
BATCH_OLDEST_OVERDUE = Gauge(
    "hyperdjango_marketplace_batch_oldest_overdue_seconds",
    "Seconds since the window end of the oldest batch item still pending at "
    "the last expiry run; 0 when none was.",
)


@dataclass(slots=True)
class BacklogReading:
    """What the last finalize run left due: how many, and the oldest deadline.

    One instance, written by the finalize job at the end of each run and read
    by the sampler every drain tick. Each field is replaced whole by one
    assignment, so a reader sees either the last run's value or the one
    before it."""

    due: int = 0
    oldest_due_at: datetime | None = None


BACKLOG = BacklogReading()

BATCH_BACKLOG = BacklogReading()
"""What the last batch expiry run left pending past its window — the same
shape, read by the same sampler."""

RATING_BACKLOG = BacklogReading()
"""The billable usage the rater had not rated at the last finalize run, and
when the oldest was taken — the rating queue's lag, aged by the sampler."""

RATING_BACKLOG_GAUGE = Gauge(
    "hyperdjango_marketplace_rating_backlog",
    "Billable usage records with no rating yet at the last finalize run.",
)
RATING_OLDEST_WAIT = Gauge(
    "hyperdjango_marketplace_rating_oldest_wait_seconds",
    "Seconds since the oldest unrated billable usage record was taken, re-aged "
    "every drain tick; 0 when none was waiting.",
)


def record_rating_backlog(waiting: int, oldest_taken_at: datetime | None) -> None:
    """The rating lag the finalize run saw, as :func:`record_backlog`."""
    RATING_BACKLOG.oldest_due_at = oldest_taken_at
    RATING_BACKLOG.due = waiting
    RATING_BACKLOG_GAUGE.set(waiting)


def record_backlog(due: int, oldest_due_at: datetime | None) -> None:
    """The finalize job's closing reading: publish the count now, and the
    oldest deadline for the sampler to age."""
    BACKLOG.oldest_due_at = oldest_due_at
    BACKLOG.due = due
    FINALIZE_BACKLOG.set(due)


def record_batch_backlog(overdue: int, oldest_due_by: datetime | None) -> None:
    """The batch expiry run's closing reading, as :func:`record_backlog`."""
    BATCH_BACKLOG.oldest_due_at = oldest_due_by
    BATCH_BACKLOG.due = overdue
    BATCH_OVERDUE.set(overdue)


def _age_seconds(oldest: datetime | None) -> int:
    return 0 if oldest is None else max(0, int((utc_now() - oldest).total_seconds()))


class AnalyticsSource(Enum):
    """What the analytics rollup job folds: attempt facts, ledger lines and
    route decisions (the demand side of the spot market)."""

    TIMING = "timing"
    LEDGER = "ledger"
    DECISIONS = "decisions"


ANALYTICS_FOLDED = CounterVec(
    "hyperdjango_marketplace_analytics_folded_total",
    "Rows the analytics rollup job folded into rollup cells, by source.",
    ("source",),
)
ANALYTICS_COLLAPSED = CounterVec(
    "hyperdjango_marketplace_analytics_collapsed_total",
    "Contributions the rollup job routed to an organization's 'other' cell "
    "(past the per-bucket cell cap), by grain.",
    ("grain",),
)
ANALYTICS_LAG = GaugeVec(
    "hyperdjango_marketplace_analytics_lag_seconds",
    "Seconds since the oldest row the analytics rollup job has not folded was "
    "written, re-aged every drain tick; 0 when it has folded everything.",
    ("source",),
)

ANALYTICS_CELLS = CounterVec(
    "hyperdjango_marketplace_analytics_rollup_cells_total",
    "Rollup rows the analytics job wrote (created or updated), by grain.",
    ("grain",),
)


class ModeClass(Enum):
    """Whether an attempt's mode answers in the call (sync) or later
    (async: a batch)."""

    SYNC = "sync"
    ASYNC = "async"


GENAI_TTFT_BUCKETS: tuple[float, ...] = (
    0.001,
    0.005,
    0.01,
    0.02,
    0.04,
    0.06,
    0.08,
    0.1,
    0.25,
    0.5,
    0.75,
    1.0,
    2.5,
    5.0,
    7.5,
    10.0,
)
"""The OpenTelemetry GenAI semantic conventions' explicit bucket boundaries
for ``gen_ai.server.time_to_first_token`` (seconds)."""

GENAI_TPOT_BUCKETS: tuple[float, ...] = (
    0.01,
    0.025,
    0.05,
    0.075,
    0.1,
    0.15,
    0.2,
    0.3,
    0.4,
    0.5,
    0.75,
    1.0,
    2.5,
)
"""The OpenTelemetry GenAI semantic conventions' explicit bucket boundaries
for ``gen_ai.server.time_per_output_token`` (seconds)."""

ATTEMPT_TTFT = HistogramVec(
    "hyperdjango_marketplace_attempt_ttft_seconds",
    "Time to first token of succeeded attempts, as the router measured it "
    "(folded once by the analytics job), by mode class and streamed.",
    ("mode_class", "streamed"),
    GENAI_TTFT_BUCKETS,
)
ATTEMPT_TPOT = HistogramVec(
    "hyperdjango_marketplace_attempt_tpot_seconds",
    "Time per output token after the first, of succeeded streamed attempts "
    "with two or more tokens, by mode class and streamed.",
    ("mode_class", "streamed"),
    GENAI_TPOT_BUCKETS,
)

_US_PER_SECOND = 1_000_000


def observe_attempt(
    mode_class: ModeClass,
    streamed: bool,
    ttft_us: int | None,
    e2e_us: int | None,
    out_gen: int | None,
) -> None:
    """One succeeded attempt into the GenAI latency histograms: its time to
    first token, and its time per output token after the first (``(e2e −
    ttft) / (out_gen − 1)``) when it streamed two tokens or more."""
    labels = (mode_class.value, "true" if streamed else "false")
    if ttft_us is not None:
        ATTEMPT_TTFT.observe_tuple(labels, ttft_us / _US_PER_SECOND)
        if (
            streamed
            and e2e_us is not None
            and out_gen is not None
            and out_gen >= 2
            and e2e_us > ttft_us
        ):
            ATTEMPT_TPOT.observe_tuple(
                labels, (e2e_us - ttft_us) / (out_gen - 1) / _US_PER_SECOND
            )


ANALYTICS_BACKLOG: frozendict[AnalyticsSource, BacklogReading] = frozendict(
    {source: BacklogReading() for source in AnalyticsSource}
)
"""What each source's last rollup run left unfolded: the creation of the
oldest row it has not folded (``oldest_due_at``), aged by the sampler."""


def record_analytics_lag(source: AnalyticsSource, oldest: datetime | None) -> None:
    """The rollup run's closing reading for ``source``."""
    ANALYTICS_BACKLOG[source].oldest_due_at = oldest
    ANALYTICS_LAG.set_tuple((source.value,), _age_seconds(oldest))


def _sample_backlog_age() -> None:
    """How long the oldest due request and the oldest overdue batch item have
    waited, as of this tick — both keep growing between runs, so a job that
    stopped shows."""
    FINALIZE_OLDEST_DUE.set(_age_seconds(BACKLOG.oldest_due_at))
    BATCH_OLDEST_OVERDUE.set(_age_seconds(BATCH_BACKLOG.oldest_due_at))
    RATING_OLDEST_WAIT.set(_age_seconds(RATING_BACKLOG.oldest_due_at))
    for source, reading in ANALYTICS_BACKLOG.items():
        ANALYTICS_LAG.set_tuple((source.value,), _age_seconds(reading.oldest_due_at))


register_sampler(_sample_backlog_age)
