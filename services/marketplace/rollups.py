"""The analytics rollup job: facts and ledger lines folded into rollup cells.

Every analytics surface reads :class:`~services.marketplace.models.PerfRollup`
rows, never the facts. This module is their one writer. It folds two
append-only sources, each once, in id order, through a platform watermark
(:mod:`hyperdjango.watermarks`):

* **timing** — each :class:`~services.marketplace.models.AttemptTiming` row
  (the router's measurement of one attempt) adds to its cell: one attempt,
  one request when it is the first attempt, its outcome and error class, the
  tokens and characters it stated, and — a SUCCEEDED attempt of a mode that
  is answered in the call — its timings into the latency sketches, its
  inter-token gaps, its output speed (milli-tokens per second after the first
  token) and its context length. Failures count; they never shape a latency.
  An attempt is bucketed at its request's ``priced_at`` (copied onto the
  fact at ingest), never when its report arrived: the ledger lines of the
  request are bucketed there too, so a bucket holds a request's tokens and
  its money together, and a price read over a bucket divides money by the
  quantities of the same requests.
* **ledger** — each :class:`~services.marketplace.models.LedgerEntry` line
  adds to the cells of its request (the snapshot's dimensions, bucketed at
  ``priced_at``): a customer receivable line to the amount the customer was
  charged, by metric, and to its billed quantity; a discount line to the
  list amount before discounts. A reversal is a line on the other side and
  subtracts, so a re-rating nets in the rows of the request's own bucket
  (analytics is not a closed book: a bucket moves when a late reversal
  lands). The first line of a request's FIRST rating counts one rated
  request and adds that rating's charge to the request-cost sketch. A line
  of a request priced at a spot ask also adds to the spot sums (list amount
  and billed quantity per metric), whose ratio is the clearing price.
* **decisions** — each :class:`~services.marketplace.models.RouteDecision`
  (every accept, routed or refused) adds to its ``demand`` cell (model,
  mode, tier, currency — grain ``demand``, bucketed at ``decided_at``): one
  decision, routed or refused on price, the bids it stated (per request and
  per canonical unit of each metric, as sketches) and, refused on price, the
  least it would have cost — the spot market's demand side (bid
  distribution, fill rate, unfilled demand), never a sale's traffic.

**Cells and buckets.** Each contribution goes to the cell of each grain
(:class:`~services.marketplace.models.Grain`: market, customer,
customer_key — the dimensions each keys, one currency per cell) and to every
bucket the grain is kept at (minute, hour, day), directly: an hour's row is
the sum of the same contributions its minutes hold, so ``hour == merge of
its minutes`` and ``day == merge of its hours`` hold exactly (histogram
merge is exact and order-free) — and a late line updates every bucket of its
cell, not only the finest. A bucket past its retention
(:func:`~services.marketplace.models.rollup_keep`) is not written: the
sweeper would take the row straight back.

**Cardinality.** A customer grain's cells are the customer's to multiply
(apps, keys). At most :data:`MAX_CELLS` cells of one organization are kept
per finest bucket of a customer grain; a contribution to a new cell past the
cap goes to the organization's ``other`` cell (every dimension but the
organization and currency ``None``, ``collapsed``), counted
(``analytics_collapsed_total{grain}``). The decision is made at the finest
bucket and carried to the coarser ones, so every invariant above holds cell
by cell. The first cells an organization's traffic reaches in a bucket keep
their identity (id order: deterministic, the same on a re-fold).

**One writer, exactly once, restartable.** Each batch is one transaction:
the rollup table's key (``locked_key``) serialises every writer, the
watermark row is locked, the batch is read, folded (existing cells
read ``FOR UPDATE``, merged in Python — a sketch merge is not SQL — and
written back) and the watermark moved, then COMMIT. A run that fails moves
nothing; a second run, in any process, waits for the key and folds what the
first did not. Each tick is fired once across processes (a schedule on the
service's sweep queue); a run stops at :attr:`RollupConfig.budget` seconds
and the next tick continues. A hole in a source's ids that another step
could pass soon (a rolled-back insert, an id an ``ON CONFLICT DO NOTHING``
spent) is settled within the run — it waits the watermark's ``retry_in`` and
steps again — so only a hole a running transaction holds waits for a later
tick. Money is added in the pricing context (exactly, never the thread's
default decimal context).

**Nothing passed silently.** A ledger line whose request has no snapshot
cannot be placed in a cell; it is passed (holding the watermark on it would
stall every ledger fact behind one broken line), logged at ERROR with its id
and counted on the watermark (``unfoldable``), which
``marketplace.analytics_gaps`` reports.

Usage:
    run = await run_rollup(db)     # the scheduled job, once per minute
"""

import asyncio
import base64
import sys
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal

from hyperdjango import HyperApp
from hyperdjango.civil import TruncUnit, utc_truncate
from hyperdjango.clock import utc_now
from hyperdjango.conf import SettingDefinition, get_setting, register_setting
from hyperdjango.database import Database
from hyperdjango.expressions import Min, Sum
from hyperdjango.immortal import pin_class
from hyperdjango.locks import locked_key
from hyperdjango.logging import logger
from hyperdjango.pricing import PRICING_CONTEXT
from hyperdjango.sketch import (
    COST_NANO,
    LATENCY_US,
    TOKENS,
    TPS_MILLI,
    UTIL_BPS,
    VALUE_CEILING,
    ExpHistogram,
    SketchSpec,
)
from hyperdjango.tasks import TaskQueue, TaskScheduler, task
from hyperdjango.watermarks import (
    DEFAULT_SETTLE,
    Watermark,
    WatermarkBatch,
    commit_batch,
    next_batch,
    oldest_unfolded,
)
from hyperdjango.write_authority import authority_objects
from services.marketplace.models import (
    GRAIN_BUCKETS,
    ORGS_SATURATE,
    AttemptOutcome,
    AttemptTiming,
    CatalogModel,
    Deployment,
    DeploymentPolicy,
    ErrorClass,
    FulfillmentMode,
    Grain,
    LatencyClass,
    LedgerAccount,
    LedgerEntry,
    LedgerSide,
    LineRole,
    Listing,
    PerfRollup,
    Rating,
    RequestSnapshot,
    RollupBucket,
    RouteDecision,
    RouteOutcome,
    buckets_of,
    rollup_keep,
)
from services.marketplace.observability import (
    ANALYTICS_CELLS,
    ANALYTICS_COLLAPSED,
    ANALYTICS_FOLDED,
    AnalyticsSource,
    ModeClass,
    observe_attempt,
    record_analytics_lag,
)
from services.marketplace.probe_identity import probe_app_ids

_THIS = sys.modules[__name__]

TIMING_WATERMARK = "marketplace.analytics.timing"
LEDGER_WATERMARK = "marketplace.analytics.ledger"
DECISION_WATERMARK = "marketplace.analytics.decisions"

CURSOR_OF: frozendict[AnalyticsSource, str] = frozendict(
    {
        AnalyticsSource.TIMING: TIMING_WATERMARK,
        AnalyticsSource.LEDGER: LEDGER_WATERMARK,
        AnalyticsSource.DECISIONS: DECISION_WATERMARK,
    }
)
"""Each source's watermark name."""

