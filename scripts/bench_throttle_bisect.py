#!/usr/bin/env python3
"""Where a REST throttle's per-request construction and check cost sits.

``benchmarks/scaling``'s ``rest_throttle_construct`` row builds one
``AnonRateThrottle()`` per operation, which is what ``check_throttles`` does
for every throttle class of every throttled request. That row read 2–17 % of
the machine's control at twenty-four threads. This program cuts the
construction and the check into the pieces they are made of and measures each
against the same control, so the piece that owns the ceiling is named rather
than guessed:

* ``alloc_plain`` / ``alloc_plain_pinned`` — an instance of an empty class
  defined here, its type ordinary and then pinned: the heap-type allocation
  reference on its own.
* ``alloc_throttle`` — ``object.__new__(AnonRateThrottle)``: allocating the
  throttle without running ``__init__``.
* ``init_body`` — ``SimpleRateThrottle.__init__`` run on an instance this
  thread owns, the constructor without the allocation.
* ``read_backend_class`` — ``SimpleRateThrottle._backend is None``, the shared
  class attribute the constructor tests on every call. Loading it hands the
  thread a reference to the one backend every thread shares.
* ``read_rate`` — ``inst.rate``, an instance read that falls through to the
  class string.
* ``parse_rate_owned`` / ``parse_rate_shared`` — ``_parse_rate`` over a rate
  string the thread owns, and over the class's own string.
* ``check_owned_key`` — ``allow_request`` on a pre-built throttle, each thread
  counting against its own client address: the in-memory backend's sharded
  check.
* ``full`` — ``AnonRateThrottle()``, the registry row's subject.
* ``full_pinned_class`` — the same through a pinned subclass: the fix shape.

The rule-based limiter's path test, the other half of the same finding
(``ratelimit_rule_match``):

* ``rule_fnmatch`` — ``fnmatch.fnmatch(path, "/api/v?/export/*")``, what
  ``_path_matches`` did per candidate rule: the ``functools.lru_cache`` in
  front of ``fnmatch``'s compiler is a critical section every call takes.
* ``rule_regex_unpinned`` / ``rule_regex_pinned`` — the pattern compiled once
  with ``fnmatch.translate``, ordinary and pinned.

Usage:
    uv run python scripts/bench_throttle_bisect.py
    uv run python scripts/bench_throttle_bisect.py --threads 1,8,24 --only full,init_body

Peak RSS: one interpreter, no fixtures, no database (not separately measured).
"""

import argparse
import dis
import fnmatch
import re
import sys
from collections.abc import Callable
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    # benchmarks/ ships only in a source checkout and is not installed.
    sys.path.insert(0, str(_ROOT))

from benchmarks.scaling.core import measure_control, measure_scaling  # noqa: E402
from benchmarks.scaling.workloads._fixtures import (  # noqa: E402
    drive_ready_coroutine,
    own_str,
)
from hyperdjango.immortal import immortal, pin_class  # noqa: E402
from hyperdjango.ratelimit import InMemoryRateLimitBackend  # noqa: E402
from hyperdjango.request import CaseInsensitiveDict, Request  # noqa: E402
from hyperdjango.rest import (  # noqa: E402
    AnonRateThrottle,
    SimpleRateThrottle,
    ViewSet,
    _parse_rate,
)


class _Plain:
    """An empty class nobody pins: the allocation reference and nothing else."""


class _PlainPinned:
    """The same empty class, pinned below."""


pin_class(_PlainPinned)


class _NoInit(AnonRateThrottle):
    """The throttle's class shape with a constructor that does nothing."""

    def __init__(self) -> None:
        pass


class _PinnedAnon(AnonRateThrottle):
    """``AnonRateThrottle`` behind a pinned subclass: the class-pin fix shape."""


pin_class(_PinnedAnon)


class _HolderPinnedValue:
    """A class attribute whose value is pinned, beside ``SimpleRateThrottle._backend``."""

    _backend: InMemoryRateLimitBackend | None = immortal(InMemoryRateLimitBackend())


class _View(ViewSet):
    """The view a throttle is checked against; the anonymous path never reads it."""


def make_alloc_plain(_index: int) -> Callable[[int], None]:
    cls = _Plain

    def work(_i: int) -> None:
        cls()

    return work


def make_alloc_plain_pinned(_index: int) -> Callable[[int], None]:
    cls = _PlainPinned

    def work(_i: int) -> None:
        cls()

    return work


def make_alloc_throttle(_index: int) -> Callable[[int], None]:
    new = object.__new__
    cls = AnonRateThrottle

    def work(_i: int) -> None:
        new(cls)

    return work


def make_alloc_plain_via_new(_index: int) -> Callable[[int], None]:
    new = object.__new__
    cls = _Plain

    def work(_i: int) -> None:
        new(cls)

    return work


def make_alloc_noinit(_index: int) -> Callable[[int], None]:
    cls = _NoInit

    def work(_i: int) -> None:
        cls()

    return work


def make_read_class_attr_pinned_value(_index: int) -> Callable[[int], None]:
    def work(_i: int) -> None:
        if _HolderPinnedValue._backend is None:
            raise AssertionError

    return work


def make_full_pinned_class(_index: int) -> Callable[[int], None]:
    build = _PinnedAnon

    def work(_i: int) -> None:
        build()

    return work


def make_init_body(_index: int) -> Callable[[int], None]:
    inst = AnonRateThrottle()
    init = SimpleRateThrottle.__init__

    def work(_i: int) -> None:
        init(inst)

    return work


