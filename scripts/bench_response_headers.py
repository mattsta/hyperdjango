"""Microbenchmark of the response header path, for both serializers.

``Response.headers`` is written on every single response — by the constructor
(content-type), by the dispatcher (x-request-id), by every response-decorating
middleware — and read back by the two serializers: ``Response.send`` on the
ASGI path and ``_serialize_extra_headers`` on the native one. A change to what
a header write costs is therefore multiplied by every header of every response,
which is too small a per-call number for a wrk run to separate from the
machine's own drift: a wire benchmark's fast/enhanced series moved 3-6 % across
runs of identical code on the measuring host.

So measure the path itself, in process, with nothing else in the loop. Four
shapes, chosen to span what real responses do:

* ``json_minimal`` — ``Response.json`` and nothing else. The floor: one
  constructor, one content-type write.
* ``text_plus_request_id`` — the shape every native route produces: a body, a
  content-type, and the dispatcher's ``setdefault("x-request-id", ...)``.
* ``middleware_stack`` — a response a realistic chain decorated: security
  headers, a cache-control, a vary, a compression content-encoding and a
  content-length rewrite (the last two in the spellings those middlewares use).
* ``native_serialize`` / ``asgi_serialize`` — the read-back halves, over a
  response with eight headers.

Each shape runs for at least ``MIN_SECONDS`` (the repository's Stability Rule),
three times, and reports the median with the spread. To compare a change,
run it on both sides of the change and compare medians:

    uv run python scripts/bench_response_headers.py

Writes ``logs/bench_response_headers.json`` and ``.txt``. Not part of the test
suite — this is a measurement tool, so it asserts nothing.
"""

from __future__ import annotations

import json
import statistics
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from hyperdjango.app import _serialize_extra_headers
from hyperdjango.response import Response

LOGS = Path(__file__).resolve().parent.parent / "logs"

#: The Stability Rule's floor: a round shorter than this is measuring the
#: scheduler, not the code.
MIN_SECONDS = 5.0
ROUNDS = 3
#: Batch size between clock reads — a per-iteration ``perf_counter`` would be a
#: large fraction of what is being measured.
BATCH = 2000


def shape_json_minimal() -> None:
    Response.json({"ok": True})


def shape_text_plus_request_id() -> None:
    response = Response.text("pong")
    response.headers.setdefault("x-request-id", "0123456789abcdef0123456789abcdef")


def shape_middleware_stack() -> None:
    response = Response.text("pong")
    headers = response.headers
    headers.setdefault("x-request-id", "0123456789abcdef0123456789abcdef")
    headers["X-Frame-Options"] = "DENY"
    headers["x-content-type-options"] = "nosniff"
    headers["Cache-Control"] = "max-age=60"
    headers["vary"] = "Accept-Encoding"
    headers["content-encoding"] = "gzip"
    headers["content-length"] = "35"


def _eight_header_response() -> Response:
    response = Response.text("pong")
    headers = response.headers
    headers["x-request-id"] = "0123456789abcdef0123456789abcdef"
    headers["x-frame-options"] = "DENY"
    headers["x-content-type-options"] = "nosniff"
    headers["cache-control"] = "max-age=60"
    headers["vary"] = "Accept-Encoding"
    headers["content-encoding"] = "gzip"
    headers["content-length"] = "35"
    return response


_SERIALIZE_SUBJECT = _eight_header_response()


def shape_native_serialize() -> None:
    _serialize_extra_headers(_SERIALIZE_SUBJECT)


async def _drain(response: Response) -> None:
    async def send(_message):
        return None

    await response.send(send)


def shape_asgi_serialize() -> None:
    # Stepped by hand rather than through ``asyncio.run``: nothing in this
    # coroutine actually suspends (the recording ``send`` returns at once), and
    # building an event loop per call would be 99 % of the measurement.
    coro = _drain(_SERIALIZE_SUBJECT)
    try:
        coro.send(None)
    except StopIteration:
        return
    coro.close()


SHAPES: dict[str, object] = {
    "json_minimal": shape_json_minimal,
    "text_plus_request_id": shape_text_plus_request_id,
    "middleware_stack": shape_middleware_stack,
    "native_serialize": shape_native_serialize,
    "asgi_serialize": shape_asgi_serialize,
}


@dataclass(slots=True)
class Result:
    """Every round's per-operation nanoseconds for one shape."""

    name: str
    ns: list[float] = field(default_factory=list)

    @property
    def median(self) -> float:
        return statistics.median(self.ns) if self.ns else 0.0

    @property
    def spread_pct(self) -> float:
        if not self.ns or self.median == 0.0:
            return 0.0
        return (max(self.ns) - min(self.ns)) / self.median * 100 / 2

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "median_ns": round(self.median, 1),
            "ops_per_sec": round(1e9 / self.median) if self.median else 0,
            "per_round_ns": [round(v, 1) for v in self.ns],
            "spread_pct": round(self.spread_pct, 2),
        }


def time_one_round(fn) -> float:
    """Nanoseconds per operation over at least ``MIN_SECONDS`` of calls."""
    started = time.perf_counter()
    calls = 0
    while True:
        for _ in range(BATCH):
            fn()
        calls += BATCH
        elapsed = time.perf_counter() - started
        if elapsed >= MIN_SECONDS:
            return elapsed / calls * 1e9


def main() -> int:
    results: list[Result] = []
    for name, fn in SHAPES.items():
        result = Result(name)
        fn()  # warm: first-touch costs belong to nobody's round
        for index in range(ROUNDS):
            result.ns.append(time_one_round(fn))
            print(f"  {name:<24} round {index + 1}: {result.ns[-1]:>8.0f} ns/op")
        results.append(result)

    lines = [
        "=" * 70,
        "  Response header path",
        f"  {ROUNDS} rounds of >= {MIN_SECONDS:.0f}s each",
        "=" * 70,
        "",
    ]
    for result in results:
        lines.append(
            f"  {result.name:<24} median {result.median:>8.0f} ns/op  "
            f"({1e9 / result.median:>10,.0f}/s)  spread ±{result.spread_pct:.1f}%"
        )
    text = "\n".join(lines)
    print("\n" + text)

    LOGS.mkdir(parents=True, exist_ok=True)
    (LOGS / "bench_response_headers.txt").write_text(text)
    (LOGS / "bench_response_headers.json").write_text(
        json.dumps(
            {
                "rounds": ROUNDS,
                "min_seconds": MIN_SECONDS,
                "shapes": [r.to_dict() for r in results],
            },
            indent=2,
        )
    )
    print(f"\n  JSON: {LOGS / 'bench_response_headers.json'}")
    print(f"  TXT:  {LOGS / 'bench_response_headers.txt'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
