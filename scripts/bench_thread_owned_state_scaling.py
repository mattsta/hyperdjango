"""Thread scaling of the six per-thread state slots the platform reads per request.

Six hot paths kept their per-thread state behind a ``threading.local``: the
middleware timeline mirror, a ``Database``'s transaction depth, the per-request
profile mirror the query path checks, the native worker's event loop, the
tracer's trace-id byte pool, and a log handler's emit re-entrancy guard. The
primitive is banned because of its WRITE, which serializes process-wide on the
free-threaded build. Each of these paths runs at least once per request,
several of them once per query or once per span.

This harness measures each of those six reaches at 1, 8 and 24 threads, so a
change to where any of them keeps its state is judged on the property that
matters: aggregate throughput as threads arrive, which is the only place the
contention is visible at all. A single-thread microbenchmark cannot see it, and
neither can reasoning — ``bench_per_thread_primitives_scaling.py`` shows that
the replacement everyone reaches for, a module-level ``get_ident()`` table,
reads about six times SLOWER than the local it replaces unless it is reached
through something the thread already owns, or looked up once and held. Which of
these curves moves, and which way, is not predictable from the diff.

The curves, each the smallest slice of its path that reaches the state:

``tx_depth``           ``Database.in_transaction()`` with a transaction open —
                       what every query on a single-flow loop asks before it
                       decides whether to run inline.
``should_track_query`` ``database._should_track_query()`` — the per-query
                       gate that reads the profile slot.
``timeline``           ``get_current_timeline()`` with no instrumented stack in
                       the process — what an application that never asked for
                       the timeline pays, which is the default.
``timeline_in_request``  the same read from inside a request on an instrumented
                       stack — the once-per-middleware-span read, which the
                       request-scoped ContextVar answers.
``timeline_after_request``  the same read once the request has finished, which
                       only the thread's mirror can answer. At most once per
                       request, and the only reason the mirror exists.
``trace_id``           ``tracing._new_trace_id()`` — once per sampled root span.
``logger_emit``        ``Handler.emit`` on a per-thread handler and sink — once
                       per record; ``AccessLogMiddleware`` emits one per
                       request. Isolates the guard from the handler's lock.
``logger_emit_shared`` the same through ONE handler every thread shares, which
                       is the shape a configured application actually has. Its
                       per-handler lock is in the path in both directions, so
                       the delta is still the guard's.
``logger_emit_below_level``  the same shared handler handed a record BELOW its
                       level: the call, the two level reads, and the return.
                       The floor for reaching into a shared handler at all,
                       and what separates "the call is expensive" from "what
                       the call does is expensive".
``logger_handler_lock``  ``with handler._lock:`` on that shared handler, empty.
                       What one serialized critical section costs at width,
                       whatever the section holds.
``logger_handler_attr``  one read of the shared handler's ``sink`` attribute —
                       a reference count on an object every thread shares,
                       which is what each ``self.x`` in ``emit`` is.
``logger_sink_write``  the shared sink's own write, no handler and no lock:
                       the ceiling any ``emit`` through one sink can reach,
                       because whatever the sink keeps is shared too.
``logger_sink_write_locked``  the same write inside the handler's lock — the
                       critical section emission actually serializes on.
``coro_dispatch``      ``native._coro.run_handler_coro`` on a never-suspending
                       coroutine — the native dispatch path's loop lookup.

Median of alternating passes per point (``_scaling.measure_scaling``, three by
default, ``--repeats`` for more), against the machine's own no-shared-state
control so a loaded host is not mistaken for a regression.

ONE ``--compare`` table cannot decide a small delta here. Measured on this
platform, the same tree against itself moved a point by as much as -13% and
+25%, and even with five repeats per point a curve doing a hundred nanoseconds
of work lands a per cent or two either side of itself. So a verdict is read
across ROUNDS, not from one table: measure base and next alternately, several
times, nothing else running on the machine, and call a point moved only when
every round agrees on the direction.

    for r in a b c; do
      (cd ../base-tree && uv run python scripts/bench_thread_owned_state_scaling.py \
          --label "base_$r" --seconds 1.5 --repeats 5)
      cp ../base-tree/logs/thread_owned_state_scaling_base_$r.json logs/
      uv run python scripts/bench_thread_owned_state_scaling.py \
          --label "next_$r" --seconds 1.5 --repeats 5
    done
    uv run python scripts/bench_thread_owned_state_scaling.py \
        --compare-rounds base next --rounds a b c

Run ``--compare-rounds base base --rounds ...`` the same way first: identical
code against itself gives the band every other verdict is read against, and
without it a two per cent reading means nothing.

Usage:
    uv run python scripts/bench_thread_owned_state_scaling.py --label base
    uv run python scripts/bench_thread_owned_state_scaling.py --label next
    uv run python scripts/bench_thread_owned_state_scaling.py --compare base next

Writes ``logs/thread_owned_state_scaling_<label>.json`` and prints the table.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from _scaling import ScalingResult, measure_control, measure_scaling  # noqa: E402

from hyperdjango.database import Database, _should_track_query  # noqa: E402
from hyperdjango.logging._handler import Handler  # noqa: E402
from hyperdjango.logging._record import RecordLevel  # noqa: E402
from hyperdjango.native._coro import (  # noqa: E402
    close_all_thread_loops,
    run_handler_coro,
)
from hyperdjango.request import Request  # noqa: E402
from hyperdjango.standalone_middleware import (  # noqa: E402
    MiddlewareStack,
    MiddlewareTimeline,
    _current_timeline,
    get_current_timeline,
)
from hyperdjango.telemetry.tracing import _new_trace_id  # noqa: E402

LOGS = HERE.parent / "logs"
THREADS: tuple[int, ...] = (1, 8, 24)

# One Database shared by every thread, exactly as a served process has: the
# transaction depth is per instance AND per thread, and the shape under test is
# many threads reaching into one instance's per-thread state. Built through
# __new__ because opening a pool is not what is being measured and a live
# PostgreSQL round-trip would dominate every number here.
_DB = Database.__new__(Database)


@dataclass(slots=True)
class _CountingSink:
    """A sink that does nothing but exist, so ``emit`` is what is measured."""

    written: int = 0

    def write(self, message: str, record: object) -> None:
        self.written += 1

    def stop(self) -> None:
        return


def _record() -> dict[str, object]:
    return {
        "level": RecordLevel(name="INFO", no=20, icon=""),
        "message": "x",
        "_raw": True,
    }


def make_tx_depth(_index: int) -> Callable[[int], None]:
    """A transaction open on this thread, asked the question a query asks."""
    db = _DB
    db._tx_depth.depth = 1
    in_transaction = db.in_transaction

    def work(_i: int) -> None:
        in_transaction()

    return work


def make_should_track_query(_index: int) -> Callable[[int], None]:
    gate = _should_track_query

    def work(_i: int) -> None:
        gate()

    return work


def make_timeline(_index: int) -> Callable[[int], None]:
    current = get_current_timeline

    def work(_i: int) -> None:
        current()

    return work


async def _ok(request: object) -> str:
    return "ok"


def _serve_one_instrumented_request() -> None:
    """Arm the process and this thread exactly the way a served request does."""
    stack = MiddlewareStack(instrument=True)

    async def tag(request, call_next):
        return await call_next(request)

    stack.add(tag)
    asyncio.run(stack.wrap(_ok)(Request()))


def make_timeline_in_request(_index: int) -> Callable[[int], None]:
    """The per-span read: instrumented, and a request in flight on this thread."""
    _serve_one_instrumented_request()
    _current_timeline.set(MiddlewareTimeline())
    current = get_current_timeline

    def work(_i: int) -> None:
        current()

    return work


def make_timeline_after_request(_index: int) -> Callable[[int], None]:
    """The post-request read: instrumented, no request in flight, so the answer
    can only come from this thread's mirror."""
    _serve_one_instrumented_request()
    _current_timeline.set(None)
    current = get_current_timeline

    def work(_i: int) -> None:
        current()

    return work


