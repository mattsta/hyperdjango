"""Launch real jobs daemons and reap them completely.

Part of the package rather than the test tree because `hyper jobs bench
e2e` needs it too: a benchmark that measures end-to-end latency has to drive
real worker processes, and importing test helpers from shipped code meant the
benchmark raised ModuleNotFoundError for anyone who installed the platform
instead of cloning it -- the wheel does not package tests/.

A command that parses ``--help`` proves nothing about whether the subsystem
behind it is wired up at all. The helpers here start the actual process
(``hyper jobs <command>``, through the installed ``hyper`` script), wait
for an observable effect, and then kill the whole process group so nothing
survives into later tests.

Usage::

    config = write_config_toml(tmp_path / "jobs.toml")
    async with daemon("worker", "-c", str(config), "--database", url,
                      "--queue", queue):
        row = await wait_until(lambda: job_finished(db, job_id))

Every helper kills by process GROUP: the worker launcher forks children,
and killing only the direct child leaves pollers behind that claim other
tests' jobs.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import subprocess
import sys
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from hyperdjango.commands import discover_entry_point_commands, resolve_command
from hyperdjango.procsignal import stop_owned_group

from .commandline import GROUP

#: The PyJobby service root, ``services/pyjobby`` beside the platform package
#: (``hyperdjango/jobs/procs.py`` -> the repository -> ``services/pyjobby``).
#: The ``cwd`` every spawned daemon inherits, so the job modules a worker
#: resolves import from the checkout and a relative config path resolves
#: against the service.
REPO_ROOT = Path(__file__).resolve().parents[2] / "services" / "pyjobby"

#: Where the environment running this code keeps its console scripts: the
#: directory of its interpreter (``.venv/bin``).
SCRIPTS_DIR = Path(sys.executable).parent

#: The installed ``hyper`` script: every jobs process is
#: ``hyper jobs <command>``, run by the very file an operator's
#: ``uv run hyper`` and a ``hyper service install`` unit run.
HYPER_SCRIPT = SCRIPTS_DIR / "hyper"


class HyperNotInstalledError(LookupError):
    """The environment's scripts directory has no ``hyper``: it was built
    without the platform installed."""


def command_argv(*args: str) -> list[str]:
    """The argv that runs ``hyper jobs <args>``.

    ``args`` is exactly what follows ``jobs`` on the command line: the
    command's words and its arguments (``"worker", "--queue", "q"``,
    ``"jobs", "why", "7"``), with the group's ``-c``/``--database``
    before the words or after them. The process is the INSTALLED ``hyper``
    script, which finds the group's commands through
    ``hyperdjango.commands.PLATFORM_COMMAND_GROUPS``, so a test that launches
    one proves the group is wired.

    The one launcher: ``spawn()``, the e2e benchmark and the test fleets all
    start the jobs commands through here. Words the group does not
    register (resolved the way ``hyper`` resolves them) are a ``KeyError``; a
    missing ``hyper`` is a :class:`HyperNotInstalledError` naming the fix,
    never a silent fallback onto another way of starting it.
    """
    argv = [GROUP, *args]
    discover_entry_point_commands(GROUP)
    if resolve_command(argv) is None:
        raise KeyError(
            f"`hyper {' '.join(argv)}` names no command the jobs group registers"
        )
    if not HYPER_SCRIPT.is_file():
        raise HyperNotInstalledError(
            f"{HYPER_SCRIPT} is not installed; run `uv sync` at the repository "
            "root (the platform installs editable into the repository's environment)"
        )
    return [str(HYPER_SCRIPT), *argv]


def write_config_toml(
    path: Path,
    *,
    priority_ceiling: int | None = None,
    app_version: str | None = None,
    liveness_grace_seconds: float | None = None,
    job_packages: tuple[str, ...] = (),
) -> Path:
    """Write a jobs.toml declaring the given keys and return its path; a
    key left None is not written, so the daemons take its default.

    No database key and no ``[db_params]`` table: every harness hands the
    spawned process its database URL (``--database``, or
    ``DATABASE_URL`` in the spawned environment), the URL that carries the
    test file's schema in its ``search_path``.

    One writer for every harness that spawns real daemons (tests and
    hyper jobs bench e2e), because hand-formatted config strings copied per file
    are how the last format's writers drifted. The keys are
    :class:`~hyperdjango.jobs.config.JobsConfig`'s own, so a harness cannot write
    one the loader would refuse as unknown.
    """
    lines: list[str] = []
    if priority_ceiling is not None:
        lines.append(f"priority_ceiling = {priority_ceiling}")
    if app_version is not None:
        escaped = app_version.replace("\\", "\\\\").replace('"', '\\"')
        lines.append(f'app_version = "{escaped}"')
    if liveness_grace_seconds is not None:
        lines.append(f"liveness_grace_seconds = {liveness_grace_seconds}")
    if job_packages:
        # the packages the spawned worker may import job classes from
        listed = ", ".join(f'"{p}"' for p in job_packages)
        lines += ["", "[worker]", f"jobs = [{listed}]"]
    path.write_text("\n".join(lines) + "\n")
    return path


def spawn(
    *args: str,
    env: dict[str, str] | None = None,
    capture: bool = False,
) -> subprocess.Popen[bytes]:
    """Start ``hyper jobs <args>`` in its own process group.

    Runs through :func:`command_argv` (``args`` follow ``hyper jobs``),
    so the command is exercised exactly as an operator's installed ``hyper``
    would run it.
    """
    argv = command_argv(*args)

    # env-boundary: the environment handed to the spawned command.
    full_env = {**os.environ, **(env or {})}
    pipe = subprocess.PIPE if capture else subprocess.DEVNULL
    return subprocess.Popen(
        argv,
        stdout=pipe,
        stderr=pipe,
        cwd=REPO_ROOT,
        env=full_env,
        start_new_session=True,  # own process group -> group kill reaps children
    )


#: How long a daemon's group has after SIGTERM before SIGKILL, and how long
#: the SIGKILL is waited on (:func:`hyperdjango.procsignal.stop_owned_group`).
STOP_GRACE_S = 5.0


@asynccontextmanager
async def daemon(
    *args: str,
    env: dict[str, str] | None = None,
    capture: bool = False,
    startup: float = 0.6,
) -> AsyncGenerator[subprocess.Popen[bytes]]:
    """Run a daemon for the duration of the block, then reap its group.

    Fails the test if the process dies during startup — a daemon that exits
    immediately (bad flag, unreadable config, import error) would otherwise
    look identical to one that is running quietly.
    """
    proc = spawn(*args, env=env, capture=capture)
    try:
        await asyncio.sleep(startup)
        if proc.poll() is not None:
            out, err = proc.communicate() if capture else (b"", b"")
            raise AssertionError(
                f"{args[0]} exited during startup with code {proc.returncode}\n"
                f"stdout: {out.decode(errors='replace')}\n"
                f"stderr: {err.decode(errors='replace')}"
            )
        yield proc
    finally:
        # Group-stopped only while the child is unreaped (the platform's one
        # rule, hyperdjango.procsignal): after a daemon died at startup its
        # pid is no longer ours to name a group by.
        stop_owned_group(proc, grace_s=STOP_GRACE_S, kill_wait_s=STOP_GRACE_S)


async def wait_until(
    condition: Callable[[], Awaitable[Any]],
    timeout: float = 15.0,
    interval: float = 0.2,
    what: str = "condition",
) -> Any:
    """Poll an async predicate until it returns something truthy.

    Returns the truthy value so callers can assert on it.
    """
    deadline = time.monotonic() + timeout
    last: Any = None
    while time.monotonic() < deadline:
        last = await condition()
        if last:
            return last
        await asyncio.sleep(interval)
    raise AssertionError(f"{what} never became true within {timeout}s (last: {last!r})")


async def wait_for_line(
    proc: subprocess.Popen[bytes], text: str, timeout: float = 30.0
) -> str:
    """The first line of ``proc``'s captured stderr containing ``text``.

    The condition a test waits on instead of a guess at how long startup
    takes: a daemon logs the line once it is in the state the test needs
    (the monitor's ``Monitor started`` follows its signal handlers). The
    process must have been spawned with ``capture=True``. A process that
    ends, or never writes the line within ``timeout``, fails the test with
    what it did write.
    """
    stream = proc.stderr
    if stream is None:
        raise AssertionError("wait_for_line needs a process spawned with capture=True")
    seen: list[str] = []

    def _read() -> str:
        for raw in iter(stream.readline, b""):
            line = raw.decode(errors="replace")
            seen.append(line)
            if text in line:
                return line
        return ""

    try:
        line = await asyncio.wait_for(asyncio.to_thread(_read), timeout)
    except TimeoutError:
        line = ""
    if not line:
        raise AssertionError(
            f"{text!r} never appeared on stderr (exit {proc.poll()}):\n" + "".join(seen)
        )
    return line


async def port_is_open(host: str, port: int) -> bool:
    """True once something accepts TCP connections on host:port."""
    try:
        reader, writer = await asyncio.open_connection(host, port)
    except ConnectionRefusedError, OSError:
        return False
    writer.close()
    with contextlib.suppress(Exception):
        await writer.wait_closed()
    return True


async def free_port() -> int:
    """An unused localhost TCP port (for binding test servers)."""
    server = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    server.close()
    await server.wait_closed()
    return int(port)
