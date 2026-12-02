"""Tests for the shared schema-provisioning helper, ``hyperdjango.testkit.hyper_setup``.

The helper replaced 59 hand-rolled ``subprocess.run(["uv","run","hyper","setup",
...], timeout=60)`` call sites. What it has to guarantee, and what these tests
pin down:

1. The argv it builds is exactly the CLI contract (``--app`` / ``--drop`` /
   ``--seed`` / pass-through flags).
2. The bound is on SILENCE: an attempt is stopped when the progress file
   ``hyper setup`` writes has not grown for the bound, never for its total
   time. The default is :data:`STALL_S`; an explicit ``stall=`` and the
   environment override win over it, and a malformed override is ignored
   rather than fatal. (That a slow, progressing setup is never stopped and a
   stalled one is, is proven in ``scripts/test_setup_stall_detector.py``.)
3. A stalled attempt is RETRIED (``--drop`` makes provisioning idempotent) and
   a refused one is NOT — a bad app spec fails fast and loudly.
4. Stopping a stalled attempt reaches the grandchild: ``uv run hyper setup``
   means the process doing DDL is not the direct child, and one left running
   would corrupt the retry.
5. The failure message names the app, the elapsed time, the load average and
   what the stalled attempt showed.
6. A stalled attempt is aborted with SIGABRT under faulthandler, so its report
   carries the Python frame it was stopped inside (and the database snapshot
   taken just before) instead of a guess that it was starved.

Usage:
    uv run hyper-test hyper_setup_helper
"""

# hyper-test: db_isolated

import os
import sys

from hyperdjango.procsignal import process_alive
from hyperdjango.testkit import (
    HyperSetupError,
    SetupAttempt,
    SetupFailure,
    SetupFailureKind,
    check,
    finish,
    hyper_setup,
    resolve_policy,
    run_main,
    setup_command,
    wait_until,
)
from hyperdjango.testkit.budgetcredit import BUDGET_CREDIT_ENV, read_budget_credit
from hyperdjango.testkit.dbsetup import (
    ATTEMPTS,
    PROJECT_ROOT,
    STALL_OVERRIDE_ENV,
    STALL_S,
    _run_once,
)
from hyperdjango.testkit.hangreport import HANG_MARKER
from hyperdjango.testkit.stallwatch import scratch_path

LOGS = PROJECT_ROOT / "logs"
# A service small enough that provisioning it is a sub-second operation on a
# quiet machine, so the live checks measure the helper and not the app.
LIVE_APP = "services.cms_lite.app:app"
LIVE_SEED = "services.cms_lite.seed:run"


def _with_env(**overrides: str | None):
    """Apply env overrides, returning a restore callable."""
    # env-boundary: these tests exercise the runner's env contract itself, so
    # they must write the same variables the runner writes.
    previous = {k: os.environ.get(k) for k in overrides}

    def restore() -> None:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    for key, value in overrides.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    return restore


# ── 1. argv contract ─────────────────────────────────────────────────────────


def test_command() -> None:
    check(
        "argv drops and seeds by default shape",
        setup_command("a:app", seed="a.seed:run")
        == [
            "uv",
            "run",
            "hyper",
            "setup",
            "--app",
            "a:app",
            "--drop",
            "--yes",
            "--seed",
            "a.seed:run",
        ],
    )
    check(
        "argv omits --drop when drop=False",
        "--drop" not in setup_command("a:app", drop=False),
    )
    check(
        "argv omits --seed when no seed given",
        "--seed" not in setup_command("a:app"),
    )
    check(
        "extra args are appended verbatim",
        setup_command(
            "a:app", drop=False, extra_args=["--drop", "--yes", "--seed", "s:run"]
        )[-4:]
        == ["--drop", "--yes", "--seed", "s:run"],
    )


# ── 2. stall policy ──────────────────────────────────────────────────────────


