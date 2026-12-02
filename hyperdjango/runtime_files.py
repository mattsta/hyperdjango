"""The files a launcher keeps about the servers it started, in one directory.

``hyper start`` and ``hyper service run`` start a server in the background and
need to find it again (``hyper stop``/``status``/``restart``, ``hyper service
stop``): they record its pid and send its output to a log. Those files live in
``RUNTIME_DIR`` (default ``.hyper/run`` under the directory the command runs
from; a deploy points it at ``/run/hyper`` or similar) — never loose in the
project root.

Only a launcher writes here. A server started any other way (a test harness,
systemd, a foreground ``hyper run``) has a supervisor that already knows its
pid and captures its output, so the server itself writes no pid file and no
crash file: a server killed with SIGKILL leaves nothing behind.

A launcher's pid file can still outlive its server (the server crashed, the
host rebooted). :func:`live_pid` is the one reading of a pid file and removes
a file whose process is gone, so every launcher command collects what a dead
server left on the next touch.
"""

from pathlib import Path

from hyperdjango.conf import get_setting
from hyperdjango.digits import ascii_digits
from hyperdjango.procsignal import process_identity, signal_identified


def runtime_dir() -> Path:
    """Where launcher-owned runtime files live (``RUNTIME_DIR``)."""
    return Path(str(get_setting("RUNTIME_DIR")))


def pid_path(port: int) -> Path:
    """The pid file of the server a launcher started on ``port``."""
    return runtime_dir() / f"{port}.pid"


def server_log_path(port: int) -> Path:
    """The output log of the server ``hyper start`` started on ``port``."""
    return runtime_dir() / f"{port}.log"


def service_log_path(name: str, port: int) -> Path:
    """The output log of bundled service ``name`` started on ``port``."""
    return runtime_dir() / f"service.{name}.{port}.log"


def service_process_log_path(name: str, process: str) -> Path:
    """The output log of process ``process`` that bundled service ``name``
    runs beside its app (a worker fleet, a scheduler)."""
    return runtime_dir() / f"service.{name}.{process}.log"


def prepared(path: Path) -> Path:
    """``path`` with its directory created — for a launcher about to write it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def write_pid(port: int, pid: int) -> Path:
    """Record ``pid`` — and which process it is
    (:func:`hyperdjango.procsignal.process_identity`) — as the server a
    launcher started on ``port``: the pid on the first line, its identity on
    the second."""
    path = prepared(pid_path(port))
    path.write_text(f"{pid}\n{process_identity(pid)}\n", encoding="utf-8")
    return path


def _recorded(port: int) -> tuple[int, str] | None:
    """The pid and identity recorded for ``port`` while it is still that
    process; the file removed and None otherwise."""
    path = pid_path(port)
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return None
    pid = int(lines[0]) if lines and ascii_digits(lines[0]) else 0
    recorded = lines[1] if len(lines) > 1 else ""
    if pid > 0 and recorded and process_identity(pid) == recorded:
        return pid, recorded
    path.unlink(missing_ok=True)
    return None


def live_pid(port: int) -> int | None:
    """The pid recorded for ``port`` while it is still the process the
    launcher recorded; ``None`` otherwise.

    A file whose process is gone, whose pid now names another process (same
    number, other start time or command), or that holds no pid and identity
    is removed here, so a dead server's file does not outlast the next look —
    and a stop never signals a stranger that inherited the number.
    """
    found = _recorded(port)
    return None if found is None else found[0]


def signal_recorded(port: int, sig: int, *, group: bool) -> bool:
    """Send ``sig`` to the server recorded for ``port`` — its process group
    when ``group`` — if it is still the process recorded; False when it is
    not (gone, or its pid reused), and nothing is signalled
    (:func:`hyperdjango.procsignal.signal_identified`, which reads the
    identity again immediately before the signal, so an escalation after a
    grace period is judged as the first signal was).
    """
    found = _recorded(port)
    if found is None:
        return False
    pid, identity = found
    return signal_identified(pid, identity, sig, group=group)


def clear_pid(port: int) -> None:
    """Forget the server recorded for ``port``."""
    pid_path(port).unlink(missing_ok=True)
