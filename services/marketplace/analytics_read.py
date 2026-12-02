"""Reading the analytics rollups: the one query path every surface shares.

Every analytics surface — the customer's API and portal, the provider's view,
the public leaderboard, the operator's view — reads
:class:`~services.marketplace.models.PerfRollup` rows through this module and
never the facts: indexed range reads of one grain (:func:`fold_rows`),
folded as they arrive into the groups the caller asked for — exact: counts
and token sums add, sketches merge bucket-wise, money adds in the pricing
context — then shaped into JSON by the one set of writers here
(:func:`latency_json`, :func:`rates_json`, :func:`usage_json`,
:func:`prices_json`), so a percentile or a price reads the same on every
surface.

**What a read loads.** A surface names what it prints (:class:`Need`: the
counts, the tokens, the money, which sketches), and a read loads those
columns only (``only()``) and merges the stored values straight into its
groups (:func:`merge_row`: no per-row copy, no sketch a surface does not
print is decoded). A trailing window is read at the coarsest buckets that
tile it (:func:`covering`: day buckets for its whole days, hour buckets for
the ragged ends), and every read is cut into slices of at most
:data:`SLICE_BUCKETS` buckets, each one plain indexed query folded and
dropped before the next — so memory is bounded by the groups, never by the
rows. What is bounded is refused, never truncated: past
:data:`MAX_SCAN_ROWS` rows scanned or :data:`MAX_GROUPS` groups held, the
read is a 400 by name.

**What may be asked.** A grain keys fixed dimensions
(:data:`GRAIN_DIMS`); a ``group_by`` names a subset of them
(:func:`parse_group_by` refuses the rest by name, 400). A window is a whole
number of buckets (:class:`Window`): ``from``/``to`` aligned outward to the
bucket, at most :data:`MAX_SPAN` long for its bucket size, or a trailing
``24h``/``72h``/``7d`` of whole hours — ending with the hour in progress
for the organization's and the operator's own views, or at the last
COMPLETED hour (``complete=True``) where another audience's numbers are
disclosed (:mod:`services.marketplace.analytics_disclosure`).

**Money is never mixed.** A group that carries money is keyed by currency
too (``by_currency``); a surface that shows latency only may merge across
currencies because it prints no amount.

**Paging.** Groups are ordered by their key (bucket start, currency, the
``other`` flag, each dimension with ``None`` first) and paged by that key:
the cursor is the last key shown, HMAC-signed and bound to the query it was
minted for (:mod:`hyperdjango.keyset`). A cursor that does not decode for
this query — tampered, from another query, signed with a retired key — is a
400 by name (:func:`page_groups`), never the first page: a parse failure is
not a value.

Read-only: nothing here writes, and the money path never imports it.
"""

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fractions import Fraction

from hyperdjango.database import Database
from hyperdjango.digits import ascii_digits
from hyperdjango.enums import Enum
from hyperdjango.exceptions import register_exception_status
from hyperdjango.expressions import Sum
from hyperdjango.immortal import pin_class
from hyperdjango.keyset import (
    CursorRefusal,
    CursorRefused,
    decode_cursor,
    encode_cursor,
)
from hyperdjango.pricing import PRICING_CONTEXT, round_for_display
from hyperdjango.query import QuerySet
from hyperdjango.sketch import ExpHistogram
from hyperdjango.types import JSONValue
from services.marketplace.attribute_bits import registry_covering
from services.marketplace.models import (
    ORGS_SATURATE,
    CatalogModel,
    ClientApp,
    Deployment,
    FulfillmentMode,
    Grain,
    PerfRollup,
    Provider,
    Quantization,
    RollupBucket,
    ServiceTier,
)
from services.marketplace.price_metrics import (
    Blended,
    as_decimal,
    price_metrics,
)
from services.marketplace.rollups import TOKEN_FIELDS, Measures, bucket_start

MAX_SCAN_ROWS = 1_000_000
"""The most rollup rows one read folds. The rows are folded and dropped
slice by slice, so this bounds the time a read takes, not its memory; a read
that would scan more is refused by name, never truncated. The whole-market
reads (the public page, the operator's view) read day buckets for whole
days, so a market of 10 000 cells reads about 50 rows per cell over a
week."""

MAX_GROUPS = 50_000
"""The most groups one read holds — what a read keeps in memory."""

SLICE_BUCKETS = 8
"""The most buckets one query of a read covers: each slice is folded and
dropped before the next is loaded."""

MAX_SPAN: frozendict[RollupBucket, timedelta] = frozendict(
    {
        RollupBucket.MINUTE: timedelta(hours=48),
        RollupBucket.HOUR: timedelta(days=31),
        RollupBucket.DAY: timedelta(days=400),
    }
)
"""The longest window a read may span at each bucket size."""

BUCKET_SIZE: frozendict[RollupBucket, timedelta] = frozendict(
    {
        RollupBucket.MINUTE: timedelta(minutes=1),
        RollupBucket.HOUR: timedelta(hours=1),
        RollupBucket.DAY: timedelta(days=1),
    }
)

