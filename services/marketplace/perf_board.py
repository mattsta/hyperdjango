"""The perf board: how each deployment has been performing, as a router reads it.

The candidate pipeline (:mod:`services.marketplace.candidates`) demotes an
offer whose deployment misses the customer's preferred thresholds, sorts by
latency or throughput, and keeps a failing deployment behind every healthy
one. What it reads for that is this board: per deployment, the time to first
token and the output throughput at four percentiles over the last
:data:`PERF_WINDOW`, the error rate, and a health circuit — built from the
analytics' ``market`` minute cells (:class:`~services.marketplace.models.
PerfRollup`), never from the facts and never per request.

**Built in the background, read with no query.** Every serving process
rebuilds the board every :data:`REFRESH_SECONDS` on a scheduler of its own
(:func:`install_perf_board` — every process routes, so every process reads;
one query per rebuild) and publishes it as a NEW source with a raised
process-wide generation. A request thread keeps its own copy of the table in
a native thread slot (:mod:`hyperdjango.threadstate`, scaling rule 2): per
request it compares the process's generation integer with its copy's, and
on a change copies the new source once — every number re-made on the thread
(``+ 0``), so no request reads an object another thread reads (scaling rules
6–7). An old source is an ordinary object, freed when no thread still holds
it — never pinned, so a board that is rebuilt forever does not grow the
process.

**Stale falls back to price.** A board older than :data:`STALE_AFTER` (the
job stopped, the database is down, the process just started and its first
build failed) answers no deployment at all: every performance key is
``None``, a latency or throughput sort orders by price, nothing is demoted
and no circuit is open — and ``hyperdjango_marketplace_perf_board_stale_total``
counts the requests that read it so.

**The health circuit** is derived from the same cells (no writes):
``open`` when the last :data:`CIRCUIT_ERROR_WINDOW` shows an error rate of at
least :data:`CIRCUIT_ERROR_RATE` over at least :data:`CIRCUIT_MIN_ATTEMPTS`
attempts, or when the minute cells of the last :data:`STREAK_WINDOW` hold at
least :data:`CIRCUIT_STREAK` connect / upstream-5xx failures and no success
(the cells do not order attempts; "that many failures and not one success in
between" is the streak they can prove) — either way only when the failing
cells' traffic comes from at least :data:`CIRCUIT_MIN_ORGS` distinct customer
organizations. One customer can provoke an upstream 5xx (a context the
deployment chokes on, a parameter it crashes on); without that floor a rival
could open a quiet deployment's circuit — demoting it for every customer —
with five requests, again and again. The floor is the approximation the
cells allow: a minute cell's organizations are everyone with traffic in it,
so a cell where one customer failed and another succeeded counts both. That
matters only to the error-rate branch, whose 50 % over 20 attempts already
takes more than a few provoked failures; the streak branch counts only
cells with no success at all, so every organization it counts failed.
Chosen over weighting failures by traffic share, which the cells cannot
compute per organization. ``half_open`` once
:data:`HALF_OPEN_AFTER` has passed since the end of the newest failing cell —
the pipeline then lets one selection in :data:`HALF_OPEN_ONE_IN` through as a
probe; ``closed`` once newer cells no longer meet either condition. An open
circuit demotes; it never excludes (the last resort stays).

**Gauges** (:func:`sample_board_gauges`, once per telemetry drain tick):
``hyperdjango_marketplace_perf_board_age_seconds`` and
``hyperdjango_marketplace_circuits_open`` (a count, never which) — a detail
of ``hyper doctor``'s ``marketplace.perf_board_stale`` when a scrape is
there. The check itself answers from the database: it builds the board from
the cells as every process does, and reads the refresh failures every
process records (:func:`refresh_or_record`: a
:class:`~services.marketplace.models.WriterDrop` under
:data:`PERF_BOARD_LEDGER`, at most one per :data:`FAILURE_REPORT_EVERY`).

**Audiences.** Each build decides, per deployment, who may be shown its
percentiles — through the disclosure authority
(:meth:`~services.marketplace.analytics_disclosure.KAnonymity.percentile_audience`,
over the distinct customer organizations and the requests its numbers come
from) — and the decision travels with the summary into every thread's copy
(:attr:`PerfSummary.audience`: nobody, anybody, or anybody but the ``k``
organizations the numbers describe). The router ranks each customer on what
it may be shown: a deployment whose percentiles are withheld from it is, for
its request, unmeasured — never demoted by a threshold, sorted as unknown —
so its thresholds, its sorts and explain cannot bisect them. The health
circuit is kept for everyone: a coarse routing-safety state, not a number a
reader can move a threshold against.

Percentiles: time to first token ``pX`` is the X-th percentile (lower is
better); throughput ``pX`` is the tail the policy language means — the rate
X % of attempts reach or beat, the ``(100 − X)``-th percentile (higher is
better).

Usage:
    front = perf_front()                       # this thread's copy, no query
    summary = front.summary(deployment_id)     # None: nothing measured / stale
"""