def make_read_backend_class(_index: int) -> Callable[[int], None]:
    AnonRateThrottle()  # the first construction creates the shared backend

    def work(_i: int) -> None:
        if SimpleRateThrottle._backend is None:
            raise AssertionError

    return work


def make_read_rate(_index: int) -> Callable[[int], None]:
    inst = AnonRateThrottle()

    def work(_i: int) -> None:
        inst.rate  # noqa: B018 — the read is the measurement

    return work


def make_parse_rate_owned(_index: int) -> Callable[[int], None]:
    rate = own_str("100/hour")

    def work(_i: int) -> None:
        _parse_rate(rate)

    return work


def make_parse_rate_shared(_index: int) -> Callable[[int], None]:
    def work(_i: int) -> None:
        _parse_rate(AnonRateThrottle.rate)

    return work


def make_check_owned_key(index: int) -> Callable[[int], None]:
    throttle = AnonRateThrottle()
    # A limit no run reaches, so every check takes the admitting branch.
    throttle._max_requests = 1 << 60
    request = Request(
        method=own_str("GET"),
        path=own_str("/books"),
        headers=CaseInsensitiveDict._adopt_lowercased({"host": own_str("x.test")}),
        query_string="",
        body=b"",
        path_params={},
        scope={"client": (own_str(f"10.0.{index // 250}.{index % 250}"), 0)},
    )
    view = _View()

    def work(_i: int) -> None:
        drive_ready_coroutine(throttle.allow_request(request, view))

    return work


_GLOB = "/api/v?/export/*"
_REGEX_UNPINNED = re.compile(fnmatch.translate(_GLOB))
_REGEX_PINNED = immortal(re.compile(fnmatch.translate(_GLOB) + ""))


def make_rule_fnmatch(_index: int) -> Callable[[int], None]:
    path = own_str("/api/v1/books/42")

    def work(_i: int) -> None:
        fnmatch.fnmatch(path, _GLOB)

    return work


def make_rule_regex_unpinned(_index: int) -> Callable[[int], None]:
    path = own_str("/api/v1/books/42")

    def work(_i: int) -> None:
        _REGEX_UNPINNED.match(path)

    return work


def make_rule_regex_pinned(_index: int) -> Callable[[int], None]:
    path = own_str("/api/v1/books/42")

    def work(_i: int) -> None:
        _REGEX_PINNED.match(path)

    return work


def make_full(_index: int) -> Callable[[int], None]:
    build = AnonRateThrottle

    def work(_i: int) -> None:
        build()

    return work


SUBJECTS: tuple[tuple[str, Callable[[int], Callable[[int], None]]], ...] = (
    ("alloc_plain", make_alloc_plain),
    ("alloc_plain_pinned", make_alloc_plain_pinned),
    ("alloc_throttle", make_alloc_throttle),
    ("alloc_plain_via_new", make_alloc_plain_via_new),
    ("alloc_noinit", make_alloc_noinit),
    ("init_body", make_init_body),
    ("read_backend_class", make_read_backend_class),
    ("read_class_attr_pinned_value", make_read_class_attr_pinned_value),
    ("read_rate", make_read_rate),
    ("parse_rate_owned", make_parse_rate_owned),
    ("parse_rate_shared", make_parse_rate_shared),
    ("check_owned_key", make_check_owned_key),
    ("full", make_full),
    ("full_pinned_class", make_full_pinned_class),
    ("rule_fnmatch", make_rule_fnmatch),
    ("rule_regex_unpinned", make_rule_regex_unpinned),
    ("rule_regex_pinned", make_rule_regex_pinned),
)


def _show_adaptive() -> None:
    """Warm the constructor and the check, then print their specialised bytecode.

    A ``LOAD_ATTR`` / ``LOAD_GLOBAL`` still bare after warm-up is a read that
    takes its owner's per-object lock on this interpreter.
    """
    work = make_full(0)
    check = make_check_owned_key(0)
    for _ in range(2000):
        work(0)
        check(0)
    for fn in (
        SimpleRateThrottle.__init__,
        SimpleRateThrottle.allow_request,
        AnonRateThrottle.get_cache_key,
    ):
        print(f"\n--- {fn.__qualname__} (adaptive) ---")
        for ins in dis.get_instructions(fn, adaptive=True):
            if ins.opname.startswith(("LOAD_ATTR", "LOAD_GLOBAL", "STORE_ATTR")):
                print(f"  {ins.opname:<32} {ins.argrepr}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--threads", default="1,8,24")
    parser.add_argument("--seconds", type=float, default=1.0)
    parser.add_argument("--only", default="", help="comma-separated arm names")
    parser.add_argument("--dis", action="store_true", help="print adaptive bytecode")
    args = parser.parse_args()
    threads = tuple(int(part) for part in args.threads.split(",") if part.strip())
    only = {part.strip() for part in args.only.split(",") if part.strip()}

    if args.dis:
        _show_adaptive()

    control_result = measure_control(threads=threads, seconds=args.seconds)
    control = {n: control_result.speedup_at(n) for n in threads}
    print("=" * 78)
    print("REST throttle — where the construction and check cost is")
    print("=" * 78)
    print(
        "control (no shared state): "
        + "  ".join(f"{n}:{control[n]:.2f}x" for n in threads)
    )
    for name, make in SUBJECTS:
        if only and name not in only:
            continue
        result = measure_scaling(make, threads=threads, seconds=args.seconds)
        print(f"\n{name}")
        for point in result.points:
            speedup = result.speedup_at(point.threads)
            fraction = speedup / control[point.threads]
            print(
                f"  {point.threads:>3} threads  {point.ops_per_sec:>13,.0f} ops/s  "
                f"{speedup:>6.2f}x  {fraction:>6.0%} of control"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
