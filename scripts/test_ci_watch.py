"""scripts/ci_watch.py reads a CI job log the way the runner wrote it.

# hyper-test: unit

Run: uv run hyper-test ci_watch

The parsers behind ``ci_watch.py report`` are pure functions over log text;
this feeds them text shaped exactly as the runner and GitHub produce it (no
network):

* clean_log removes colour escapes and GitHub's per-line timestamps;
* failed_files reads the runner's closing "Failed files:" section -- each
  file's failure count, exit code and first detail lines, pointer lines
  ("→ subprocess log", "Full output") dropped, a negative exit (a timeout)
  read as one -- and stops at the closing rule;
* fail_fast_stop reads the --fail-fast line, and is None without one;
* signature_counts counts only signatures present;
* failure_matrix orders files by how many jobs they failed in;
* commit_for_tree names the newest commit with a tree, or None.

Peak RSS: ~40 MB.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from ci_watch import (  # noqa: E402
    FailedFile,
    clean_log,
    commit_for_tree,
    fail_fast_stop,
    failed_files,
    failure_matrix,
    progress,
    signature_counts,
)

from hyperdjango.testkit import check, finish, run_main  # noqa: E402

PREFIX = "2026-12-01 14:12:07.700874 | INFO     | hyperdjango.test_runner:main:4909 - "

RAW = (
    "2026-12-01T14:12:04.9617Z \x1b[33m  FAIL  \x1b[0mroute_epoch_slot_recycling      ?   550ms\n"
    "2026-12-01T14:12:04.9618Z "
    + "2026-12-01 14:12:04.961673 | WARNING  | hyperdjango.test_runner:_async_main:4018 - "
    "--fail-fast: route_epoch_slot_recycling failed; stopped 2 running file(s) and "
    "started 2007 fewer -- the summary counts only what finished\n"
    "2026-12-01T14:12:07.7Z 2026-12-01 14:12:07.700800 | INFO     | "
    "hyperdjango.test_runner:main:4906 - Failed files:\n"
    f"2026-12-01T14:12:07.7Z {PREFIX}  route_epoch_slot_recycling: 0 failures (exit 127)\n"
    "2026-12-01T14:12:07.7Z     → subprocess log: /x/route_epoch_slot_recycling.log\n"
    "2026-12-01T14:12:07.7Z     560 workers against a 512-slot pool\n"
    "2026-12-01T14:12:07.7Z     cannot allocate memory for thread-local data: ABORT\n"
    f"2026-12-01T14:12:07.7Z {PREFIX}  metric_shards: 1 failures (exit -1)\n"
    "2026-12-01T14:12:07.7Z     Full output: /x/metric_shards.log\n"
    "2026-12-01T14:12:07.7Z     TIMEOUT\n"
    "2026-12-01T14:12:07.7Z ======================================================================\n"
    "2026-12-01T14:12:07.7Z   after the rule: not part of any block\n"
)


def main() -> bool:
    log = clean_log(RAW)
    check(
        "clean_log removes colour escapes and GitHub's timestamps",
        "\x1b" not in log and "2026-12-01T" not in log and "  FAIL  route_epoch" in log,
        log[:200],
    )

    files = failed_files(log)
    check(
        "failed_files reads every block, in order",
        [f.name for f in files] == ["route_epoch_slot_recycling", "metric_shards"],
        str(files),
    )
    if len(files) == 2:
        first, second = files
        check(
            "the failure count and exit code are read; a negative exit stays negative",
            (first.failures, first.exit_code, second.failures, second.exit_code)
            == (0, 127, 1, -1),
            str(files),
        )
        check(
            "detail keeps what the file said, drops the pointer lines",
            first.detail
            == (
                "560 workers against a 512-slot pool",
                "cannot allocate memory for thread-local data: ABORT",
            )
            and second.detail == ("TIMEOUT",),
            str(files),
        )
    check("no section, no files", failed_files("Total: 1/1 tests passed\n") == [])

    stop = fail_fast_stop(log)
    check(
        "fail_fast_stop names the file, how many it stopped and never started",
        stop is not None
        and (stop.name, stop.stopped, stop.not_started)
        == ("route_epoch_slot_recycling", 2, 2007),
        str(stop),
    )
    current = fail_fast_stop(
        "--fail-fast: x_file failed; cancelled 789 unfinished file(s) (running or "
        "waiting for a lane) and started 0 fewer -- the summary counts only what "
        "finished"
    )
    check(
        "the current wording reads the same (cancelled files, none unstarted)",
        current is not None
        and (current.name, current.stopped, current.not_started) == ("x_file", 789, 0),
        str(current),
    )
    check("no --fail-fast line, no stop", fail_fast_stop("Total: 1/1\n") is None)

    counts = dict(signature_counts(log))
    check(
        "signature_counts counts what is there and nothing else",
        counts == {"thread-local data abort": 1, "timeout": 1},
        str(counts),
    )

    matrix = failure_matrix(
        {
            "test (ubuntu-latest)": [
                FailedFile("a", 1, 1, ()),
                FailedFile("b", 1, 1, ()),
            ],
            "test (macos-latest)": [FailedFile("b", 1, 1, ())],
        }
    )
    check(
        "failure_matrix puts the most widespread file first, with its jobs",
        matrix
        == [
            ("b", ["test (ubuntu-latest)", "test (macos-latest)"]),
            ("a", ["test (ubuntu-latest)"]),
        ],
        str(matrix),
    )

    live = (
        "  pass  a_file          3/3   10ms  [1/2014 (0%), 9s elapsed]\n"
        "  FAIL  b_file          0/1   20ms  [2/2014 (0%), 9s elapsed, ~2h31m left]\n"
        f"{PREFIX}  c_file: held 20.5s for load (load 11.8, limit 12.0) -- under\n"
        f"{PREFIX}  d_file: waited 4.0s for lane unit\n"
        f"{PREFIX}  e_file: waited 0.0s for lane host\n"
    )
    p = progress(live)
    check(
        "progress counts finished files, load holds, real lane waits and the run total",
        (
            p.passed,
            p.failed,
            p.load_holds,
            p.load_held_s,
            p.lane_waits,
            p.lane_waited_s,
            p.total,
        )
        == (1, 1, 1, 20.5, 1, 4.0, 2014),
        str(p),
    )

    history = [("c3", "t2", "third"), ("c2", "t2", "second"), ("c1", "t1", "first")]
    check(
        "commit_for_tree names the NEWEST commit carrying the tree",
        commit_for_tree("t2", history) == ("c3", "third"),
    )
    check("an unknown tree names no commit", commit_for_tree("t9", history) is None)
    return finish()


if __name__ == "__main__":
    run_main(main)
