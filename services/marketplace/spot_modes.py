"""Spot modes that post by themselves: a weekly schedule, and a demand formula.

A spot offer's asks are posted through one verb
(:func:`services.marketplace.spot.post_tick_held`). A provider may push them
(``push``), or name what the platform should post for it:

**Schedule** (``schedule``) — a :class:`~services.marketplace.models.
PricingWindow` of the provider's (a weekly pattern with dated exceptions,
:mod:`hyperdjango.windows`) and two sets of prices: ``open`` while the window
is open, ``closed`` while it is not. The job (:mod:`services.marketplace.
spot_jobs`, every minute on the claimed scheduler) posts, per offer, the tick
the window calls for — :func:`schedule_post` decides which, from the window,
the asks already posted and the instant:

1. no ask of this policy in force now at the prices the window calls for
   (the policy was just set, the job was down across a boundary, the ask
   expired), and none announced at them → post those prices, effective now;
2. the window changes within :func:`schedule_lookahead` (two minutes, or the
   policy's increase notice and one minute when that is longer — so an
   increase announced then takes effect ON the boundary) and no ask is
   posted for that instant yet → post the prices of the other state,
   effective AT the boundary instant (:meth:`WeeklyWindow.next_change`: DST
   and dated exceptions included);
3. the ask in force expires within the lookahead with nothing announced
   after it (a boundary more than :data:`~services.marketplace.models.
   SPOT_MAX_TTL` away) → post the same prices again, effective now.

Every tick lives until the next boundary plus :data:`SCHEDULE_OVERLAP` (so a
job a few minutes late leaves no gap), at most ``SPOT_MAX_TTL``. Keys are a
function of the policy and the instant posted for (:func:`schedule_key`), so
a job that runs twice — two processes, a restart mid-run — posts each tick
once (the verb answers a retried key with the stored tick). The move between
the two states is checked against the policy's floor, ceiling and step when
the policy is set, so a boundary tick is never refused for its size.

**Formula** (``formula``) — demand-indexed, platform-computed, opt-in:

    u_t   = requests / (declared_rps × period)           # PA1 market minute cells
    û_t   = smoothing · u_t + (1 − smoothing) · û_{t−1}   # EWMA, kept on the tick
    raw   = base · (1 + k · (û_t − target))
    p_t   = clamp(raw, floor, ceiling, prev · (1 ± max_step_bps / 10⁴))

``u`` is the deployment's accepted requests — less those the provider's own
organization sent to its own offers (``own_requests``: a provider never
raises its price with its own traffic) — over the ``period`` ending at the
rollup's fold (:func:`folded_end` — only complete minute cells are read,
never one still being folded, which would read the price low) in the
analytics' ``market`` minute cells (read by the job — one query per run for
every formula offer — never per request) over the rate the provider declares
it serves (``declared_rps``): the minute cells carry requests, not requests
in flight, so the spec's seat-count form has no measure to divide and the
declared rate is the one capacity stated. ``û_{t−1}`` is the EWMA the last
formula tick of the policy carried (``SpotTick.index_ewma``); with none,
``û = u``. Exact decimals in the pricing context; the price is rounded to
the ledger's scale TOWARDS the interior of its bounds, so a posted price
always passes the verb's floor, ceiling and step (I2, I3). A stale index —
the rollup has left attempts unfolded for more than two periods — posts
nothing (:data:`FORMULA_STALE_PERIODS`): the ask in force expires and the
policy's ``on_stale`` applies. One tick per period at most: its key is the
policy and the period's index (:func:`formula_key`).

Pure: every function here is a function of its arguments (the jobs read and
post). A leaf over the models, the platform and :mod:`services.marketplace.
spot_ask`.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, InvalidOperation
from fractions import Fraction

from hyperdjango.civil import TruncUnit, utc_truncate
from hyperdjango.enums import Enum
from hyperdjango.exceptions import register_exception_status
from hyperdjango.immortal import pin_class
from hyperdjango.pricing import LEDGER_SCALE, PRICING_CONTEXT
from hyperdjango.types import JSONValue
from hyperdjango.windows import WeeklyWindow
from services.marketplace.models import SPOT_MAX_TTL
from services.marketplace.spot_ask import SpotAsk

SCHEDULE_LOOKAHEAD = timedelta(minutes=2)
"""How far ahead of a window boundary the schedule job posts its tick."""

SCHEDULE_OVERLAP = timedelta(minutes=5)
"""How long a schedule tick outlives the boundary that ends its state."""

FORMULA_INDEXES: frozenset[str] = frozenset({"utilization"})
"""The demand indexes a formula may name."""

FORMULA_MIN_PERIOD = timedelta(seconds=60)
FORMULA_MAX_PERIOD = timedelta(hours=1)
FORMULA_MAX_K = Decimal(10)
FORMULA_MAX_RPS = Decimal(1_000_000)

FORMULA_STALE_PERIODS = 2
"""How many periods the rollup may leave attempts unfolded before a formula
index is stale (and posts nothing)."""

FORMULA_KEYS: frozenset[str] = frozenset(
    {"base", "index", "target", "k", "period_seconds", "smoothing", "declared_rps"}
)

_QUANTUM = Decimal(1).scaleb(-LEDGER_SCALE)
_ONE = Decimal(1)
_BPS = Decimal(10_000)


class SpotModeRefused(ValueError):
    """A schedule or formula a spot policy cannot carry, by name (400)."""


register_exception_status(SpotModeRefused, 400, safe_detail=True)


# ── Specs ────────────────────────────────────────────────────────────────────


class WindowState(Enum):
    """Which of a schedule's two price sets the window calls for."""

    OPEN = "open"
    CLOSED = "closed"


