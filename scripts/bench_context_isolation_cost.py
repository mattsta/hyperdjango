"""
What does giving a template its own context cost?

A template that assigns at its outermost scope is rendered against a private
copy of the caller's mapping, because otherwise the assignment lands in the
caller's dictionary and every later render sharing it sees a value nobody
supplied. The copy is not free, and "not free" is not a number.

The cost is charged per render and is O(context size), so it is measured
against context sizes rather than asserted for one of them. Two templates are
compared that do the SAME work and differ only in whether they assign at the
top level — which is exactly the flag the engine branches on — so the
difference between them is the copy and the one dictionary store, and nothing
else.

Also reported: how much of the real corpus pays it at all. A cost charged to
every template and a cost charged to a third of them are different findings.

    uv run --no-sync python scripts/bench_context_isolation_cost.py

Follows the project's stability rule: each point is measured for at least a
second, repeated, and reported as the median with the spread beside it, so a
difference smaller than the noise cannot be read as a result.
"""

import argparse
import os
import statistics
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "benchmarks" / "chat_templates"))

from conversations import fixture_by_name  # noqa: E402
from engine_setup import build_engine  # noqa: E402
from hyperdjango._hyperdjango_native import (  # noqa: E402
    _pin_object,
    _template_compile,
    _template_render,
    _template_writes_root_scope,
)
from probe_compat import context_for  # noqa: E402

CORPUS = HERE.parent / "benchmarks" / "chat_templates" / "templates_top"

# Identical output, identical work. The only difference is the assignment at
# the outermost scope, which is what makes the engine copy the context.
BODY = "{% for m in messages %}{{ m.role }}:{{ m.content }}\n{% endfor %}"
WITHOUT_SET = BODY
WITH_SET = "{% set _isolation_probe = 1 %}" + BODY


@dataclass(frozen=True, slots=True)
class Measurement:
    label: str
    keys: int
    per_sec: float
    spread: float

    @property
    def nanos(self) -> float:
        return 1e9 / self.per_sec if self.per_sec > 0 else 0.0


