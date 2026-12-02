"""
Does a workload actually get faster with more threads?

On a free-threaded build that question has a counter-intuitive answer often
enough that guessing is useless. Touching ONE object shared between threads —
reading an attribute off a shared config, passing a shared handle, calling a
method on a shared service — costs a contended reference count, and measured
here, a single such touch per operation cuts aggregate throughput to 0.12x on
eight threads while pure computation scales 4.2x. The count barely matters:
eight shared touches measure 0.10x, almost the same as one. The budget for a
hot path is zero, not "few".

That makes scaling something to MEASURE per subsystem rather than reason about,
which is what this module is for. It is deliberately generic: templates found
the pattern first, but caches, rate limiters, connection pools and middleware
all have the same failure mode.

Two properties matter and are easy to get wrong, so they are built in rather
than left to callers:

**One workload per thread.** `make_work(index)` is called once per thread and
returns that thread's callable. Handing every thread the same closure means
each call loads one shared function object and touches its refcount, and any
name it reads from module scope does the same — so the harness contends more
than the code under test, and fast workloads look like they cannot scale. This
mistake produced three wrong conclusions before it was found.

**A calibrated batch.** The stop flag is shared, so checking it is itself a
contended touch. A fixed batch size cannot serve both a 100 µs render and a
100 ns call; the batch is timed and sized to about 5 ms of work.

Always gate a scaling assertion on `measure_control()`. A machine that is
loaded, thermally throttled, or short of cores cannot demonstrate parallelism,
and a test that cannot tell that apart from a regression will fail for the
wrong reason.

Validation infrastructure, not runtime platform code: nothing an application
serves calls this, so it ships with the tests and benchmarks that do rather
than in the wheel. It is the measurement core of `benchmarks.scaling`, whose
registry, runner and ledger turn one-off harnesses into a standing per-release
measurement; `scripts/_scaling.py` re-exports it so the harnesses and tests
that grew up around the module keep their import path. Exactly one
implementation, so a fix to it reaches everything.

Usage:

    from benchmarks.scaling.core import measure_control, measure_scaling

    def make_work(index: int):
        target = per_thread_thing(index)
        def work(_i: int) -> None:
            target.do_it()
        return work

    control = measure_control(threads=(1, 4), seconds=0.25)
    if control.speedup_at(4) >= 1.5:          # the machine CAN scale
        result = measure_scaling(make_work, threads=(1, 4), seconds=0.25)
        assert result.speedup_at(4) > 2.0
"""

import contextvars
import gc
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from time import perf_counter

# Work per batch between stop-flag checks. The flag is shared, so checking it
# is a contended touch; 5 ms makes that cost ~0.1% of the loop at any speed.
_BATCH_TARGET_SECONDS = 0.005
_MIN_BATCH = 32
_MAX_BATCH = 1 << 20

# Operations the control performs per call. Enough arithmetic to dominate call
# overhead, small enough that a point completes quickly.
_CONTROL_ITERATIONS = 200


class _MeasuredWorker(threading.Thread):
    """A measured worker thread, carrying the closers its ``make_work``
    registered with :func:`at_thread_end`.

    On the thread object, not in a ContextVar: every worker runs in an EMPTY
    context (see ``run_once``) because a serving thread has none, and a
    variable set there would put one entry in the map every ContextVar
    set/reset of the measured path rebuilds -- the harness measuring itself.
    The list is this thread's own; nothing else reads it.
    """

    def __init__(self, target: Callable[[int], None], index: int) -> None:
        super().__init__(target=target, args=(index,), context=contextvars.Context())
        self.closers: list[Callable[[], None]] = []


def at_thread_end(closer: Callable[[], None]) -> None:
    """Run ``closer`` on THIS worker thread when its point ends.

    For what a ``make_work`` opens that belongs to its thread -- an event
    loop above all. A loop closed from another thread after its owner exited,
    or never closed, is finalized by the collector in whatever order the
    cycle falls apart: its self-pipe sockets first, then ``__del__`` closing a
    selector over fd -1, printed as an ignored exception per loop per point.
    Closers run in reverse order of registration, after the measured loop
    (and after a failure), on the thread that registered them.
    """
    worker = threading.current_thread()
    if not isinstance(worker, _MeasuredWorker):
        raise RuntimeError(
            "at_thread_end() is for a make_work running on a measured worker "
            "thread; this thread is not one"
        )
    worker.closers.append(closer)


