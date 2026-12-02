"""The one rule the platform sends signals by -- the only module that calls
``os.kill`` or ``os.killpg`` (gate: tests/test_signals_through_procsignal.py).

Every sender goes through it: the launcher (``hyper start/stop/restart``,
``hyper service run/stop``, through :mod:`hyperdjango.runtime_files`), the job
engine's process helpers (``hyperdjango.jobs.procs``), the bundled mesh, and
the test harness (``hyperdjango.test_runner``, ``hyperdjango.testkit``). A
child held as a ``Popen`` that a caller signals itself goes through
``Popen.send_signal``, which signals only an unreaped child -- the first shape
below, enforced by the standard library.

THE RULE: the harness signals only a process it started and still owns, and it
identifies that process by the :class:`subprocess.Popen` object it holds — never
by an integer pid it wrote down earlier. A pid is not an identity. It is a
number the kernel reuses the moment the process it named is gone, and every
place the harness stored one and signalled it later held a window in which the
number had come to mean somebody else's process.

Two shapes of sender existed, and this module is where both of them now decide.

The first is a child of ours: ``uv run hyper setup``, an ``AppRunner`` server.
Ownership here is exact and needs no probing — a child that has not been reaped
cannot have its pid reused, because the zombie holds the number until the parent
collects it. So ``proc.poll() is None`` IS the ownership proof, and it is the
only one used. After a reap, ``proc.pid`` is a stale integer and nothing is
signalled with it. ``os.killpg(proc.pid, …)`` in particular was reaching for a
process GROUP by that number, so a reaped pid that had been reused as another
session leader's id would have taken that whole group down; the group is
signalled only while the child is unreaped AND is still its own group leader.

The second is an orphan: a listener on a reserved port that a previous run of
this checkout left behind. That one genuinely is a bare pid, discovered by
``lsof`` and signalled some milliseconds later, so the window is real. It is
closed by re-reading the process's identity immediately before the signal and
refusing unless it is the same pid, the same working directory, and the same
executable — and refusing outright, whatever the working directory says, if the
executable is a database server or any binary outside this checkout. A harness
that cannot prove what it is about to kill does not kill it.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from hyperdjango.digits import ascii_digits

# Binaries this harness never signals, whatever else is true about them. A
# reused pid pointing at the machine's PostgreSQL is the difference between a
# failed test and every checkout on the box losing its database for the minutes
# it takes to run crash recovery.
REFUSED_EXECUTABLE_NAMES = frozenset(
    {
        "postgres",
        "postmaster",
        "pg_ctl",
        "pg_ctlcluster",
        "pg_ctld",
        "launchd",
        "systemd",
        "init",
        "sshd",
        "Dock",
        "WindowServer",
    }
)

#: Where a signal landed. ``"group"`` is the child's whole process group,
#: ``"child"`` the single process, ``"none"`` means nothing was sent.
SignalScope = Literal["group", "child", "none"]

#: Why nothing was sent. Empty when a signal WAS sent.
RefusalKind = Literal[
    "",
    "already_exited",
    "lookup_failed",
    "gone",
    "identity_changed",
    "not_ours",
]


@dataclass(frozen=True, slots=True)
class ProcessFacts:
    """A process's identity as one observation of it reported.

    ``command`` is the full ``ps -o command=`` line; ``cwd`` the working
    directory. Two observations of the same pid that disagree on either are two
    different processes wearing the same number.
    """

    pid: int
    cwd: str
    command: str

    @property
    def executable(self) -> str:
        """The binary path the process was started from, or ``""``."""
        if not self.command:
            return ""
        return self.command.split()[0]

    def describe(self) -> str:
        return f"pid {self.pid} (cwd {self.cwd or 'unknown'}) — {self.command}"


@dataclass(frozen=True, slots=True)
class SignalOutcome:
    """What became of one signal the harness intended to send."""

    pid: int
    scope: SignalScope
    signal_number: int
    refused_because: str
    refused_kind: RefusalKind

    @property
    def signalled(self) -> bool:
        return self.scope != "none"


def _sent(pid: int, scope: SignalScope, sig: int) -> SignalOutcome:
    return SignalOutcome(
        pid=pid, scope=scope, signal_number=sig, refused_because="", refused_kind=""
    )


def _refused(pid: int, kind: RefusalKind, why: str) -> SignalOutcome:
    return SignalOutcome(
        pid=pid, scope="none", signal_number=0, refused_because=why, refused_kind=kind
    )


#: The signals a run is stopped with, and that tests stop what they started
#: with: Ctrl-C and ``kill``.
STOP_SIGNALS: tuple[signal.Signals, ...] = (signal.SIGINT, signal.SIGTERM)


@dataclass(frozen=True, slots=True)
class InheritedSignals:
    """What the process that launched the runner left in its signal state.

    Both survive ``exec`` into every process the runner starts: a signal
    BLOCKED in the mask stays pending forever in a child that never unblocks
    it — a native server's own ``sigaction`` cannot receive it — and a signal
    IGNORED stays ignored in a Python child, which then installs no
    ``KeyboardInterrupt`` handler and no asyncio Ctrl-C handler.
    """

    #: Names of every signal that arrived blocked in the mask.
    blocked: tuple[str, ...]
    #: Names of the stop signals that arrived ignored.
    ignored: tuple[str, ...]

    @property
    def clean(self) -> bool:
        return not self.blocked and not self.ignored

    def describe(self) -> str:
        parts: list[str] = []
        if self.blocked:
            parts.append(f"blocked: {', '.join(self.blocked)}")
        if self.ignored:
            parts.append(f"ignored: {', '.join(self.ignored)}")
        return "; ".join(parts) or "clean"


def _signal_name(number: int) -> str:
    """``SIGINT`` for 2; a real-time signal the enum does not name by number."""
    try:
        return signal.Signals(number).name
    except ValueError:
        return f"signal {number}"


def take_stop_signals() -> InheritedSignals:
    """Make the stop signals reach this process and every child it starts.

    Called on the main thread before any child is started. The mask is
    cleared (a harness blocks nothing on purpose; children inherit the mask of
    the thread that starts them) and a stop signal that arrived ignored is
    given back its default meaning — ``KeyboardInterrupt`` for SIGINT, so
    ``asyncio.run`` installs its Ctrl-C handler, and termination for SIGTERM
    until the run installs its own. A caught or default disposition becomes
    the default in a child at ``exec``, an ignored one would not.

    A runner launched with SIGINT blocked could not be stopped by Ctrl-C, and
    every nested runner, server and helper its files started inherited the
    same: a test that stopped a server with SIGINT waited out its deadline
    while the signal sat pending, and one that stopped a nested runner with
    it waited for a process that never saw it.
    """
    previous = signal.pthread_sigmask(signal.SIG_SETMASK, [])
    blocked = tuple(_signal_name(s) for s in sorted(previous))
    ignored: list[str] = []
    for sig in STOP_SIGNALS:
        if signal.getsignal(sig) is signal.Handlers.SIG_IGN:
            ignored.append(sig.name)
            signal.signal(
                sig,
                signal.default_int_handler
                if sig is signal.SIGINT
                else signal.Handlers.SIG_DFL,
            )
    return InheritedSignals(blocked=blocked, ignored=tuple(ignored))


def signal_owned_group(
    proc: subprocess.Popen[str] | subprocess.Popen[bytes], sig: int
) -> SignalOutcome:
    """Signal a child's process group, and only while the child is still ours.

    Sends nothing once the child has been reaped: ``proc.pid`` is then a number
    the kernel is free to hand to anyone, and the group id derived from it names
    whatever group now happens to have it. Narrows to the single child when the
    child is not its own group leader, because ``proc.pid`` is then not a group
    id at all and passing it to ``killpg`` asks the kernel for a group we did
    not create.
    """
    return signal_owned_group_of(
        proc.pid,
        sig,
        reaped=proc.poll() is not None,
        send_to_child=proc.send_signal,
    )


def signal_owned_group_of(
    pid: int,
    sig: int,
    *,
    reaped: bool,
    send_to_child: Callable[[int], None],
) -> SignalOutcome:
    """The same rule, for a child held by something other than a ``Popen``.

    The test runner's children are :class:`asyncio.subprocess.Process`, which
    says "already reaped" as ``returncode is not None`` and has no ``poll()``.
    Only the ownership proof differs, so only the ownership proof is the
    caller's to supply: everything that decides whether a GROUP or a single
    child is signalled stays here, and there is still exactly one place in the
    harness that decides it.
    """
    if reaped:
        return _refused(
            pid, "already_exited", "the child has already exited and been reaped"
        )
    try:
        pgid = os.getpgid(pid)
    except (ProcessLookupError, PermissionError, OSError) as exc:
        return _refused(pid, "lookup_failed", f"process group unreadable: {exc}")
    if pgid != pid:
        # Not a group leader, so the pid is not a group id. Signal the one
        # process we know, through the object that owns it.
        try:
            send_to_child(sig)
        except (ProcessLookupError, PermissionError, OSError) as exc:
            return _refused(pid, "gone", f"the child exited first: {exc}")
        return _sent(pid, "child", sig)
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError, OSError) as exc:
        return _refused(pid, "gone", f"process group already gone: {exc}")
    return _sent(pid, "group", sig)


def stop_owned_group(
    proc: subprocess.Popen[str] | subprocess.Popen[bytes],
    *,
    grace_s: float,
    kill_wait_s: float,
) -> SignalOutcome:
    """SIGTERM the child's group, wait ``grace_s``, then SIGKILL it.

    Returns the outcome of the LAST signal attempted, so a caller can tell a
    graceful stop from a forced one from a child that was already gone.
    """
    term = signal_owned_group(proc, signal.SIGTERM)
    if not term.signalled:
        # Nothing to signal. Still collect the child if it is a zombie, so the
        # pid stops being ours and nobody signals it later.
        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
            proc.wait(timeout=kill_wait_s)
        return term
    try:
        proc.wait(timeout=grace_s)
        return term
    except subprocess.TimeoutExpired:
        pass
    kill = signal_owned_group(proc, signal.SIGKILL)
    with contextlib.suppress(subprocess.TimeoutExpired, OSError):
        proc.wait(timeout=kill_wait_s)
    return kill


@dataclass(frozen=True, slots=True)
class ProcessSnapshot:
    """One ``ps`` observation of every process: its parent and its start time.

    The start time is what makes a pid an identity across two observations: a
    number the kernel hands out again belongs to a process that started later,
    so the same pid with the same start time is the same process.
    """

    parent: dict[int, int]
    started: dict[int, str]

    def descendants(self, root: int) -> list[DescendantProcess]:
        """Everything under ``root`` in this snapshot, ``root`` itself excluded.

        Found by parentage, not by process group or session, because those are
        exactly what a launcher changes: a server started with
        ``start_new_session=True`` leaves its launcher's group and session but
        stays its launcher's child, so the tree still reaches it.
        """
        children: dict[int, list[int]] = {}
        for pid, ppid in self.parent.items():
            children.setdefault(ppid, []).append(pid)
        found: list[DescendantProcess] = []
        seen: set[int] = {root}
        stack = list(children.get(root, ()))
        while stack:
            pid = stack.pop()
            if pid in seen:
                continue
            seen.add(pid)
            found.append(DescendantProcess(pid=pid, started=self.started[pid]))
            stack.extend(children.get(pid, ()))
        return found


@dataclass(frozen=True, slots=True)
class DescendantProcess:
    """A process found under an owned child, and when it started."""

    pid: int
    started: str


@dataclass(frozen=True, slots=True)
class TreeKill:
    """What stopping an owned child's whole tree did."""

    #: The signal to the child's own group, through the owned-group rule.
    group: SignalOutcome
    #: Descendants SIGKILLed because they were still the processes found.
    killed: int
    #: Descendants skipped: gone, or their pid now names another process.
    skipped: int