def make_trace_id(_index: int) -> Callable[[int], None]:
    new_trace_id = _new_trace_id

    def work(_i: int) -> None:
        new_trace_id()

    return work


def make_logger_emit(_index: int) -> Callable[[int], None]:
    """One handler and one sink per thread, so no lock is shared."""
    handler = Handler(sink=_CountingSink(), level_no=0)
    record = _record()
    emit = handler.emit

    def work(_i: int) -> None:
        emit(record)

    return work


_SHARED_HANDLER = Handler(sink=_CountingSink(), level_no=0)

# A shared handler whose level is above every record below, so `emit` returns
# on its first comparison.
_ABOVE_RECORD_HANDLER = Handler(sink=_CountingSink(), level_no=100)


def make_logger_emit_shared(_index: int) -> Callable[[int], None]:
    """One handler for every thread — what a configured application has."""
    record = _record()
    emit = _SHARED_HANDLER.emit

    def work(_i: int) -> None:
        emit(record)

    return work


def make_logger_emit_below_level(_index: int) -> Callable[[int], None]:
    """The shared handler, handed a record it will not emit.

    ``emit`` returns on its first comparison, so this is the cost of reaching
    into a shared handler at all — the bound call and the two level reads —
    with nothing the handler does afterwards in it.
    """
    record = _record()
    record["level"] = RecordLevel(name="TRACE", no=5, icon="")
    emit = _ABOVE_RECORD_HANDLER.emit

    def work(_i: int) -> None:
        emit(record)

    return work