def state_of(window: WeeklyWindow, at: datetime) -> WindowState:
    return WindowState.OPEN if window.contains(at) else WindowState.CLOSED


@dataclass(frozen=True, slots=True)
class ScheduleSpec:
    """A schedule as a provider states it: its window and the prices of each
    state (metric → exact amount, per the card's unit of the metric)."""

    window_id: int
    open: Mapping[str, Decimal]
    closed: Mapping[str, Decimal]

    def prices(self, state: WindowState) -> Mapping[str, Decimal]:
        return self.open if state is WindowState.OPEN else self.closed

    def stored(self) -> dict[str, dict[str, str]]:
        """The policy's ``schedule_prices`` column."""
        return {
            WindowState.OPEN.value: {m: str(self.open[m]) for m in sorted(self.open)},
            WindowState.CLOSED.value: {
                m: str(self.closed[m]) for m in sorted(self.closed)
            },
        }


def schedule_of(
    window_id: int, stored: Mapping[str, Mapping[str, str]]
) -> ScheduleSpec:
    """A stored schedule (the policy's columns) as a spec."""
    return ScheduleSpec(
        window_id,
        {m: Decimal(v) for m, v in stored[WindowState.OPEN.value].items()},
        {m: Decimal(v) for m, v in stored[WindowState.CLOSED.value].items()},
    )


@dataclass(frozen=True, slots=True)
class FormulaSpec:
    """A demand formula (module docstring): ``base`` per metric, the
    utilization ``target`` in (0, 1], gain ``k`` in [0, 10], EWMA
    ``smoothing`` in (0, 1], its ``period`` and the requests per second the
    deployment is declared to serve."""

    base: Mapping[str, Decimal]
    target: Decimal
    k: Decimal
    smoothing: Decimal
    period: timedelta
    declared_rps: Decimal
    index: str = "utilization"

    def stored(self) -> dict[str, JSONValue]:
        """The policy's ``formula`` column: exact decimal strings."""
        return {
            "base": {m: str(self.base[m]) for m in sorted(self.base)},
            "index": self.index,
            "target": str(self.target),
            "k": str(self.k),
            "smoothing": str(self.smoothing),
            "period_seconds": int(self.period.total_seconds()),
            "declared_rps": str(self.declared_rps),
        }


def _decimal(name: str, raw: JSONValue) -> Decimal:
    if isinstance(raw, bool) or not isinstance(raw, (int, str)):
        raise SpotModeRefused(f"formula.{name} is a decimal string")
    try:
        value = Decimal(raw)
    except InvalidOperation:
        raise SpotModeRefused(f"formula.{name} {raw!r} is not a decimal") from None
    if not value.is_finite():
        raise SpotModeRefused(f"formula.{name} is finite")
    return value


