"""Contract tests for runner teardown surviving interpreter shutdown.

Test-database teardown is registered with `atexit` as a backstop, and by the
time those handlers run the interpreter has already told the thread pools to
stop. Submitting to a `ThreadPoolExecutor` then raises `RuntimeError: cannot
schedule new futures after interpreter shutdown`, which printed a traceback
over the tail of the session log — after the results, so harmless to the run
and corrosive to the artifact anyone reads afterwards.

`_map_parallel` is the one place that decides how the teardown work is spread,
so these tests pin its two shutdown behaviours (predicted and caught) and that
it is what the slot-release path actually goes through.
"""

import concurrent.futures
import os
import subprocess
from pathlib import Path
from unittest.mock import patch

from hyperdjango import test_runner
from hyperdjango.testkit.dbrelease import DEFERRED_DROPS_ENV
from hyperdjango.testkit.dbslots import SlotLease, SlotReport, SlotState


def _outside_a_run() -> dict[str, str]:
    """This process's environment without the enclosing run's ledger.

    Under hyper-test the file runs INSIDE a suite, where a release hands its
    names to the outer run instead of dropping; these tests are about the
    drop the outermost run performs, so they take that position.
    """
    return {k: v for k, v in os.environ.items() if k != DEFERRED_DROPS_ENV}


def test_work_is_parallel_in_normal_operation():
    seen: list[int] = []
    result = test_runner._map_parallel(
        lambda n: seen.append(n) or n * 2, [1, 2, 3], max_workers=3
    )
    assert result == [2, 4, 6]
    assert sorted(seen) == [1, 2, 3]


def test_an_empty_batch_never_touches_a_pool():
    with patch.object(
        concurrent.futures, "ThreadPoolExecutor", side_effect=AssertionError("no pool")
    ):
        assert test_runner._map_parallel(lambda n: n, []) == []


def test_shutdown_is_predicted_and_the_work_still_runs():
    """`sys.is_finalizing()` short-circuits to the calling thread."""
    with (
        patch.object(test_runner.sys, "is_finalizing", return_value=True),
        patch.object(
            concurrent.futures,
            "ThreadPoolExecutor",
            side_effect=AssertionError("must not schedule during shutdown"),
        ),
    ):
        assert test_runner._map_parallel(lambda n: n * 2, [1, 2, 3]) == [2, 4, 6]


def test_a_pool_that_refuses_falls_back_instead_of_raising():
    """The executor's own shutdown flag can trip before finalizing is visible."""
    with patch.object(
        concurrent.futures,
        "ThreadPoolExecutor",
        side_effect=RuntimeError(
            "cannot schedule new futures after interpreter shutdown"
        ),
    ):
        assert test_runner._map_parallel(lambda n: n + 1, [1, 2]) == [2, 3]


def test_releasing_slots_goes_through_the_shutdown_safe_path():
    """The atexit path resets the run's slots without reaching a pool, and
    releases every lease — and drops nothing."""
    reset: list[str] = []
    dropped: list[list[str]] = []

    def _fake_run(cmd, **kw):
        if cmd[0] == "dropdb":
            dropped.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def _fake_reset(name, on_progress=None):
        # The reset runs its own watched psql session; what matters here is
        # that it is reached for every slot, from the calling thread.
        reset.append(name)
        return SlotReport(name, SlotState.REUSED)

    leases = [
        SlotLease(0, "hd_slot_0a1b2c_0", Path("/nonexistent/0.lock")),
        SlotLease(1, "hd_slot_0a1b2c_1", Path("/nonexistent/1.lock")),
    ]
    test_runner._leases.extend(leases)
    try:
        with (
            patch.object(test_runner.sys, "is_finalizing", return_value=True),
            patch.object(
                concurrent.futures,
                "ThreadPoolExecutor",
                side_effect=AssertionError("must not schedule during shutdown"),
            ),
            patch.object(test_runner.subprocess, "run", side_effect=_fake_run),
            patch.object(test_runner, "reset_slot", side_effect=_fake_reset),
            patch.dict(os.environ, _outside_a_run(), clear=True),
        ):
            test_runner._release_run_databases()
    finally:
        for lease in leases:
            if lease in test_runner._leases:
                test_runner._leases.remove(lease)

    # Each slot is reset.
    assert sorted(set(reset)) == ["hd_slot_0a1b2c_0", "hd_slot_0a1b2c_1"]
    assert not dropped
    assert not test_runner._leases


def test_teardown_after_a_completed_run_is_a_no_op():
    """`main` releases before the atexit point, so the backstop finds nothing."""
    assert not test_runner._leases
    with patch.object(
        test_runner.subprocess, "run", side_effect=AssertionError("nothing to do")
    ):
        test_runner._release_run_databases()