ROLLUP_LOCK = "mkt_analytics_rollup"
"""The name every writer of the rollup table holds for its transaction."""

BATCH = 5000
"""The most source rows one transaction folds."""

BUDGET_SECONDS = 45.0
"""How long one run folds before it leaves the rest to the next tick."""

SHOWN_IDS = 20
"""How many unfoldable line ids one log line names."""

GAP_GRACE = "MARKETPLACE_ANALYTICS_GAP_GRACE"
"""The setting: seconds a hole in a source's ids is waited for before it is
passed whatever holds it (:mod:`hyperdjango.watermarks`)."""

MAX_CELLS = "MARKETPLACE_ANALYTICS_MAX_CELLS"
"""The setting: the most cells one organization keeps in one finest bucket of
a customer grain before the rest go to its ``other`` cell."""

register_setting(
    SettingDefinition(
        name=GAP_GRACE,
        type=float,
        default=120.0,
        min_value=0.0,
        max_value=86_400.0,
        description="seconds the analytics rollup waits on a hole in a "
        "source's ids before passing it",
    )
)
register_setting(
    SettingDefinition(
        name=MAX_CELLS,
        type=int,
        default=256,
        min_value=1,
        max_value=100_000,
        description="cells one organization keeps per bucket of a customer "
        "analytics grain before the rest collapse into its 'other' cell",
    )
)


@dataclass(frozen=True, slots=True)
class RollupConfig:
    """How one run folds: rows per transaction, its time budget, how long a
    hole is waited for, and the customer grains' cell cap."""

    batch: int = BATCH
    budget: float = BUDGET_SECONDS
    grace: timedelta = timedelta(seconds=120)
    settle: timedelta = DEFAULT_SETTLE
    max_cells: int = 256

    @classmethod
    def from_settings(cls) -> RollupConfig:
        return cls(
            grace=timedelta(seconds=float(get_setting(GAP_GRACE))),
            max_cells=int(get_setting(MAX_CELLS)),
        )


# ── Dimensions and cells ─────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Dims:
    """Every dimension a contribution carries — the request's, frozen at
    accept, plus ``streamed`` when the contribution is an attempt's."""

    model_id: int
    listing_id: int | None
    provider_id: int | None
    deployment_id: int | None
    mode_id: int
    tier_id: int
    org_id: int
    client_app_id: int | None
    key_id: int | None
    streamed: bool | None
    currency: str
    probe: bool = False
    """A synthetic probe's (:mod:`.probe_identity`): its market cell is apart."""

    @classmethod
    def of_timing(cls, row: AttemptTiming) -> Dims:
        return cls(
            row.model_id,
            row.listing_id,
            row.provider_id,
            row.deployment_id,
            row.mode_id,
            row.tier_id,
            row.org_id,
            row.client_app_id,
            row.key_id,
            row.streamed,
            row.currency,
        )

    @classmethod
    def of_snapshot(cls, snapshot: RequestSnapshot) -> Dims:
        return cls(
            snapshot.model_id,
            snapshot.listing_id,
            snapshot.provider_id,
            snapshot.deployment_id,
            snapshot.mode_id,
            snapshot.tier_id,
            snapshot.org_id,
            snapshot.client_app_id,
            snapshot.key_id,
            None,
            snapshot.currency,
        )

    @classmethod
    def of_decision(cls, row: RouteDecision) -> Dims:
        """A route decision's dimensions: what was asked for (model, mode,
        tier, currency) and by whom — no offer (a refusal has none)."""
        return cls(
            row.model_id,
            None,
            None,
            None,
            row.mode_id,
            row.tier_id,
            row.org_id,
            row.client_app_id,
            row.key_id,
            None,
            row.currency,
        )


def _tag(value: int | bool | None) -> str:
    if value is None:
        return "-"
    if value is True:
        return "1"
    if value is False:
        return "0"
    return str(value)


@dataclass(frozen=True, slots=True)
class Cell:
    """One cell of one grain: the grain's dimensions (the rest ``None``)."""

    grain: Grain
    currency: str
    model_id: int | None = None
    listing_id: int | None = None
    provider_id: int | None = None
    deployment_id: int | None = None
    mode_id: int | None = None
    tier_id: int | None = None
    org_id: int | None = None
    client_app_id: int | None = None
    key_id: int | None = None
    streamed: bool | None = None
    collapsed: bool = False
    probe: bool = False

    @property
    def text(self) -> str:
        """The canonical key: every dimension tagged, in a fixed order."""
        text = (
            f"m={_tag(self.model_id)}|l={_tag(self.listing_id)}"
            f"|p={_tag(self.provider_id)}|d={_tag(self.deployment_id)}"
            f"|mo={_tag(self.mode_id)}|t={_tag(self.tier_id)}"
            f"|o={_tag(self.org_id)}|a={_tag(self.client_app_id)}"
            f"|k={_tag(self.key_id)}|s={_tag(self.streamed)}|c={self.currency}"
        )
        if self.probe:
            # Only a probe cell carries it: every organic key is unchanged.
            text = f"{text}|probe"
        return f"{text}|other" if self.collapsed else text

    def other(self) -> Cell:
        """The organization's ``other`` cell of this grain and currency."""
        return Cell(self.grain, self.currency, org_id=self.org_id, collapsed=True)


def cell_of(grain: Grain, d: Dims) -> Cell:
    """The cell of ``grain`` a contribution with dimensions ``d`` goes to."""
    if grain is Grain.DEMAND:
        return Cell(
            grain, d.currency, model_id=d.model_id, mode_id=d.mode_id, tier_id=d.tier_id
        )
    if grain is Grain.MARKET:
        return Cell(
            grain,
            d.currency,
            model_id=d.model_id,
            listing_id=d.listing_id,
            provider_id=d.provider_id,
            deployment_id=d.deployment_id,
            mode_id=d.mode_id,
            tier_id=d.tier_id,
            streamed=d.streamed,
            probe=d.probe,
        )
    if grain is Grain.CUSTOMER:
        return Cell(
            grain,
            d.currency,
            model_id=d.model_id,
            listing_id=d.listing_id,
            provider_id=d.provider_id,
            mode_id=d.mode_id,
            org_id=d.org_id,
            client_app_id=d.client_app_id,
            streamed=d.streamed,
        )
    return Cell(
        grain, d.currency, model_id=d.model_id, org_id=d.org_id, key_id=d.key_id
    )


#: A rollup bucket -> the UTC unit civil.utc_truncate floors to.
_ROLLUP_UNITS: frozendict[RollupBucket, TruncUnit] = frozendict(
    {
        RollupBucket.MINUTE: TruncUnit.MINUTE,
        RollupBucket.HOUR: TruncUnit.HOUR,
        RollupBucket.DAY: TruncUnit.DAY,
    }
)


def bucket_start(at: datetime, bucket: RollupBucket) -> datetime:
    """The start (UTC) of the ``bucket`` holding ``at``: civil's truncation."""
    return utc_truncate(at, _ROLLUP_UNITS[bucket])


# ── Measures ─────────────────────────────────────────────────────────────────


def _add_money(target: dict[str, Decimal], code: str, amount: Decimal) -> None:
    target[code] = PRICING_CONTEXT.add(target.get(code, Decimal(0)), amount)