TRAILING: frozendict[str, timedelta] = frozendict(
    {
        "24h": timedelta(hours=24),
        "72h": timedelta(hours=72),
        "7d": timedelta(days=7),
    }
)
"""The trailing windows a performance read may ask for, read at hour
buckets."""

GROUP_BY_MAX = 200
"""The longest ``group_by`` read (every dimension named once is under 80)."""

PAGE_DEFAULT = 100
PAGE_MAX = 500
"""How many groups one page carries, by default and at most."""

RATE_PLACES = 6
"""The decimal places a rate (errors over attempts) is shown to."""

PER_UNIT_PLACES = 4
"""The extra places past the currency's minor units a per-unit price shows."""

_QUANTILES: tuple[tuple[str, Fraction], ...] = (
    ("p50", Fraction(1, 2)),
    ("p90", Fraction(9, 10)),
    ("p95", Fraction(19, 20)),
    ("p99", Fraction(99, 100)),
)


class AnalyticsQueryRefused(ValueError):
    """An analytics read asked for something malformed or too wide (400),
    named."""


register_exception_status(AnalyticsQueryRefused, 400, safe_detail=True)


# ── Dimensions ───────────────────────────────────────────────────────────────


class GroupDim(Enum):
    """A dimension a rollup read may group by."""

    MODEL = "model"
    PROVIDER = "provider"
    LISTING = "listing"
    DEPLOYMENT = "deployment"
    MODE = "mode"
    TIER = "tier"
    APP = "app"
    KEY = "key"
    STREAMED = "streamed"


GRAIN_DIMS: frozendict[Grain, frozenset[GroupDim]] = frozendict(
    {
        Grain.MARKET: frozenset(
            {
                GroupDim.MODEL,
                GroupDim.PROVIDER,
                GroupDim.LISTING,
                GroupDim.DEPLOYMENT,
                GroupDim.MODE,
                GroupDim.TIER,
                GroupDim.STREAMED,
            }
        ),
        Grain.CUSTOMER: frozenset(
            {
                GroupDim.MODEL,
                GroupDim.PROVIDER,
                GroupDim.LISTING,
                GroupDim.MODE,
                GroupDim.APP,
                GroupDim.STREAMED,
            }
        ),
        Grain.CUSTOMER_KEY: frozenset({GroupDim.MODEL, GroupDim.KEY}),
    }
)
"""The dimensions each grain's cells key — what a read of it may group by."""

type DimValue = int | bool | None


def dim_value(row: PerfRollup, dim: GroupDim) -> DimValue:
    """The value ``row``'s cell has for ``dim`` (``None`` where its grain
    does not key it, or its ``other`` cell)."""
    match dim:
        case GroupDim.MODEL:
            return row.model_id
        case GroupDim.PROVIDER:
            return row.provider_id
        case GroupDim.LISTING:
            return row.listing_id
        case GroupDim.DEPLOYMENT:
            return row.deployment_id
        case GroupDim.MODE:
            return row.mode_id
        case GroupDim.TIER:
            return row.tier_id
        case GroupDim.APP:
            return row.client_app_id
        case GroupDim.KEY:
            return row.key_id
        case GroupDim.STREAMED:
            return row.streamed


def parse_group_by(
    raw: str, allowed: frozenset[GroupDim], default: tuple[GroupDim, ...] = ()
) -> tuple[GroupDim, ...]:
    """A comma-separated ``group_by`` as dimensions, in a fixed order (the
    enum's), each at most once — refused by name unless every one is in
    ``allowed``. Empty is ``default``; past :data:`GROUP_BY_MAX` characters
    it is refused before it is split."""
    if not raw:
        return default
    if len(raw) > GROUP_BY_MAX:
        raise AnalyticsQueryRefused(f"group_by is at most {GROUP_BY_MAX} characters")
    asked: set[GroupDim] = set()
    for part in raw.split(","):
        name = part.strip()
        try:
            dim = GroupDim(name)
        except ValueError:
            dim = None
        if dim is None or dim not in allowed:
            names = ", ".join(sorted(d.value for d in allowed))
            raise AnalyticsQueryRefused(
                f"group_by {name!r} is not one of: {names}"
            ) from None
        asked.add(dim)
    return tuple(dim for dim in GroupDim if dim in asked)


# ── Windows ──────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Window:
    """The buckets a read covers: every ``bucket`` row whose start is in
    ``[start, end)``."""

    start: datetime
    end: datetime
    bucket: RollupBucket