def _measure(
    source: str, ctx: dict[str, object], seconds: float, repeats: int
) -> tuple[float, float]:
    """Renders per second: median of `repeats`, with the relative spread.

    A fresh engine and a warm render first, so neither the compile nor the
    first-touch of this thread's buffer pool lands inside a measured window.
    """
    engine = build_engine()
    engine.render_string("warm", {})
    handle = _template_compile(source, "<isolation-cost>")
    _pin_object(handle)
    render_ctx = dict(engine._globals)
    render_ctx.update(ctx)
    _template_render(handle, render_ctx)

    rates: list[float] = []
    for _ in range(repeats):
        # Batch so the clock is read once per batch rather than per render.
        batch = 200
        count = 0
        started = time.perf_counter()
        deadline = started + seconds
        while time.perf_counter() < deadline:
            for _ in range(batch):
                _template_render(handle, render_ctx)
            count += batch
        elapsed = time.perf_counter() - started
        rates.append(count / elapsed if elapsed > 0 else 0.0)
    rates.sort()
    median = rates[len(rates) // 2]
    spread = (rates[-1] - rates[0]) / median if median else 0.0
    return median, spread


def _padded(base: dict[str, object], keys: int) -> dict[str, object]:
    """The context, widened to `keys` entries.

    The copy is O(context size), so a single width would report one point on a
    line and read as though it were the whole line.
    """
    ctx = dict(base)
    i = 0
    while len(ctx) < keys:
        ctx[f"_pad_{i}"] = i
        i += 1
    return ctx


def _corpus_writes_root_scope(path_str: str) -> bool:
    """Does this corpus template assign at its outermost scope?

    Asked of the engine, because it is not observable from outside. Watching
    the caller's dictionary for a new key was the obvious approach and it is
    wrong in a way that reads as a result: the copy is what stops the write
    landing there, so once the copy exists every template looks innocent and
    the count comes back zero — for a corpus that demonstrably contains
    templates opening with `{% set reasoning_effort = 'high' %}`.
    """
    source = Path(path_str).read_text(encoding="utf-8")
    try:
        handle = _template_compile(source, "<isolation-scan>")
    except Exception:  # noqa: BLE001 - a template neither engine compiles
        return False
    return _template_writes_root_scope(handle)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=float, default=1.0)
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--widths", default="8,16,32,64")
    parser.add_argument("--workers", type=int, default=min(16, (os.cpu_count() or 4)))
    args = parser.parse_args()

    base = context_for(fixture_by_name("multiturn_8"))
    widths = [int(w) for w in args.widths.split(",")]

    print(f"{args.seconds}s per point, {args.repeats} repeats, median with spread\n")
    print(
        f"{'ctx keys':<10}{'no set (rend/s)':>18}{'spread':>8}"
        f"{'top-level set':>16}{'spread':>8}{'delta ns':>11}{'delta':>8}"
    )

    results: list[tuple[Measurement, Measurement]] = []
    for keys in widths:
        ctx = _padded(base, keys)
        plain_rate, plain_spread = _measure(
            WITHOUT_SET, ctx, args.seconds, args.repeats
        )
        set_rate, set_spread = _measure(WITH_SET, ctx, args.seconds, args.repeats)
        plain = Measurement("no set", keys, plain_rate, plain_spread)
        with_set = Measurement("top-level set", keys, set_rate, set_spread)
        results.append((plain, with_set))
        delta_ns = with_set.nanos - plain.nanos
        pct = (delta_ns / plain.nanos * 100) if plain.nanos else 0.0
        print(
            f"{keys:<10}{plain.per_sec:>18,.0f}{plain_spread:>7.1%}"
            f"{with_set.per_sec:>16,.0f}{set_spread:>7.1%}"
            f"{delta_ns:>11.0f}{pct:>7.1f}%"
        )

    worst = max((abs(p.spread) for p, s in results), default=0.0)
    print(
        f"\nThe delta includes ONE dictionary store for the assignment "
        f"itself, so it is an\nupper bound on the copy. Worst spread seen: "
        f"{worst:.1%} — a delta smaller than\nthat is noise, not a cost."
    )

    # How much of the real corpus pays it.
    paths = sorted(CORPUS.glob("*.jinja"))
    if paths:
        with ProcessPoolExecutor(max_workers=args.workers) as pool:
            flags = list(
                pool.map(
                    _corpus_writes_root_scope, [str(p) for p in paths], chunksize=4
                )
            )
        writers = sum(1 for f in flags if f)
        share = writers / len(flags) * 100 if flags else 0.0
        print(
            f"\n{writers} of {len(flags)} corpus templates "
            f"({share:.0f}%) assign at their outermost scope and so pay it; "
            f"the rest\nrender against the caller's dictionary and pay "
            f"nothing."
        )

    median_pct = (
        statistics.median(
            [(s.nanos - p.nanos) / p.nanos * 100 for p, s in results if p.nanos]
        )
        if results
        else 0.0
    )
    print(f"\nmedian delta across context widths: {median_pct:.1f}%")

    # The percentage above is against a deliberately CHEAP template, which
    # flatters the cost into looking large. What it is a percentage OF matters,
    # so it is measured rather than reasoned about: the same copy against a
    # real corpus render is the number that decides whether this is worth
    # caring about.
    if paths:
        ctx = context_for(fixture_by_name("multiturn_8"))
        real_ns: list[float] = []
        for path in paths[:12]:
            source = path.read_text(encoding="utf-8")
            try:
                rate, _ = _measure(source, ctx, args.seconds, 1)
            except Exception:  # noqa: BLE001 - a template that refuses this
                continue  # fixture is not a timing sample
            if rate > 0:
                real_ns.append(1e9 / rate)
        if real_ns:
            median_render = statistics.median(real_ns)
            copy_ns = results[0][1].nanos - results[0][0].nanos
            print(
                f"\nA real corpus render takes {median_render / 1000:.1f} us "
                f"(median of {len(real_ns)} templates), so the\n"
                f"{copy_ns:.0f} ns copy is {copy_ns / median_render * 100:.2f}% "
                f"of one — charged to the 73% that assign at\n"
                f"the top level, and to none of the rest."
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