def _merge_money(target: dict[str, Decimal], other: Mapping[str, Decimal]) -> None:
    for code, amount in other.items():
        _add_money(target, code, amount)


def _decimals(stored: Mapping[str, str]) -> dict[str, Decimal]:
    return {code: Decimal(text) for code, text in stored.items()}


def _texts(amounts: Mapping[str, Decimal]) -> dict[str, str]:
    return {code: str(amount) for code, amount in sorted(amounts.items())}


def _of(stored: ExpHistogram | None, spec: SketchSpec) -> ExpHistogram:
    return ExpHistogram(spec) if stored is None else stored.copy()


def _stored(h: ExpHistogram) -> ExpHistogram | None:
    return None if h.count == 0 else h


@dataclass(slots=True)
class Measures:
    """The additive part of a rollup row: what a cell's contributions add up
    to. Two merge by addition (:meth:`merge`) — exactly, in any order."""

    attempts: int = 0
    requests: int = 0
    own_requests: int = 0
    """Of ``requests``, those whose customer is the provider's own
    organization — never demand to a formula (SP1-c)."""
    succeeded: int = 0
    failed: int = 0
    cancelled: int = 0
    timed_out: int = 0
    errors_by_class: dict[str, int] = field(default_factory=dict)
    orgs: list[int] = field(default_factory=list)
    input_total: int = 0
    cache_read: int = 0
    cache_write: int = 0
    out_gen: int = 0
    content_out: int = 0
    reasoning: int = 0
    characters: int = 0
    h_queue: ExpHistogram = field(default_factory=lambda: ExpHistogram(LATENCY_US))
    h_ttfb: ExpHistogram = field(default_factory=lambda: ExpHistogram(LATENCY_US))
    h_ttft: ExpHistogram = field(default_factory=lambda: ExpHistogram(LATENCY_US))
    h_ttft_content: ExpHistogram = field(
        default_factory=lambda: ExpHistogram(LATENCY_US)
    )
    h_e2e: ExpHistogram = field(default_factory=lambda: ExpHistogram(LATENCY_US))
    h_client_e2e: ExpHistogram = field(default_factory=lambda: ExpHistogram(LATENCY_US))
    h_itl: ExpHistogram = field(default_factory=lambda: ExpHistogram(LATENCY_US))
    h_tps: ExpHistogram = field(default_factory=lambda: ExpHistogram(TPS_MILLI))
    h_context: ExpHistogram = field(default_factory=lambda: ExpHistogram(TOKENS))
    h_context_util: ExpHistogram = field(default_factory=lambda: ExpHistogram(UTIL_BPS))
    h_request_cost: ExpHistogram = field(
        default_factory=lambda: ExpHistogram(COST_NANO)
    )
    h_claimed_ttft: ExpHistogram = field(
        default_factory=lambda: ExpHistogram(LATENCY_US)
    )
    amount_customer: Decimal = Decimal(0)
    amount_list: Decimal = Decimal(0)
    amount_by_dim: dict[str, Decimal] = field(default_factory=dict)
    list_by_dim: dict[str, Decimal] = field(default_factory=dict)
    qty_by_dim: dict[str, Decimal] = field(default_factory=dict)
    rated_requests: int = 0
    spot_list_by_dim: dict[str, Decimal] = field(default_factory=dict)
    spot_qty_by_dim: dict[str, Decimal] = field(default_factory=dict)
    decisions: int = 0
    routed: int = 0
    refused_price: int = 0
    h_bid_request: ExpHistogram = field(default_factory=lambda: ExpHistogram(COST_NANO))
    h_bid_unit: dict[str, ExpHistogram] = field(default_factory=dict)
    unfilled_amount: Decimal = Decimal(0)
    h_unfilled: ExpHistogram = field(default_factory=lambda: ExpHistogram(COST_NANO))

    def add_tokens(self, other: Measures | PerfRollup) -> None:
        """Add ``other``'s token sums (:data:`TOKEN_FIELDS`) into this one.

        The one place the token sums are added: :meth:`merge` and the read
        path's column-narrowed fold both call it, so a token column added
        here and to :data:`TOKEN_FIELDS` reaches every reader.
        """
        self.input_total += other.input_total
        self.cache_read += other.cache_read
        self.cache_write += other.cache_write
        self.out_gen += other.out_gen
        self.content_out += other.content_out
        self.reasoning += other.reasoning
        self.characters += other.characters

    def merge(self, other: Measures) -> None:
        """Add ``other`` into this one."""
        self.attempts += other.attempts
        self.requests += other.requests
        self.own_requests += other.own_requests
        self.succeeded += other.succeeded
        self.failed += other.failed
        self.cancelled += other.cancelled
        self.timed_out += other.timed_out
        for code, n in other.errors_by_class.items():
            self.errors_by_class[code] = self.errors_by_class.get(code, 0) + n
        self.orgs = sorted(set(self.orgs) | set(other.orgs))[:ORGS_SATURATE]
        self.add_tokens(other)
        self.h_queue.merge(other.h_queue)
        self.h_ttfb.merge(other.h_ttfb)
        self.h_ttft.merge(other.h_ttft)
        self.h_ttft_content.merge(other.h_ttft_content)
        self.h_e2e.merge(other.h_e2e)
        self.h_client_e2e.merge(other.h_client_e2e)
        self.h_itl.merge(other.h_itl)
        self.h_tps.merge(other.h_tps)
        self.h_context.merge(other.h_context)
        self.h_context_util.merge(other.h_context_util)
        self.h_request_cost.merge(other.h_request_cost)
        self.h_claimed_ttft.merge(other.h_claimed_ttft)
        self.amount_customer = PRICING_CONTEXT.add(
            self.amount_customer, other.amount_customer
        )
        self.amount_list = PRICING_CONTEXT.add(self.amount_list, other.amount_list)
        _merge_money(self.amount_by_dim, other.amount_by_dim)
        _merge_money(self.list_by_dim, other.list_by_dim)
        _merge_money(self.qty_by_dim, other.qty_by_dim)
        self.rated_requests += other.rated_requests
        _merge_money(self.spot_list_by_dim, other.spot_list_by_dim)
        _merge_money(self.spot_qty_by_dim, other.spot_qty_by_dim)
        self.decisions += other.decisions
        self.routed += other.routed
        self.refused_price += other.refused_price
        self.h_bid_request.merge(other.h_bid_request)
        for code, h in other.h_bid_unit.items():
            held = self.h_bid_unit.get(code)
            if held is None:
                held = self.h_bid_unit[code] = ExpHistogram(COST_NANO)
            held.merge(h)
        self.unfilled_amount = PRICING_CONTEXT.add(
            self.unfilled_amount, other.unfilled_amount
        )
        self.h_unfilled.merge(other.h_unfilled)

    @classmethod
    def of_row(cls, row: PerfRollup) -> Measures:
        """A stored row's measures (independent copies of its sketches)."""
        return cls(
            attempts=row.attempts,
            requests=row.requests,
            own_requests=row.own_requests,
            succeeded=row.succeeded,
            failed=row.failed,
            cancelled=row.cancelled,
            timed_out=row.timed_out,
            errors_by_class=dict(row.errors_by_class),
            orgs=list(row.orgs),
            input_total=row.input_total,
            cache_read=row.cache_read,
            cache_write=row.cache_write,
            out_gen=row.out_gen,
            content_out=row.content_out,
            reasoning=row.reasoning,
            characters=row.characters,
            h_queue=_of(row.h_queue, LATENCY_US),
            h_ttfb=_of(row.h_ttfb, LATENCY_US),
            h_ttft=_of(row.h_ttft, LATENCY_US),
            h_ttft_content=_of(row.h_ttft_content, LATENCY_US),
            h_e2e=_of(row.h_e2e, LATENCY_US),
            h_client_e2e=_of(row.h_client_e2e, LATENCY_US),
            h_itl=_of(row.h_itl, LATENCY_US),
            h_tps=_of(row.h_tps, TPS_MILLI),
            h_context=_of(row.h_context, TOKENS),
            h_context_util=_of(row.h_context_util, UTIL_BPS),
            h_request_cost=_of(row.h_request_cost, COST_NANO),
            h_claimed_ttft=_of(row.h_claimed_ttft, LATENCY_US),
            amount_customer=row.amount_customer,
            amount_list=row.amount_list,
            amount_by_dim=_decimals(row.amount_by_dim),
            list_by_dim=_decimals(row.list_by_dim),
            qty_by_dim=_decimals(row.qty_by_dim),
            rated_requests=row.rated_requests,
            spot_list_by_dim=_decimals(row.spot_list_by_dim),
            spot_qty_by_dim=_decimals(row.spot_qty_by_dim),
            decisions=row.decisions,
            routed=row.routed,
            refused_price=row.refused_price,
            h_bid_request=_of(row.h_bid_request, COST_NANO),
            h_bid_unit=decode_sketches(row.h_bid_unit),
            unfilled_amount=row.unfilled_amount,
            h_unfilled=_of(row.h_unfilled, COST_NANO),
        )

    def apply_to(self, row: PerfRollup) -> None:
        """Write these measures onto ``row`` (replacing its own)."""
        row.attempts = self.attempts
        row.requests = self.requests
        row.own_requests = self.own_requests
        row.succeeded = self.succeeded
        row.failed = self.failed
        row.cancelled = self.cancelled
        row.timed_out = self.timed_out
        row.errors_by_class = dict(sorted(self.errors_by_class.items()))
        row.orgs = list(self.orgs)
        row.input_total = self.input_total
        row.cache_read = self.cache_read
        row.cache_write = self.cache_write
        row.out_gen = self.out_gen
        row.content_out = self.content_out
        row.reasoning = self.reasoning
        row.characters = self.characters
        row.h_queue = _stored(self.h_queue)
        row.h_ttfb = _stored(self.h_ttfb)
        row.h_ttft = _stored(self.h_ttft)
        row.h_ttft_content = _stored(self.h_ttft_content)
        row.h_e2e = _stored(self.h_e2e)
        row.h_client_e2e = _stored(self.h_client_e2e)
        row.h_itl = _stored(self.h_itl)
        row.h_tps = _stored(self.h_tps)
        row.h_context = _stored(self.h_context)
        row.h_context_util = _stored(self.h_context_util)
        row.h_request_cost = _stored(self.h_request_cost)
        row.h_claimed_ttft = _stored(self.h_claimed_ttft)
        row.amount_customer = self.amount_customer
        row.amount_list = self.amount_list
        row.amount_by_dim = _texts(self.amount_by_dim)
        row.list_by_dim = _texts(self.list_by_dim)
        row.qty_by_dim = _texts(self.qty_by_dim)
        row.rated_requests = self.rated_requests
        row.spot_list_by_dim = _texts(self.spot_list_by_dim)
        row.spot_qty_by_dim = _texts(self.spot_qty_by_dim)
        row.decisions = self.decisions
        row.routed = self.routed
        row.refused_price = self.refused_price
        row.h_bid_request = _stored(self.h_bid_request)
        row.h_bid_unit = encode_sketches(self.h_bid_unit)
        row.unfilled_amount = self.unfilled_amount
        row.h_unfilled = _stored(self.h_unfilled)