def _instant(raw: str, name: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        raise AnalyticsQueryRefused(f"{name} must be an ISO 8601 instant") from None
    if parsed.tzinfo is None:
        raise AnalyticsQueryRefused(f"{name} must carry its UTC offset")
    return parsed


def parse_bucket(raw: str, allowed: tuple[RollupBucket, ...]) -> RollupBucket:
    """``bucket`` as a bucket size, refused by name unless one of
    ``allowed``."""
    for bucket in allowed:
        if bucket.value == raw:
            return bucket
    names = ", ".join(b.value for b in allowed)
    raise AnalyticsQueryRefused(f"bucket must be one of: {names}")


def usage_window(
    raw_from: str, raw_to: str, bucket: RollupBucket, now: datetime
) -> Window:
    """``from``/``to`` as a window of ``bucket``: aligned outward to whole
    buckets (the bucket holding ``to`` included). ``to`` defaults to now,
    ``from`` to a week (hour buckets) or thirty days (day buckets) before
    it. Refused by name when ``from`` is not before ``to`` or the window is
    longer than :data:`MAX_SPAN` allows."""
    to = _instant(raw_to, "to") if raw_to else now
    default_span = (
        timedelta(days=7) if bucket is RollupBucket.HOUR else timedelta(days=30)
    )
    start_at = _instant(raw_from, "from") if raw_from else to - default_span
    if start_at >= to:
        raise AnalyticsQueryRefused("from must be before to")
    start = bucket_start(start_at, bucket)
    end = bucket_start(to, bucket) + BUCKET_SIZE[bucket]
    if end - start > MAX_SPAN[bucket] + BUCKET_SIZE[bucket]:
        raise AnalyticsQueryRefused(
            f"a window of {bucket.value} buckets spans at most "
            f"{MAX_SPAN[bucket].days} days"
        )
    return Window(start, end, bucket)


def window_json(window: Window) -> dict[str, JSONValue]:
    """A window as every answer states it."""
    return {
        "from": window.start.isoformat(),
        "to": window.end.isoformat(),
        "bucket": window.bucket.value,
    }


def trailing_span(span: timedelta, now: datetime, *, complete: bool = False) -> Window:
    """``span`` of whole hours ending with the hour holding ``now`` — or,
    ``complete``, ending where that hour starts: the last completed hour,
    so an answer does not change inside an hour and two of them cannot be
    subtracted to describe the traffic of the minutes between them."""
    hour = bucket_start(now, RollupBucket.HOUR)
    end = hour if complete else hour + BUCKET_SIZE[RollupBucket.HOUR]
    return Window(end - span, end, RollupBucket.HOUR)


def trailing_window(
    raw: str, now: datetime, default: str = "24h", *, complete: bool = False
) -> Window:
    """A trailing ``24h`` / ``72h`` / ``7d`` as whole hours
    (:func:`trailing_span`)."""
    span = TRAILING.get(raw or default)
    if span is None:
        raise AnalyticsQueryRefused(f"window must be one of: {', '.join(TRAILING)}")
    return trailing_span(span, now, complete=complete)


def complete_days(days: int, now: datetime) -> Window:
    """The ``days`` whole days before the day holding ``now`` (day buckets):
    an answer that changes once a day."""
    end = bucket_start(now, RollupBucket.DAY)
    return Window(end - timedelta(days=days), end, RollupBucket.DAY)


def covering(window: Window) -> tuple[Window, ...]:
    """``window`` as the coarsest buckets that tile it exactly: an hour
    window's whole days as day buckets, its ragged ends as hour buckets
    (every grain that keeps hours keeps days). A window of any other bucket
    is itself."""
    if window.bucket is not RollupBucket.HOUR:
        return (window,)
    first_day = bucket_start(window.start, RollupBucket.DAY)
    if first_day < window.start:
        first_day += BUCKET_SIZE[RollupBucket.DAY]
    last_day = bucket_start(window.end, RollupBucket.DAY)
    if first_day >= last_day:
        return (window,)
    parts: list[Window] = []
    if window.start < first_day:
        parts.append(Window(window.start, first_day, RollupBucket.HOUR))
    parts.append(Window(first_day, last_day, RollupBucket.DAY))
    if last_day < window.end:
        parts.append(Window(last_day, window.end, RollupBucket.HOUR))
    return tuple(parts)


def slices(window: Window) -> tuple[Window, ...]:
    """``window`` cut into consecutive windows of at most
    :data:`SLICE_BUCKETS` buckets — one query each."""
    step = BUCKET_SIZE[window.bucket] * SLICE_BUCKETS
    out: list[Window] = []
    start = window.start
    while start < window.end:
        end = min(start + step, window.end)
        out.append(Window(start, end, window.bucket))
        start = end
    return tuple(out)


# ── Reading ──────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class RowFilter:
    """What narrows a read beyond grain and window — each ``None`` is not
    filtered on. ``listing_ids`` an explicit set (empty reads nothing).
    ``probe`` picks the organic cells (``False``, every read's default) or
    the synthetic probes' own (``True``) — never both mixed."""

    org_id: int | None = None
    model_id: int | None = None
    provider_id: int | None = None
    currency: str | None = None
    listing_ids: tuple[int, ...] | None = None
    model_ids: tuple[int, ...] | None = None
    probe: bool = False

    def reads_nothing(self) -> bool:
        """An explicit empty set: no row can match."""
        return (self.listing_ids is not None and not self.listing_ids) or (
            self.model_ids is not None and not self.model_ids
        )


class Sketch(Enum):
    """A distribution a rollup row stores, by its column."""

    QUEUE = "h_queue"
    TTFB = "h_ttfb"
    TTFT = "h_ttft"
    TTFT_CONTENT = "h_ttft_content"
    E2E = "h_e2e"
    CLIENT_E2E = "h_client_e2e"
    ITL = "h_itl"
    TPS = "h_tps"
    CONTEXT = "h_context"
    CONTEXT_UTIL = "h_context_util"
    REQUEST_COST = "h_request_cost"
    CLAIMED_TTFT = "h_claimed_ttft"


LATENCY_SKETCHES: frozenset[Sketch] = frozenset(
    {
        Sketch.QUEUE,
        Sketch.TTFB,
        Sketch.TTFT,
        Sketch.TTFT_CONTENT,
        Sketch.E2E,
        Sketch.CLIENT_E2E,
        Sketch.ITL,
        Sketch.TPS,
        Sketch.CONTEXT,
        Sketch.CONTEXT_UTIL,
    }
)
"""The sketches :func:`latency_json` prints."""

COUNT_COLUMNS: tuple[str, ...] = (
    "attempts",
    "requests",
    "succeeded",
    "failed",
    "cancelled",
    "timed_out",
    "errors_by_class",
    "orgs",
)
TOKEN_COLUMNS: tuple[str, ...] = TOKEN_FIELDS
MONEY_COLUMNS: tuple[str, ...] = (
    "amount_customer",
    "amount_list",
    "amount_by_dim",
    "list_by_dim",
    "qty_by_dim",
    "rated_requests",
)

_KEY_COLUMNS: tuple[str, ...] = ("id", "bucket_start", "currency", "collapsed")

_DIM_COLUMN: frozendict[GroupDim, str] = frozendict(
    {
        GroupDim.MODEL: "model_id",
        GroupDim.PROVIDER: "provider_id",
        GroupDim.LISTING: "listing_id",
        GroupDim.DEPLOYMENT: "deployment_id",
        GroupDim.MODE: "mode_id",
        GroupDim.TIER: "tier_id",
        GroupDim.APP: "client_app_id",
        GroupDim.KEY: "key_id",
        GroupDim.STREAMED: "streamed",
    }
)


@dataclass(frozen=True, slots=True)
class Need:
    """What a surface prints of a group, so what a read of it loads: the
    counts (attempts, outcomes, errors by class, the organizations), the
    token sums, the money, and which sketches. A column no surface prints is
    never loaded, and a sketch no surface prints is never decoded."""

    counts: bool = True
    tokens: bool = False
    money: bool = False
    sketches: frozenset[Sketch] = frozenset()

    def columns(self, dims: Sequence[GroupDim]) -> tuple[str, ...]:
        """The columns a read grouped by ``dims`` loads."""
        out = [*_KEY_COLUMNS, *(_DIM_COLUMN[d] for d in dims)]
        if self.counts:
            out.extend(COUNT_COLUMNS)
        if self.tokens:
            out.extend(TOKEN_COLUMNS)
        if self.money:
            out.extend(MONEY_COLUMNS)
        out.extend(s.value for s in Sketch if s in self.sketches)
        return tuple(dict.fromkeys(out))


NEED_USAGE = Need(tokens=True, money=True, sketches=frozenset({Sketch.REQUEST_COST}))
"""The usage page: counts (its rates), tokens, money, the request cost."""

NEED_LATENCY = Need(sketches=LATENCY_SKETCHES)
"""A performance page: counts (its rates) and the latency sketches."""

NEED_PROVIDER = Need(tokens=True, money=True, sketches=LATENCY_SKETCHES)
"""The provider's page: latency, rates, tokens and sales."""

NEED_ALL = Need(tokens=True, money=True, sketches=frozenset(Sketch))
"""Every measure."""


def _merge_texts(target: dict[str, Decimal], stored: Mapping[str, str]) -> None:
    for code, text in stored.items():
        target[code] = PRICING_CONTEXT.add(target.get(code, Decimal(0)), Decimal(text))


def _merge_sketch(total: ExpHistogram, stored: ExpHistogram | None) -> None:
    if stored is not None:
        total.merge(stored)


def merge_row(total: Measures, row: PerfRollup, need: Need) -> None:
    """Add what ``need`` names of ``row``'s stored measures into ``total`` —
    in place, reading the stored sketches directly (``merge`` never mutates
    its argument, so no copy is taken). The organizations are not merged
    here: :class:`GroupFolder` keeps them as a set and saturates once."""
    if need.counts:
        total.attempts += row.attempts
        total.requests += row.requests
        total.succeeded += row.succeeded
        total.failed += row.failed
        total.cancelled += row.cancelled
        total.timed_out += row.timed_out
        for code, n in row.errors_by_class.items():
            total.errors_by_class[code] = total.errors_by_class.get(code, 0) + n
    if need.tokens:
        total.add_tokens(row)
    if need.money:
        total.amount_customer = PRICING_CONTEXT.add(
            total.amount_customer, row.amount_customer
        )
        total.amount_list = PRICING_CONTEXT.add(total.amount_list, row.amount_list)
        _merge_texts(total.amount_by_dim, row.amount_by_dim)
        _merge_texts(total.list_by_dim, row.list_by_dim)
        _merge_texts(total.qty_by_dim, row.qty_by_dim)
        total.rated_requests += row.rated_requests
    wanted = need.sketches
    if not wanted:
        return
    if Sketch.QUEUE in wanted:
        _merge_sketch(total.h_queue, row.h_queue)
    if Sketch.TTFB in wanted:
        _merge_sketch(total.h_ttfb, row.h_ttfb)
    if Sketch.TTFT in wanted:
        _merge_sketch(total.h_ttft, row.h_ttft)
    if Sketch.TTFT_CONTENT in wanted:
        _merge_sketch(total.h_ttft_content, row.h_ttft_content)
    if Sketch.E2E in wanted:
        _merge_sketch(total.h_e2e, row.h_e2e)
    if Sketch.CLIENT_E2E in wanted:
        _merge_sketch(total.h_client_e2e, row.h_client_e2e)
    if Sketch.ITL in wanted:
        _merge_sketch(total.h_itl, row.h_itl)
    if Sketch.TPS in wanted:
        _merge_sketch(total.h_tps, row.h_tps)
    if Sketch.CONTEXT in wanted:
        _merge_sketch(total.h_context, row.h_context)
    if Sketch.CONTEXT_UTIL in wanted:
        _merge_sketch(total.h_context_util, row.h_context_util)
    if Sketch.REQUEST_COST in wanted:
        _merge_sketch(total.h_request_cost, row.h_request_cost)
    if Sketch.CLAIMED_TTFT in wanted:
        _merge_sketch(total.h_claimed_ttft, row.h_claimed_ttft)


# ── Groups ───────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class GroupKey:
    """One group of a read: its bucket (``None`` for the whole window), its
    currency (``None`` when the read merges currencies — no money shown),
    whether it is an organization's ``other`` cell, and its value of each
    grouped dimension."""

    start: datetime | None
    currency: str | None
    other: bool
    values: tuple[DimValue, ...]


def _order(value: DimValue) -> tuple[int, int]:
    return (0, 0) if value is None else (1, int(value))


_EARLIEST = datetime.min.replace(tzinfo=UTC)

type SortKey = tuple[bool, datetime, str, bool, tuple[tuple[int, int], ...]]


def sort_key(key: GroupKey) -> SortKey:
    """The total order groups are listed and paged in: bucket, currency, the
    ``other`` flag, then each dimension with ``None`` first."""
    return (
        key.start is not None,
        _EARLIEST if key.start is None else key.start,
        "" if key.currency is None else key.currency,
        key.other,
        tuple(_order(v) for v in key.values),
    )


@dataclass(slots=True)
class GroupFolder:
    """Rows folded into groups as they arrive: per ``dims`` value, per
    bucket when ``by_bucket``, per currency when ``by_currency`` (always,
    where money is shown); an ``other`` cell stays a group of its own. Holds
    the groups only — past :data:`MAX_GROUPS` of them, or
    :data:`MAX_SCAN_ROWS` rows, it refuses by name."""

    dims: tuple[GroupDim, ...]
    need: Need
    by_bucket: bool = False
    by_currency: bool = True
    scanned: int = 0
    groups: dict[GroupKey, Measures] = field(default_factory=dict)
    orgs: dict[GroupKey, set[int]] = field(default_factory=dict)

    def add(self, row: PerfRollup) -> None:
        """Fold one row into its group."""
        self.scanned += 1
        if self.scanned > MAX_SCAN_ROWS:
            raise AnalyticsQueryRefused(
                f"the read scans more than {MAX_SCAN_ROWS} rollup rows: narrow "
                "the window, the bucket or the filters"
            )
        key = GroupKey(
            row.bucket_start if self.by_bucket else None,
            row.currency if self.by_currency else None,
            row.collapsed,
            tuple(dim_value(row, dim) for dim in self.dims),
        )
        total = self.groups.get(key)
        if total is None:
            if len(self.groups) >= MAX_GROUPS:
                raise AnalyticsQueryRefused(
                    f"the read holds more than {MAX_GROUPS} groups: group by "
                    "fewer dimensions or narrow the window"
                )
            total = self.groups[key] = Measures()
            self.orgs[key] = set()
        merge_row(total, row, self.need)
        if self.need.counts and row.orgs:
            self.orgs[key].update(row.orgs)

    def finish(self) -> dict[GroupKey, Measures]:
        """The groups, each with its organizations saturated (the smallest
        :data:`~services.marketplace.models.ORGS_SATURATE` ids — which
        commutes with union, so it equals merging row by row)."""
        for key, total in self.groups.items():
            total.orgs = sorted(self.orgs[key])[:ORGS_SATURATE]
        return self.groups


def group_rows(
    rows: Iterable[PerfRollup],
    dims: Sequence[GroupDim],
    *,
    need: Need = NEED_ALL,
    by_bucket: bool = False,
    by_currency: bool = True,
) -> dict[GroupKey, Measures]:
    """Rows already in hand merged per group (:class:`GroupFolder`)."""
    folder = GroupFolder(tuple(dims), need, by_bucket, by_currency)
    for row in rows:
        folder.add(row)
    return folder.finish()


def _query(grain: Grain, window: Window, where: RowFilter, db: Database) -> QuerySet:
    qs = PerfRollup.objects.using(db).filter(
        grain=grain,
        bucket=window.bucket,
        bucket_start__gte=window.start,
        bucket_start__lt=window.end,
        probe=where.probe,
    )
    if where.org_id is not None:
        qs = qs.filter(org_id=where.org_id)
    if where.model_id is not None:
        qs = qs.filter(model_id=where.model_id)
    if where.provider_id is not None:
        qs = qs.filter(provider_id=where.provider_id)
    if where.currency is not None:
        qs = qs.filter(currency=where.currency)
    if where.listing_ids is not None:
        qs = qs.filter(listing_id__in=sorted(where.listing_ids))
    if where.model_ids is not None:
        qs = qs.filter(model_id__in=sorted(where.model_ids))
    return qs


async def fold_rows(
    grain: Grain,
    windows: Sequence[Window],
    where: RowFilter,
    dims: Sequence[GroupDim],
    need: Need,
    db: Database,
    *,
    by_bucket: bool = False,
    by_currency: bool = True,
) -> dict[GroupKey, Measures]:
    """The ``grain`` rows of ``windows`` (disjoint; :func:`covering` of one
    trailing window, or a single window) that ``where`` admits, folded into
    groups. Each window is read slice by slice (:func:`slices`), loading
    only the columns ``need`` names, each slice folded and dropped before
    the next; bounded by :data:`MAX_SCAN_ROWS` rows and :data:`MAX_GROUPS`
    groups (refused past either). Grouping by bucket reads one window."""
    if by_bucket and len(windows) != 1:
        raise ValueError("a read grouped by bucket reads one window")
    folder = GroupFolder(tuple(dims), need, by_bucket, by_currency)
    if where.reads_nothing():
        return folder.finish()
    columns = need.columns(dims)
    for window in windows:
        for part in slices(window):
            remaining = MAX_SCAN_ROWS - folder.scanned
            rows = (
                await _query(grain, part, where, db)
                .only(*columns)
                .limit(remaining + 1)
                .all()
            )
            for row in rows:
                folder.add(row)
    return folder.finish()


async def distinct_ids(
    grain: Grain, window: Window, where: RowFilter, dim: GroupDim, db: Database
) -> tuple[int, ...]:
    """The distinct ids of ``dim`` in ``window``'s ``grain`` rows that
    ``where`` admits (``None`` left out) — one indexed read, grouped in the
    database."""
    if where.reads_nothing():
        return ()
    column = _DIM_COLUMN[dim]
    found: set[int] = set()
    for part in covering(window):
        for row in await _query(grain, part, where, db).values(column).distinct().all():
            value = row[column]
            if isinstance(value, int) and not isinstance(value, bool):
                found.add(value)
    return tuple(sorted(found))


async def requests_in(
    grain: Grain, window: Window, where: RowFilter, db: Database
) -> int:
    """The requests of ``window``'s ``grain`` rows that ``where`` admits,
    summed in the database."""
    if where.reads_nothing():
        return 0
    total = 0
    for part in covering(window):
        found = await _query(grain, part, where, db).aggregate(n=Sum("requests"))
        value = found["n"]
        total += 0 if value is None else int(value)
    return total


def ordered(groups: Mapping[GroupKey, Measures]) -> list[tuple[GroupKey, Measures]]:
    """``groups`` in their listing order."""
    return sorted(groups.items(), key=lambda item: sort_key(item[0]))


@dataclass(frozen=True, slots=True)
class GroupPage:
    """One page of groups and the cursor of the next (``None``: the last)."""

    items: list[tuple[GroupKey, Measures]]
    next_cursor: str | None


def _cursor_values(key: GroupKey) -> tuple[datetime | str | bool | int | None, ...]:
    return (key.start, key.currency, key.other, *key.values)


def cursor_after(cursor: str, scope: str) -> SortKey | None:
    """The sort key a page cursor names (``None`` for no cursor: the first
    page). A cursor that does not decode for ``scope`` — too long, tampered,
    minted for another query, signed with a key since rotated, or shaped as
    no group key — is refused (:class:`hyperdjango.keyset.CursorRefused`,
    400) by name, never read as the first page: a client paging while keys
    rotate would otherwise re-read page one as page N+1."""
    if not cursor:
        return None
    payload = decode_cursor(cursor, scope)
    if len(payload.values) >= 3:
        start, currency, other, *values = payload.values
        if (
            (start is None or isinstance(start, datetime))
            and (currency is None or isinstance(currency, str))
            and isinstance(other, bool)
            and all(v is None or isinstance(v, int) for v in values)
        ):
            return sort_key(GroupKey(start, currency, other, tuple(values)))
    raise CursorRefused(CursorRefusal.STALE)


def page_groups(
    groups: Mapping[GroupKey, Measures],
    *,
    scope: str,
    cursor: str,
    limit: int,
) -> GroupPage:
    """The page of ``groups`` after ``cursor`` (the first page for none).
    A cursor that does not decode as a group key of this ``scope`` is
    refused by name (:func:`cursor_after`)."""
    listed = ordered(groups)
    after = cursor_after(cursor, scope)
    if after is not None:
        listed = [item for item in listed if sort_key(item[0]) > after]
    page = listed[:limit]
    more = len(listed) > limit
    next_cursor = (
        encode_cursor("next", _cursor_values(page[-1][0]), scope)
        if more and page
        else None
    )
    return GroupPage(page, next_cursor)


def page_limit(raw: str) -> int:
    """The ``limit`` query parameter: 1 to :data:`PAGE_MAX`, default
    :data:`PAGE_DEFAULT`."""
    if not raw:
        return PAGE_DEFAULT
    if not ascii_digits(raw) or not 1 <= int(raw) <= PAGE_MAX:
        raise AnalyticsQueryRefused(f"limit is 1 to {PAGE_MAX}")
    return int(raw)


# ── Names ────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class DimNames:
    """How each id a page shows is named: model and provider slugs, mode and
    tier codes, deployment regions, application slugs."""

    models: dict[int, str] = field(default_factory=dict)
    providers: dict[int, str] = field(default_factory=dict)
    modes: dict[int, str] = field(default_factory=dict)
    tiers: dict[int, str] = field(default_factory=dict)
    deployments: dict[int, str] = field(default_factory=dict)
    apps: dict[int, str] = field(default_factory=dict)


def _ids(
    keys: Iterable[GroupKey], dims: Sequence[GroupDim], dim: GroupDim
) -> list[int]:
    if dim not in dims:
        return []
    at = list(dims).index(dim)
    found: set[int] = set()
    for key in keys:
        value = key.values[at]
        if isinstance(value, int) and not isinstance(value, bool):
            found.add(value)
    return sorted(found)


async def dim_names(
    keys: Sequence[GroupKey], dims: Sequence[GroupDim], db: Database
) -> DimNames:
    """The names of every id ``keys`` hold — one read per dimension shown,
    bounded by the page."""
    names = DimNames()
    ids = _ids(keys, dims, GroupDim.MODEL)
    if ids:
        for m in await CatalogModel.objects.using(db).filter(id__in=ids).all():
            names.models[m.id] = m.slug
    ids = _ids(keys, dims, GroupDim.PROVIDER)
    if ids:
        for p in await Provider.objects.using(db).filter(id__in=ids).all():
            names.providers[p.id] = p.slug
    ids = _ids(keys, dims, GroupDim.MODE)
    if ids:
        for mode in await FulfillmentMode.objects.using(db).filter(id__in=ids).all():
            names.modes[mode.id] = mode.code
    ids = _ids(keys, dims, GroupDim.TIER)
    if ids:
        for tier in await ServiceTier.objects.using(db).filter(id__in=ids).all():
            names.tiers[tier.id] = tier.code
    ids = _ids(keys, dims, GroupDim.DEPLOYMENT)
    if ids:
        deployments = await Deployment.objects.using(db).filter(id__in=ids).all()
        registry = await registry_covering((), db, {d.region_id for d in deployments})
        for d in deployments:
            region = registry.region_code_of(d.region_id)
            names.deployments[d.id] = (
                region
                if d.quantization is Quantization.UNKNOWN
                else f"{region}/{d.quantization.value}"
            )
    ids = _ids(keys, dims, GroupDim.APP)
    if ids:
        for app in await ClientApp.objects.using(db).filter(id__in=ids).all():
            names.apps[app.id] = app.slug
    return names


def _named(dim: GroupDim, value: DimValue, names: DimNames) -> JSONValue:
    if value is None or isinstance(value, bool):
        return value
    match dim:
        case GroupDim.MODEL:
            return names.models.get(value, str(value))
        case GroupDim.PROVIDER:
            return names.providers.get(value, str(value))
        case GroupDim.MODE:
            return names.modes.get(value, str(value))
        case GroupDim.TIER:
            return names.tiers.get(value, str(value))
        case GroupDim.DEPLOYMENT:
            return names.deployments.get(value, str(value))
        case GroupDim.APP:
            return names.apps.get(value, str(value))
        case GroupDim.LISTING | GroupDim.KEY | GroupDim.STREAMED:
            return value


def group_json(
    key: GroupKey, dims: Sequence[GroupDim], names: DimNames
) -> dict[str, JSONValue]:
    """A group's key as a page shows it: each dimension by name, the bucket,
    the currency, and whether it is the organization's ``other`` cell."""
    out: dict[str, JSONValue] = {
        dim.value: _named(dim, value, names)
        for dim, value in zip(dims, key.values, strict=True)
    }
    if key.start is not None:
        out["bucket_start"] = key.start.isoformat()
    if key.currency is not None:
        out["currency"] = key.currency
    if key.other:
        out["other"] = True
    return out


# ── Measures as JSON ─────────────────────────────────────────────────────────


type QuantilesWriter = Callable[[ExpHistogram], dict[str, JSONValue]]
"""How a sketch's percentiles are written: :func:`quantiles_json` for the
owner of the traffic, the disclosure module's for another audience."""


def quantiles_json(h: ExpHistogram) -> dict[str, JSONValue]:
    """A sketch's percentiles (within its relative error bound) with its
    count beside them — never a percentile without the number it is of."""
    out: dict[str, JSONValue] = {name: h.quantile(q) for name, q in _QUANTILES}
    out["count"] = h.count
    return out


def ratio_text(numerator: int, denominator: int) -> str | None:
    """``numerator / denominator`` to :data:`RATE_PLACES` places, ``None``
    for a zero denominator."""
    if denominator == 0:
        return None
    return str(round_for_display(Fraction(numerator, denominator), RATE_PLACES))


def latency_json(
    m: Measures, quantiles: QuantilesWriter = quantiles_json
) -> dict[str, JSONValue]:
    """Every latency distribution of a group (succeeded attempts of modes
    answered in the call), each with its count."""
    return {
        "queue_us": quantiles(m.h_queue),
        "ttfb_us": quantiles(m.h_ttfb),
        "ttft_us": quantiles(m.h_ttft),
        "ttft_content_us": quantiles(m.h_ttft_content),
        "e2e_us": quantiles(m.h_e2e),
        "client_e2e_us": quantiles(m.h_client_e2e),
        "itl_us": quantiles(m.h_itl),
        "output_tps_milli": quantiles(m.h_tps),
        "context_tokens": quantiles(m.h_context),
        "context_util_bps": quantiles(m.h_context_util),
    }


def rates_json(m: Measures) -> dict[str, JSONValue]:
    """A group's attempts and how they ended — the rates beside every
    percentile."""
    return {
        "attempts": m.attempts,
        "requests": m.requests,
        "succeeded": m.succeeded,
        "failed": m.failed,
        "cancelled": m.cancelled,
        "timed_out": m.timed_out,
        "error_rate": ratio_text(m.failed + m.timed_out, m.attempts),
        "timeout_rate": ratio_text(m.timed_out, m.attempts),
        "cancel_rate": ratio_text(m.cancelled, m.attempts),
        "errors_by_class": {k: v for k, v in sorted(m.errors_by_class.items())},
    }


def _money(amount: Decimal) -> str:
    return str(amount)


def usage_json(m: Measures) -> dict[str, JSONValue]:
    """A group's tokens and money (exact decimal strings, the group's one
    currency)."""
    return {
        "requests": m.requests,
        "rated_requests": m.rated_requests,
        "input_tokens": m.input_total,
        "cache_read_tokens": m.cache_read,
        "cache_write_tokens": m.cache_write,
        "output_tokens": m.out_gen,
        "content_output_tokens": m.content_out,
        "reasoning_tokens": m.reasoning,
        # Of the output whose split was stated: a report of tokens_out alone
        # splits nothing, so out_gen is not the denominator.
        "reasoning_share": ratio_text(m.reasoning, m.content_out + m.reasoning),
        "characters": m.characters,
        "cache_hit_ratio": ratio_text(m.cache_read, m.input_total),
        "amount": _money(m.amount_customer),
        "list_amount": _money(m.amount_list),
        "amount_by_metric": {k: _money(v) for k, v in sorted(m.amount_by_dim.items())},
        "quantity_by_metric": {k: _money(v) for k, v in sorted(m.qty_by_dim.items())},
    }


def _price(value: Fraction | None, currency: str, extra: int) -> str | None:
    return None if value is None else str(as_decimal(value, currency, extra))


def _blended(b: Blended, currency: str) -> dict[str, JSONValue]:
    return {
        "price": _price(b.price, currency, PER_UNIT_PLACES),
        "estimated": [c.value for c in b.estimated],
    }


def prices_json(m: Measures, currency: str) -> dict[str, JSONValue]:
    """Every normalized price of a group (computed at read from its exact
    sums, :mod:`services.marketplace.price_metrics`), rounded once for
    display; ``None`` where the quantity it divides by is zero."""
    p = price_metrics(m, currency)
    return {
        "effective_per_unit": {
            code: _price(v, currency, PER_UNIT_PLACES)
            for code, v in p.effective.items()
        },
        "list_per_unit": {
            code: _price(v, currency, PER_UNIT_PLACES) for code, v in p.listed.items()
        },
        "all_in_per_million": _price(p.all_in_per_million, currency, PER_UNIT_PLACES),
        "blended_3_1": _blended(p.blended_3_1, currency),
        "blended_own_mix": _blended(p.blended_own_mix, currency),
        "average_request_cost": _price(
            p.average_request_cost, currency, PER_UNIT_PLACES
        ),
        "request_cost": {
            "p50": _price(p.request_cost.p50, currency, PER_UNIT_PLACES),
            "p90": _price(p.request_cost.p90, currency, PER_UNIT_PLACES),
            "p95": _price(p.request_cost.p95, currency, PER_UNIT_PLACES),
            "p99": _price(p.request_cost.p99, currency, PER_UNIT_PLACES),
            "count": p.request_cost.count,
        },
        "size_normalized_per_million": _price(
            p.size_normalized, currency, PER_UNIT_PLACES
        ),
        "effective_input_per_million": _price(
            p.effective_input, currency, PER_UNIT_PLACES
        ),
        "cache_savings": _price(p.cache_savings, currency, 0),
        "average_cache_price_per_million": _price(
            p.average_cache_price, currency, PER_UNIT_PLACES
        ),
        "per_1k_characters": _price(p.per_1k_characters, currency, PER_UNIT_PLACES),
    }


for _cls in (Window, RowFilter, Need, GroupKey, GroupFolder, GroupPage, DimNames):
    pin_class(_cls)