def make_logger_handler_lock(_index: int) -> Callable[[int], None]:
    """The shared handler's lock, taken and released around nothing."""
    lock = _SHARED_HANDLER._lock

    def work(_i: int) -> None:
        with lock:
            pass

    return work


def make_logger_handler_attr(_index: int) -> Callable[[int], None]:
    """One attribute read off the shared handler, the shape every ``self.x`` is."""
    handler = _SHARED_HANDLER

    def work(_i: int) -> None:
        handler.sink  # noqa: B018 — the read IS the measurement

    return work


def make_logger_sink_write(_index: int) -> Callable[[int], None]:
    """The shared sink's own write, with no handler and no lock around it.

    Whatever a sink keeps — a counter here, a file position and a byte count in
    a real one — is shared state its write touches, so this is the ceiling any
    shape of ``emit`` can reach through one shared sink however cheap the
    handler becomes.
    """
    sink = _SHARED_HANDLER.sink
    record = _record()

    def work(_i: int) -> None:
        sink.write("x\n", record)

    return work


def make_logger_sink_write_locked(_index: int) -> Callable[[int], None]:
    """The same write inside the handler's lock — the critical section itself."""
    sink = _SHARED_HANDLER.sink
    lock = _SHARED_HANDLER._lock
    record = _record()

    def work(_i: int) -> None:
        with lock:
            sink.write("x\n", record)

    return work


async def _nothing() -> int:
    return 1


def make_coro_dispatch(_index: int) -> Callable[[int], None]:
    run = run_handler_coro
    coro = _nothing

    def work(_i: int) -> None:
        run(coro())

    return work


_SUBJECTS: tuple[tuple[str, Callable[[int], Callable[[int], None]]], ...] = (
    ("tx_depth", make_tx_depth),
    ("should_track_query", make_should_track_query),
    ("timeline", make_timeline),
    ("timeline_in_request", make_timeline_in_request),
    ("timeline_after_request", make_timeline_after_request),
    ("trace_id", make_trace_id),
    ("logger_emit", make_logger_emit),
    ("logger_emit_shared", make_logger_emit_shared),
    ("logger_emit_below_level", make_logger_emit_below_level),
    ("logger_handler_lock", make_logger_handler_lock),
    ("logger_handler_attr", make_logger_handler_attr),
    ("logger_sink_write", make_logger_sink_write),
    ("logger_sink_write_locked", make_logger_sink_write_locked),
    ("coro_dispatch", make_coro_dispatch),
)


@dataclass(frozen=True, slots=True)
class SubjectCurve:
    subject: str
    ops_per_sec: dict[int, float]
    ns_per_op: dict[int, float]
    speedup: dict[int, float]


@dataclass(frozen=True, slots=True)
class ScalingReport:
    label: str
    threads: tuple[int, ...]
    seconds: float
    control_speedup: dict[int, float]
    curves: tuple[SubjectCurve, ...]


def _curve(name: str, result: ScalingResult) -> SubjectCurve:
    ops = {p.threads: p.ops_per_sec for p in result.points}
    return SubjectCurve(
        subject=name,
        ops_per_sec=ops,
        ns_per_op={n: (n / v) * 1e9 for n, v in ops.items()},
        speedup={n: result.speedup_at(n) for n in ops},
    )


def measure(label: str, seconds: float, repeats: int) -> ScalingReport:
    control = measure_control(THREADS, seconds)
    curves = tuple(
        _curve(
            name, measure_scaling(make, THREADS, seconds, label=name, repeats=repeats)
        )
        for name, make in _SUBJECTS
    )
    # The coro curve leaves one event loop per worker thread. Close them here
    # rather than letting the interpreter finalize each loop out from under its
    # own already-collected self-pipe sockets at exit.
    close_all_thread_loops()
    return ScalingReport(
        label=label,
        threads=THREADS,
        seconds=seconds,
        control_speedup={n: control.speedup_at(n) for n in THREADS},
        curves=curves,
    )