import math
import os
import socket
import threading
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from fractions import Fraction
from time import monotonic

from hyperdjango import HyperApp
from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.enums import Enum
from hyperdjango.immortal import immortal, pin_class
from hyperdjango.logging import logger
from hyperdjango.sketch import LATENCY_US, TPS_MILLI, ExpHistogram
from hyperdjango.tasks import TaskQueue, TaskScheduler, task
from hyperdjango.telemetry.metrics import Counter, Gauge, register_sampler
from hyperdjango.threadstate import read_thread_slot, thread_slot, write_thread_slot
from services.marketplace.analytics_disclosure import (
    EVERYONE,
    NOBODY,
    KAnonymity,
    PercentileAudience,
)
from services.marketplace.models import (
    ORGS_SATURATE,
    ErrorClass,
    Grain,
    PerfRollup,
    RollupBucket,
    WriterDrop,
)

PERF_WINDOW = timedelta(minutes=30)
"""How far back the board's percentiles reach."""

REFRESH_SECONDS = 15.0
"""How often every process rebuilds its board."""

STALE_AFTER = 120.0
"""How old (seconds, this process's monotonic clock) a board may be before
the pipeline reads it as no board at all."""

CIRCUIT_ERROR_WINDOW = timedelta(minutes=2)
CIRCUIT_MIN_ATTEMPTS = 20
CIRCUIT_ERROR_RATE = Fraction(1, 2)
STREAK_WINDOW = timedelta(seconds=60)
CIRCUIT_STREAK = 5
HALF_OPEN_AFTER = timedelta(seconds=30)
HALF_OPEN_ONE_IN = 10
CIRCUIT_MIN_ORGS = 2
"""The fewest distinct customer organizations whose failing traffic may open
a circuit (module docstring)."""

PERF_BOARD_LEDGER = "marketplace.perf_board"
"""What a process's refresh failures are recorded under
(:class:`~services.marketplace.models.WriterDrop`)."""

FAILURE_REPORT_EVERY = 60.0
"""The least time (seconds, monotonic) between two failure records of one
process."""

MINUTE = timedelta(minutes=1)

STREAK_CLASSES: tuple[str, ...] = (
    ErrorClass.CONNECT.value,
    ErrorClass.UPSTREAM_5XX.value,
)
"""The error classes a streak of failures counts: the deployment could not
be reached or failed outright — never the customer's 4xx or a cancel."""

PERCENTILES: tuple[int, ...] = (50, 75, 90, 99)
_LATENCY_Q: tuple[Fraction, ...] = tuple(Fraction(p, 100) for p in PERCENTILES)
_TAIL_Q: tuple[Fraction, ...] = tuple(Fraction(100 - p, 100) for p in PERCENTILES)

