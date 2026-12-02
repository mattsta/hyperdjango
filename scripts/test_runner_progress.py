"""The runner says how far a run has got: done/total on every result line.

# hyper-test: unit

Run: uv run hyper-test runner_progress

Why: a full run is a couple of thousand files, and its log gave no way to
tell whether five remained or five thousand. Every result line now ends with
``[done/total (pct%), elapsed, ~left]`` (RunProgress), and a progress line
names what is running every PROGRESS_INTERVAL_S. This holds the arithmetic:

* the count, the percentage and the elapsed time;
* the estimate is the pace so far over what remains, and is absent at the end
  (nothing left) and before the first file finishes (no pace yet);
* durations read as 9s / 12m05s / 1h02m;
* a run with no files says nothing (no division by zero, no suffix).

A real nested run's result line carrying the counter is held by
scripts/test_runner_fail_fast.py.

Peak RSS: ~60 MB.
"""

from __future__ import annotations

import time

from hyperdjango.test_runner import RunProgress, _clock
from hyperdjango.testkit import check, finish, run_main


def main() -> bool:
    check(
        "durations read as seconds, minutes, hours",
        (_clock(9), _clock(725), _clock(3725), _clock(-3))
        == ("9s", "12m05s", "1h02m", "0s"),
    )

    progress = RunProgress()
    progress.begin(4)
    check(
        "before any file: the count and no estimate",
        progress.status().startswith("0/4 (0%), ") and "left" not in progress.status(),
        progress.status(),
    )
    progress.started = time.perf_counter() - 60
    suffix = progress.finished_one()
    check(
        "one of four after a minute: 25%, and ~3 minutes left at that pace",
        suffix.startswith("  [1/4 (25%), 1m00s elapsed, ~3m0")
        and suffix.endswith(" left]"),
        suffix,
    )
    for _ in range(3):
        last = progress.finished_one()
    check(
        "the last file: 100% and no estimate",
        "[4/4 (100%)" in last and "left" not in last,
        last,
    )

    empty = RunProgress()
    empty.begin(0)
    check(
        "a run with no files carries no suffix",
        empty.finished_one() == "" and empty.status() == "",
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
