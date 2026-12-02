"""Which read path an in-process cache can afford at twenty-four threads.

``LocMemCache.get`` used to take the backend's mutex and call ``move_to_end``
on every hit, so the recency order it maintained was exact — and a structure
that writes on every READ cannot scale, because every thread that reads it is
serialised behind the one that is writing. The registry's matched pair
(``locmem_cache_get_shared`` against ``locmem_cache_get_own``) prices the
sharing; this file prices the ALTERNATIVES, so what replaced it was chosen by
measurement rather than by argument — and can be re-chosen the same way, which
is why the incumbent is still an arm here rather than a memory.

Every arm performs the identical work around the part under test — the same
namespaced key construction, the same two telemetry counters, the same stored
values, this thread's own copies of the key strings — so the only thing that
differs between two arms is the read discipline named in its description.

``locked_lru``   the shape this replaced: the backend's mutex held across the
                 lookup, exact LRU maintained by ``move_to_end`` on every hit,
                 and the telemetry label tuples built per call. Kept so the
                 comparison that chose the replacement can be re-run rather
                 than only read about.
``shipped``      whatever ``LocMemCache`` does today, measured through its own
                 public ``get``.
``shipped_own``  the same class, one backend per thread. The ceiling: what
                 remains is the reference count on the stored value, which
                 belongs to the value and no cache can remove.
``clock``        lock-free read with a per-entry reference bit (CLOCK /
                 second chance). Nothing is reordered on a read and the bit is
                 written only when it is not already set, so a hot entry's
                 steady state is a pure read. The hand sweeps on insert.
``clock_pinned`` the same candidate with the backend object and its map
                 pinned, which is what removes the two contended reference
                 counts every method call on a shared object pays before its
                 body runs.
``clock_all``    the same again with the two telemetry counters pinned, their
                 label tuples pre-built and pinned, and the key namespace
                 built from the settings values rather than read out of the
                 module-level memo the platform used to keep — every shared
                 singleton the read reached by name, removed. This is the arm
                 that showed removing the mutex alone leaves most of the cost
                 behind, and it is why the shipped read does all three.
``sampled``      lock-free read that promotes to most-recently-used on every
                 k-th hit, counted in a native thread slot. Approximate LRU:
                 the reordering survives, at 1/k of the rate.
``thread_l1``    a per-thread L1 dict in front of the shared backend — the
                 two-tier shape, measured in its most favourable form (the L1
                 is a plain dict in this thread's closure, with no TTL work
                 and no invalidation path at all).
``dict_floor``   a plain ``dict.get`` of the same values out of a dict every
                 thread shares: no key construction, no telemetry, no policy.
                 The floor a shared in-process cache is measured against.
``dict_floor_pinned``
                 the same shared dict with its values PINNED. Not a candidate
                 — an entry a bounded store may evict must stay an ordinary
                 object — but the diagnostic that says whether the shared dict
                 read or the reference count on the value handed back is what
                 caps a shared cache, and therefore whether anything is left
                 to win inside the backend.

The thread_l1 arm is measured for its number and not as a candidate: a
per-thread tier cannot see another thread's ``delete``, ``set`` or ``clear``,
so every invalidation the query cache performs would be invisible to twenty-
three of the twenty-four workers until their own copy aged out. It is in the
table so the cost of that correctness is on the record.

Usage:
    uv run python scripts/bench_locmem_read_shapes.py --label before
    uv run python scripts/bench_locmem_read_shapes.py --only clock sampled
    uv run python scripts/bench_locmem_read_shapes.py --compare before after

Writes ``logs/locmem_read_shapes_<label>.json`` and prints the table.
"""

from __future__ import annotations

import argparse
import itertools
import json
import sys
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from _scaling import ScalingResult, measure_control, measure_scaling  # noqa: E402

from hyperdjango.cache import (  # noqa: E402
    LOCMEM_BACKEND,
    OP_GET,
    LocMemCache,
    _cache_op_kinds,
    _cache_ops,
    make_cache_key,
)
from hyperdjango.conf import get_setting  # noqa: E402
from hyperdjango.immortal import immortal  # noqa: E402
from hyperdjango.native import _tls_get, _tls_set  # noqa: E402
from hyperdjango.threadstate import thread_slot  # noqa: E402
from hyperdjango.types import JSONValue  # noqa: E402

LOGS = HERE.parent / "logs"
THREADS: tuple[int, ...] = (1, 8, 24)