PERF_BOARD_STALE = Counter(
    "hyperdjango_marketplace_perf_board_stale_total",
    "Routing decisions that read a perf board older than its stale bound "
    "(performance keys read as unknown: sorted by price, nothing demoted).",
)
PERF_BOARD_AGE = Gauge(
    "hyperdjango_marketplace_perf_board_age_seconds",
    "Whole seconds since this process last built its perf board (-1: never "
    "built); past the stale bound the router reads no performance at all.",
)
CIRCUITS_OPEN = Gauge(
    "hyperdjango_marketplace_circuits_open",
    "Deployments whose health circuit this process's perf board holds open "
    "(a count, never which).",
)


class Circuit(Enum):
    """A deployment's health as the board derives it."""

    CLOSED = "closed"
    HALF_OPEN = "half_open"
    OPEN = "open"


@dataclass(frozen=True, slots=True)
class PerfSummary:
    """One deployment on the board: time to first token (µs) and output
    throughput (tokens per second × 1000) at :data:`PERCENTILES` — ``None``
    where nothing was measured — its attempts and error rate over the
    window, its circuit, and who may be shown (and so routed on) its
    percentiles."""

    ttft_us: tuple[int | None, ...]
    tps_milli: tuple[int | None, ...]
    attempts: int
    error_rate: float | None
    circuit: Circuit
    audience: PercentileAudience

    @property
    def ttft_p50_us(self) -> int | None:
        return self.ttft_us[0]

    @property
    def tps_p50_milli(self) -> int | None:
        return self.tps_milli[0]


@dataclass(frozen=True, slots=True)
class BoardSource:
    """One build of the board: when (wall clock), every deployment's
    summary — what a thread copies its own table from — and the end of the
    newest cell it read (``None``: none; what the doctor reports)."""

    built_at: datetime
    entries: tuple[tuple[int, PerfSummary], ...]
    newest_cell_end: datetime | None = None


@dataclass(slots=True)
class _Cells:
    """What one deployment's cells add up to while a board is built."""

    ttft: ExpHistogram = field(default_factory=lambda: ExpHistogram(LATENCY_US))
    tps: ExpHistogram = field(default_factory=lambda: ExpHistogram(TPS_MILLI))
    attempts: int = 0
    failed: int = 0
    recent_attempts: int = 0
    recent_failed: int = 0
    streak_failures: int = 0
    streak_successes: int = 0
    newest_failure_end: datetime | None = None
    requests: int = 0
    orgs: set[int] = field(default_factory=set)
    # The organizations of each window's failing cells (only whether they
    # reach CIRCUIT_MIN_ORGS is read, so they stop growing there).
    recent_failing_orgs: set[int] = field(default_factory=set)
    streak_failing_orgs: set[int] = field(default_factory=set)


def _add_orgs(into: set[int], orgs: Iterable[int]) -> None:
    for org in orgs:
        if len(into) >= CIRCUIT_MIN_ORGS:
            return
        into.add(org)


def _circuit(cells: _Cells, now: datetime) -> Circuit:
    tripped = (
        cells.recent_attempts >= CIRCUIT_MIN_ATTEMPTS
        and Fraction(cells.recent_failed, cells.recent_attempts) >= CIRCUIT_ERROR_RATE
        and len(cells.recent_failing_orgs) >= CIRCUIT_MIN_ORGS
    ) or (
        cells.streak_failures >= CIRCUIT_STREAK
        and cells.streak_successes == 0
        and len(cells.streak_failing_orgs) >= CIRCUIT_MIN_ORGS
    )
    if not tripped:
        return Circuit.CLOSED
    end = cells.newest_failure_end
    if end is not None and now - end >= HALF_OPEN_AFTER:
        return Circuit.HALF_OPEN
    return Circuit.OPEN