def _print(report: ScalingReport) -> None:
    print(f"thread-owned state scaling — {report.label} ({report.seconds}s per point)")
    ctl = " ".join(f"{n}:{v:.2f}x" for n, v in report.control_speedup.items())
    print(f"  control (no shared state): {ctl}")
    for curve in report.curves:
        print(f"  {curve.subject}:")
        for n in report.threads:
            print(
                f"    {n:>2} threads  {curve.ops_per_sec[n]:>14,.0f} ops/s"
                f"  {curve.ns_per_op[n]:>8,.0f} ns/op  {curve.speedup[n]:.2f}x"
            )


def _load(label: str) -> dict[str, object]:
    return json.loads((LOGS / f"thread_owned_state_scaling_{label}.json").read_text())


def compare(before: str, after: str) -> int:
    a = _load(before)
    b = _load(after)
    worst = 0.0
    print(f"thread-owned state scaling — {before} → {after}")
    for ca, cb in zip(a["curves"], b["curves"], strict=True):
        print(f"  {ca['subject']}:")
        for n in map(str, a["threads"]):
            oa, ob = ca["ops_per_sec"][n], cb["ops_per_sec"][n]
            delta = (ob - oa) / oa * 100.0
            worst = min(worst, delta)
            print(
                f"    {int(n):>2} threads  {oa:>14,.0f} → {ob:>14,.0f} ops/s"
                f"  {delta:+.1f}%   speedup {ca['speedup'][n]:.2f}x → {cb['speedup'][n]:.2f}x"
            )
    print(f"  worst throughput delta: {worst:+.1f}%")
    return 0


def compare_rounds(before: str, after: str, rounds: list[str]) -> int:
    """The same comparison repeated, so a delta can be told from the machine.

    One ``--compare`` table cannot answer "is this a regression" on a curve
    whose run-to-run band is wider than the delta, and on this platform several
    of these curves have a band of twenty per cent or more. Run the pair
    several times, alternating trees, and read a point as MOVED only when every
    round agrees on the direction; a point whose deltas straddle zero is the
    machine talking. ``--compare-rounds base base <rounds>`` is the control:
    the same tree against itself gives the band the verdict is read against.
    """
    print(f"thread-owned state scaling — {before} → {after} over {len(rounds)} rounds")
    subjects = [c["subject"] for c in _load(f"{before}_{rounds[0]}")["curves"]]
    threads = [str(n) for n in _load(f"{before}_{rounds[0]}")["threads"]]
    consistent_losses: list[str] = []
    for index, subject in enumerate(subjects):
        print(f"  {subject}:")
        for n in threads:
            deltas: list[float] = []
            for rnd in rounds:
                ca = _load(f"{before}_{rnd}")["curves"][index]
                cb = _load(f"{after}_{rnd}")["curves"][index]
                oa, ob = ca["ops_per_sec"][n], cb["ops_per_sec"][n]
                deltas.append((ob - oa) / oa * 100.0)
            ordered = sorted(deltas)
            median = ordered[len(ordered) // 2]
            spread = " ".join(f"{d:+.1f}%" for d in deltas)
            verdict = "unresolved"
            if ordered[0] > 0:
                verdict = "FASTER"
            elif ordered[-1] < 0:
                verdict = "SLOWER"
                consistent_losses.append(
                    f"{subject} @{n} threads (median {median:+.1f}%)"
                )
            print(
                f"    {int(n):>2} threads  median {median:+7.1f}%   "
                f"[{spread}]  {verdict}"
            )
    if consistent_losses:
        print("  every round slower, so not the machine:")
        for loss in consistent_losses:
            print(f"    {loss}")
    else:
        print("  no point was slower in every round")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--label", default="next")
    parser.add_argument("--seconds", type=float, default=1.0)
    parser.add_argument(
        "--repeats",
        type=int,
        default=3,
        help=(
            "alternating passes per point, median taken. Raise it when a "
            "comparison has to resolve below the run-to-run band."
        ),
    )
    parser.add_argument("--compare", nargs=2, metavar=("BEFORE", "AFTER"))
    parser.add_argument(
        "--compare-rounds",
        nargs=2,
        metavar=("BEFORE", "AFTER"),
        help="compare <BEFORE>_<r> against <AFTER>_<r> for each --rounds value",
    )
    parser.add_argument("--rounds", nargs="+", default=["a", "b"])
    args = parser.parse_args()
    if args.compare_rounds:
        return compare_rounds(*args.compare_rounds, args.rounds)
    if args.compare:
        return compare(*args.compare)
    report = measure(args.label, args.seconds, args.repeats)
    _print(report)
    LOGS.mkdir(exist_ok=True)
    out = LOGS / f"thread_owned_state_scaling_{args.label}.json"
    out.write_text(json.dumps(asdict(report), indent=2, default=str))
    print(f"→ {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
