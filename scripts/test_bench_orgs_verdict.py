#!/usr/bin/env python3
# hyper-test: db_isolated
"""The organizations overhead benchmark measures the shipped shape, and its
verdict is answerable by the run that produced it.

Two things were wrong with the gate that certifies the layer's headline
performance claim.

It measured a configuration nothing ships. The benchmark installed the layer
without a meter engine, while every service that installs it passes one — which
is what puts MeteringMiddleware on the request path. The one configuration
where the claim could be false was the one configuration not measured.

And its verdict was not answerable by its own run. A 3% budget was scored
against a peak-to-peak spread of ten to twenty-seven percent, so the same build
scored FAIL with three rounds and PASS with nine — and peak-to-peak gets WIDER
as rounds are added, so more evidence made the verdict less confident. A run in
which a server stopped answering scored PASS, because a round with no requests
in it was folded into the median like any other.

This file proves the rules, without needing a load generator: a configuration
that carries the metering middleware, a verdict that separates "over budget" from
"over budget and resolved", an unresolved verdict that says how many rounds
would resolve it, and a round that measured nothing invalidating the run it is
part of.

Run: uv run hyper-test bench_orgs_verdict
"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import bench_orgs_overhead as bench  # noqa: E402
from _wrk_bench import WrkRunSample  # noqa: E402

from hyperdjango.database import Database, set_db  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)

# env-boundary: suite-local database locator, not a framework configuration read.
DB_URL = isolated_database_url()


def _round(rps: float, errors: int = 0) -> bench.Round:
    return bench.Round(
        WrkRunSample(rps=rps, p50_ms=0.1, p99_ms=1.0, errors=errors), "", ""
    )


def _config(key: str, rps: list[float], errors: int = 0) -> bench.Config:
    config = bench.Config(
        key=key,
        label=f"configuration {key}",
        url="http://127.0.0.1/bench",
        headers={},
        guard_name="Require.org_member",
    )
    config.rounds = [_round(value, errors) for value in rps]
    return config


# ── The shipped configuration is measured ────────────────────────────────────


def test_the_shipped_configuration_is_gated() -> None:
    check(
        "the metered configuration is measured",
        "E" in bench.ORDER,
        str(bench.ORDER),
    )
    check(
        "and it is gated, not merely reported",
        "E" in bench.GATED,
        str(bench.GATED),
    )


def test_the_metered_configuration_carries_the_metering_middleware() -> None:
    """The gap itself: B's stack is what was measured, E's is what ships."""
    clean, control = bench.control_stack_is_clean()
    metered = bench.metered_stack()
    check("the control carries no organization middleware", clean, str(control))
    check(
        "the metered configuration carries MeteringMiddleware",
        "MeteringMiddleware" in metered,
        str(metered),
    )
    check(
        "and the control does not",
        "MeteringMiddleware" not in control,
        str(control),
    )


# ── A verdict the run can answer ─────────────────────────────────────────────


def test_a_delta_inside_the_uncertainty_is_not_a_regression() -> None:
    configs = {
        "A": _config("A", [10_000, 12_000, 8_000]),
        "B": _config("B", [9_400, 11_300, 7_500]),
    }
    judgement = bench._judge(configs, "B")
    check(
        "an overhead over budget but inside the uncertainty is UNRESOLVED",
        judgement.over_budget and not judgement.failed,
        f"{judgement.overhead_pct:+.2f}% vs ±{judgement.noise_pct:.2f}%",
    )
    check(
        "so the run is not scored as a regression",
        judgement.status() == "UNRESOLVED",
        judgement.status(),
    )
    check(
        "and it says how many rounds would resolve the budget",
        judgement.rounds_to_resolve > judgement.rounds,
        str(judgement.rounds_to_resolve),
    )


def test_a_delta_outside_the_uncertainty_is_a_regression() -> None:
    configs = {
        "A": _config("A", [10_000, 10_050, 9_950]),
        "E": _config("E", [4_000, 4_020, 3_980]),
    }
    judgement = bench._judge(configs, "E")
    check(
        "a large, repeatable delta fails",
        judgement.failed and judgement.status() == "FAIL",
        f"{judgement.overhead_pct:+.2f}% vs ±{judgement.noise_pct:.2f}%",
    )
    check(
        "and the run resolved the budget it was judged against",
        judgement.resolved,
        f"±{judgement.noise_pct:.2f}%",
    )


def test_uncertainty_falls_as_rounds_are_added() -> None:
    """The property peak-to-peak spread does not have, and the reason the
    verdict is judged against the standard error instead."""
    few = _config("B", [10_000, 12_000, 8_000])
    many = _config("B", [10_000, 12_000, 8_000] * 4)
    check(
        "more rounds of the same distribution narrow the uncertainty",
        many.uncertainty_pct() < few.uncertainty_pct(),
        f"{many.uncertainty_pct():.2f}% vs {few.uncertainty_pct():.2f}%",
    )
    check(
        "while the peak-to-peak spread does not",
        many.spread_pct() >= few.spread_pct(),
        f"{many.spread_pct():.2f}% vs {few.spread_pct():.2f}%",
    )


def test_one_round_resolves_nothing() -> None:
    configs = {"A": _config("A", [10_000]), "B": _config("B", [5_000])}
    judgement = bench._judge(configs, "B")
    check(
        "a single round carries no confidence and is not a regression",
        not judgement.measurable and not judgement.failed,
        judgement.status(),
    )


# ── A round that measured nothing invalidates the run ────────────────────────


def test_a_round_that_served_nothing_is_invalid() -> None:
    configs = {key: _config(key, [10_000, 10_000, 10_000]) for key in bench.ORDER}
    configs["D"].rounds[1] = _round(0.0)
    broken = bench._invalid_rounds(configs)
    check("a round with no requests invalidates the run", len(broken) == 1, str(broken))
    check(
        "and it names the configuration and the round",
        broken and broken[0].startswith("D round 2:"),
        str(broken),
    )
    passed, _judgements, lines = bench._verdict(configs, True, ["SessionAuth"])
    check("the run does not pass", not passed)
    check(
        "and the report says the numbers cannot be scored",
        any("[INVALID]" in line for line in lines),
        "\n".join(lines),
    )


def test_a_round_of_refusals_is_invalid() -> None:
    configs = {key: _config(key, [10_000, 10_000, 10_000]) for key in bench.ORDER}
    configs["A"].rounds[0] = _round(9_000.0, errors=45_000)
    broken = bench._invalid_rounds(configs)
    check(
        "a round whose responses were not 2xx invalidates the run",
        len(broken) == 1 and "not 2xx" in broken[0],
        str(broken),
    )


def test_a_clean_run_is_scored() -> None:
    configs = {key: _config(key, [10_000, 10_020, 9_980]) for key in bench.ORDER}
    passed, judgements, lines = bench._verdict(configs, True, ["SessionAuth"])
    check("a clean run with no overhead passes", passed, "\n".join(lines))
    check("both gated configurations are judged", len(judgements) == 2)
    check(
        "and nothing is reported as invalid",
        not any("[INVALID]" in line for line in lines),
        "\n".join(lines),
    )


async def _with_db() -> None:
    db = Database(DB_URL, max_size=2)
    await db.connect()
    set_db(db)
    try:
        test_the_metered_configuration_carries_the_metering_middleware()
    finally:
        await db.disconnect()


def main() -> bool:
    print("── the shipped configuration ──")
    test_the_shipped_configuration_is_gated()
    asyncio.run(_with_db())

    print("\n── a verdict the run can answer ──")
    test_a_delta_inside_the_uncertainty_is_not_a_regression()
    test_a_delta_outside_the_uncertainty_is_a_regression()
    test_uncertainty_falls_as_rounds_are_added()
    test_one_round_resolves_nothing()

    print("\n── a round that measured nothing ──")
    test_a_round_that_served_nothing_is_invalid()
    test_a_round_of_refusals_is_invalid()
    test_a_clean_run_is_scored()
    return finish()


if __name__ == "__main__":
    run_main(main)