def encode_sketches(sketches: Mapping[str, ExpHistogram]) -> dict[str, str]:
    """Per-metric sketches as a row stores them: base64 of each sketch's
    encoding, sorted by metric, empty ones left out."""
    return {
        code: base64.b64encode(h.encode()).decode("ascii")
        for code, h in sorted(sketches.items())
        if h.count
    }


def decode_sketches(stored: Mapping[str, str]) -> dict[str, ExpHistogram]:
    """A row's per-metric sketches, decoded (independent copies)."""
    return {
        code: ExpHistogram.decode(COST_NANO, base64.b64decode(text))
        for code, text in stored.items()
    }


TOKEN_FIELDS: tuple[str, ...] = (
    "input_total",
    "cache_read",
    "cache_write",
    "out_gen",
    "content_out",
    "reasoning",
    "characters",
)
"""The token sums of a cell, added by :meth:`Measures.add_tokens`; the read
path loads exactly these columns when a surface prints tokens."""

MEASURE_FIELDS: tuple[str, ...] = (
    "attempts",
    "requests",
    "own_requests",
    "succeeded",
    "failed",
    "cancelled",
    "timed_out",
    "errors_by_class",
    "orgs",
    *TOKEN_FIELDS,
    "h_queue",
    "h_ttfb",
    "h_ttft",
    "h_ttft_content",
    "h_e2e",
    "h_client_e2e",
    "h_itl",
    "h_tps",
    "h_context",
    "h_context_util",
    "h_request_cost",
    "h_claimed_ttft",
    "amount_customer",
    "amount_list",
    "amount_by_dim",
    "list_by_dim",
    "qty_by_dim",
    "rated_requests",
    "spot_list_by_dim",
    "spot_qty_by_dim",
    "decisions",
    "routed",
    "refused_price",
    "h_bid_request",
    "h_bid_unit",
    "unfilled_amount",
    "h_unfilled",
)
"""The columns :meth:`Measures.apply_to` writes."""


# ── Contributions ────────────────────────────────────────────────────────────


def _observe(h: ExpHistogram, value: int | None) -> None:
    if value is not None:
        h.add(value)


def output_tps_milli(row: AttemptTiming) -> int | None:
    """Output speed after the first token, in milli-tokens per second:
    ``(out_gen − 1) / decode seconds``, decode = first token → last. ``None``
    unless streamed with at least two generated tokens and a decode time."""
    if (
        not row.streamed
        or row.out_gen is None
        or row.out_gen < 2
        or row.ttft_us is None
        or row.e2e_us is None
        or row.e2e_us <= row.ttft_us
    ):
        return None
    return (row.out_gen - 1) * 1_000_000_000 // (row.e2e_us - row.ttft_us)


def _zero(value: int | None) -> int:
    return 0 if value is None else value