#: The same shape the registry rows use: a thousand keys, every read a hit.
KEY_COUNT = 1_000
CAPACITY = 4 * KEY_COUNT

KEYS: tuple[str, ...] = tuple(f"session:{n:05d}" for n in range(KEY_COUNT))
VALUES: tuple[JSONValue, ...] = tuple(
    {"id": n, "name": f"user-{n}", "roles": ["reader", "member"], "plan": "pro"}
    for n in range(KEY_COUNT)
)

#: How many hits between promotions in the ``sampled`` arm. Small enough that
#: the recency order still tracks the workload, large enough that the mutex is
#: taken on one read in sixty-four rather than on all of them.
PROMOTE_EVERY = 64

_SAMPLE_SLOT = thread_slot("bench_locmem_read_shapes.sample_counter")


def _own_keys() -> list[str]:
    """This thread's own copies of the key strings — same characters, own objects."""
    return ["".join([key[:1], key[1:]]) for key in KEYS]


# ── the incumbent this replaced: mutex + exact LRU ───────────────────────────


@dataclass(slots=True)
class LockedLRUCache:
    """The read path ``LocMemCache`` had before: a mutex and ``move_to_end``.

    Reproduced here rather than described, because a comparison that cannot be
    re-run is an anecdote. The one part that cannot be reproduced is the
    module-level namespace memo the old ``make_cache_key`` read, which has been
    replaced platform-wide; this arm therefore understates the incumbent's cost
    slightly, in the incumbent's favour.
    """

    max_size: int = CAPACITY
    _data: OrderedDict[str, tuple[JSONValue, float]] = field(
        default_factory=OrderedDict
    )
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def get(self, key: str, default: JSONValue = None) -> JSONValue:
        full_key = make_cache_key(key)
        outcome = "miss"
        result = default
        with self._lock:
            entry = self._data.get(full_key)
            if entry is not None:
                value, expires_at = entry
                if expires_at > 0 and time.time() > expires_at:
                    del self._data[full_key]
                    outcome = "expired"
                else:
                    self._data.move_to_end(full_key)
                    outcome = "hit"
                    result = value
        _cache_ops.inc_tuple((LOCMEM_BACKEND, outcome))
        _cache_op_kinds.inc_tuple((LOCMEM_BACKEND, OP_GET))
        return result

    def set(self, key: str, value: JSONValue, ttl: int | None = None) -> None:
        full_key = make_cache_key(key)
        with self._lock:
            self._data[full_key] = (
                value,
                time.time() + ttl if ttl is not None else 0.0,
            )
            self._data.move_to_end(full_key)
            while len(self._data) > self.max_size:
                self._data.popitem(last=False)


# ── candidate: CLOCK / second chance ─────────────────────────────────────────


@dataclass(slots=True)
class _ClockEntry:
    """One cached value, its expiry, and whether it has been read since the
    hand last passed it."""

    value: JSONValue
    expires_at: float
    referenced: bool = False


@dataclass(slots=True)
class ClockCache:
    """Lock-free reads; the recency signal is one bit per entry."""

    max_size: int = CAPACITY
    _data: dict[str, _ClockEntry] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def get(self, key: str, default: JSONValue = None) -> JSONValue:
        entry = self._data.get(make_cache_key(key))
        outcome = "miss"
        result = default
        if entry is not None:
            expires_at = entry.expires_at
            if expires_at and time.time() > expires_at:
                outcome = "expired"
            else:
                if not entry.referenced:
                    entry.referenced = True
                outcome = "hit"
                result = entry.value
        _cache_ops.inc_tuple((LOCMEM_BACKEND, outcome))
        _cache_op_kinds.inc_tuple((LOCMEM_BACKEND, OP_GET))
        return result

    def set(self, key: str, value: JSONValue, ttl: int | None = None) -> None:
        full_key = make_cache_key(key)
        entry = _ClockEntry(value, time.time() + ttl if ttl is not None else 0.0)
        with self._lock:
            self._data[full_key] = entry
            while len(self._data) > self.max_size:
                self._evict_one()

    def _evict_one(self) -> None:
        for _ in range(2):
            for victim, entry in list(self._data.items()):
                if entry.referenced:
                    entry.referenced = False
                    continue
                del self._data[victim]
                return
        self._data.pop(next(iter(self._data)), None)