def formula_of(raw: JSONValue) -> FormulaSpec:
    """A formula object read strictly (the API's and the stored column's
    one reader): every field present, each in its range, refused by name."""
    if not isinstance(raw, dict):
        raise SpotModeRefused("formula is an object")
    unknown = sorted(set(raw) - FORMULA_KEYS)
    missing = sorted(FORMULA_KEYS - set(raw) - {"index"})
    if unknown:
        raise SpotModeRefused("formula has unknown field(s) " + ", ".join(unknown))
    if missing:
        raise SpotModeRefused("formula states " + ", ".join(missing))
    index = raw.get("index", "utilization")
    if not isinstance(index, str) or index not in FORMULA_INDEXES:
        raise SpotModeRefused(
            "formula.index is one of " + ", ".join(sorted(FORMULA_INDEXES))
        )
    base_raw = raw["base"]
    if not isinstance(base_raw, dict) or not base_raw:
        raise SpotModeRefused("formula.base prices at least one metric")
    base = {str(m): _decimal(f"base.{m}", v) for m, v in base_raw.items()}
    target = _decimal("target", raw["target"])
    if not Decimal(0) < target <= _ONE:
        raise SpotModeRefused("formula.target is above 0 and at most 1")
    k = _decimal("k", raw["k"])
    if not Decimal(0) <= k <= FORMULA_MAX_K:
        raise SpotModeRefused(f"formula.k is 0 to {FORMULA_MAX_K}")
    smoothing = _decimal("smoothing", raw["smoothing"])
    if not Decimal(0) < smoothing <= _ONE:
        raise SpotModeRefused("formula.smoothing is above 0 and at most 1")
    seconds = raw["period_seconds"]
    if isinstance(seconds, bool) or not isinstance(seconds, int):
        raise SpotModeRefused("formula.period_seconds is a whole number")
    period = timedelta(seconds=seconds)
    if not FORMULA_MIN_PERIOD <= period <= FORMULA_MAX_PERIOD:
        raise SpotModeRefused(
            f"formula.period_seconds is {int(FORMULA_MIN_PERIOD.total_seconds())} "
            f"to {int(FORMULA_MAX_PERIOD.total_seconds())}"
        )
    rps = _decimal("declared_rps", raw["declared_rps"])
    if not Decimal(0) < rps <= FORMULA_MAX_RPS:
        raise SpotModeRefused(
            f"formula.declared_rps is above 0 and at most {FORMULA_MAX_RPS}"
        )
    return FormulaSpec(base, target, k, smoothing, period, rps, index)


# ── Schedule ─────────────────────────────────────────────────────────────────


def schedule_lookahead(notice: timedelta) -> timedelta:
    """How far ahead of a boundary its tick is posted: two minutes, or the
    increase notice and a minute when longer (an increase then takes effect
    on the boundary, I5)."""
    return max(SCHEDULE_LOOKAHEAD, notice + timedelta(minutes=1))


def schedule_key(policy_id: int, effective_at: datetime) -> str:
    """The idempotency key of a schedule tick: the policy and the instant it
    was posted for (whole seconds)."""
    return f"sched:{policy_id}:{int(effective_at.timestamp())}"


@dataclass(frozen=True, slots=True)
class ScheduledPost:
    """A tick the schedule calls for: its state's prices, effective at
    ``effective_at`` (``now`` for an immediate post, a boundary otherwise),
    living until ``expires_at``, under ``key``."""

    state: WindowState
    prices: Mapping[str, Decimal]
    effective_at: datetime
    expires_at: datetime
    key: str
    reason: str
    """``missing`` (rule 1), ``boundary`` (2) or ``refresh`` (3)."""


def _same(ask: SpotAsk, prices: Mapping[str, Decimal]) -> bool:
    return dict(ask.prices.prices) == dict(prices)


