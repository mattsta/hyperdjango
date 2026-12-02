#!/usr/bin/env python3
"""The load benchmark scores a spread, never the middle of a climb.

What was wrong
--------------
``bench_load_orm.py`` warmed each endpoint until two consecutive WARMUP runs
agreed within 3%, then scored three runs and reported their median with the
spread as jitter. Two consecutive runs agreeing says the curve is locally flat
— which a slow climb is too, at every point along it. On the quiet host that
recorded the committed baseline, three endpoints then produced scored runs that
each beat the one before: 3830, 3980, 4378 requests per second on one of them,
a 14% climb reported as ±7.1% of jitter around a median taken out of the middle
of it.

Why it mattered
---------------
That median is the number the baseline holds, and every later run is compared
against it with a 15% regression tolerance. A baseline recorded from a rising
curve is somewhere below where the machine actually settles, so a real
regression of several per cent lands inside the tolerance and passes, and the
jitter line that should have caught it reported the climb as spread.

The fix
-------
The convergence rule now applies to the runs that are SCORED. A set whose runs
rise in order, end to end, by more than the tolerance is discarded and taken
again — the discarded set is exactly the extra warmup the endpoint was asking
for — and the trend of the set that is kept travels with the row and into the
baseline file. A set that falls the same way is a machine getting slower under
the measurement rather than an endpoint warming, so it is reported and not
retried. ``--save-baseline`` refuses to write a run in which any endpoint was
still climbing.

What this proves
----------------
The numbers that produced the defect are classified as a climb and the spread
that should pass is not; a climbing set is discarded and the row that comes
back is the settled one; a set that never settles comes back flagged rather
than silently; a falling set is called what it is; and the baseline refuses the
climbing run and accepts the settled one, with ``--force-baseline`` still able
to override.

Nothing here runs wrk: the scored runs are handed in, which is what makes the
rule testable at all.

Measured peak RSS: 60 MB.

Run: uv run hyper-test load_orm_trend_rule
"""

# hyper-test: unit

import importlib.util
import tempfile
from argparse import Namespace
from collections.abc import Callable
from pathlib import Path

from hyperdjango.testkit import check, finish, run_main

_ROOT = Path(__file__).resolve().parent.parent
_BENCH = _ROOT / "scripts" / "bench_load_orm.py"

#: The runs that produced the defect, from the orchestrator's quiet recording.
_THE_CLIMB: tuple[float, ...] = (3830.0, 3980.0, 4378.0)