# ── candidate: CLOCK with every module-level singleton pinned ────────────────
#
# Removing the mutex does not by itself make a read touch nothing shared. Three
# module-level singletons are reached by NAME on every read and each of them is
# an ordinary object whose reference count all twenty-four threads share: the
# two telemetry counter vectors, and the memoised key namespace. This arm pins
# what is process-lifetime (the counters, the label tuples they are handed) and
# builds the namespace from the settings values directly, so no shared memo is
# read at all, and says what the whole set is worth together.

_PINNED_OPS = immortal(
    _cache_ops.__class__(
        "bench_locmem_shapes_operations_total",
        "Bench-local copy of the cache read-outcome counter.",
        label_names=("backend", "result"),
    )
)
_PINNED_OP_KINDS = immortal(
    _cache_op_kinds.__class__(
        "bench_locmem_shapes_ops_total",
        "Bench-local copy of the cache operation-kind counter.",
        label_names=("backend", "op"),
    )
)
_PINNED_HIT = immortal((LOCMEM_BACKEND, "hit"))
_PINNED_MISS = immortal((LOCMEM_BACKEND, "miss"))
_PINNED_EXPIRED = immortal((LOCMEM_BACKEND, "expired"))
_PINNED_GET = immortal((LOCMEM_BACKEND, OP_GET))


def _unmemoised_cache_key(key: str) -> str:
    """The namespaced key, built from the settings values with no shared memo."""
    prefix = get_setting("CACHE_KEY_PREFIX")
    version = get_setting("CACHE_VERSION")
    if prefix:
        return f"{prefix}:v{version}:{key}"
    return f"v{version}:{key}"


@dataclass(slots=True)
class ClockAllCache:
    """The CLOCK read with every shared module-level touch removed."""

    max_size: int = CAPACITY
    _data: dict[str, _ClockEntry] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def get(self, key: str, default: JSONValue = None) -> JSONValue:
        entry = self._data.get(_unmemoised_cache_key(key))
        _PINNED_OP_KINDS.inc_tuple(_PINNED_GET)
        if entry is None:
            _PINNED_OPS.inc_tuple(_PINNED_MISS)
            return default
        expires_at = entry.expires_at
        if expires_at and time.time() > expires_at:
            _PINNED_OPS.inc_tuple(_PINNED_EXPIRED)
            return default
        if not entry.referenced:
            entry.referenced = True
        _PINNED_OPS.inc_tuple(_PINNED_HIT)
        return entry.value

    def set(self, key: str, value: JSONValue, ttl: int | None = None) -> None:
        full_key = _unmemoised_cache_key(key)
        entry = _ClockEntry(value, time.time() + ttl if ttl is not None else 0.0)
        with self._lock:
            self._data[full_key] = entry


# ── candidate: sampled promotion ─────────────────────────────────────────────


@dataclass(slots=True)
class SampledCache:
    """Lock-free reads; exact LRU order maintained on one read in ``PROMOTE_EVERY``."""

    max_size: int = CAPACITY
    _data: dict[str, tuple[JSONValue, float]] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def get(self, key: str, default: JSONValue = None) -> JSONValue:
        full_key = make_cache_key(key)
        entry = self._data.get(full_key)
        outcome = "miss"
        result = default
        if entry is not None:
            value, expires_at = entry
            if expires_at and time.time() > expires_at:
                outcome = "expired"
            else:
                outcome = "hit"
                result = value
                count = _tls_get(_SAMPLE_SLOT)
                count = 1 if count is None else count + 1
                if count >= PROMOTE_EVERY:
                    _tls_set(_SAMPLE_SLOT, 0)
                    with self._lock:
                        held = self._data.pop(full_key, None)
                        if held is not None:
                            self._data[full_key] = held
                else:
                    _tls_set(_SAMPLE_SLOT, count)
        _cache_ops.inc_tuple((LOCMEM_BACKEND, outcome))
        _cache_op_kinds.inc_tuple((LOCMEM_BACKEND, OP_GET))
        return result

    def set(self, key: str, value: JSONValue, ttl: int | None = None) -> None:
        full_key = make_cache_key(key)
        with self._lock:
            self._data[full_key] = (
                value,
                time.time() + ttl if ttl is not None else 0.0,
            )
            while len(self._data) > self.max_size:
                self._data.pop(next(iter(self._data)), None)


# ── the shared subjects, built once ──────────────────────────────────────────


def _filled[T](backend: T) -> T:
    for key, value in zip(KEYS, VALUES, strict=True):
        backend.set(key, value)  # type: ignore[attr-defined]
    return backend