def _lives_until(window: WeeklyWindow, effective_at: datetime) -> datetime:
    """When a tick effective at ``effective_at`` expires: the window's next
    change after it plus the overlap, at most ``SPOT_MAX_TTL`` after it."""
    most = effective_at + SPOT_MAX_TTL
    change = window.next_change(effective_at)
    if change is None:
        return most
    return min(change + SCHEDULE_OVERLAP, most)


def schedule_post(
    window: WeeklyWindow,
    spec: ScheduleSpec,
    policy_id: int,
    in_force: SpotAsk | None,
    latest: SpotAsk | None,
    now: datetime,
    notice: timedelta,
) -> ScheduledPost | None:
    """The tick the schedule calls for at ``now`` (module docstring, rules
    1–3), or ``None``. ``in_force`` is the ask in force at ``now``,
    ``latest`` the last posted (an announced one included) — each counted
    only when posted under ``policy_id``."""
    if in_force is not None and in_force.policy_id != policy_id:
        in_force = None
    if latest is not None and latest.policy_id != policy_id:
        latest = None
    lookahead = schedule_lookahead(notice)
    state = state_of(window, now)
    wanted = spec.prices(state)
    announced = latest is not None and latest.prices.effective_at > now
    if (in_force is None or not _same(in_force, wanted)) and not (
        announced and latest is not None and _same(latest, wanted)
    ):
        return ScheduledPost(
            state,
            wanted,
            now,
            _lives_until(window, now),
            schedule_key(policy_id, utc_truncate(now, TruncUnit.MINUTE)),
            "missing",
        )
    boundary = window.next_change(now)
    if boundary is not None and boundary <= now + lookahead:
        if latest is not None and latest.prices.effective_at == boundary:
            return None
        after = state_of(window, boundary)
        return ScheduledPost(
            after,
            spec.prices(after),
            boundary,
            _lives_until(window, boundary),
            schedule_key(policy_id, boundary),
            "boundary",
        )
    if (
        in_force is not None
        and not announced
        and in_force.expires_at <= now + lookahead
    ):
        return ScheduledPost(
            state,
            wanted,
            now,
            _lives_until(window, now),
            schedule_key(policy_id, utc_truncate(now, TruncUnit.MINUTE)),
            "refresh",
        )
    return None


# ── Formula ──────────────────────────────────────────────────────────────────


def formula_key(policy_id: int, period_index: int) -> str:
    """The idempotency key of a formula tick: the policy and the period."""
    return f"formula:{policy_id}:{period_index}"


def period_index(at: datetime, period: timedelta) -> int:
    """Which period of ``period`` since the epoch ``at`` falls in."""
    return int(at.timestamp()) // int(period.total_seconds())


def utilization(requests: int, spec: FormulaSpec) -> Decimal:
    """``u``: the requests over one period per the requests the declared
    rate serves in it — exact, then in the pricing context."""
    served = Fraction(spec.declared_rps) * int(spec.period.total_seconds())
    ratio = Fraction(requests) / served
    return PRICING_CONTEXT.divide(Decimal(ratio.numerator), Decimal(ratio.denominator))


def ewma(u: Decimal, previous: Decimal | None, smoothing: Decimal) -> Decimal:
    """``û = smoothing·u + (1 − smoothing)·û_prev`` (``û = u`` with none)."""
    if previous is None:
        return u
    c = PRICING_CONTEXT
    return c.add(
        c.multiply(smoothing, u), c.multiply(c.subtract(_ONE, smoothing), previous)
    )


def raw_price(base: Decimal, smoothed: Decimal, spec: FormulaSpec) -> Decimal:
    """``base · (1 + k·(û − target))``, never below zero."""
    c = PRICING_CONTEXT
    factor = c.add(_ONE, c.multiply(spec.k, c.subtract(smoothed, spec.target)))
    return max(Decimal(0), c.multiply(base, factor))


@dataclass(frozen=True, slots=True)
class Bounds:
    """What one metric's price may be: the policy's floor and ceiling and,
    from a previous ask, its step."""

    floor: Decimal
    ceiling: Decimal
    previous: Decimal | None
    max_step_bps: int

    def interval(self) -> tuple[Decimal, Decimal]:
        c = PRICING_CONTEXT
        low, high = self.floor, self.ceiling
        if self.previous is not None:
            step = c.divide(Decimal(self.max_step_bps), _BPS)
            low = max(low, c.multiply(self.previous, c.subtract(_ONE, step)))
            high = min(high, c.multiply(self.previous, c.add(_ONE, step)))
        return low, high


