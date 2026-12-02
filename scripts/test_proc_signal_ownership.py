# hyper-test: unit
"""What the test harness is allowed to send a signal to.

The harness had three senders and each one addressed its target by an integer
it had written down earlier. ``reclaim_port`` ran ``lsof``, then SIGKILLed the
pids it got back — milliseconds later, by which time a pid that had exited
belonged to whatever the kernel handed it to next. ``AppRunner.stop`` and the
``hyper setup`` group kill called ``os.killpg`` on a child's pid, which names a
process GROUP only while that child is unreaped; afterwards it is a number that
may have become another session leader's group id, and signalling it takes down
a group the harness never started. On a machine where several checkouts run
their suites at once and the box's PostgreSQL is a few hundred pids away, the
worst case of each of those windows is the same: a SIGKILL delivered to a
process nobody in this repository started.

The rule is now stated once, in ``hyperdjango/procsignal.py``: signal
only a process this harness started and still owns, identified by the ``Popen``
object it holds, never by a stored pid. An unreaped child's pid CANNOT be
reused — the zombie holds the number until the parent collects it — so
``poll() is None`` is the ownership proof and the only one used. The one target
that genuinely is a bare pid, an orphan listener left on a reserved port by a
previous run, is re-read immediately before the signal and refused unless it is
still the same pid, the same working directory and the same executable, and
refused outright if that executable is a database server or any binary outside
this checkout.

These checks prove the outcomes. A live sentinel process stands in for the
process that must not be hit: it is passed to the reclaim path as a holder
whose identity has changed underneath it, as a holder that has become the
machine's ``postgres``, and through ``reclaim_port`` itself with the re-read
disagreeing — and it must still be running afterwards in all three. A genuine
orphan whose identity matches is still killed, or the rule would have bought
safety by doing nothing. A reaped child is not signalled at all. And a child
that is not its own group leader is signalled alone: the check sends SIGUSR1
with a handler installed in this process, so if the group were signalled
instead, the test process would receive it and say so.

Run: uv run hyper-test proc_signal_ownership
"""

import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from hyperdjango.procsignal import (  # noqa: E402
    ProcessFacts,
    executable_is_inside,
    kill_reclaimed_listener,
    signal_owned_group,
    stop_owned_group,
)
from hyperdjango.testkit import check, finish, run_main  # noqa: E402
from hyperdjango.testkit.e2e import (  # noqa: E402
    PortHeldElsewhereError,
    PortHolder,
    reclaim_port,
)

SLEEPER = "import time; time.sleep(120)"
POSTGRES_COMMAND = "/opt/homebrew/bin/postgres -D /opt/homebrew/var/postgresql@18"
POSTGRES_CWD = "/opt/homebrew/var/postgresql@18"


def _spawn_sentinel(*, own_group: bool = True) -> subprocess.Popen[bytes]:
    """A live process standing in for one the harness must not signal."""
    return subprocess.Popen(
        [sys.executable, "-c", SLEEPER],
        cwd=str(ROOT),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=own_group,
    )


def _facts_of(proc: subprocess.Popen[bytes]) -> ProcessFacts:
    """The identity the port scan would report for ``proc``."""
    out = subprocess.run(
        ["ps", "-o", "command=", "-p", str(proc.pid)],
        capture_output=True,
        text=True,
        check=False,
    )
    return ProcessFacts(
        pid=proc.pid, cwd=str(ROOT), command=out.stdout.strip()[:200] or "unreadable"
    )


def _still_running(proc: subprocess.Popen[bytes], settle_s: float = 1.0) -> bool:
    """Whether ``proc`` survived — after giving a signal time to land."""
    deadline = time.monotonic() + settle_s
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return False
        time.sleep(0.05)
    return proc.poll() is None


def _died(proc: subprocess.Popen[bytes], deadline_s: float = 10.0) -> bool:
    deadline = time.monotonic() + deadline_s
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return True
        time.sleep(0.05)
    return proc.poll() is not None


