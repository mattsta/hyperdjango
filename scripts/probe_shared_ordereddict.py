"""Does a shared ``OrderedDict`` survive unlocked eviction from many threads?

The question behind the bounded-map primitive (``hyperdjango.boundedmap``):
several platform caches were an ``OrderedDict`` evicted with
``popitem(last=False)``, and two of them touched it from every request thread
without a lock around the whole of each operation —

``unlocked_fifo``   ``database._QUERY_KIND_CACHE`` as it was: ``get``, then on
                    a miss ``len`` / ``popitem(last=False)`` / ``__setitem__``,
                    from every query thread, no lock at all.
``query_kind``      ``database._query_kind_labels`` itself: the unlocked shape
                    above until the bounded-map change, a per-thread memo
                    (``ThreadBoundedMap``) since; ``final_size`` is the
                    largest thread's memo.
``lockfree_read``   ``templating._LRUCache`` as it is: ``get`` with no lock
                    while writers ``__setitem__`` / ``move_to_end`` /
                    ``popitem(last=False)`` under a lock the readers never
                    take.
``dict_fifo``       the same unlocked FIFO on a builtin ``dict`` evicted with
                    ``del d[next(iter(d))]`` — the comparison row: a builtin
                    dict's single operations each hold the dict's own critical
                    section.

An ``OrderedDict`` is a dict PLUS a linked list of nodes and an index array
kept in step with the dict's key table; one Python-level operation updates
both, and the probe asks whether another thread can see (or break) the two
out of step. Each shape runs its threads, collects every exception a thread
raised (type and first message), and then checks the structure it left
behind: the dict's size equals the linked list's length, every key the list
yields is found in the dict, reverse iteration is the forward order reversed,
and the whole map drains with ``popitem(last=False)`` to empty.

Usage:
    uv run python scripts/probe_shared_ordereddict.py
    uv run python scripts/probe_shared_ordereddict.py --threads 24 --ops 200000
    uv run python scripts/probe_shared_ordereddict.py --only unlocked_fifo

Writes ``logs/probe_shared_ordereddict.json`` and prints one line per shape.
Measured peak RSS: about 70 MB at the defaults (24 threads, short keys).
"""

from __future__ import annotations

import argparse
import json
import threading
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path

from hyperdjango import database

REPORT = Path("logs/probe_shared_ordereddict.json")


@dataclass(slots=True)
class ShapeResult:
    """What one shape's run left behind."""

    shape: str
    threads: int
    ops_per_thread: int
    exceptions: dict[str, int] = field(default_factory=dict)
    first_messages: dict[str, str] = field(default_factory=dict)
    structure_errors: list[str] = field(default_factory=list)
    final_size: int = 0

    @property
    def clean(self) -> bool:
        return not self.exceptions and not self.structure_errors


@dataclass(slots=True)
class _Errors:
    """Exceptions raised by worker threads, by type name."""

    lock: threading.Lock = field(default_factory=threading.Lock)
    counts: dict[str, int] = field(default_factory=dict)
    first: dict[str, str] = field(default_factory=dict)

    def record(self, exc: BaseException) -> None:
        name = type(exc).__name__
        with self.lock:
            self.counts[name] = self.counts.get(name, 0) + 1
            self.first.setdefault(name, str(exc)[:200])


def _run_threads(threads: int, body: Callable[[int], None], errors: _Errors) -> None:
    start = threading.Barrier(threads)

    def worker(index: int) -> None:
        start.wait()
        try:
            body(index)
        # blind-except: the probe's whole job is to record whatever a racing
        # structure raises, by type, rather than die on the first one.
        except BaseException as exc:
            errors.record(exc)

    pool = [threading.Thread(target=worker, args=(i,)) for i in range(threads)]
    for thread in pool:
        thread.start()
    for thread in pool:
        thread.join()


def _check_ordered(od: OrderedDict[str, int]) -> list[str]:
    """The structure an OrderedDict must keep, read after the threads stop."""
    problems: list[str] = []
    try:
        forward = list(od)
    # blind-except: a corrupted linked list can raise anything on iteration;
    # what it raised is the finding.
    except BaseException as exc:
        return [f"forward iteration raised {type(exc).__name__}: {exc}"]
    if len(forward) != len(od):
        problems.append(f"len(od)={len(od)} but the list yields {len(forward)} keys")
    if len(set(forward)) != len(forward):
        problems.append("the linked list yields a key twice")
    missing = [key for key in forward if key not in od]
    if missing:
        problems.append(f"{len(missing)} listed keys are not in the dict")
    try:
        backward = list(reversed(od))
    # blind-except: as above, for the reverse links.
    except BaseException as exc:
        problems.append(f"reverse iteration raised {type(exc).__name__}: {exc}")
    else:
        if backward != forward[::-1]:
            problems.append("reverse iteration is not the forward order reversed")
    drained = 0
    try:
        while od:
            od.popitem(last=False)
            drained += 1
    # blind-except: as above, for the drain.
    except BaseException as exc:
        problems.append(f"draining raised {type(exc).__name__} after {drained}: {exc}")
    return problems


def _check_dict(d: dict[str, int]) -> list[str]:
    problems: list[str] = []
    keys = list(d)
    if len(keys) != len(d):
        problems.append(f"len(d)={len(d)} but iteration yields {len(keys)} keys")
    return problems


def shape_unlocked_fifo(threads: int, ops: int, capacity: int) -> ShapeResult:
    od: OrderedDict[str, int] = OrderedDict()
    errors = _Errors()

    def body(index: int) -> None:
        keys = [f"t{index}-{i}" for i in range(ops)]
        for i, key in enumerate(keys):
            if od.get(key) is not None:
                continue
            if len(od) >= capacity:
                od.popitem(last=False)
            od[key] = i

    _run_threads(threads, body, errors)
    result = ShapeResult("unlocked_fifo", threads, ops, errors.counts, errors.first)
    result.final_size = len(od)
    result.structure_errors = _check_ordered(od)
    return result


