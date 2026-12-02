"""Provision a service app's schema — the ONE way a test or benchmark runs
``hyper setup``.

Every end-to-end suite starts by recreating its app's tables from the model
definitions (``hyper setup --app ... --drop --seed ...``). Each suite used to
spawn that subprocess itself with a hand-written literal timeout calibrated for
an idle machine; under the full parallel suite that literal killed healthy
setups, and the file reported zero tests with no stated reason.

:func:`hyper_setup` is that provisioning step, once:

- **A setup is stopped when it stops making progress, never for being slow.**
  The command writes a line for every step it takes — each phase, and each
  statement as it is sent — to a file this helper names
  (:data:`hyperdjango.setup_progress.SETUP_PROGRESS_ENV`), and an attempt is
  stopped only after that file has not grown for :data:`STALL_S` seconds.
  The total-time ceiling this replaced was the wrong detector: inside a full
  run a hyperticket setup was killed at its 76 s ceiling in the middle of a
  DDL batch that was running (no lock waits, the statement two seconds old),
  then again at 50 s on the retry — slow and progressing, killed twice, and
  the file failed. A ceiling long enough never to do that is too long to
  report a genuinely stuck setup in useful time; silence separates the two.
- **A stall is retried once; a rejection is not.** ``--drop`` makes
  provisioning idempotent, so re-running after a stall is safe. A non-zero
  exit is a real answer from the CLI (a bad app spec, a broken model, an
  unreachable database) and is raised immediately.
- **The child is killed as a group.** ``hyper setup`` runs under ``uv``, so the
  process that does the DDL is a grandchild; the child gets its own session
  and the whole group is signalled.
- **A stall says where it was.** At the stall the attempt's own pools are read
  from inside its processes (``hangreport.client_pool_snapshot``: size, in
  use, threads waiting for a connection -- a wait no backend row shows), then
  the database (lock waits, and every backend stuck in one state), then the
  attempt's group is aborted with SIGABRT; the child runs with faulthandler
  on, so it writes its Python stack before it dies. :class:`HyperSetupError`
  carries the last step the command reported, the frame it was stopped
  inside, what its pools and the server were doing, every attempt's elapsed
  time, the load average and the CLI's own output tail.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO

from hyperdjango.enums import StrEnum
from hyperdjango.poolprobe import POOL_PROBE_ENV
from hyperdjango.procsignal import (
    read_process_snapshot,
    signal_owned_group,
    stop_owned_group,
)
from hyperdjango.setup_progress import SETUP_PROGRESS_ENV
from hyperdjango.testkit.budgetcredit import LiveCredit
from hyperdjango.testkit.hangreport import (
    ClientPoolSnapshot,
    DatabaseSnapshot,
    client_pool_snapshot,
    database_snapshot,
    hang_excerpt,
    innermost_frame,
    make_pool_probe_dir,
)
from hyperdjango.testkit.stallwatch import (
    ProgressStream,
    scratch_file,
    scratch_path,
    watch,
)

# ── Environment contract ─────────────────────────────────────────────────────
# The test runner owns these. A caller outside the runner (a benchmark, a
# developer running one file by hand) sees none of them.

#: Set to ``"1"`` by the runner for every file in the parallel fleet.
PARALLEL_ENV = "HYPER_TEST_PARALLEL"
#: Wall-clock seconds the runner allows the calling file, as a decimal string.
FILE_BUDGET_ENV = "HYPER_TEST_FILE_BUDGET"
#: Explicit no-progress bound override, in seconds, for the whole run.
STALL_OVERRIDE_ENV = "HYPER_TEST_SETUP_STALL"

# ── Stall policy ─────────────────────────────────────────────────────────────

#: Seconds without a progress line after which an attempt is stopped. The
#: longest silence a healthy setup has is start-up — ``uv run``, the
#: interpreter and importing the app before the first line after "loading" —
#: or one statement; on the reference machine the WHOLE setup takes 0.8-1.7 s
#: alone and at most 43 s inside a full run, so one silent minute is a setup
#: that has stopped. A DDL statement waiting on a lock is refused by the server
#: at its 30 s ``lock_timeout`` well inside this, and the command moves on.
STALL_S = 60.0
#: Attempts, including the first. A stalled attempt is retried once.
ATTEMPTS = 2
#: Budget assumed for a caller the runner did not schedule (benchmarks, a
#: single file run by hand).
SOLO_FILE_BUDGET_S = 240.0
#: Pause between a stopped attempt and the retry.
RETRY_SETTLE_S = 2.0
#: Grace given to a killed process group before escalating to SIGKILL.
GROUP_KILL_GRACE_S = 5.0
#: How long an aborted attempt gets to write its stack and exit.
ABORT_COLLECT_S = 10.0
#: The CLI output kept for a failure report.
OUTPUT_TAIL_CHARS = 1200

#: Repository root — the working directory ``hyper setup`` needs to import
#: ``services.*`` and the framework itself.
PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent


class SetupFailureKind(StrEnum):
    """Why provisioning ended without a schema."""

    #: Every attempt stopped making progress and was stopped.
    STALLED = "stalled"
    #: ``hyper setup`` ran to completion and refused. A real answer.
    REJECTED = "rejected"


@dataclass(frozen=True, slots=True)
class SetupAttempt:
    """One ``hyper setup`` invocation and how it ended."""

    index: int
    elapsed_s: float
    #: The no-progress bound the attempt ran under.
    stall_s: float
    returncode: int | None
    stalled: bool
    #: Progress lines the command wrote: steps it completed or started.
    progress_marks: int = 0
    #: The last progress line: the step it was inside when it stopped.
    last_progress: str = ""
    #: For a stalled attempt: its Python frames at the kill (faulthandler).
    stack: str = ""
    #: For a stalled attempt: the call it was inside, as one ``File ...`` line.
    innermost: str = ""
    #: For a stalled attempt: what its own pools were doing at the kill.
    pools: ClientPoolSnapshot = ClientPoolSnapshot()
    #: For a stalled attempt: what the database was doing at the kill.
    db_snapshot: DatabaseSnapshot = DatabaseSnapshot()

    def describe(self) -> str:
        if self.stalled:
            return (
                f"attempt {self.index}: {self.elapsed_s:.1f}s, stopped after "
                f"{self.stall_s:.0f}s with no progress ({self.progress_marks} "
                f"step(s) reported, last: {self.last_progress or '(none)'})"
            )
        return f"attempt {self.index}: {self.elapsed_s:.1f}s, exit {self.returncode}"


@dataclass(frozen=True, slots=True)
class SetupFailure:
    """Everything a reader needs to act on a failed provisioning step."""

    app: str
    seed: str | None
    kind: SetupFailureKind
    attempts: tuple[SetupAttempt, ...]
    load_average: tuple[float, float, float]
    output_tail: str

    @property
    def total_elapsed_s(self) -> float:
        return sum(a.elapsed_s for a in self.attempts)

    def describe(self) -> str:
        """The one-paragraph message that reaches the session log."""
        seed = self.seed or "(none)"
        load = ", ".join(f"{v:.2f}" for v in self.load_average)
        head = (
            f"hyper setup did not provision {self.app} "
            f"(seed {seed}) after {len(self.attempts)} attempt(s) "
            f"in {self.total_elapsed_s:.1f}s total; "
            f"load average {load}"
        )
        trail = "; ".join(a.describe() for a in self.attempts)
        if self.kind is SetupFailureKind.STALLED:
            parts = [head, trail, "Every attempt stopped making progress."]
            parts.extend(_stall_evidence(self.attempts[-1]))
        else:
            parts = [
                head,
                trail,
                "The CLI ran to completion and refused, so the app spec, a "
                "model definition or the database is at fault — not the "
                "schedule. Its own output follows.",
            ]
        if self.output_tail:
            parts.append(f"hyper setup output tail:\n{self.output_tail}")
        return "\n".join(parts)


def _stall_evidence(last: SetupAttempt) -> list[str]:
    """What a stalled attempt showed at its kill, in the order a reader acts."""
    lines = [
        "The last step it reported: "
        + (last.last_progress or "(none — it stalled before its first step)")
    ]
    if last.innermost:
        lines.append(f"The last attempt was stopped inside: {last.innermost}")
    else:
        lines.append(
            "The last attempt left no Python stack: it had not reached Python "
            "(still in `uv` or interpreter start-up), or it exited before "
            "faulthandler could write one."
        )
    lines.append(last.pools.describe("kill"))
    lines.append(last.db_snapshot.describe("kill"))
    if last.stack:
        lines.append(last.stack)
    return lines


class HyperSetupError(RuntimeError):
    """Provisioning failed. Carries the structured :class:`SetupFailure`."""

    def __init__(self, failure: SetupFailure) -> None:
        self.failure = failure
        super().__init__(failure.describe())


@dataclass(frozen=True, slots=True)
class SetupStallPolicy:
    """The no-progress bound for one provisioning step, and its attempts."""

    stall_s: float
    attempts: int
    explicit: bool

    def describe(self) -> str:
        source = "explicit" if self.explicit else "default"
        return f"{self.stall_s:.0f}s no-progress bound ({source})"


def _read_float_env(name: str) -> float | None:
    """Read a decimal-seconds environment value, ignoring an unusable one.

    A malformed value must not take down every e2e file in the run, so it is
    treated as absent — the default is always a safe answer.
    """
    # env-boundary: the test runner's contract with its subprocesses, not a
    # framework configuration read (those go through hyperdjango.conf).
    raw = os.environ.get(name)
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if value > 0 else None


def file_budget_seconds() -> float:
    """Wall-clock seconds the runner allows the calling file.

    The runner publishes this per file; a caller it did not schedule (a
    benchmark, or a single file run by hand) gets :data:`SOLO_FILE_BUDGET_S`.
    Anything in the toolkit that needs a ceiling derives it from here rather
    than writing a literal, so the same machine-speed assumption is not
    re-guessed in thirty places.
    """
    return _read_float_env(FILE_BUDGET_ENV) or SOLO_FILE_BUDGET_S


def resolve_policy(stall: float | None = None) -> SetupStallPolicy:
    """The no-progress bound: ``stall`` if given, else :data:`STALL_OVERRIDE_ENV`,
    else :data:`STALL_S`."""
    explicit = stall if stall is not None else _read_float_env(STALL_OVERRIDE_ENV)
    if explicit is not None:
        if explicit <= 0:
            raise ValueError(f"a no-progress bound must be positive, got {explicit!r}")
        return SetupStallPolicy(stall_s=explicit, attempts=ATTEMPTS, explicit=True)
    return SetupStallPolicy(stall_s=STALL_S, attempts=ATTEMPTS, explicit=False)


def setup_command(
    app: str,
    *,
    seed: str | None = None,
    drop: bool = True,
    extra_args: Sequence[str] = (),
) -> list[str]:
    """The exact argv every caller runs. Exposed so tests can assert it."""
    argv = ["uv", "run", "hyper", "setup", "--app", app]
    if drop:
        argv += ["--drop", "--yes"]
    if seed:
        argv += ["--seed", seed]
    argv += list(extra_args)
    return argv


def _kill_group(proc: subprocess.Popen[bytes]) -> None:
    """Signal the child's whole process group and wait for it to go.

    ``uv run hyper setup`` means the process doing DDL is a grandchild.
    Terminating only the direct child would leave it writing to the database
    while the retry drops and recreates the same tables. The group is
    addressed through :func:`stop_owned_group`, which signals it only while
    the child is unreaped and ``proc.pid`` still names it.
    """
    stop_owned_group(proc, grace_s=GROUP_KILL_GRACE_S, kill_wait_s=GROUP_KILL_GRACE_S)


@dataclass(slots=True)
class StepClock:
    """Which step of a watched ``hyper setup`` took longest, as its lines arrive.

    A progress line is written as its step STARTS, so the time until the next
    line (or the exit) belongs to that step. Resolution is the watch's poll.
    The time before the first line — ``uv run``, the interpreter, the imports —
    is the ``(start)`` step.
    """

    since: float
    step: str = "(start)"
    longest_s: float = 0.0
    longest_step: str = ""

    def arrive(self, line: str, now: float) -> None:
        text = line.strip()
        if not text:
            return
        self.close(now)
        self.step = text
        self.since = now

    def close(self, now: float) -> None:
        spent = now - self.since
        if spent > self.longest_s:
            self.longest_s = spent
            self.longest_step = self.step

    def describe(self) -> str:
        return f"longest step {self.longest_s:.1f}s: {self.longest_step[:120]}"


@dataclass(frozen=True, slots=True)
class AttemptRun:
    """What one ``hyper setup`` invocation produced."""

    elapsed_s: float
    returncode: int | None
    stalled: bool
    #: stdout + stderr, in that order.
    output: str
    progress_marks: int = 0
    last_progress: str = ""
    #: The step that took longest, and how long (see :class:`StepClock`).
    longest_step: str = ""
    #: Stalled attempts only: the Python frames faulthandler wrote at the abort.
    stack: str = ""
    #: Stalled attempts only: the one ``File ...`` line it was inside.
    innermost: str = ""
    #: Stalled attempts only: what its own pools were doing at the kill.
    pools: ClientPoolSnapshot = ClientPoolSnapshot()
    #: Stalled attempts only: what the database was doing at the kill.
    db_snapshot: DatabaseSnapshot = DatabaseSnapshot()


@dataclass(frozen=True, slots=True)
class StallEvidence:
    """What a stalled attempt was doing at its kill, read before the abort."""

    pools: ClientPoolSnapshot
    db_snapshot: DatabaseSnapshot


def _read_all(stream: IO[bytes]) -> str:
    stream.seek(0)
    return stream.read().decode("utf-8", "replace")


def _abort_for_evidence(
    proc: subprocess.Popen[bytes], probe_dir: Path
) -> StallEvidence:
    """Collect what a stalled attempt was doing, then end it.

    Read FIRST, while whatever the attempt waits on still exists, across the
    attempt's whole tree (``uv run`` starts the interpreter that holds the
    pools and connections as its child): each process's own pools, asked
    through the probe it armed in ``probe_dir``, then the database. Then the
    group gets SIGABRT: the child runs with faulthandler on, so the Python
    process writes its stack to stderr before it dies. Whatever is left of
    the group afterwards is stopped.
    """
    tree = read_process_snapshot().descendants(proc.pid)
    pids = [proc.pid, *(p.pid for p in tree)]
    pools = client_pool_snapshot(probe_dir, pids)
    snapshot = database_snapshot(client_pids=pids)
    signal_owned_group(proc, signal.SIGABRT)
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=ABORT_COLLECT_S)
    _kill_group(proc)
    return StallEvidence(pools=pools, db_snapshot=snapshot)


def _run_once(
    argv: list[str],
    *,
    stall_s: float,
    env: dict[str, str] | None,
    cwd: Path,
) -> AttemptRun:
    """One attempt, watched for progress.

    BOTH output streams go to files (a pipe nobody reads while the command
    runs would fill and block it — which would read as a stall) and are
    reported together: the CLI reports a refusal through the framework logger,
    which lands on stdout, so a stderr-only tail reads as an unexplained
    non-zero exit for exactly the failures this helper exists to explain.
    """
    progress_path = scratch_path("hyper_setup_progress_")
    stream = ProgressStream.open(progress_path)
    out = scratch_file("hyper_setup_out_")
    err = scratch_file("hyper_setup_err_")
    # env-boundary: the child's own environment, with faulthandler switched on
    # so an abort at a stall writes the Python stack (it passes through `uv
    # run` to the interpreter that does the work), and the progress file the
    # command writes its steps to.
    base_env = dict(os.environ) if env is None else env
    # The directory the attempt's processes arm their pool probes in: the
    # runner's for the calling file when it set one (so a file-level timeout
    # during setup reads them too), else one made for this attempt.
    inherited_probe_dir = base_env.get(POOL_PROBE_ENV, "")
    probe_dir = (
        Path(inherited_probe_dir) if inherited_probe_dir else make_pool_probe_dir()
    )
    child_env = {
        **base_env,
        "PYTHONFAULTHANDLER": "1",
        SETUP_PROGRESS_ENV: str(progress_path),
        POOL_PROBE_ENV: str(probe_dir),
    }
    try:
        started = time.monotonic()
        proc = subprocess.Popen(
            argv,
            stdout=out,
            stderr=err,
            cwd=str(cwd),
            env=child_env,
            start_new_session=True,  # own process group, so the kill reaches `hyper`
        )
        clock = StepClock(since=started)
        # Progressing time is credited to the file's budget as it is seen, so
        # an attempt that outlasts what is left of the budget is not stopped
        # before it can report (see budgetcredit).
        credit = LiveCredit(credited_until=started)

        def arrived(line: str) -> None:
            now = time.monotonic()
            clock.arrive(line, now)
            credit.progressed(now)

        watched = watch(proc, stream, stall_s=stall_s, on_line=arrived)
        evidence = StallEvidence(
            pools=ClientPoolSnapshot(), db_snapshot=DatabaseSnapshot()
        )
        if watched.stalled:
            credit.stalled()
            evidence = _abort_for_evidence(proc, probe_dir)
        else:
            credit.finished(time.monotonic())
        stream.new_lines()
        last = stream.last or stream.rest()
        stdout, stderr = _read_all(out), _read_all(err)
        ended = time.monotonic()
        clock.close(ended)
        elapsed = ended - started
        if watched.stalled:
            return AttemptRun(
                elapsed_s=elapsed,
                returncode=None,
                stalled=True,
                output=stdout,
                progress_marks=stream.lines,
                last_progress=last,
                stack=hang_excerpt(stderr),
                innermost=innermost_frame(stderr),
                pools=evidence.pools,
                db_snapshot=evidence.db_snapshot,
            )
        return AttemptRun(
            elapsed_s=elapsed,
            returncode=watched.returncode,
            stalled=False,
            output=f"{stdout}{stderr}",
            progress_marks=stream.lines,
            last_progress=last,
            longest_step=clock.describe(),
        )
    finally:
        stream.close()
        progress_path.unlink(missing_ok=True)
        out.close()
        err.close()
        if not inherited_probe_dir:
            shutil.rmtree(probe_dir, ignore_errors=True)


def run_setup_once(
    app: str,
    *,
    seed: str | None = None,
    drop: bool = True,
    stall: float | None = None,
    env: dict[str, str] | None = None,
    cwd: Path | str | None = None,
    extra_args: Sequence[str] = (),
) -> AttemptRun:
    """One ``hyper setup`` invocation under the no-progress bound, and what it
    produced — for a test of the command itself (its exit code, its output),
    which must not retry and must not raise. A run that is still making
    progress is never cut off by a wall clock; one that stops progressing for
    the bound is stopped and reported ``stalled``."""
    return _run_once(
        setup_command(app, seed=seed, drop=drop, extra_args=extra_args),
        stall_s=resolve_policy(stall).stall_s,
        env=env,
        cwd=Path(cwd) if cwd is not None else PROJECT_ROOT,
    )


def hyper_setup(
    app: str,
    *,
    seed: str | None = None,
    drop: bool = True,
    stall: float | None = None,
    env: dict[str, str] | None = None,
    cwd: Path | str | None = None,
    extra_args: Sequence[str] = (),
) -> None:
    """Create the app's tables from its models, and run its seed.

    Raises :class:`HyperSetupError` if provisioning does not succeed, so a
    caller never proceeds to start a server against a schema that is not there.

    Args:
        app: ``module:attr`` import path of the ``HyperApp``.
        seed: ``module:function`` seed path, or ``None`` for schema only.
        drop: Recreate tables (the default, and what makes a retry safe).
        stall: No-progress bound override, in seconds, for every attempt.
        env: Full environment for the subprocess; inherits this process's when
            omitted, matching ``subprocess`` semantics.
        cwd: Working directory; the repository root when omitted.
        extra_args: Further ``hyper setup`` flags, appended verbatim.
    """
    policy = resolve_policy(stall)
    argv = setup_command(app, seed=seed, drop=drop, extra_args=extra_args)
    root = Path(cwd) if cwd is not None else PROJECT_ROOT

    attempts: list[SetupAttempt] = []
    output = ""
    for index in range(1, policy.attempts + 1):
        run = _run_once(argv, stall_s=policy.stall_s, env=env, cwd=root)
        output = run.output
        attempts.append(
            SetupAttempt(
                index=index,
                elapsed_s=run.elapsed_s,
                stall_s=policy.stall_s,
                returncode=run.returncode,
                stalled=run.stalled,
                progress_marks=run.progress_marks,
                last_progress=run.last_progress,
                stack=run.stack,
                innermost=run.innermost,
                pools=run.pools,
                db_snapshot=run.db_snapshot,
            )
        )
        if not run.stalled and run.returncode == 0:
            # One line of provenance per provisioning step: the elapsed times
            # and step counts of every run in the fleet land in the per-file
            # output log.
            print(
                f"[hyper_setup] {app} ok in {run.elapsed_s:.1f}s, "
                f"{run.progress_marks} step(s) ({policy.describe()}, "
                f"attempt {index}); {run.longest_step}",
                file=sys.stderr,
            )
            return
        if not run.stalled:
            # A real refusal. Retrying spends time to be told the same thing.
            raise HyperSetupError(
                SetupFailure(
                    app=app,
                    seed=seed,
                    kind=SetupFailureKind.REJECTED,
                    attempts=tuple(attempts),
                    load_average=os.getloadavg(),
                    output_tail=output.strip()[-OUTPUT_TAIL_CHARS:],
                )
            )
        if index < policy.attempts:
            where = run.innermost or "no Python stack"
            print(
                f"[hyper_setup] {app} made no progress for {policy.stall_s:.0f}s "
                f"after {run.progress_marks} step(s) (last: "
                f"{run.last_progress or '(none)'}) inside {where}; retrying "
                f"(load {os.getloadavg()[0]:.2f})",
                file=sys.stderr,
            )
            time.sleep(RETRY_SETTLE_S)

    raise HyperSetupError(
        SetupFailure(
            app=app,
            seed=seed,
            kind=SetupFailureKind.STALLED,
            attempts=tuple(attempts),
            load_average=os.getloadavg(),
            output_tail=output.strip()[-OUTPUT_TAIL_CHARS:],
        )
    )