def clamp(raw: Decimal, bounds: Bounds) -> Decimal:
    """``raw`` clamped into ``bounds`` at the ledger's scale, rounded towards
    the interior — a price the verb's floor, ceiling and step all pass (the
    previous ask, itself ledger-exact and inside, when the interval holds no
    other)."""
    low, high = bounds.interval()
    chosen = min(max(raw, low), high)
    quantized = chosen.quantize(_QUANTUM, context=PRICING_CONTEXT)
    if quantized > high:
        quantized = high.quantize(
            _QUANTUM, rounding=ROUND_FLOOR, context=PRICING_CONTEXT
        )
    if quantized < low:
        quantized = low.quantize(
            _QUANTUM, rounding=ROUND_CEILING, context=PRICING_CONTEXT
        )
    if not low <= quantized <= high:
        return bounds.previous if bounds.previous is not None else bounds.floor
    return plain(quantized)


def plain(amount: Decimal) -> Decimal:
    """``amount`` with no trailing zeros, in plain notation (``0.000001``,
    never ``1E-6``) — the form a tick stores."""
    return Decimal(format(amount.normalize(PRICING_CONTEXT), "f"))


@dataclass(frozen=True, slots=True)
class FormulaTick:
    """What one formula period posts: the prices, the smoothed index they
    were computed from and the utilization read."""

    prices: Mapping[str, Decimal]
    smoothed: Decimal
    utilization: Decimal


def formula_tick(
    spec: FormulaSpec,
    floor: Mapping[str, Decimal],
    ceiling: Mapping[str, Decimal],
    max_step_bps: int,
    previous: SpotAsk | None,
    previous_ewma: Decimal | None,
    requests: int,
) -> FormulaTick:
    """The prices one period posts (module docstring). ``previous`` is the
    ask the step is measured from (``None``: the first of the policy)."""
    u = utilization(requests, spec)
    smoothed = ewma(u, previous_ewma, spec.smoothing)
    prices: dict[str, Decimal] = {}
    for metric in sorted(spec.base):
        before = None if previous is None else previous.prices.customer(metric)
        prices[metric] = clamp(
            raw_price(spec.base[metric], smoothed, spec),
            Bounds(floor[metric], ceiling[metric], before, max_step_bps),
        )
    return FormulaTick(prices, smoothed, u)


def formula_ttl(spec: FormulaSpec, default_ttl: timedelta) -> timedelta:
    """How long a formula tick lives: the policy's default, at most one
    period past the staleness bound — so a stale index lets the ask in force
    expire soon after it stops being recomputed (``on_stale`` then)."""
    return min(default_ttl, (FORMULA_STALE_PERIODS + 1) * spec.period)


def folded_end(now: datetime, oldest_unfolded: datetime | None) -> datetime:
    """Where the demand a formula reads at ``now`` ends: the minute boundary
    at or before the oldest attempt the rollup has not folded yet (every
    minute cell before it is complete; the one it falls in may not be),
    ``now``'s minute when nothing is unfolded. The period read is the one
    ending there; a tick stays keyed by the wall-clock period it is posted in
    (the policy's first tick, posted when it is set, is keyed so). Pure."""
    end = now if oldest_unfolded is None else min(now, oldest_unfolded)
    return utc_truncate(end, TruncUnit.MINUTE)


def index_stale(
    oldest_unfolded: datetime | None, now: datetime, period: timedelta
) -> bool:
    """Whether the analytics a formula reads are too far behind to price on:
    an attempt unfolded for more than :data:`FORMULA_STALE_PERIODS` periods."""
    return (
        oldest_unfolded is not None
        and now - oldest_unfolded > FORMULA_STALE_PERIODS * period
    )


for _cls in (ScheduleSpec, FormulaSpec, ScheduledPost, Bounds, FormulaTick):
    pin_class(_cls)