def _reap(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is None:
        proc.kill()
    proc.wait(timeout=10)


# ── The orphan listener ─────────────────────────────────────────────────────


def _check_recycled_pid_is_not_signalled() -> None:
    """A pid that changed hands between discovery and the signal is refused."""
    sentinel = _spawn_sentinel()
    try:
        discovered = ProcessFacts(
            pid=sentinel.pid,
            cwd=str(ROOT),
            command=f"{sys.executable} {ROOT}/scripts/test_something.py --hold",
        )
        outcome = kill_reclaimed_listener(
            discovered, _facts_of(sentinel), repo_root=ROOT
        )
        check(
            "a pid whose command changed since discovery is refused",
            outcome.refused_kind == "identity_changed",
            f"outcome was {outcome}",
        )
        check(
            "nothing was signalled",
            not outcome.signalled,
            f"scope {outcome.scope}, signal {outcome.signal_number}",
        )
        check(
            "and the process now holding that pid is still running",
            _still_running(sentinel),
            f"the sentinel died (exit {sentinel.poll()})",
        )
    finally:
        _reap(sentinel)


def _check_postgres_is_never_signalled() -> None:
    """A pid that reads back as the machine's database server is refused."""
    sentinel = _spawn_sentinel()
    try:
        real = _facts_of(sentinel)
        outcome = kill_reclaimed_listener(
            real,
            ProcessFacts(pid=sentinel.pid, cwd=real.cwd, command=POSTGRES_COMMAND),
            repo_root=ROOT,
        )
        check(
            "a holder that reads back as postgres is refused",
            outcome.refused_kind == "not_ours",
            f"outcome was {outcome}",
        )
        check(
            "the refusal names the binary it would not signal",
            "postgres" in outcome.refused_because,
            outcome.refused_because,
        )
        check(
            "and the process is still running",
            _still_running(sentinel),
            f"the sentinel died (exit {sentinel.poll()})",
        )
    finally:
        _reap(sentinel)


def _check_foreign_binary_is_refused() -> None:
    """A holder whose executable is outside this checkout is refused."""
    sentinel = _spawn_sentinel()
    try:
        real = _facts_of(sentinel)
        outcome = kill_reclaimed_listener(
            real,
            ProcessFacts(
                pid=sentinel.pid, cwd=real.cwd, command="/usr/bin/yes forever"
            ),
            repo_root=ROOT,
        )
        check(
            "a holder running a binary from outside this checkout is refused",
            outcome.refused_kind == "not_ours",
            f"outcome was {outcome}",
        )
        check(
            "and it is still running",
            _still_running(sentinel),
            f"the sentinel died (exit {sentinel.poll()})",
        )
    finally:
        _reap(sentinel)


def _check_genuine_orphan_is_still_killed() -> None:
    """The rule still reclaims what it is there to reclaim."""
    orphan = _spawn_sentinel()
    try:
        real = _facts_of(orphan)
        outcome = kill_reclaimed_listener(real, real, repo_root=ROOT)
        check(
            "an orphan whose identity still matches is signalled",
            outcome.signalled and outcome.signal_number == signal.SIGKILL,
            f"outcome was {outcome}",
        )
        check("and it dies", _died(orphan), "the orphan survived the SIGKILL")
    finally:
        _reap(orphan)


def _check_vanished_holder_is_not_an_error() -> None:
    """A holder that let go of the port before the signal is simply gone."""
    gone = _spawn_sentinel()
    facts = _facts_of(gone)
    _reap(gone)
    outcome = kill_reclaimed_listener(facts, None, repo_root=ROOT)
    check(
        "a holder that is no longer listening is not signalled",
        outcome.refused_kind == "gone" and not outcome.signalled,
        f"outcome was {outcome}",
    )


def _check_reclaim_port_re_reads_before_killing() -> None:
    """``reclaim_port`` itself refuses when the re-read disagrees."""
    sentinel = _spawn_sentinel()
    try:
        real = _facts_of(sentinel)
        first = [PortHolder(pid=sentinel.pid, cwd=real.cwd, command=real.command)]
        second = [
            PortHolder(pid=sentinel.pid, cwd=POSTGRES_CWD, command=POSTGRES_COMMAND)
        ]
        refusal: PortHeldElsewhereError | None = None
        with mock.patch(
            "hyperdjango.testkit.e2e._port_listeners", side_effect=[first, second]
        ):
            try:
                reclaim_port(19811)
            except PortHeldElsewhereError as exc:
                refusal = exc
        check(
            "reclaiming refuses a holder whose identity changed under it",
            refusal is not None,
            "reclaim_port returned normally",
        )
        check(
            "and the process wearing that pid is still running",
            _still_running(sentinel),
            f"the sentinel was killed (exit {sentinel.poll()})",
        )
    finally:
        _reap(sentinel)


# ── Our own children ────────────────────────────────────────────────────────


def _check_reaped_child_is_not_signalled() -> None:
    """A pid the harness no longer owns is not signalled, as a group or at all."""
    child = _spawn_sentinel()
    child.kill()
    child.wait(timeout=10)
    outcome = stop_owned_group(child, grace_s=0.5, kill_wait_s=0.5)
    check(
        "a reaped child is not signalled",
        outcome.refused_kind == "already_exited" and not outcome.signalled,
        f"outcome was {outcome}",
    )
    check(
        "the scope records that nothing was addressed",
        outcome.scope == "none",
        f"scope was {outcome.scope}",
    )


def _check_owned_group_is_stopped() -> None:
    """A live child of ours is still stopped through its group."""
    child = _spawn_sentinel()
    try:
        outcome = stop_owned_group(child, grace_s=3.0, kill_wait_s=3.0)
        check(
            "a live child is signalled as a group",
            outcome.signalled and outcome.scope == "group",
            f"outcome was {outcome}",
        )
        check("and it stops", _died(child), "the child survived")
    finally:
        _reap(child)


def _check_non_leader_child_is_signalled_alone() -> None:
    """A child sharing our process group is signalled alone, not by group."""
    received: list[int] = []
    previous = signal.signal(signal.SIGUSR1, lambda signum, frame: received.append(1))
    child = _spawn_sentinel(own_group=False)
    try:
        check(
            "the child shares this process's group",
            os.getpgid(child.pid) != child.pid,
            "the child unexpectedly leads its own group",
        )
        outcome = signal_owned_group(child, signal.SIGUSR1)
        # timing-window: the assertion below is that a signal was NOT delivered
        # to this process; there is no event to wait for, only a window in
        # which a group-wide delivery would already have run the handler.
        time.sleep(0.5)
        check(
            "the signal is narrowed to the child",
            outcome.scope == "child",
            f"scope was {outcome.scope}",
        )
        check(
            "and this process — in the same group — did not receive it",
            not received,
            "the test process was signalled through its own process group",
        )
    finally:
        signal.signal(signal.SIGUSR1, previous)
        _reap(child)


def _check_executable_scope() -> None:
    """The path test judges the executable as reported, not as resolved."""
    check(
        "an interpreter inside the checkout is ours",
        executable_is_inside(f"{ROOT}/.venv/bin/python3 script.py", ROOT),
        "the checkout's own interpreter read as foreign",
    )
    check(
        "a system binary is not",
        not executable_is_inside("/opt/homebrew/bin/postgres -D x", ROOT),
        "a system binary read as ours",
    )
    check(
        "and neither is a bare name with no path",
        not executable_is_inside("postgres", ROOT),
        "an unqualified command read as ours",
    )


def main() -> int:
    _check_recycled_pid_is_not_signalled()
    _check_postgres_is_never_signalled()
    _check_foreign_binary_is_refused()
    _check_genuine_orphan_is_still_killed()
    _check_vanished_holder_is_not_an_error()
    _check_reclaim_port_re_reads_before_killing()
    _check_reaped_child_is_not_signalled()
    _check_owned_group_is_stopped()
    _check_non_leader_child_is_signalled_alone()
    _check_executable_scope()
    return finish()


if __name__ == "__main__":
    run_main(main)