def build_board(
    rows: Iterable[PerfRollup], now: datetime, k: KAnonymity
) -> BoardSource:
    """The board over ``rows`` — ``market``-grain minute cells of the last
    :data:`PERF_WINDOW` — as of ``now``, each deployment's audience decided
    under ``k``. Pure."""
    by_deployment: dict[int, _Cells] = {}
    newest: datetime | None = None
    recent_from = now - CIRCUIT_ERROR_WINDOW
    streak_from = now - STREAK_WINDOW
    for row in rows:
        deployment_id = row.deployment_id
        if deployment_id is None:
            continue
        cells = by_deployment.get(deployment_id)
        if cells is None:
            cells = by_deployment[deployment_id] = _Cells()
        if row.h_ttft is not None:
            cells.ttft.merge(row.h_ttft)
        if row.h_tps is not None:
            cells.tps.merge(row.h_tps)
        cells.attempts += row.attempts
        cells.failed += row.failed
        cells.requests += row.requests
        if len(cells.orgs) < ORGS_SATURATE:
            cells.orgs.update(row.orgs)
        end = row.bucket_start + MINUTE
        if newest is None or end > newest:
            newest = end
        if end > recent_from:
            cells.recent_attempts += row.attempts
            cells.recent_failed += row.failed
            if row.failed:
                _add_orgs(cells.recent_failing_orgs, row.orgs)
        streaked = sum(row.errors_by_class.get(code, 0) for code in STREAK_CLASSES)
        if end > streak_from:
            cells.streak_failures += streaked
            cells.streak_successes += row.succeeded
            if streaked:
                _add_orgs(cells.streak_failing_orgs, row.orgs)
        if (row.failed or streaked) and (
            cells.newest_failure_end is None or end > cells.newest_failure_end
        ):
            cells.newest_failure_end = end
    entries = tuple(
        (
            deployment_id,
            PerfSummary(
                tuple(cells.ttft.quantile(q) for q in _LATENCY_Q),
                tuple(cells.tps.quantile(q) for q in _TAIL_Q),
                cells.attempts,
                None if not cells.attempts else cells.failed / cells.attempts,
                _circuit(cells, now),
                k.percentile_audience(cells.orgs, cells.requests),
            ),
        )
        for deployment_id, cells in sorted(by_deployment.items())
    )
    return BoardSource(now, entries, newest)


# ── The process's board and each thread's copy ──────────────────────────────


@dataclass(slots=True, eq=False)
class _Published:
    """The process's newest board: its generation (raised per publish) and
    source, and when it was built on this process's monotonic clock."""

    generation: int = 0
    source: BoardSource | None = None
    built_monotonic: float = -math.inf
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def publish(self, source: BoardSource, built_monotonic: float) -> int:
        """Make ``source`` the process's board; its generation."""
        with self._lock:
            self.source = source
            self.built_monotonic = built_monotonic
            # Read by every request of every thread: the one number a
            # request touches of the process's board.
            self.generation = immortal(self.generation + 1)
            return self.generation

    def newest(self) -> tuple[BoardSource | None, float]:
        """The newest source and when it was built (monotonic)."""
        with self._lock:
            return self.source, self.built_monotonic


_BOARD = immortal(_Published())
"""The process's board (module-level, read by every request)."""


@dataclass(slots=True, eq=False)
class PerfFront:
    """One thread's copy of the board: the generation it was copied at, its
    own table and the monotonic instant it goes stale."""

    generation: int
    table: dict[int, PerfSummary]
    stale_monotonic: float

    def summary(self, deployment_id: int | None) -> PerfSummary | None:
        """The deployment's summary, ``None`` when it has none."""
        if deployment_id is None:
            return None
        return self.table.get(deployment_id)


def _own_ints(values: tuple[int | None, ...]) -> tuple[int | None, ...]:
    return tuple(None if v is None else v + 0 for v in values)


def _own_audience(audience: PercentileAudience) -> PercentileAudience:
    """``audience`` as this thread reads it: the pinned "everyone" and
    "nobody", or a set of its own (at most ``k`` organizations, copied once
    per generation)."""
    if not audience.anyone:
        return NOBODY
    if not audience.except_orgs:
        return EVERYONE
    return PercentileAudience(True, frozenset(o + 0 for o in audience.except_orgs))