def context_util_bps(input_total: int | None, limit: int | None) -> int | None:
    """How full a prompt of ``input_total`` tokens left a context of
    ``limit`` tokens, in basis points (``None`` when either is unknown)."""
    if not input_total or not limit or limit <= 0:
        return None
    return max(1, min(20_000, input_total * 10_000 // limit))


def timing_measures(
    row: AttemptTiming, *, latency: bool, context_limit: int | None = None
) -> Measures:
    """What one attempt adds to its cell. ``latency`` — its mode is answered
    in the call (an async mode's attempts count, and shape no latency);
    ``context_limit`` — its deployment's context, for ``context_util``."""
    request = 1 if row.attempt_no == 1 else 0
    m = Measures(
        attempts=1,
        requests=request,
        own_requests=request if row.org_id == row.provider_org_id else 0,
        succeeded=1 if row.outcome is AttemptOutcome.SUCCEEDED else 0,
        failed=1 if row.outcome is AttemptOutcome.FAILED else 0,
        cancelled=1 if row.outcome is AttemptOutcome.CANCELLED else 0,
        timed_out=1 if row.outcome is AttemptOutcome.TIMED_OUT else 0,
        orgs=[row.org_id],
        input_total=_zero(row.input_total),
        cache_read=_zero(row.cache_read),
        cache_write=_zero(row.cache_write),
        out_gen=_zero(row.out_gen),
        content_out=_zero(row.content_out),
        reasoning=_zero(row.reasoning),
        characters=_zero(row.characters),
    )
    if row.error_class is not ErrorClass.NONE:
        m.errors_by_class[row.error_class.value] = 1
    if latency and row.outcome is AttemptOutcome.SUCCEEDED:
        _observe(m.h_queue, row.queue_us)
        _observe(m.h_ttfb, row.ttfb_us)
        _observe(m.h_ttft, row.ttft_us)
        _observe(m.h_ttft_content, row.ttft_content_us)
        _observe(m.h_e2e, row.e2e_us)
        _observe(m.h_client_e2e, row.client_e2e_us)
        if row.itl is not None:
            m.h_itl.merge(row.itl)
        _observe(m.h_tps, output_tps_milli(row))
        _observe(m.h_context, row.input_total)
        _observe(m.h_context_util, context_util_bps(row.input_total, context_limit))
        _observe(m.h_claimed_ttft, row.provider_claimed_ttft_us)
    return m


@dataclass(frozen=True, slots=True)
class FirstRating:
    """A request's first rating, as its first ledger line carries it: the
    rating's whole charge to the customer."""

    charge: Decimal


def nano(amount: Decimal) -> int:
    """``amount`` in whole billionths (half-even), within ``[0, VALUE_CEILING]``
    — the request-cost sketch's unit (a value past the sketch's range lands
    in its overflow bucket); the exact sums stay Decimal."""
    scaled = PRICING_CONTEXT.scaleb(amount, 9).to_integral_value(
        rounding=ROUND_HALF_EVEN, context=PRICING_CONTEXT
    )
    return min(VALUE_CEILING, max(0, int(scaled)))


def _signed(amount: Decimal, side: LedgerSide) -> Decimal:
    return amount if side is LedgerSide.DEBIT else amount.copy_negate()


def line_measures(
    line: LedgerEntry, first: FirstRating | None, *, spot: bool = False
) -> Measures | None:
    """What one ledger line adds to its request's cells, or ``None`` when it
    adds nothing: the customer's receivable (a charge, or its reversal)
    moves the charged amount, its metric's amount and billed quantity, and
    the list amount; a discount — and a capped bid's ``bid_cap`` line —
    moves the list amount (it is what the customer was let off); the other
    accounts are the provider's and the platform's. ``first`` — this is the
    first line of the request's first rating: one rated request, and the
    rating's charge into the cost sketch. ``spot`` — the request was priced
    at a spot ask: its list amount and billed quantity also go to the spot
    sums (the clearing price is their ratio)."""
    receivable = line.account is LedgerAccount.CUSTOMER_RECEIVABLE
    discount = line.role is LineRole.DISCOUNT or line.role is LineRole.BID_CAP
    if not receivable and not discount and first is None:
        return None
    m = Measures(orgs=[line.customer_org_id])
    amount = _signed(line.amount, line.side)
    code = line.metric_code
    if receivable:
        m.amount_customer = amount
        m.amount_by_dim[code] = amount
        m.qty_by_dim[code] = _signed(line.quantity, line.side)
    if receivable or discount:
        m.amount_list = amount
        m.list_by_dim[code] = amount
        if spot:
            m.spot_list_by_dim[code] = amount
            if receivable:
                m.spot_qty_by_dim[code] = _signed(line.quantity, line.side)
    if first is not None:
        m.rated_requests = 1
        m.h_request_cost.add(nano(first.charge))
    return m


def decision_measures(row: RouteDecision) -> Measures:
    """What one route decision adds to its demand cell: one decision, routed
    or refused on price, the bids it stated (per request, and per canonical
    unit of each metric — nanos, each metric its own sketch) and, refused on
    price, the least it would have cost (the unfilled demand)."""
    m = Measures(
        decisions=1,
        routed=1 if row.outcome is RouteOutcome.ROUTED else 0,
        refused_price=1 if row.outcome is RouteOutcome.REFUSED_PRICE else 0,
        orgs=[row.org_id],
    )
    if row.bid_request is not None:
        m.h_bid_request.add(nano(row.bid_request))
    for code, text in sorted(row.bid_unit.items()):
        sketch = m.h_bid_unit[code] = ExpHistogram(COST_NANO)
        sketch.add(nano(Decimal(text)))
    if row.outcome is RouteOutcome.REFUSED_PRICE and row.unfilled_worst is not None:
        m.unfilled_amount = row.unfilled_worst
        m.h_unfilled.add(nano(row.unfilled_worst))
    return m


SALE_GRAINS: tuple[Grain, ...] = tuple(GRAIN_BUCKETS)
"""The grains a sale's contributions (an attempt, a ledger line) go to."""

CUSTOMER_GRAINS: frozenset[Grain] = frozenset({Grain.CUSTOMER, Grain.CUSTOMER_KEY})
"""The grains whose cells a customer multiplies — capped per organization."""

DEMAND_GRAINS: tuple[Grain, ...] = (Grain.DEMAND,)
"""The grain a route decision goes to."""


@dataclass(slots=True)
class Contribution:
    """One source row's measures, for the cells of ``dims`` at ``at`` of
    each grain of ``grains``."""

    dims: Dims
    at: datetime
    measures: Measures
    grains: tuple[Grain, ...] = SALE_GRAINS


# ── Routing, reading and writing cells ───────────────────────────────────────

type RowKey = tuple[Grain, RollupBucket, datetime, str]


@dataclass(slots=True)
class Pending:
    """One row's share of a batch: its cell and what to add to it."""

    cell: Cell
    measures: Measures


async def _known_cells(
    contributions: Sequence[Contribution], db: Database
) -> dict[tuple[Grain, datetime, int], set[str]]:
    """Per customer grain, finest bucket and organization touched: the cell
    texts (not ``other``) it already has."""
    known: dict[tuple[Grain, datetime, int], set[str]] = {}
    orgs = sorted({c.dims.org_id for c in contributions})
    for grain in (Grain.CUSTOMER, Grain.CUSTOMER_KEY):
        finest = GRAIN_BUCKETS[grain][0]
        starts = sorted(
            {bucket_start(c.at, finest) for c in contributions if grain in c.grains}
        )
        if not starts:
            continue
        rows = (
            await PerfRollup.objects.using(db)
            .filter(
                grain=grain,
                bucket=finest,
                bucket_start__in=starts,
                org_id__in=orgs,
                collapsed=False,
            )
            .values("bucket_start", "org_id", "cell")
            .all()
        )
        for row in rows:
            known.setdefault((grain, row["bucket_start"], row["org_id"]), set()).add(
                row["cell"]
            )
    return known


@dataclass(slots=True)
class FoldResult:
    """What one batch did to the rollup table."""

    cells_written: int = 0
    collapsed: dict[Grain, int] = field(default_factory=dict)
    cells: dict[Grain, int] = field(default_factory=dict)
    """The rows written, per grain."""


async def fold(
    contributions: Sequence[Contribution],
    *,
    now: datetime,
    max_cells: int,
    db: Database,
) -> FoldResult:
    """Add ``contributions`` into their rollup rows on ``db`` (inside the
    caller's transaction, under the rollup key): route, merge per row, read
    the existing rows ``FOR UPDATE``, merge, write back."""
    if not contributions:
        return FoldResult()
    routed = route(
        contributions,
        await _known_cells(contributions, db),
        now=now,
        max_cells=max_cells,
    )
    await _write(routed.rows, db)
    cells: dict[Grain, int] = {}
    for grain, _bucket, _start, _text in routed.rows:
        cells[grain] = cells.get(grain, 0) + 1
    return FoldResult(len(routed.rows), routed.collapsed, cells)


@dataclass(slots=True)
class Routed:
    """Contributions routed to their rows: each row's cell and the measures
    to add to it, and how many contributions went to an ``other`` cell."""

    rows: dict[RowKey, Pending] = field(default_factory=dict)
    collapsed: dict[Grain, int] = field(default_factory=dict)


def route(
    contributions: Iterable[Contribution],
    known: dict[tuple[Grain, datetime, int], set[str]],
    *,
    now: datetime,
    max_cells: int,
) -> Routed:
    """Where each contribution goes — every grain, every bucket the grain is
    kept at and still retains — merged per row. ``known`` is, per customer
    grain, finest bucket start and organization, the cells already kept
    (updated as new ones are admitted under ``max_cells``). Pure."""
    routed = Routed()
    for contribution in contributions:
        for grain in contribution.grains:
            buckets = buckets_of(grain)
            cell = cell_of(grain, contribution.dims)
            if grain in CUSTOMER_GRAINS:
                finest = bucket_start(contribution.at, buckets[0])
                seen = known.setdefault(
                    (grain, finest, contribution.dims.org_id), set()
                )
                if cell.text not in seen:
                    if len(seen) < max_cells:
                        seen.add(cell.text)
                    else:
                        cell = cell.other()
                        routed.collapsed[grain] = routed.collapsed.get(grain, 0) + 1
            text = cell.text
            for bucket in buckets:
                start = bucket_start(contribution.at, bucket)
                if start < now - rollup_keep(grain, bucket):
                    continue
                key = (grain, bucket, start, text)
                slot = routed.rows.get(key)
                if slot is None:
                    slot = routed.rows[key] = Pending(cell, Measures())
                slot.measures.merge(contribution.measures)
    return routed


async def _existing(
    pending: Mapping[RowKey, Pending], db: Database
) -> dict[RowKey, PerfRollup]:
    groups: dict[tuple[Grain, RollupBucket], tuple[set[datetime], set[str]]] = {}
    for grain, bucket, start, text in pending:
        starts, texts = groups.setdefault((grain, bucket), (set(), set()))
        starts.add(start)
        texts.add(text)
    found: dict[RowKey, PerfRollup] = {}
    for (grain, bucket), (starts, texts) in groups.items():
        rows = (
            await PerfRollup.objects.using(db)
            .filter(
                grain=grain,
                bucket=bucket,
                bucket_start__in=sorted(starts),
                cell__in=sorted(texts),
            )
            .order_by("id")
            .select_for_update()
            .all()
        )
        for row in rows:
            key = (row.grain, row.bucket, row.bucket_start, row.cell)
            if key in pending:
                found[key] = row
    return found


def _new_row(key: RowKey, cell: Cell) -> PerfRollup:
    grain, bucket, start, text = key
    return PerfRollup(
        grain=grain,
        bucket=bucket,
        bucket_start=start,
        cell=text,
        model_id=cell.model_id,
        listing_id=cell.listing_id,
        provider_id=cell.provider_id,
        deployment_id=cell.deployment_id,
        mode_id=cell.mode_id,
        tier_id=cell.tier_id,
        org_id=cell.org_id,
        client_app_id=cell.client_app_id,
        key_id=cell.key_id,
        streamed=cell.streamed,
        currency=cell.currency,
        collapsed=cell.collapsed,
        probe=cell.probe,
    )


async def _write(pending: Mapping[RowKey, Pending], db: Database) -> None:
    existing = await _existing(pending, db)
    updated: list[PerfRollup] = []
    created: list[PerfRollup] = []
    for key, slot in pending.items():
        row = existing.get(key)
        if row is None:
            row = _new_row(key, slot.cell)
            slot.measures.apply_to(row)
            created.append(row)
            continue
        total = Measures.of_row(row)
        total.merge(slot.measures)
        total.apply_to(row)
        updated.append(row)
    writer = authority_objects(PerfRollup, _THIS).using(db)
    if updated:
        await writer.bulk_update(updated, list(MEASURE_FIELDS))
    if created:
        await writer.bulk_create(created)


# ── The sources ──────────────────────────────────────────────────────────────


async def _async_modes(db: Database) -> frozenset[int]:
    """The modes answered later, not in the call: their attempts shape no
    latency."""
    modes = (
        await FulfillmentMode.objects.using(db)
        .filter(latency_class=LatencyClass.ASYNC)
        .all()
    )
    return frozenset(mode.id for mode in modes)


def timing_contributions(
    rows: Sequence[AttemptTiming],
    async_modes: frozenset[int],
    context_limits: Mapping[int, int] | None = None,
) -> list[Contribution]:
    """The contributions of a batch of attempt rows, each bucketed at its
    request's ``priced_at`` — the instant its ledger lines are bucketed at,
    so a request's attempts and its money are in one bucket whenever each
    arrived (an async trailer hours later included). Pure."""
    return [
        Contribution(
            Dims.of_timing(row),
            row.priced_at,
            timing_measures(
                row,
                latency=row.mode_id not in async_modes,
                context_limit=None
                if context_limits is None or row.deployment_id is None
                else context_limits.get(row.deployment_id),
            ),
        )
        for row in rows
    ]


@dataclass(frozen=True, slots=True)
class RatingFacts:
    """What the ledger batch needs to know about the ratings its lines
    belong to: the snapshot of each request, and each first rating's first
    line and charge."""

    snapshots: dict[int, RequestSnapshot]
    first_line: dict[int, int]
    """rating id → the id of its first line, for first ratings only."""
    charge: dict[int, Decimal]
    """first rating id → its charge to the customer."""


async def rating_facts(lines: Sequence[LedgerEntry], db: Database) -> RatingFacts:
    """Read, once per batch, the snapshots and first ratings ``lines`` need."""
    request_ids = sorted({line.request_id for line in lines})
    rating_ids = sorted({line.rating_id for line in lines})
    snapshots = {
        snap.request_id: snap
        for snap in await RequestSnapshot.objects.using(db)
        .filter(request_id__in=request_ids)
        .all()
    }
    firsts = [
        row["id"]
        for row in await Rating.objects.using(db)
        .filter(id__in=rating_ids, replaces_id=None)
        .values("id")
        .all()
    ]
    first_line: dict[int, int] = {}
    charge: dict[int, Decimal] = {}
    if firsts:
        for row in (
            await LedgerEntry.objects.using(db)
            .filter(rating_id__in=firsts)
            .values("rating_id")
            .annotate(first=Min("id"))
            .all()
        ):
            first_line[row["rating_id"]] = row["first"]
        for row in (
            await LedgerEntry.objects.using(db)
            .filter(
                rating_id__in=firsts,
                account=LedgerAccount.CUSTOMER_RECEIVABLE,
                side=LedgerSide.DEBIT,
            )
            .values("rating_id")
            .annotate(total=Sum("amount"))
            .all()
        ):
            charge[row["rating_id"]] = row["total"]
    return RatingFacts(snapshots, first_line, charge)


@dataclass(frozen=True, slots=True)
class LedgerContributions:
    """A batch of ledger lines as contributions, and the lines that could
    not be: ``no_snapshot`` — the ids of lines whose request has no
    :class:`RequestSnapshot` (every rated request has one; a line without is
    an invariant broken, never dropped silently — see :func:`_step`)."""

    contributions: list[Contribution]
    no_snapshot: tuple[int, ...] = ()


def ledger_contributions(
    lines: Sequence[LedgerEntry], facts: RatingFacts
) -> LedgerContributions:
    """The contributions of a batch of ledger lines. Pure."""
    out: list[Contribution] = []
    orphans: list[int] = []
    for line in lines:
        snapshot = facts.snapshots.get(line.request_id)
        if snapshot is None:
            orphans.append(line.id)
            continue
        first = (
            FirstRating(facts.charge.get(line.rating_id, Decimal(0)))
            if facts.first_line.get(line.rating_id) == line.id
            else None
        )
        measures = line_measures(line, first, spot=snapshot.spot_tick_id is not None)
        if measures is not None:
            out.append(
                Contribution(Dims.of_snapshot(snapshot), snapshot.priced_at, measures)
            )
    return LedgerContributions(out, tuple(orphans))


def mark_probes(
    contributions: Sequence[Contribution], probe_apps: frozenset[int]
) -> list[Contribution]:
    """``contributions`` with every synthetic probe's marked (its client
    application one of ``probe_apps``), so its market cell is apart. Pure."""
    if not probe_apps:
        return list(contributions)
    return [
        replace(c, dims=replace(c.dims, probe=True))
        if c.dims.client_app_id in probe_apps
        else c
        for c in contributions
    ]


async def context_limits(deployment_ids: set[int], db: Database) -> dict[int, int]:
    """Each deployment's context in tokens: its declared limit (the policy in
    force), else its model's context window; a deployment with neither is
    left out."""
    if not deployment_ids:
        return {}
    ids = sorted(deployment_ids)
    declared = {
        p.deployment_id: p.context_limit
        for p in await DeploymentPolicy.objects.using(db)
        .filter(deployment_id__in=ids)
        .current()
        .all()
        if p.context_limit
    }
    deployments = await Deployment.objects.using(db).filter(id__in=ids).all()
    listings = {
        listing.id: listing.model_id
        for listing in await Listing.objects.using(db)
        .filter(id__in=sorted({d.listing_id for d in deployments}))
        .all()
    }
    windows = {
        m.id: m.context_window
        for m in await CatalogModel.objects.using(db)
        .filter(id__in=sorted(set(listings.values())))
        .all()
        if m.context_window
    }
    found: dict[int, int] = {}
    for d in deployments:
        limit = declared.get(d.id) or windows.get(listings.get(d.listing_id, 0))
        if limit:
            found[d.id] = int(limit)
    return found


def decision_contributions(rows: Sequence[RouteDecision]) -> list[Contribution]:
    """The contributions of a batch of route decisions — each to its demand
    cell, bucketed at the instant it was decided. Pure."""
    return [
        Contribution(
            Dims.of_decision(row), row.decided_at, decision_measures(row), DEMAND_GRAINS
        )
        for row in rows
    ]


# ── The job ──────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class SourceRun:
    """What one run did with one source."""

    source: AnalyticsSource
    folded: int
    burned: int
    """Ids passed as holes proven empty."""
    skipped: int
    """Ids given up on after the grace (a row committed there is never folded)."""
    batches: int
    blocked: bool
    """The last read stopped at a hole it may not pass yet."""
    oldest_unfolded: datetime | None


@dataclass(frozen=True, slots=True)
class RollupRun:
    """What one run of the rollup job did."""

    timing: SourceRun
    ledger: SourceRun
    cells_written: int
    collapsed: int
    decisions: SourceRun | None = None


async def _step[M: ("AttemptTiming", "LedgerEntry", "RouteDecision")](
    source: AnalyticsSource,
    model: type[M],
    config: RollupConfig,
    now: datetime,
    async_modes: frozenset[int],
    db: Database,
    probe_apps: frozenset[int] = frozenset(),
) -> tuple[WatermarkBatch[M] | None, FoldResult]:
    """One transaction of one source: lock, read, fold, move."""
    async with db.transaction():
        await locked_key(db, ROLLUP_LOCK)
        batch = await next_batch(
            CURSOR_OF[source],
            model,
            db=db,
            limit=config.batch,
            grace=config.grace,
            settle=config.settle,
        )
        if batch is None:
            return None, FoldResult()
        unfoldable = 0
        if source is AnalyticsSource.TIMING:
            contributions = timing_contributions(
                batch.rows,
                async_modes,
                await context_limits(
                    {
                        r.deployment_id
                        for r in batch.rows
                        if r.deployment_id is not None
                    },
                    db,
                ),
            )
        elif source is AnalyticsSource.DECISIONS:
            contributions = decision_contributions(batch.rows)
        else:
            ledger = ledger_contributions(
                batch.rows, await rating_facts(batch.rows, db)
            )
            contributions = ledger.contributions
            unfoldable = len(ledger.no_snapshot)
            if unfoldable:
                # Holding the watermark on the line would stall every ledger
                # fact behind it; it is passed, and counted where the doctor
                # reads (the watermark's unfoldable, marketplace.analytics_gaps).
                logger.error(
                    "analytics rollup: {n} ledger line(s) name a request with no "
                    "snapshot and are not folded: {ids}",
                    n=unfoldable,
                    ids=list(ledger.no_snapshot[:SHOWN_IDS]),
                )
        result = await fold(
            mark_probes(contributions, probe_apps),
            now=now,
            max_cells=config.max_cells,
            db=db,
        )
        await commit_batch(batch, db, unfoldable=unfoldable)
    return batch, result


def observe_folded(
    rows: Sequence[AttemptTiming | LedgerEntry | RouteDecision],
    async_modes: frozenset[int],
) -> None:
    """The GenAI latency histograms of the attempts one batch folded —
    called after its transaction committed, so an attempt is observed once
    across every process (the tick is claimed, the batch folds once)."""
    for row in rows:
        if (
            not isinstance(row, AttemptTiming)
            or row.outcome is not AttemptOutcome.SUCCEEDED
        ):
            continue
        observe_attempt(
            ModeClass.ASYNC if row.mode_id in async_modes else ModeClass.SYNC,
            row.streamed,
            row.ttft_us,
            row.e2e_us,
            row.out_gen,
        )


async def _run_source(
    source: AnalyticsSource,
    model: type[AttemptTiming] | type[LedgerEntry] | type[RouteDecision],
    config: RollupConfig,
    deadline: float,
    async_modes: frozenset[int],
    totals: FoldResult,
    db: Database,
    probe_apps: frozenset[int] = frozenset(),
) -> SourceRun:
    folded = burned = skipped = batches = 0
    blocked = False
    while time.monotonic() < deadline:
        batch, result = await _step(
            source, model, config, utc_now(), async_modes, db, probe_apps
        )
        if batch is None:
            break
        batches += 1
        folded += len(batch.rows)
        burned += batch.advance.burned
        skipped += batch.advance.skipped
        totals.cells_written += result.cells_written
        for grain, n in result.collapsed.items():
            totals.collapsed[grain] = totals.collapsed.get(grain, 0) + n
            ANALYTICS_COLLAPSED.inc_tuple((grain.value,), n)
        for grain, n in result.cells.items():
            ANALYTICS_CELLS.inc_tuple((grain.value,), n)
        if batch.rows:
            ANALYTICS_FOLDED.inc_tuple((source.value,), len(batch.rows))
        if source is AnalyticsSource.TIMING:
            observe_folded(batch.rows, async_modes)
        blocked = batch.blocked
        if blocked:
            # A hole another step can pass soon (to take its horizon, or
            # just after taking it) is settled within this run's budget; one
            # a running transaction holds waits for a later run.
            wait = batch.retry_in
            if wait is None:
                break
            seconds = wait.total_seconds()
            if time.monotonic() + seconds >= deadline:
                break
            await asyncio.sleep(seconds)
            continue
        if batch.read < config.batch:
            break
    oldest = await oldest_unfolded(CURSOR_OF[source], model, db)
    record_analytics_lag(source, oldest)
    return SourceRun(source, folded, burned, skipped, batches, blocked, oldest)


async def run_rollup(db: Database, config: RollupConfig | None = None) -> RollupRun:
    """Fold what each source has not folded yet, within the run's budget:
    attempt facts first, then ledger lines, then route decisions."""
    config = config if config is not None else RollupConfig.from_settings()
    deadline = time.monotonic() + config.budget
    async_modes = await _async_modes(db)
    probe_apps = await probe_app_ids(db)
    totals = FoldResult()
    timing = await _run_source(
        AnalyticsSource.TIMING,
        AttemptTiming,
        config,
        deadline,
        async_modes,
        totals,
        db,
        probe_apps,
    )
    ledger = await _run_source(
        AnalyticsSource.LEDGER,
        LedgerEntry,
        config,
        deadline,
        async_modes,
        totals,
        db,
        probe_apps,
    )
    decisions = await _run_source(
        AnalyticsSource.DECISIONS,
        RouteDecision,
        config,
        deadline,
        async_modes,
        totals,
        db,
        probe_apps,
    )
    return RollupRun(
        timing,
        ledger,
        totals.cells_written,
        sum(totals.collapsed.values()),
        decisions,
    )


# ── Where the job stands ─────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class SourceLag:
    """How far the job has folded one source: its watermark (by name), the
    position it stands at (``last_id``) and life counts, whether it waits on a hole now, and when the oldest row it
    has not folded was written (``None``: it has folded everything).
    ``skipped`` counts ids given up on after the grace (``skipped_at``: the
    last time), ``burned`` ids proven empty (routine: a rolled-back write, an
    ``ON CONFLICT DO NOTHING`` that spent an id), ``unfoldable`` rows read
    and not foldable (``unfoldable_at``: the last time)."""

    source: AnalyticsSource
    watermark: str
    last_id: int
    folded: int
    skipped: int
    waiting_on_gap: bool
    oldest_unfolded: datetime | None
    burned: int = 0
    skipped_at: datetime | None = None
    unfoldable: int = 0
    unfoldable_at: datetime | None = None


_SOURCES: tuple[
    tuple[
        AnalyticsSource,
        str,
        type[AttemptTiming] | type[LedgerEntry] | type[RouteDecision],
    ],
    ...,
] = (
    (AnalyticsSource.TIMING, TIMING_WATERMARK, AttemptTiming),
    (AnalyticsSource.LEDGER, LEDGER_WATERMARK, LedgerEntry),
    (AnalyticsSource.DECISIONS, DECISION_WATERMARK, RouteDecision),
)


async def source_lags(db: Database) -> list[SourceLag]:
    """Each source's :class:`SourceLag`, read now (two reads per source:
    its watermark, its oldest unfolded row) — the operator's view and the
    doctor read it."""
    out: list[SourceLag] = []
    for source, name, model in _SOURCES:
        watermark = await Watermark.objects.using(db).filter(name=name).first()
        oldest = await oldest_unfolded(name, model, db)
        if watermark is None:
            out.append(SourceLag(source, name, 0, 0, 0, False, oldest))
            continue
        out.append(
            SourceLag(
                source,
                name,
                watermark.last_id,
                watermark.folded,
                watermark.skipped,
                watermark.gap_after is not None,
                oldest,
                burned=watermark.burned,
                skipped_at=watermark.skipped_at,
                unfoldable=watermark.unfoldable,
                unfoldable_at=watermark.unfoldable_at,
            )
        )
    return out


# ── The lag, in every serving process ────────────────────────────────────────

LAG_READING_SECONDS = 15.0
"""How often every serving process reads the job's lag from its watermarks."""


async def read_analytics_lag(db: Database) -> None:
    """This process's reading of each source's lag, from the watermarks the job
    moves (per source: its watermark by name and the first row above it — two
    indexed point reads): ``analytics_lag_seconds`` then says the same in
    every process, and keeps ageing between readings (the sampler), so a
    stopped job shows wherever the scrape lands."""
    for source, name, model in _SOURCES:
        record_analytics_lag(source, await oldest_unfolded(name, model, db))


def install_lag_readings(app: HyperApp, db: Database) -> None:
    """Read the lag every :data:`LAG_READING_SECONDS` in THIS process — a
    per-process scheduler of its own, never a tick fired once across
    processes (every process exports the gauge, so every process reads it) —
    started and stopped with ``app``."""
    queue = TaskQueue(workers=1, per_process=True)
    scheduler = TaskScheduler(queue, per_process=True)

    async def analytics_lag_reading() -> None:
        await read_analytics_lag(db)

    scheduler.add(
        task(analytics_lag_reading, queue=queue),
        every_seconds=LAG_READING_SECONDS,
        tenant=None,
        name="marketplace.analytics_lag_reading",
        max_active_runs=1,
    )

    app.add_health_check("analytics_lag_scheduler", scheduler.is_running)

    @app.on_startup
    async def _start_lag_readings() -> None:
        scheduler.start()


for _cls in (
    SourceLag,
    RollupConfig,
    Dims,
    Cell,
    Measures,
    FirstRating,
    Contribution,
    RatingFacts,
    LedgerContributions,
    SourceRun,
    RollupRun,
    FoldResult,
):
    pin_class(_cls)
