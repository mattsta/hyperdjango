#!/usr/bin/env python3
"""
Benchmark: Native SIMD string ops vs Python stdlib.

Both sides of every comparison go through `_stability.measure`, which sizes the
iteration count from a calibration burst so each run reaches the Stability
Rule's five-second floor, takes the median of three runs, and reports the
jitter. A row whose spread exceeds the rule prints a verdict instead of being
quoted: the speedup ranges in `docs/performance.md` come from this script, and
they used to come from a single un-medianed 50,000-iteration run.

Run: uv run python scripts/bench_string_ops.py
"""

import html as _html
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote

sys.path.insert(0, str(Path(__file__).parent))

from _stability import Measurement, Stability, measure  # noqa: E402
from hyperdjango._hyperdjango_native import (  # noqa: E402
    html_escape_native,
    parse_query_string_native,
    url_decode_native,
    url_encode_native,
)

#: These operations are tens to hundreds of nanoseconds, so the five-second
#: floor wants tens of millions of iterations. The cap bounds that.
RULE = Stability(max_ops=20_000_000)


@dataclass(frozen=True, slots=True)
class Comparison:
    """One input measured on both implementations."""

    name: str
    native: Measurement
    stdlib: Measurement
    agrees: bool

    @property
    def ratio(self) -> float:
        return (
            self.stdlib.median_ns / self.native.median_ns
            if self.native.median_ns
            else 0.0
        )

    @property
    def is_admissible(self) -> bool:
        return self.native.is_admissible and self.stdlib.is_admissible and self.agrees


RESULTS: list[Comparison] = []


def bench(name, native_fn, stdlib_fn, input_val):
    """Measure the native op against the stdlib one under the Stability Rule."""
    # Correctness first: a benchmark of two functions that disagree is not a
    # comparison, and printing its ratio would be publishing a wrong number.
    native_result = native_fn(input_val)
    stdlib_result = stdlib_fn(input_val)
    agrees = native_result == stdlib_result

    result = Comparison(
        name=name,
        native=measure(f"{name} native", lambda: native_fn(input_val), RULE),
        stdlib=measure(f"{name} stdlib", lambda: stdlib_fn(input_val), RULE),
        agrees=agrees,
    )
    RESULTS.append(result)

    verdict = ""
    if not agrees:
        verdict = f"   MISMATCH: native={native_result!r} vs stdlib={stdlib_result!r}"
    elif not result.is_admissible:
        verdict = "   NOT ADMISSIBLE — do not quote"
    print(
        f"  {result.name:<40} "
        f"{result.native.median_ns:>7.0f} ns ±{result.native.jitter_pct:>4.1f}%  "
        f"{result.stdlib.median_ns:>7.0f} ns ±{result.stdlib.jitter_pct:>4.1f}%  "
        f"{result.ratio:>5.2f}x{verdict}"
    )
    return result


def print_range() -> None:
    """The range this run actually measured, which is what may be quoted."""
    admissible = [c for c in RESULTS if c.is_admissible]
    print("=" * 96)
    if admissible:
        ratios = sorted(c.ratio for c in admissible)
        print(
            f"  Measured range across {len(admissible)} admissible inputs: "
            f"{ratios[0]:.2f}x to {ratios[-1]:.2f}x vs stdlib."
        )
    rejected = [c.name for c in RESULTS if not c.is_admissible]
    if rejected:
        print(f"  Not admissible (do not quote): {', '.join(rejected)}")


print(
    "String Operations Benchmark — iterations derived per input to reach the "
    f"Stability Rule's {RULE.min_seconds:.0f}s floor, median of {RULE.runs} runs"
)
print(f"{'':>43} {'native':>13}   {'stdlib':>13}   {'ratio':>5}")
print("=" * 96)

# html_escape
print("\nhtml_escape:")
bench(
    "no escapes (short)",
    html_escape_native,
    lambda s: _html.escape(s, quote=True),
    "hello world",
)
bench(
    "no escapes (64 chars)",
    html_escape_native,
    lambda s: _html.escape(s, quote=True),
    "a" * 64,
)
bench(
    "with <>&\"' chars",
    html_escape_native,
    lambda s: _html.escape(s, quote=True),
    '<script>alert("xss")</script>&foo=bar\'s',
)
bench(
    "mixed long string",
    html_escape_native,
    lambda s: _html.escape(s, quote=True),
    "Hello <b>World</b> & 'everyone' who reads \"this\" page! " * 3,
)

# url_encode
print("\nurl_encode:")
bench("all safe chars", url_encode_native, lambda s: quote(s, safe=""), "helloworld123")
bench(
    "with spaces and specials",
    url_encode_native,
    lambda s: quote(s, safe=""),
    "hello world & foo=bar",
)
bench(
    "long path",
    url_encode_native,
    lambda s: quote(s, safe=""),
    "/api/v1/users/search?q=hello world&page=1",
)

# url_decode
print("\nurl_decode:")
bench("no encoding", url_decode_native, unquote, "helloworld123")
bench("percent-encoded", url_decode_native, unquote, "hello%20world%26foo%3Dbar")
bench("plus spaces", url_decode_native, unquote, "hello+world+foo+bar")

# parse_query_string
print("\nparse_query_string:")
bench(
    "simple k=v",
    parse_query_string_native,
    lambda s: parse_qs(s, keep_blank_values=True),
    "a=1&b=2&c=3",
)
bench(
    "multi-value",
    parse_query_string_native,
    lambda s: parse_qs(s, keep_blank_values=True),
    "tag=python&tag=zig&tag=rust&sort=name",
)
bench(
    "url-encoded values",
    parse_query_string_native,
    lambda s: parse_qs(s, keep_blank_values=True),
    "q=hello%20world&page=1&filter=name%3Dalice",
)
bench(
    "long query (10 params)",
    parse_query_string_native,
    lambda s: parse_qs(s, keep_blank_values=True),
    "&".join(f"key{i}=value{i}" for i in range(10)),
)

print("\nDone.")

print_range()