def test_policy() -> None:
    restore = _with_env(**{STALL_OVERRIDE_ENV: None})
    try:
        policy = resolve_policy()
        check("attempts include exactly one retry", policy.attempts == ATTEMPTS)
        check("the default bound is STALL_S", policy.stall_s == STALL_S)
        check("the default is not marked explicit", not policy.explicit)
        check("the policy describes its bound", "no-progress" in policy.describe())
        check(
            "an explicit argument sets the bound",
            resolve_policy(3.25).stall_s == 3.25 and resolve_policy(3.25).explicit,
        )
    finally:
        restore()

    restore = _with_env(**{STALL_OVERRIDE_ENV: "7.5"})
    try:
        policy = resolve_policy()
        check("the env override sets the bound", policy.stall_s == 7.5)
        check("the env override is marked explicit", policy.explicit)
        check(
            "an explicit argument beats the env override",
            resolve_policy(3.25).stall_s == 3.25,
        )
    finally:
        restore()

    restore = _with_env(**{STALL_OVERRIDE_ENV: "not-a-number"})
    try:
        check(
            "a malformed override falls back instead of failing the file",
            resolve_policy().stall_s == STALL_S,
        )
    finally:
        restore()

    try:
        resolve_policy(0.0)
    except ValueError:
        check("a non-positive bound is refused", True)
    else:
        check("a non-positive bound is refused", False, "no error")


# ── 4. process-group kill ────────────────────────────────────────────────────


def test_group_kill() -> None:
    LOGS.mkdir(parents=True, exist_ok=True)
    pidfile = LOGS / f"hyper_setup_group_kill_{os.getpid()}.pid"
    pidfile.unlink(missing_ok=True)
    # A direct child that waits, plus a long-lived GRANDCHILD that records its
    # own pid — the shape of `uv run hyper setup`, where the process doing the
    # DDL is not the one we spawned. Killing only the child would leave the
    # grandchild running its DDL underneath the retry.
    #
    # The grandchild records its pid atomically (a whole file renamed into
    # place) and only THEN reports one step, then goes silent: the stall is
    # measured from the last step, so the kill cannot land before the pid is
    # on disk however long the grandchild waits to be scheduled. (Recording
    # with a bare `echo $$ > file` and no step let a loaded host kill the group
    # between the shell creating the file and writing to it.)
    staged = pidfile.with_suffix(".tmp")
    grandchild_sh = (
        f"echo $$ > {staged} && mv {staged} {pidfile}"
        ' && echo recorded >> "$HYPER_SETUP_PROGRESS"; sleep 60'
    )
    argv = ["/bin/sh", "-c", f"sh -c '{grandchild_sh}' & wait"]
    run = _run_once(argv, stall_s=1.5, env=None, cwd=PROJECT_ROOT)
    check("a silent attempt reports as stalled", run.stalled)
    check("a stalled attempt has no return code", run.returncode is None)
    check(
        "it reported the one step before its silence",
        run.progress_marks == 1 and run.last_progress == "recorded",
        f"{run.progress_marks} step(s), last {run.last_progress!r}",
    )
    check("the grandchild recorded itself", pidfile.exists())
    if pidfile.exists():
        grandchild = int(pidfile.read_text().strip())
        reaped = True
        try:
            wait_until(
                lambda: not process_alive(grandchild),
                timeout_s=10.0,
                desc="grandchild exit",
            )
        except TimeoutError:
            reaped = False
        check(
            "the grandchild died with its group",
            reaped,
            f"pid {grandchild} still alive",
        )
    pidfile.unlink(missing_ok=True)


# ── 6. a stalled attempt reports where it was ─────────────────────────────────

#: A child that parks in a named function, the shape of a `hyper setup` stuck
#: inside one call. Written to a file: the harness never runs inline programs.
_PARKED_SOURCE = (
    "import time\n\n\n"
    "def parked_in_pool_open():\n"
    "    time.sleep(120)\n\n\n"
    "parked_in_pool_open()\n"
)


def test_killed_attempt_reports_its_stack() -> None:
    LOGS.mkdir(parents=True, exist_ok=True)
    script = LOGS / f"hyper_setup_parked_{os.getpid()}.py"
    script.write_text(_PARKED_SOURCE)
    try:
        run = _run_once(
            [sys.executable, str(script)], stall_s=2.0, env=None, cwd=PROJECT_ROOT
        )
    finally:
        script.unlink(missing_ok=True)
    check("the parked attempt is stopped as stalled", run.stalled)
    check(
        "the abort wrote the Python stack (faulthandler was on)",
        HANG_MARKER in run.stack,
        run.stack or "(no stack)",
    )
    check(
        "the innermost frame names the call it was stopped inside",
        "parked_in_pool_open" in run.innermost,
        run.innermost or "(no frame)",
    )
    failure = SetupFailure(
        app="services.x.app:app",
        seed=None,
        kind=SetupFailureKind.STALLED,
        attempts=(
            SetupAttempt(
                index=1,
                elapsed_s=run.elapsed_s,
                stall_s=2.0,
                returncode=None,
                stalled=True,
                stack=run.stack,
                innermost=run.innermost,
                db_snapshot=run.db_snapshot,
            ),
        ),
        load_average=(1.0, 1.0, 1.0),
        output_tail="",
    )
    text = failure.describe()
    check(
        "the report states the call the attempt was stopped inside",
        "stopped inside:" in text and "parked_in_pool_open" in text,
        text,
    )
    check(
        "the report states what the database showed",
        "At the kill the database" in text,
        text,
    )
    check("the report no longer guesses starvation", "starved" not in text, text)