@dataclass(frozen=True, slots=True)
class ScalingPoint:
    """Aggregate throughput at one thread count."""

    threads: int
    operations: int
    seconds: float
    # Sum of whatever `collect` returned on each worker. Zero when unused.
    collected: float = 0.0
    # Cyclic collections during the window. Recorded always, because on a
    # free-threaded build every collection stops the world: one thread collects
    # and the rest park in `_PyThreadState_Attach` until it finishes. That cost
    # is invisible in a single-thread run and grows with the thread count, so
    # it is the first thing to rule out when threads scale worse than the same
    # work in separate processes — which each have their own collector and so
    # never stop one another.
    collections: int = 0

    @property
    def ops_per_sec(self) -> float:
        return self.operations / self.seconds if self.seconds > 0 else 0.0

    @property
    def ops_per_collection(self) -> float:
        """Operations between collections. Higher is better, infinite is best."""
        if self.collections <= 0:
            return float("inf")
        return self.operations / self.collections


@dataclass(frozen=True, slots=True)
class ScalingResult:
    """Throughput across thread counts, and what it says about scaling."""

    label: str
    points: tuple[ScalingPoint, ...] = field(default_factory=tuple)

    @property
    def baseline(self) -> float:
        """Single-thread throughput, the denominator for every speedup."""
        for point in self.points:
            if point.threads == 1:
                return point.ops_per_sec
        return 0.0

    def speedup_at(self, threads: int) -> float:
        """Aggregate throughput at `threads` relative to one thread.

        Above 1.0 means the extra threads added work. Below 1.0 means they
        took work away, which is what contention looks like.
        """
        base = self.baseline
        if base <= 0:
            return 0.0
        for point in self.points:
            if point.threads == threads:
                return point.ops_per_sec / base
        return 0.0

    def efficiency_at(self, threads: int) -> float:
        """Speedup per thread. 1.0 is linear scaling.

        On a machine with performance and efficiency cores this cannot reach
        1.0 however clean the code is, so prefer `speedup_at` for assertions.
        """
        return self.speedup_at(threads) / threads if threads > 0 else 0.0

    @property
    def best_speedup(self) -> float:
        return max((self.speedup_at(p.threads) for p in self.points), default=0.0)


def run_once(
    make_work: Callable[[int], Callable[[int], None]],
    threads: int,
    seconds: float,
    collect: Callable[[int], float] | None = None,
) -> ScalingPoint:
    """Run one workload per thread for `seconds`, counting operations.

    A single point. Callers wanting a curve should use `measure_scaling`, which
    repeats and takes medians; this is for benchmarks that arrange their own
    sweeps.

    `collect(index)` runs ON EACH WORKER after its loop, and the values are
    summed into `collected`. It exists because thread-local instrumentation
    cannot be read from the main thread: doing that reported the main thread's
    setup as if it were the workers' render activity, which is a fabricated
    number rather than a wrong one.

    Every worker's warm-up and calibration batch happens BEFORE the barrier, so
    the timed window excludes per-thread cold start. Including it charged more
    threads with more cold starts and biased the very comparison being made.
    """
    counts = [0] * threads
    collected = [0.0] * threads
    barrier = threading.Barrier(threads + 1)
    stop = threading.Event()
    collections_before = sum(stat["collections"] for stat in gc.get_stats())

    # A worker that raises — a workload fixture with a typo, a work() that
    # trips — must end the point with that exception on the main thread. A
    # thread that dies before the barrier would otherwise leave every other
    # party, the main thread included, waiting at it forever; one that dies in
    # the measured loop would leave a count of zero that reads as a result.
    failures: list[BaseException | None] = [None] * threads

    def runner(index: int) -> None:
        closers = workers[index].closers
        try:
            work = make_work(index)
            # Warm this thread's caches and size its batch BEFORE the barrier,
            # so neither lands inside the measured window.
            batch = _MIN_BATCH
            started = perf_counter()
            for _ in range(batch):
                work(index)
            span = perf_counter() - started
            if span > 0:
                batch = min(
                    max(int(_BATCH_TARGET_SECONDS / (span / batch)), _MIN_BATCH),
                    _MAX_BATCH,
                )
            barrier.wait()  # start together; startup and warm-up are not measured
            performed = 0
            # Every worker runs at least one batch after the barrier: a thread
            # the scheduler reaches only after the window closed would
            # otherwise report zero work for a workload that ran fine, and the
            # clock ends at the join, so its batch is inside the measurement.
            while True:
                for _ in range(batch):
                    work(index)
                performed += batch
                if stop.is_set():
                    break
            counts[index] = performed
            if collect is not None:
                collected[index] = collect(index)
        except threading.BrokenBarrierError:
            # Another worker failed and aborted the barrier; its exception is
            # the one to report, not this thread's wake-up.
            stop.set()
        except BaseException as exc:  # noqa: BLE001 — re-raised on the main thread below
            failures[index] = exc
            barrier.abort()
            stop.set()
        finally:
            # This thread's own resources, closed on this thread while every
            # object they reference is still alive.
            while closers:
                try:
                    closers.pop()()
                except BaseException as exc:  # noqa: BLE001 — re-raised on the main thread below
                    if failures[index] is None:
                        failures[index] = exc

    # Every worker starts in an EMPTY context of its own, because that is what
    # a serving thread has: the native server builds each worker's thread state
    # with PyThreadState_New, which carries no context, and the platform's own
    # task-queue workers are started with one (hyperdjango/tasks.py). A plain
    # Thread on the free-threaded build instead starts in a copy of the
    # context that started it, and a copy shares the starter's variable map.
    # The main thread's map holds ordinary objects every worker then shares —
    # decimal's current context and the warnings context, at least — and every
    # ContextVar.set/reset rebuilds the map's root node, taking and dropping a
    # reference on each of them: the per-request log-context set measured at
    # 15 % of the control in an inherited context and 120 % in an empty one.
    # A worker that inherited would measure the harness, not the path.
    workers = [_MeasuredWorker(runner, i) for i in range(threads)]
    for worker in workers:
        worker.start()
    try:
        barrier.wait()
    except threading.BrokenBarrierError:
        stop.set()
    started = perf_counter()
    while perf_counter() - started < seconds:
        stop.wait(0.005)
    stop.set()
    for worker in workers:
        worker.join()
    for failure in failures:
        if failure is not None:
            raise failure
    # Measured after the join: a thread finishes the batch it is in when the
    # flag is set, so its operations are counted against a window that ends
    # when the last one stops, not when the flag was raised. Ending the clock
    # early credited that overrun as free work, and the overrun grows with
    # thread count — inflating exactly the points under scrutiny.
    elapsed = perf_counter() - started
    after = sum(stat["collections"] for stat in gc.get_stats())
    return ScalingPoint(
        threads=threads,
        operations=sum(counts),
        seconds=elapsed,
        collected=sum(collected),
        collections=after - collections_before,
    )