SHIPPED = _filled(LocMemCache(max_size=CAPACITY))
LOCKED_LRU = _filled(LockedLRUCache())
CLOCK = _filled(ClockCache())
SAMPLED = _filled(SampledCache())
#: The same CLOCK candidate with the backend object and the map it holds
#: PINNED. A method call on a shared object increfs the receiver, and an
#: attribute load hands back the map the same way, so an unpinned backend puts
#: two contended reference counts on every read no matter how the read path
#: itself is written. Both are process-lifetime by construction — a cache
#: backend is built while the application is being configured and read until
#: the process exits — so this pair is eligible, and this arm says what it is
#: worth.
CLOCK_PINNED = _filled(ClockCache())
immortal(CLOCK_PINNED)
immortal(CLOCK_PINNED._data)
CLOCK_ALL = _filled(ClockAllCache())
immortal(CLOCK_ALL)
immortal(CLOCK_ALL._data)
PLAIN: dict[str, JSONValue] = {
    make_cache_key(key): value for key, value in zip(KEYS, VALUES, strict=True)
}
#: The same shared dict holding PINNED values. Pinning a cache entry is not a
#: thing any cache may do — an entry a bounded store can evict must stay
#: ordinary — so this arm is a diagnostic and not a candidate: it separates
#: "the shared dict read is the ceiling" from "the reference count on the
#: value handed back is the ceiling", which decides whether anything is left
#: to win inside the backend at all.
PINNED: dict[str, JSONValue] = {
    make_cache_key(key): immortal(value)
    for key, value in zip(KEYS, VALUES, strict=True)
}


def make_shipped(_index: int) -> Callable[[int], None]:
    cursor = itertools.cycle(_own_keys())
    backend = SHIPPED

    def work(_i: int) -> None:
        backend.get(next(cursor))

    return work


def make_locked_lru(_index: int) -> Callable[[int], None]:
    cursor = itertools.cycle(_own_keys())
    backend = LOCKED_LRU

    def work(_i: int) -> None:
        backend.get(next(cursor))

    return work


def make_shipped_own(_index: int) -> Callable[[int], None]:
    keys = _own_keys()
    backend = LocMemCache(max_size=CAPACITY)
    for key, value in zip(keys, VALUES, strict=True):
        backend.set(key, value)
    cursor = itertools.cycle(keys)

    def work(_i: int) -> None:
        backend.get(next(cursor))

    return work


def make_clock(_index: int) -> Callable[[int], None]:
    cursor = itertools.cycle(_own_keys())
    backend = CLOCK

    def work(_i: int) -> None:
        backend.get(next(cursor))

    return work


def make_clock_pinned(_index: int) -> Callable[[int], None]:
    cursor = itertools.cycle(_own_keys())
    backend = CLOCK_PINNED

    def work(_i: int) -> None:
        backend.get(next(cursor))

    return work


def make_clock_all(_index: int) -> Callable[[int], None]:
    cursor = itertools.cycle(_own_keys())
    backend = CLOCK_ALL

    def work(_i: int) -> None:
        backend.get(next(cursor))

    return work


def make_sampled(_index: int) -> Callable[[int], None]:
    cursor = itertools.cycle(_own_keys())
    backend = SAMPLED

    def work(_i: int) -> None:
        backend.get(next(cursor))

    return work


def make_thread_l1(_index: int) -> Callable[[int], None]:
    """The two-tier shape at its most favourable: the L1 never misses."""
    keys = _own_keys()
    level1: dict[str, JSONValue] = dict(zip(keys, VALUES, strict=True))
    cursor = itertools.cycle(keys)
    backend = SHIPPED

    def work(_i: int) -> None:
        key = next(cursor)
        if level1.get(key) is None:
            backend.get(key)

    return work


def make_dict_floor(_index: int) -> Callable[[int], None]:
    cursor = itertools.cycle([make_cache_key(key) for key in _own_keys()])
    store = PLAIN

    def work(_i: int) -> None:
        store.get(next(cursor))

    return work


def make_dict_floor_pinned(_index: int) -> Callable[[int], None]:
    cursor = itertools.cycle([make_cache_key(key) for key in _own_keys()])
    store = PINNED

    def work(_i: int) -> None:
        store.get(next(cursor))

    return work