def read_process_snapshot() -> ProcessSnapshot:
    """Every process's parent and start time, in one ``ps`` call.

    Empty when ``ps`` cannot answer; a caller then finds no descendants and
    signals nothing beyond what it owns directly, which is the safe direction.
    """
    try:
        out = subprocess.run(
            ["ps", "-axo", "pid=,ppid=,lstart="],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except OSError, subprocess.TimeoutExpired:
        return ProcessSnapshot(parent={}, started={})
    parent: dict[int, int] = {}
    started: dict[int, str] = {}
    for line in out.stdout.splitlines():
        parts = line.split(maxsplit=2)
        if len(parts) != 3 or not ascii_digits(parts[0]) or not ascii_digits(parts[1]):
            continue
        pid = int(parts[0])
        parent[pid] = int(parts[1])
        started[pid] = parts[2].strip()
    return ProcessSnapshot(parent=parent, started=started)


def kill_descendants(found: list[DescendantProcess]) -> tuple[int, int]:
    """SIGKILL every process in ``found`` that is still the process found.

    ``found`` was read while its root was still an unreaped child of ours, so
    every entry was ours at that instant. Each is re-read immediately before
    its signal and skipped unless its pid still carries the same start time —
    one that exited and whose number was handed out again is somebody else's.
    Returns ``(killed, skipped)``.
    """
    if not found:
        return 0, 0
    now = read_process_snapshot().started
    killed = 0
    skipped = 0
    for proc in found:
        if now.get(proc.pid) != proc.started:
            skipped += 1
            continue
        try:
            os.kill(proc.pid, signal.SIGKILL)
        except ProcessLookupError, PermissionError, OSError:
            skipped += 1
            continue
        killed += 1
    return killed, skipped


def kill_owned_tree(
    pid: int,
    *,
    reaped: bool,
    send_to_child: Callable[[int], None],
) -> TreeKill:
    """SIGKILL an owned child and every process it started, however started.

    A group signal alone stops at the child's process group, and every
    launcher that starts its server in a session of its own (``AppRunner``,
    ``hyper setup``, a nested runner's files) has stepped out of it: those
    servers outlived the kill, reparented to init and still connected to the
    run's database. So the tree is read FIRST, while the child is unreaped and
    everything under it is still attached to it, and only then is anything
    signalled — the child's group through :func:`signal_owned_group_of`, and
    each descendant by :func:`kill_descendants`. Reading it after the first
    signal would lose exactly the processes this exists for: a killed parent
    hands its children to init, and parentage is the only link they had.
    """
    found = read_process_snapshot().descendants(pid) if not reaped else []
    group = signal_owned_group_of(
        pid, signal.SIGKILL, reaped=reaped, send_to_child=send_to_child
    )
    killed, skipped = kill_descendants(found)
    return TreeKill(group=group, killed=killed, skipped=skipped)


def signal_this_process(sig: int) -> None:
    """Send ``sig`` to this process -- PROCESS-directed, so a main thread
    blocked in a wait (``Thread.join``, a lock) is interrupted and runs its
    handler. ``signal.raise_signal`` is THREAD-directed: called from another
    thread it lands on that thread, and a main thread waiting on a lock never
    sees it. Signalling oneself needs no ownership proof."""
    os.kill(os.getpid(), sig)


def process_alive(pid: int) -> bool:
    """Whether process ``pid`` exists (one owned by another user counts).

    Signal 0 probes without delivering anything; it answers for the number,
    not for an identity -- a caller about to signal proves the identity with
    :func:`signal_identified`.
    """
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def process_identity(pid: int) -> str:
    """Which process ``pid`` is now -- its start time and command line, as
    ``ps`` reports them -- or ``""`` when no process has that pid.

    A pid alone is not an identity: after the process exits (or the host
    reboots) the number is reused, and a pid recorded earlier names whatever
    process holds it then. The start time and command do not survive reuse.
    """
    if pid <= 0:
        return ""
    try:
        out = subprocess.run(
            ["ps", "-o", "lstart=,command=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except OSError, subprocess.TimeoutExpired:
        return ""
    return " ".join(out.stdout.split())


def signal_identified(pid: int, identity: str, sig: int, *, group: bool) -> bool:
    """Signal a process that is not our child -- one a launcher started and
    recorded as ``pid`` with its :func:`process_identity` -- only while it is
    still that process; its process group when ``group``. False, and nothing
    sent, when it is gone or its pid now names another process.

    The identity is read again immediately before the signal, so an escalation
    after a grace period is judged as the first signal was.
    """
    if pid <= 0 or not identity or process_identity(pid) != identity:
        return False
    try:
        if group:
            os.killpg(os.getpgid(pid), sig)
        else:
            os.kill(pid, sig)
    except ProcessLookupError:
        return False
    return True


def executable_is_inside(command: str, root: Path) -> bool:
    """Whether the binary in ``command`` lives inside ``root``.

    The path is compared as the process reports it, unresolved: a virtualenv's
    interpreter is a symlink out to the shared Python install, and following it
    would make every server this harness starts look foreign.
    """
    exe = command.split()[0] if command else ""
    if not exe or not exe.startswith("/"):
        return False
    candidate = Path(exe)
    return candidate == root or root in candidate.parents


def kill_reclaimed_listener(
    before: ProcessFacts, now: ProcessFacts | None, *, repo_root: Path
) -> SignalOutcome:
    """Kill an orphan listener, but only if it is still the process we found.

    ``before`` is what the port scan reported; ``now`` is the same pid read
    again immediately before the signal, or ``None`` if it is no longer holding
    the port. Every disagreement between them is a refusal, because the one
    thing that cannot be distinguished after the fact is a pid that changed
    hands from a process that simply moved on.
    """
    pid = before.pid
    if now is None:
        return _refused(pid, "gone", "no longer listening on the port")
    if now.pid != pid:
        return _refused(pid, "identity_changed", "re-read reported a different pid")
    exe = now.executable
    if Path(exe).name in REFUSED_EXECUTABLE_NAMES:
        return _refused(
            pid, "not_ours", f"refusing to signal {Path(exe).name}: {now.describe()}"
        )
    if not executable_is_inside(now.command, repo_root):
        return _refused(
            pid,
            "not_ours",
            f"executable is outside this checkout: {now.describe()}",
        )
    if now.cwd != before.cwd or now.command != before.command:
        return _refused(
            pid,
            "identity_changed",
            f"pid {pid} changed hands between discovery and the signal: "
            f"was {before.describe()}, now {now.describe()}",
        )
    try:
        os.kill(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError) as exc:
        return _refused(pid, "gone", f"exited before the signal: {exc}")
    return _sent(pid, "child", signal.SIGKILL)
