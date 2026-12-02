#!/usr/bin/env python3
"""Where the native header serialiser's thread-scaling cost sits.

``benchmarks/scaling``'s ``response_native_serialize`` row is
:func:`hyperdjango.app._serialize_extra_headers` over an eight-header
``Response`` — the block every native response pays before its bytes reach the
socket. When that row sits short of the machine's own control, this program
says WHICH part of the path holds it there, by measuring the path cut into the
pieces it is made of, each against the same control:

* ``full`` — the registry row's subject exactly.
* ``items_iter`` — ``for k, v in response.headers.items(): pass``, the walk and
  nothing else. ``dict.items()`` increfs every key and value it yields, so this
  is where a header string that is shared between threads and NOT immortal
  would show. (Code-constant strings are immortal in this build; this row is
  what proves it rather than assuming it.)
* ``header_predicates`` — the two ``str`` predicates the fast path runs per
  header, over the same pairs.
* ``header_format`` — the ``f"\\r\\n{name}: {value}"`` per header, which is the
  per-call allocation the row is mostly made of.
* ``join_parts`` — ``"".join(parts)`` plus ``block.isascii()``, the tail.
* ``cookie_lines`` — ``response._cookie_lines()``, the single call the
  serialiser makes through an INSTANCE. A plain function in a class body is the
  one shared object on this path that :func:`hyperdjango.immortal.pin_class`
  deliberately leaves ordinary, on the ground that a method reached through an
  instance is deferred-reference-counted. ``probe_method_pinned`` and
  ``probe_method_plain`` beside it are the same call on two identical
  purpose-built classes, one whose function is pinned and one whose is not, so
  the pair says whether that ground holds.

Usage:
    uv run python scripts/bench_response_serialize_bisect.py
    uv run python scripts/bench_response_serialize_bisect.py --threads 1,8,24

Measured peak RSS: 130 MB (one interpreter, no fixtures, no database).
"""

import argparse
import sys
from collections.abc import Callable
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    # benchmarks/ ships only in a source checkout and is not installed.
    sys.path.insert(0, str(_ROOT))

from benchmarks.scaling.core import measure_control, measure_scaling  # noqa: E402
from benchmarks.scaling.workloads._fixtures import own_str  # noqa: E402
from hyperdjango.app import _serialize_extra_headers  # noqa: E402
from hyperdjango.immortal import pin_class  # noqa: E402
from hyperdjango.native import _immortalize  # noqa: E402
from hyperdjango.response import Response  # noqa: E402

EIGHT_HEADERS: tuple[tuple[str, str], ...] = (
    ("x-request-id", "0123456789abcdef0123456789abcdef"),
    ("x-frame-options", "DENY"),
    ("x-content-type-options", "nosniff"),
    ("cache-control", "max-age=60"),
    ("vary", "Accept-Encoding"),
    ("content-encoding", "gzip"),
    ("content-length", "35"),
)


def _eight_header_response() -> Response:
    """The registry row's subject: a text response plus seven written headers."""
    response = Response.text(own_str("pong"))
    headers = response.headers
    for name, value in EIGHT_HEADERS:
        headers[name] = value
    return response


def make_full(_index: int) -> Callable[[int], None]:
    subject = _eight_header_response()
    serialize = _serialize_extra_headers

    def work(_i: int) -> None:
        serialize(subject)

    return work


def make_items_iter(_index: int) -> Callable[[int], None]:
    headers = _eight_header_response().headers

    def work(_i: int) -> None:
        for _hk, _hv in headers.items():
            pass

    return work


def make_header_predicates(_index: int) -> Callable[[int], None]:
    headers = _eight_header_response().headers

    def work(_i: int) -> None:
        for hk, hv in headers.items():
            name = hk if hk.islower() else hk.lower()
            if hv.isprintable() and name.isprintable():
                pass

    return work


def make_header_format(_index: int) -> Callable[[int], None]:
    headers = _eight_header_response().headers

    def work(_i: int) -> None:
        parts: list[str] = []
        for hk, hv in headers.items():
            parts.append(f"\r\n{hk}: {hv}")

    return work


def make_join_parts(_index: int) -> Callable[[int], None]:
    parts = [f"\r\n{name}: {value}" for name, value in EIGHT_HEADERS]

    def work(_i: int) -> None:
        block = "".join(parts)
        block.isascii()

    return work


def make_cookie_lines(_index: int) -> Callable[[int], None]:
    subject = _eight_header_response()

    def work(_i: int) -> None:
        subject._cookie_lines()

    return work


def _build_probe_class() -> type:
    """A class with the shape ``_cookie_lines`` is reached through.

    Built by a factory so two calls give two DISTINCT classes holding two
    distinct function objects — which is what lets one be pinned and the other
    left ordinary inside a single process.
    """

    class Probe:
        __slots__ = ("_cookies", "headers")

        def __init__(self) -> None:
            self._cookies: list[str] = []
            self.headers: dict[str, str] = {}

        def cookie_lines(self) -> list[str]:
            if self._cookies:
                return self._cookies
            raw = self.headers.get("set-cookie")
            if raw:
                return raw.split("\r\nset-cookie: ")
            return []

    return Probe


_PROBE_PINNED = _build_probe_class()
pin_class(_PROBE_PINNED)
_immortalize(_PROBE_PINNED.__dict__["cookie_lines"])

_PROBE_PLAIN = _build_probe_class()


def make_probe_method_pinned(_index: int) -> Callable[[int], None]:
    subject = _PROBE_PINNED()

    def work(_i: int) -> None:
        subject.cookie_lines()

    return work


def make_probe_method_plain(_index: int) -> Callable[[int], None]:
    subject = _PROBE_PLAIN()

    def work(_i: int) -> None:
        subject.cookie_lines()

    return work


CONSTRUCTS: dict[str, Callable[[int], Callable[[int], None]]] = {
    "full": make_full,
    "items_iter": make_items_iter,
    "header_predicates": make_header_predicates,
    "header_format": make_header_format,
    "join_parts": make_join_parts,
    "cookie_lines": make_cookie_lines,
    "probe_method_pinned": make_probe_method_pinned,
    "probe_method_plain": make_probe_method_plain,
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--threads", default="1,8,24")
    parser.add_argument("--seconds", type=float, default=1.0)
    args = parser.parse_args(argv)
    counts = tuple(int(part) for part in args.threads.split(",") if part.strip())

    control = measure_control(counts, seconds=args.seconds)
    print(
        "control (no shared state): "
        + "  ".join(f"{n}:{control.speedup_at(n):.2f}x" for n in counts)
    )
    for name, factory in CONSTRUCTS.items():
        result = measure_scaling(factory, counts, seconds=args.seconds, label=name)
        cells = []
        for point in result.points:
            speedup = result.speedup_at(point.threads)
            base = control.speedup_at(point.threads)
            fraction = speedup / base if base else 0.0
            cells.append(
                f"{point.threads:>2}t {point.ops_per_sec:>12,.0f} "
                f"{speedup:>5.2f}x {fraction * 100:>4.0f}%"
            )
        print(f"  {name:22s} " + "  ".join(cells))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
