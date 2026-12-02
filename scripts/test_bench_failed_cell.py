"""A load cell whose client never measured is a failed cell, named — never 0 rps.

wrk resolves its target with a blocking connect() before it starts; when that
connect fails (refused, or timed out) wrk prints "unable to connect …" and
exits 1 having measured nothing. The harness printed that line and then parsed
the empty output into a cell of zeros, so the sweep and its report showed
``0 rps`` — indistinguishable from a server that served nothing — and the
reason lived only in a scrolled-past log line.

The cell now carries ``client_failed`` (why the client measured nothing, ``""``
when it measured), the cell line prints ``CLIENT FAILED: …`` instead of
degradation counters, and the report names it as the cell's only cause.

Pure: wrk itself is stood in for (its exit status and its own message), so no
wrk binary or server is needed.

    uv run hyper-test bench_failed_cell
"""

# hyper-test: unit

import subprocess
from unittest import mock

from benchmarks.http import loadgen
from benchmarks.http.report import _degradation_causes
from benchmarks.http.run import _degradation_columns
from hyperdjango.testkit import check, finish, run_main

UNABLE = "unable to connect to 127.0.0.1:18981 Operation timed out"
MEASURED = """Running 2s test @ http://127.0.0.1:18981/
  4 threads and 8 connections
  Thread Stats   Avg      Stdev     Max   +/- Stdev
    Latency   100.00us   10.00us   1.00ms   90.00%
  Latency Distribution
     50%  100.00us
     90%  120.00us
     99%  200.00us
  2000 requests in 2.00s, 200.00KB read
Requests/sec:   1000.00
Transfer/sec:    100.00KB
"""


def _wrk(returncode: int, stdout: str, stderr: str) -> mock._patch:
    done = subprocess.CompletedProcess([], returncode, stdout=stdout, stderr=stderr)
    return mock.patch.object(loadgen.subprocess, "run", return_value=done)


def _drive() -> dict:
    with mock.patch.object(loadgen, "_WRK", "wrk"):
        return loadgen.run_load_wrk(
            "127.0.0.1", 18981, "/", 8, duration_s=2.0, warmup_s=0.0
        )


def main() -> bool:
    print("\n── wrk could not connect ──")
    with _wrk(1, "", UNABLE + "\n"):
        failed = _drive()
    check(
        "the cell says the client failed and why",
        failed["client_failed"] == f"wrk exited 1: {UNABLE}",
        repr(failed["client_failed"]),
    )
    check(
        "the cell line names the failure instead of printing counters",
        _degradation_columns(failed) == f"  CLIENT FAILED: wrk exited 1: {UNABLE}",
        _degradation_columns(failed),
    )
    check(
        "the report names it as the only cause: nothing was measured",
        _degradation_causes(failed)
        == [f"client failed, no measurement (wrk exited 1: {UNABLE})"],
        repr(_degradation_causes(failed)),
    )

    print("\n── wrk measured ──")
    with _wrk(0, MEASURED, ""):
        measured = _drive()
    check(
        "a measured cell has no failure and its rate",
        measured["client_failed"] == "" and measured["throughput_rps"] == 1000.0,
        f"{measured['client_failed']!r} {measured['throughput_rps']}",
    )
    check(
        "and its line carries no failure",
        "CLIENT FAILED" not in _degradation_columns(measured),
        _degradation_columns(measured),
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