_ARMS: tuple[tuple[str, Callable[[int], Callable[[int], None]]], ...] = (
    ("locked_lru", make_locked_lru),
    ("shipped", make_shipped),
    ("shipped_own", make_shipped_own),
    ("clock", make_clock),
    ("clock_pinned", make_clock_pinned),
    ("clock_all", make_clock_all),
    ("sampled", make_sampled),
    ("thread_l1", make_thread_l1),
    ("dict_floor", make_dict_floor),
    ("dict_floor_pinned", make_dict_floor_pinned),
)


@dataclass(frozen=True, slots=True)
class ArmCurve:
    arm: str
    ops_per_sec: dict[int, float]
    ns_per_op: dict[int, float]
    speedup: dict[int, float]


@dataclass(frozen=True, slots=True)
class ShapesReport:
    label: str
    threads: tuple[int, ...]
    seconds: float
    control_speedup: dict[int, float]
    curves: tuple[ArmCurve, ...]


def _curve(name: str, result: ScalingResult) -> ArmCurve:
    rates = {p.threads: p.ops_per_sec for p in result.points}
    return ArmCurve(
        arm=name,
        ops_per_sec=rates,
        ns_per_op={n: (n / v) * 1e9 for n, v in rates.items()},
        speedup={n: result.speedup_at(n) for n in rates},
    )


def measure(
    label: str, seconds: float, repeats: int, only: tuple[str, ...]
) -> ShapesReport:
    known = {name for name, _ in _ARMS}
    unknown = set(only) - known
    if unknown:
        raise SystemExit(f"--only names {sorted(unknown)}; known arms: {sorted(known)}")
    control = measure_control(THREADS, seconds)
    curves = tuple(
        _curve(
            name, measure_scaling(make, THREADS, seconds, label=name, repeats=repeats)
        )
        for name, make in _ARMS
        if not only or name in only
    )
    return ShapesReport(
        label=label,
        threads=THREADS,
        seconds=seconds,
        control_speedup={n: control.speedup_at(n) for n in THREADS},
        curves=curves,
    )


def _print(report: ShapesReport) -> None:
    print(f"locmem read shapes — {report.label} ({report.seconds}s per point)")
    ctl = " ".join(f"{n}:{v:.2f}x" for n, v in report.control_speedup.items())
    print(f"  control (no shared state): {ctl}")
    for curve in report.curves:
        print(f"  {curve.arm}:")
        for n in report.threads:
            fraction = (
                curve.speedup[n] / report.control_speedup[n] * 100.0
                if report.control_speedup[n]
                else 0.0
            )
            print(
                f"    {n:>2} threads  {curve.ops_per_sec[n]:>13,.0f} ops/s"
                f"  {curve.ns_per_op[n]:>9,.0f} ns/op  {curve.speedup[n]:.2f}x"
                f"  {fraction:>5.0f}% of control"
            )


def _load(label: str) -> dict[str, object]:
    return json.loads((LOGS / f"locmem_read_shapes_{label}.json").read_text())


def compare(before: str, after: str) -> int:
    a = _load(before)
    b = _load(after)
    print(f"locmem read shapes — {before} → {after}")
    worst = 0.0
    for ca, cb in zip(a["curves"], b["curves"], strict=True):
        print(f"  {ca['arm']}:")
        for n in map(str, a["threads"]):
            oa, ob = ca["ops_per_sec"][n], cb["ops_per_sec"][n]
            delta = (ob - oa) / oa * 100.0
            worst = min(worst, delta)
            print(
                f"    {int(n):>2} threads  {oa:>13,.0f} → {ob:>13,.0f} ops/s"
                f"  {delta:+.1f}%   speedup {ca['speedup'][n]:.2f}x"
                f" → {cb['speedup'][n]:.2f}x"
            )
    print(f"  worst throughput delta: {worst:+.1f}%")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--label", default="next")
    parser.add_argument("--seconds", type=float, default=1.0)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--compare", nargs=2, metavar=("BEFORE", "AFTER"))
    parser.add_argument("--only", nargs="*", default=[], metavar="ARM")
    args = parser.parse_args()
    if args.compare:
        return compare(*args.compare)
    report = measure(args.label, args.seconds, args.repeats, tuple(args.only))
    _print(report)
    LOGS.mkdir(exist_ok=True)
    out = LOGS / f"locmem_read_shapes_{args.label}.json"
    out.write_text(json.dumps(asdict(report), indent=2, default=str))
    print(f"→ {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