def _bench_module():
    """The benchmark, imported as a module so its decisions can be called."""
    spec = importlib.util.spec_from_file_location("_bench_load_orm_trend", _BENCH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _scripted_runs(bench, sets: list[tuple[float, ...]]) -> Callable[..., object]:
    """Replace the load generator with a script of runs, set by set."""
    queued = [rps for one_set in sets for rps in one_set]
    index = {"next": 0}

    def fake_run_once(name: str, url: str, shape: object):
        position = min(index["next"], len(queued) - 1)
        index["next"] += 1
        return bench.BenchResult(
            name=name, url=url, rps=queued[position], requests=1000, avg_ms=1.0
        )

    return fake_run_once


def _drive(bench, sets: list[tuple[float, ...]]):
    """Run one endpoint's scoring against a scripted set of runs."""
    bench.run_bench_once = _scripted_runs(bench, sets)
    bench.warm_up = lambda name, url, shape: "warm (scripted)"
    shape = bench.LoadShape(threads=4, connections=48, duration="10s", runs=3)
    return bench.run_bench("List", "http://x/list", shape)


def test_the_runs_that_produced_the_defect_read_as_a_climb() -> None:
    bench = _bench_module()
    trend = bench.trend_of(list(_THE_CLIMB))
    check(
        "3830/3980/4378 is a rising trend",
        trend.direction == "rising",
        f"direction {trend.direction!r}",
    )
    check(
        "and the climb is measured end to end",
        13.0 < trend.change_pct < 15.0,
        f"{trend.change_pct:+.1f}% (expected about +14%)",
    )
    check(
        "so the set counts as still warming",
        trend.still_warming,
        "the defect's own numbers would still be scored",
    )


def test_a_spread_is_not_a_trend() -> None:
    bench = _bench_module()
    spread = bench.trend_of([4000.0, 3900.0, 4050.0])
    check(
        "runs out of order are a spread",
        spread.direction == "none" and not spread.still_warming,
        f"direction {spread.direction!r}",
    )
    small = bench.trend_of([4000.0, 4010.0, 4020.0])
    check(
        "a climb inside the tolerance is left alone",
        small.direction == "rising" and not small.still_warming,
        f"{small.direction!r} {small.change_pct:+.2f}%",
    )
    falling = bench.trend_of([4400.0, 4100.0, 3800.0])
    check(
        "a set that only falls is called degrading, not warming",
        falling.degrading and not falling.still_warming,
        f"{falling.direction!r} {falling.change_pct:+.1f}%",
    )


def test_a_climbing_set_is_discarded_and_scored_again() -> None:
    bench = _bench_module()
    settled = (4500.0, 4480.0, 4510.0)
    row = _drive(bench, [_THE_CLIMB, settled])
    check(
        "the row comes from the settled set, not the climb",
        tuple(row.per_run_rps) == settled,
        f"scored {row.per_run_rps}",
    )
    check(
        "the median is the settled median",
        row.rps == 4500.0,
        f"{row.rps}",
    )
    check(
        "and the row is not flagged as climbing",
        not row.trend_direction_climbing,
        f"{row.trend_direction!r} {row.trend_pct:+.1f}%",
    )


def test_an_endpoint_that_never_settles_is_flagged() -> None:
    bench = _bench_module()
    forever = [
        (3000.0, 3300.0, 3700.0),
        (3800.0, 4100.0, 4500.0),
        (4600.0, 4900.0, 5300.0),
    ]
    row = _drive(bench, forever)
    check(
        "a set is tried at most three times",
        tuple(row.per_run_rps) == forever[-1],
        f"scored {row.per_run_rps}",
    )
    check(
        "and the row that comes back says it was still climbing",
        row.trend_direction_climbing,
        f"{row.trend_direction!r} {row.trend_pct:+.1f}%",
    )


def test_a_settled_set_is_scored_once() -> None:
    bench = _bench_module()
    settled = (4000.0, 3950.0, 4020.0)
    row = _drive(bench, [settled, (9999.0, 9999.0, 9999.0)])
    check(
        "a settled set is kept as scored",
        tuple(row.per_run_rps) == settled,
        f"scored {row.per_run_rps}",
    )
    check(
        "trend travels with the row", row.trend_direction == "none", row.trend_direction
    )


def test_the_baseline_refuses_a_run_that_was_still_climbing() -> None:
    bench = _bench_module()
    shape = bench.LoadShape(threads=4, connections=48, duration="10s", runs=3)
    climbing = bench.BenchResult(
        name="Health",
        url="http://x/health",
        rps=3980.0,
        trend_pct=14.3,
        trend_direction="rising",
    )
    settled = bench.BenchResult(
        name="List",
        url="http://x/list",
        rps=4500.0,
        trend_pct=-0.4,
        trend_direction="none",
    )

    with tempfile.TemporaryDirectory() as tmp:
        bench.BASELINE_PATH = Path(tmp) / "load_orm.json"
        asked = Namespace(save_baseline=True, force_baseline=False, runs=3)

        refusal = bench.resolve_baseline(
            [climbing, settled], "wrk", shape, asked, False
        )
        check(
            "a climbing endpoint stops the baseline being written",
            "NOT updated" in refusal,
            refusal,
        )
        check(
            "and the refusal names the endpoint and the climb",
            "Health" in refusal and "14.3" in refusal,
            refusal,
        )
        check(
            "nothing was written",
            not bench.BASELINE_PATH.exists(),
            "a baseline file appeared despite the refusal",
        )

        accepted = bench.resolve_baseline([settled], "wrk", shape, asked, False)
        check("a settled run is written", "Baseline saved" in accepted, accepted)
        check("the file is there", bench.BASELINE_PATH.exists(), "no baseline written")

        forced = Namespace(save_baseline=True, force_baseline=True, runs=3)
        override = bench.resolve_baseline(
            [climbing, settled], "wrk", shape, forced, False
        )
        check(
            "--force-baseline still accepts it deliberately",
            "NOT updated" not in override,
            override,
        )


def main() -> bool:
    test_the_runs_that_produced_the_defect_read_as_a_climb()
    test_a_spread_is_not_a_trend()
    test_a_climbing_set_is_discarded_and_scored_again()
    test_an_endpoint_that_never_settles_is_flagged()
    test_a_settled_set_is_scored_once()
    test_the_baseline_refuses_a_run_that_was_still_climbing()
    return finish()


if __name__ == "__main__":
    run_main(main)