def shape_query_kind(threads: int, ops: int, capacity: int) -> ShapeResult:
    """The platform function itself, with statements no two threads share, so
    nearly every call misses and evicts. ``capacity`` is unused: the
    function's own bound applies."""
    errors = _Errors()
    labels = database._query_kind_labels

    def body(index: int) -> None:
        statements = [f"SELECT {index} AS t, {i} AS n" for i in range(ops)]
        for statement in statements:
            if labels(statement) != ("select",):
                raise AssertionError(f"wrong label for {statement!r}")

    _run_threads(threads, body, errors)
    result = ShapeResult("query_kind", threads, ops, errors.counts, errors.first)
    sizes = database._QUERY_KINDS.sizes()
    bound = database._QUERY_KIND_CACHE_MAX
    result.final_size = max(sizes, default=0)
    over = [size for size in sizes if size > bound]
    if over:
        result.structure_errors.append(f"memos past their bound of {bound}: {over}")
    return result


def shape_lockfree_read(threads: int, ops: int, capacity: int) -> ShapeResult:
    od: OrderedDict[str, int] = OrderedDict()
    lock = threading.Lock()
    errors = _Errors()
    writers = max(1, threads // 4)

    def body(index: int) -> None:
        if index < writers:
            for i in range(ops):
                key = f"k{(index * ops + i) % (capacity * 4)}"
                with lock:
                    if key in od:
                        od.move_to_end(key)
                    od[key] = i
                    while len(od) > capacity:
                        od.popitem(last=False)
        else:
            for i in range(ops):
                od.get(f"k{i % (capacity * 4)}")

    _run_threads(threads, body, errors)
    result = ShapeResult("lockfree_read", threads, ops, errors.counts, errors.first)
    result.final_size = len(od)
    result.structure_errors = _check_ordered(od)
    return result


def shape_dict_fifo(threads: int, ops: int, capacity: int) -> ShapeResult:
    d: dict[str, int] = {}
    errors = _Errors()

    def body(index: int) -> None:
        keys = [f"t{index}-{i}" for i in range(ops)]
        for i, key in enumerate(keys):
            if d.get(key) is not None:
                continue
            if len(d) >= capacity:
                try:
                    del d[next(iter(d))]
                except (KeyError, StopIteration, RuntimeError) as exc:
                    # Another thread evicted the same front key (KeyError),
                    # emptied the map (StopIteration) or changed it under the
                    # iterator (RuntimeError): the eviction is lost and the
                    # map keeps the entry it meant to drop. Recorded by type.
                    errors.record(exc)
            d[key] = i

    _run_threads(threads, body, errors)
    result = ShapeResult("dict_fifo", threads, ops, errors.counts, errors.first)
    result.final_size = len(d)
    result.structure_errors = _check_dict(d)
    if len(d) > capacity + threads:
        result.structure_errors.append(
            f"bound lost: {len(d)} entries against a bound of {capacity}"
        )
    return result


def shape_dict_pop_front(threads: int, ops: int, capacity: int) -> ShapeResult:
    """``templating``'s resolved-path cache: a shared builtin dict, store then
    ``d.pop(next(iter(d)), None)`` past the bound, no lock. ``pop(..., None)``
    absorbs a lost race on the key; whatever ``next(iter(d))`` raises reaches
    the caller (a template lookup), so every exception here is one a render
    would have raised."""
    d: dict[str, int] = {}
    errors = _Errors()

    def body(index: int) -> None:
        keys = [f"t{index}-{i}" for i in range(ops)]
        for i, key in enumerate(keys):
            d[key] = i
            if len(d) > capacity:
                try:
                    d.pop(next(iter(d)), None)
                except (StopIteration, RuntimeError) as exc:
                    errors.record(exc)

    _run_threads(threads, body, errors)
    result = ShapeResult("dict_pop_front", threads, ops, errors.counts, errors.first)
    result.final_size = len(d)
    result.structure_errors = _check_dict(d)
    if len(d) > capacity + threads:
        result.structure_errors.append(
            f"bound lost: {len(d)} entries against a bound of {capacity}"
        )
    return result


SHAPES: dict[str, Callable[[int, int, int], ShapeResult]] = {
    "dict_pop_front": shape_dict_pop_front,
    "query_kind": shape_query_kind,
    "unlocked_fifo": shape_unlocked_fifo,
    "lockfree_read": shape_lockfree_read,
    "dict_fifo": shape_dict_fifo,
}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--threads", type=int, default=24)
    parser.add_argument("--ops", type=int, default=100_000)
    parser.add_argument("--capacity", type=int, default=16)
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--only", nargs="*", choices=sorted(SHAPES))
    args = parser.parse_args()
    names = args.only or list(SHAPES)
    results: list[ShapeResult] = []
    for round_index in range(args.rounds):
        for name in names:
            result = SHAPES[name](args.threads, args.ops, args.capacity)
            results.append(result)
            verdict = "clean" if result.clean else "BROKEN"
            print(
                f"round {round_index + 1} {name:14} {verdict:6} "
                f"exceptions={result.exceptions} "
                f"structure={result.structure_errors[:2]} "
                f"final_size={result.final_size}"
            )
            for kind, message in result.first_messages.items():
                print(f"    first {kind}: {message}")
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(
        json.dumps([asdict(r) | {"clean": r.clean} for r in results], indent=2) + "\n"
    )
    print(f"report: {REPORT}")
    return 0 if all(r.clean for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