def _own(summary: PerfSummary) -> PerfSummary:
    """``summary`` re-made on this thread: every number a new object."""
    rate = summary.error_rate
    return PerfSummary(
        _own_ints(summary.ttft_us),
        _own_ints(summary.tps_milli),
        summary.attempts + 0,
        None if rate is None else rate + 0.0,
        summary.circuit,
        _own_audience(summary.audience),
    )


_FRONT_SLOT: int = thread_slot("marketplace.perf_board")


def _copy_front(generation: int) -> PerfFront:
    source = _BOARD.source
    built = _BOARD.built_monotonic
    table: dict[int, PerfSummary] = {}
    if source is not None:
        for deployment_id, summary in source.entries:
            table[deployment_id + 0] = _own(summary)
    return PerfFront(generation + 0, table, built + STALE_AFTER)


def perf_front() -> PerfFront:
    """This thread's copy of the process's board — copied once per
    generation, otherwise one slot read and one integer compare."""
    front = read_thread_slot(_FRONT_SLOT)
    generation = _BOARD.generation
    if front is None or front.generation != generation:
        front = _copy_front(generation)
        write_thread_slot(_FRONT_SLOT, front)
    return front


def board_state() -> tuple[float, int]:
    """The process's board as the gauges report it: its age in seconds on
    this process's monotonic clock (infinite: never built) and how many
    deployments' circuits it holds open."""
    source, built = _BOARD.newest()
    if source is None:
        return math.inf, 0
    opened = sum(1 for _d, s in source.entries if s.circuit is Circuit.OPEN)
    return monotonic() - built, opened


def sample_board_gauges() -> None:
    """The perf board's gauges, once per telemetry drain tick."""
    age, opened = board_state()
    # Whole seconds: a gauge is an integer, and the stale bound is 120 s.
    PERF_BOARD_AGE.set(-1 if math.isinf(age) else int(age))
    CIRCUITS_OPEN.set(opened)


register_sampler(sample_board_gauges)


def publish_board(source: BoardSource, *, built_monotonic: float | None = None) -> int:
    """Publish ``source`` as the process's board (a rebuild; a test seeding
    one). ``built_monotonic`` defaults to now."""
    return _BOARD.publish(
        source, monotonic() if built_monotonic is None else built_monotonic
    )


# Only the columns the board reads: a market cell carries money and a dozen
# sketches the board has no use for.
_BOARD_COLUMNS: tuple[str, ...] = (
    "deployment_id",
    "bucket_start",
    "attempts",
    "requests",
    "orgs",
    "succeeded",
    "failed",
    "errors_by_class",
    "h_ttft",
    "h_tps",
)


async def read_board(db: Database, now: datetime | None = None) -> BoardSource:
    """Build the board from the ``market`` minute cells of the last
    :data:`PERF_WINDOW` — one query — under the disclosure thresholds in
    force."""
    at = utc_now() if now is None else now
    rows = (
        await PerfRollup.objects.using(db)
        .filter(
            grain=Grain.MARKET,
            bucket=RollupBucket.MINUTE,
            bucket_start__gte=at - PERF_WINDOW,
            deployment_id__isnull=False,
            probe=False,
        )
        .only(*_BOARD_COLUMNS)
        .all()
    )
    return build_board(rows, at, KAnonymity.from_settings())


async def refresh_board(db: Database) -> int:
    """Rebuild and publish this process's board; its new generation."""
    return publish_board(await read_board(db))


_HOST = socket.gethostname()[:255]