# ── 3. fail fast on refusal ─────────────────────────────────────────────────


def test_bad_app_fails_fast() -> None:
    try:
        hyper_setup("services.not_a_real_service.app:app")
    except HyperSetupError as exc:
        failure = exc.failure
        check("a bad app spec raises the named error", True)
        check(
            "a refusal is classified as rejected",
            failure.kind is SetupFailureKind.REJECTED,
        )
        check("a refusal is NOT retried", len(failure.attempts) == 1)
        check(
            "a refusal fails fast rather than burning the ceiling",
            not failure.attempts[0].stalled
            and failure.attempts[0].returncode not in (None, 0),
            repr(failure.attempts[0]),
        )
        check("the refusal carries the CLI's own output", bool(failure.output_tail))
        check(
            "the message points at the app rather than the schedule",
            "refused" in str(exc),
        )
    else:
        check("a bad app spec raises the named error", False, "no exception raised")


# ── live provisioning ────────────────────────────────────────────────────────


def test_live_setup() -> None:
    # Returning at all means the CLI exited 0 without a stall; there is no
    # latency claim to make here, and asserting one would be a timing
    # assertion on a machine running the rest of the suite.
    credit_file = scratch_path("budget_credit_probe_")
    restore = _with_env(**{BUDGET_CREDIT_ENV: str(credit_file)})
    try:
        hyper_setup(LIVE_APP, seed=LIVE_SEED)
        credited = read_budget_credit(credit_file)
    finally:
        restore()
        credit_file.unlink(missing_ok=True)
    check("a real app provisions without raising", True)
    check(
        "a setup that progressed to its end credits its time to the file's budget",
        credited > 0,
        f"credited={credited}",
    )
    # Idempotent by construction: that is what makes the retry safe.
    hyper_setup(LIVE_APP, seed=LIVE_SEED)
    check("provisioning twice in a row is safe", True)


# ── 5. failure description ───────────────────────────────────────────────────


def test_failure_shape() -> None:
    attempts = (
        SetupAttempt(
            index=1,
            elapsed_s=66.0,
            stall_s=60.0,
            returncode=None,
            stalled=True,
            progress_marks=12,
            last_progress="sql CREATE TABLE ht_tickets",
        ),
        SetupAttempt(
            index=2,
            elapsed_s=66.0,
            stall_s=60.0,
            returncode=None,
            stalled=True,
            progress_marks=12,
            last_progress="sql CREATE TABLE ht_tickets",
        ),
    )
    failure = SetupFailure(
        app="services.x.app:app",
        seed=None,
        kind=SetupFailureKind.STALLED,
        attempts=attempts,
        load_average=(12.5, 11.0, 9.0),
        output_tail="",
    )
    check("total elapsed sums the attempts", failure.total_elapsed_s == 132.0)
    text = failure.describe()
    check("a seedless failure says so", "(none)" in text)
    check("every attempt is itemised", "attempt 1:" in text and "attempt 2:" in text)
    check("the no-progress bound is named", "after 60s with no progress" in text)
    check(
        "the last reported step is named",
        "The last step it reported: sql CREATE TABLE ht_tickets" in text,
        text,
    )
    check("the load average is reported", "12.50" in text)
    check("the error message is the description", str(HyperSetupError(failure)) == text)


def main() -> bool:
    test_command()
    test_policy()
    test_group_kill()
    test_killed_attempt_reports_its_stack()
    test_bad_app_fails_fast()
    test_live_setup()
    test_failure_shape()
    return finish()


if __name__ == "__main__":
    run_main(main)