def measure_scaling(
    make_work: Callable[[int], Callable[[int], None]],
    threads: tuple[int, ...] = (1, 2, 4),
    seconds: float = 0.25,
    label: str = "workload",
    repeats: int = 3,
    collect: Callable[[int], float] | None = None,
) -> ScalingResult:
    """Aggregate throughput at each thread count, as a median of repeats.

    `make_work(index)` is called ONCE PER THREAD and returns that thread's
    callable, which is invoked with its thread index. Give each thread its own
    targets, bound as locals in the returned closure — anything it reads from
    module scope is shared, and shared reads are what this measures.

    Two properties make the curve trustworthy, and a single ordered pass has
    neither:

    **Repeats with a median.** One sample per point reports noise as signal.
    Comparisons drawn from single samples flipped direction between runs here,
    which is a measurement that cannot support a conclusion.

    **Alternating direction.** Consecutive passes sweep the thread list
    forwards then backwards, so any effect that grows with elapsed time —
    clock ramp, allocator fragmentation, other load arriving — lands on the
    high thread counts in one pass and the low ones in the next, instead of
    always on the same end. Taking the median across passes then cancels it
    rather than reporting it as a property of thread count.
    """
    run_once(make_work, threads[0], seconds)  # discarded warm-up

    samples: dict[int, list[ScalingPoint]] = {n: [] for n in threads}
    for repeat in range(max(repeats, 1)):
        order = threads if repeat % 2 == 0 else tuple(reversed(threads))
        for n in order:
            samples[n].append(run_once(make_work, n, seconds, collect))

    points: list[ScalingPoint] = []
    for n in threads:
        taken = sorted(samples[n], key=lambda p: p.ops_per_sec)
        points.append(taken[len(taken) // 2])
    return ScalingResult(label=label, points=tuple(points))


def measure_control(
    threads: tuple[int, ...] = (1, 2, 4),
    seconds: float = 0.25,
) -> ScalingResult:
    """Scaling of a workload with no shared state — the machine's ceiling.

    Gate every scaling assertion on this. It answers "can this machine
    demonstrate parallelism right now", which a loaded CI runner, a throttled
    laptop or a two-core container cannot, and which is otherwise
    indistinguishable from the regression a test is looking for.
    """

    def make_work(_index: int) -> Callable[[int], None]:
        span = range(_CONTROL_ITERATIONS)

        def work(_i: int) -> None:
            total = 0
            for value in span:
                total += value * value
            if total < 0:  # keep the loop from being optimised away
                raise AssertionError

        return work

    return measure_scaling(make_work, threads, seconds, label="control")