@dataclass(slots=True, eq=False)
class RefreshFailures:
    """One process's perf board refreshes that failed and are not recorded
    yet: how many, the first and last instants, the last error's class, and
    when this process last recorded any (monotonic)."""

    count: int = 0
    first_at: datetime | None = None
    last_at: datetime | None = None
    error: str = ""
    reported_monotonic: float = -math.inf
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def failed(self, exc: BaseException, at: datetime) -> None:
        """Count one failed refresh."""
        with self._lock:
            self.count += 1
            if self.first_at is None:
                self.first_at = at
            self.last_at = at
            self.error = type(exc).__name__[:64]

    def due(self, now_monotonic: float) -> WriterDrop | None:
        """The record to write now — failures pending and none written in
        the last :data:`FAILURE_REPORT_EVERY` — or ``None``."""
        with self._lock:
            if (
                self.count == 0
                or self.first_at is None
                or self.last_at is None
                or now_monotonic - self.reported_monotonic < FAILURE_REPORT_EVERY
            ):
                return None
            return WriterDrop(
                ledger=PERF_BOARD_LEDGER,
                rows=self.count,
                first_dropped_at=self.first_at,
                last_dropped_at=self.last_at,
                host=_HOST,
                pid=os.getpid(),
                error=self.error,
            )

    def recorded(self, drop: WriterDrop, now_monotonic: float) -> None:
        """``drop`` is written: forget the failures it covered."""
        with self._lock:
            self.count = max(0, self.count - drop.rows)
            self.reported_monotonic = now_monotonic
            if self.count == 0:
                self.first_at = None
                self.last_at = None
                self.error = ""


async def record_refresh_failures(
    failures: RefreshFailures, db: Database, now_monotonic: float | None = None
) -> bool:
    """Write ``failures``' pending record when one is due; whether one was
    written. A write the database refuses too is tried again next tick:
    the failures are kept until a record of them is written."""
    at = monotonic() if now_monotonic is None else now_monotonic
    drop = failures.due(at)
    if drop is None:
        return False
    try:
        await drop.save(db=db)
    # blind-except: still refused: kept, written on a later tick
    except Exception as exc:
        logger.warning(
            "perf board refresh failures not recorded yet ({err})",
            err=type(exc).__name__,
        )
        return False
    failures.recorded(drop, at)
    return True


async def refresh_or_record(db: Database, failures: RefreshFailures) -> bool:
    """One refresh tick: rebuild and publish the board, or count the
    failure (logged, never raised — the next tick tries again); then write
    the pending failure record when one is due. Whether the board was
    rebuilt."""
    try:
        await refresh_board(db)
        rebuilt = True
    except Exception as exc:  # blind-except: counted and recorded: the doctor reads it
        failures.failed(exc, utc_now())
        logger.error("perf board refresh failed ({err})", err=type(exc).__name__)
        rebuilt = False
    await record_refresh_failures(failures, db)
    return rebuilt


def install_perf_board(app: HyperApp, db: Database) -> None:
    """Build the board at startup and every :data:`REFRESH_SECONDS` after,
    in THIS process (a per-process scheduler of its own — every process
    routes, so every process keeps a board), started and stopped with
    ``app``. A refresh that fails is recorded (:func:`refresh_or_record`),
    never raised."""
    queue = TaskQueue(workers=1, per_process=True)
    scheduler = TaskScheduler(queue, per_process=True)
    failures = RefreshFailures()

    async def perf_board_refresh() -> None:
        await refresh_or_record(db, failures)

    scheduler.add(
        task(perf_board_refresh, queue=queue),
        every_seconds=REFRESH_SECONDS,
        tenant=None,
        name="marketplace.perf_board_refresh",
        max_active_runs=1,
    )

    app.add_health_check("perf_board_scheduler", scheduler.is_running)

    @app.on_startup
    async def _start_perf_board() -> None:
        await refresh_or_record(db, failures)
        scheduler.start()


for _cls in (PerfSummary, PerfFront, BoardSource, _Published, RefreshFailures):
    pin_class(_cls)
pin_class(Circuit)
for _member in Circuit:
    immortal(_member)
