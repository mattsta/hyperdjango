#!/usr/bin/env python3
# hyper-test: e2e
"""Smoke test for the organizations overhead benchmark.

The bench is a gate, so the gate itself has to be known-working: a harness that
silently stopped producing numbers would report PASS forever. This runs it for
one short round and asserts it produced a complete, well-formed report — every
configuration the bench declares, non-zero throughput and no non-2xx responses
on each, the session-size measurement for both membership counts, the
structural "not installed" proof, and the middleware stack of the metered
configuration, which is the one the budget is actually about.

It does NOT assert the overhead budget. A test suite runs under whatever load
the machine is carrying, and gating a throughput comparison there would be
noise, not a guarantee; the budget is scored by the bench itself on a quiet
machine.

Usage:
    uv run hyper-test bench_orgs_overhead
"""

import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from bench_orgs_overhead import (  # noqa: E402
    FANOUT_COUNT,
    GATED,
    LOGS,
    ORDER,
    control_stack_is_clean,
)

from hyperdjango.testkit import check, finish, run_main  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def _invalid_round_output(stdout: str) -> str:
    """The bench's printed wrk output for every round that did not measure
    serving, or "" when every round did."""
    lines = stdout.splitlines()
    kept: list[str] = []
    for i, line in enumerate(lines):
        if "round did not measure serving" in line:
            kept.extend(lines[i : i + 40])
    return "\n".join(kept)


def run() -> bool:
    # The structural half of the budget, checked directly: an application that
    # never installs the layer carries none of its middleware.
    clean, names = control_stack_is_clean()
    check("control app has no organization middleware", clean, " → ".join(names))

    report = LOGS / "bench_orgs_overhead.json"
    if report.exists():
        report.unlink()

    proc = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "bench_orgs_overhead.py"),
            "--rounds",
            "1",
            "--duration",
            "2s",
            "--threads",
            "1",
            "--connections",
            "4",
            "--load-note",
            "Load note: smoke run inside the test suite — numbers are not a verdict.",
        ],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=600,
    )
    # A FAIL verdict exits 1 and is a legitimate outcome under suite load; only
    # a crash (no report written) is a failure of the harness.
    check(
        "bench produced logs/bench_orgs_overhead.json",
        report.exists(),
        f"rc={proc.returncode}\n{proc.stdout[-2000:]}\n{proc.stderr[-2000:]}",
    )
    if not report.exists():
        return finish()

    check(
        "bench produced logs/bench_orgs_overhead.txt",
        (LOGS / "bench_orgs_overhead.txt").exists(),
    )

    data = json.loads(report.read_text())
    configs = {entry["key"]: entry for entry in data["configs"]}
    check(
        f"{len(ORDER)} configurations measured",
        sorted(configs) == sorted(ORDER),
        repr(sorted(configs)),
    )
    check(
        "the metered configuration is one of them and is gated",
        "E" in configs and "E" in GATED,
        f"{sorted(configs)} gated={GATED}",
    )
    check(
        "and it carries the metering middleware the control does not",
        "MeteringMiddleware" in data["metered_middleware"]
        and "MeteringMiddleware" not in data["control_middleware"],
        f"{data['metered_middleware']} vs {data['control_middleware']}",
    )

    for key in ORDER:
        entry = configs.get(key, {})
        # A round that served nothing is explained by wrk's own lines (socket
        # errors, timeouts), which the bench prints for every invalid round;
        # they travel with the failure instead of being dropped with stdout.
        check(
            f"{key}: throughput measured",
            entry.get("median_rps", 0) > 0,
            f"{entry!r}\n{_invalid_round_output(proc.stdout)}",
        )
        check(f"{key}: no non-2xx responses", entry.get("errors", 1) == 0, repr(entry))

    check(
        "B is a 1-membership session",
        configs["B"]["memberships"] == 1,
        repr(configs["B"]),
    )
    check(
        f"C is a {FANOUT_COUNT}-membership session",
        configs["C"]["memberships"] == FANOUT_COUNT,
        repr(configs["C"]),
    )
    sizes = data["session_bytes"]
    check(
        "session payload grows with membership count",
        sizes["fifty_memberships"] > sizes["one_membership"] > 0,
        repr(sizes),
    )
    check(
        "structural not-installed proof recorded", data["control_stack_clean"] is True
    )
    check(
        "verdict line present",
        data["verdict"] in ("PASS", "FAIL"),
        repr(data.get("verdict")),
    )
    check("load note recorded", bool(data["load_note"]))
    check(
        "every gated configuration is scored",
        sorted(j["config"] for j in data["judgements"]) == sorted(GATED),
        repr(data["judgements"]),
    )
    check(
        "and each score says whether the run resolved the budget",
        all(
            j["status"] in ("PASS", "FAIL", "UNRESOLVED") and "resolved" in j
            for j in data["judgements"]
        ),
        repr(data["judgements"]),
    )

    print(
        "\n  "
        + " | ".join(f"{key} {configs[key]['median_rps']:,.0f} rps" for key in ORDER)
        + f" | verdict {data['verdict']}"
    )
    return finish()


if __name__ == "__main__":
    run_main(run)
