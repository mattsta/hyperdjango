"""Launcher pid files and logs live in RUNTIME_DIR; a server writes nothing where it runs.

Every server wrote ``.hyper.<port>.pid`` and ``.hyper.<port>.crash.log`` into the
directory it ran from and removed them only on a clean exit, so every server a
test harness killed (SIGKILL fallback, a timed-out file) left both behind in the
project root — nineteen pairs had piled up, every crash log empty.

Now (``hyperdjango.runtime_files``):

* a server started by anything but a launcher (here the test harness) writes
  no file at all — killed with SIGKILL, it leaves nothing, neither where it ran
  nor in RUNTIME_DIR; its native-crash traceback goes to stderr, which every
  supervisor captures;
* ``hyper start`` keeps its server's pid file and log in RUNTIME_DIR, and
  ``hyper status`` / ``hyper stop`` find the server through it; after ``stop``
  the pid file is gone;
* the one reading of a pid file (``live_pid``) removes a file whose process is
  gone or that holds no pid, so a dead server's file does not outlast the next
  look. The file records the process's identity (start time and
  command) beside its pid, and a pid another process took since reads as no
  server: ``hyper stop`` / ``hyper service stop`` (``signal_recorded``) never
  signal a process that inherited the number.

    uv run hyper-test runtime_files
"""

# hyper-test-scans: scratch

# hyper-test: e2e

import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import TEST_PORTS, AppRunner  # noqa: E402

from hyperdjango.procsignal import process_alive  # noqa: E402
from hyperdjango.runtime_files import (  # noqa: E402
    live_pid,
    pid_path,
    server_log_path,
    signal_recorded,
    write_pid,
)
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    override_setting,
    run_main,
    scratch_dir,
)

ROOT = Path(__file__).resolve().parent.parent
APP = "services.hello.app:app"
HOST = "127.0.0.1"
SUPERVISED = TEST_PORTS["runtime_files_supervised"]
LAUNCHED = TEST_PORTS["runtime_files_launched"]
CLI_TIMEOUT_S = 120


def _files_naming(directory: Path, port: int) -> list[str]:
    """Entries of ``directory`` whose name carries ``port``."""
    if not directory.is_dir():
        return []
    return sorted(p.name for p in directory.iterdir() if str(port) in p.name)


def _hyper(*args: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "hyperdjango.cli", *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=CLI_TIMEOUT_S,
        check=False,
    )


def check_live_pid(runtime: Path) -> None:
    print("\n── the one reading of a pid file ──")
    with override_setting("RUNTIME_DIR", str(runtime)):
        check(
            "pid files and logs are named inside RUNTIME_DIR",
            pid_path(8000) == runtime / "8000.pid"
            and server_log_path(8000) == runtime / "8000.log",
            f"{pid_path(8000)} {server_log_path(8000)}",
        )
        check("no file: no pid", live_pid(8000) is None)
        write_pid(8000, os.getpid())
        check("a live process's pid is read back", live_pid(8000) == os.getpid())
        # A child that has exited and been reaped: its pid names no process.
        gone = subprocess.Popen([sys.executable, "-c", "pass"])
        gone.wait()
        check("the reaped child is gone", not process_alive(gone.pid))
        write_pid(8001, gone.pid)
        check(
            "a dead process's pid file reads as no server and is removed",
            live_pid(8001) is None and not pid_path(8001).exists(),
            str(pid_path(8001).exists()),
        )
        pid_path(8002).write_text("not a pid", encoding="utf-8")
        check(
            "a file holding no pid reads as no server and is removed",
            live_pid(8002) is None and not pid_path(8002).exists(),
        )
        check_reused_pid_is_not_signalled()
        pid_path(8000).unlink()


def check_reused_pid_is_not_signalled() -> None:
    """A pid file outlives its server and the number is taken by another
    process: the file names a live pid that is not the server. Stop must
    signal nothing."""
    # Alive until this test lets go of its stdin: no clock in it.
    stranger = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE
    )
    try:
        write_pid(8003, stranger.pid)
        recorded = pid_path(8003).read_text(encoding="utf-8").splitlines()
        check(
            "the pid file records the process's identity beside its pid",
            len(recorded) == 2 and recorded[0] == str(stranger.pid) and recorded[1],
            str(recorded),
        )
        # The same number, recorded for a process that started at another
        # time: what a pid file left by a server before a reboot looks like.
        pid_path(8003).write_text(
            f"{stranger.pid}\nMon Jan  1 00:00:00 2001 hyper-server-before-reboot\n",
            encoding="utf-8",
        )
        check(
            "a pid now naming another process reads as no server and is removed",
            live_pid(8003) is None and not pid_path(8003).exists(),
        )
        pid_path(8003).write_text(
            f"{stranger.pid}\nMon Jan  1 00:00:00 2001 hyper-server-before-reboot\n",
            encoding="utf-8",
        )
        check(
            "…and stop signals nothing: the other process keeps running",
            not signal_recorded(8003, signal.SIGTERM, group=False)
            and stranger.poll() is None,
        )
        pid_path(8004).write_text(f"{stranger.pid}\n", encoding="utf-8")
        check(
            "a pid file with no identity reads as no server",
            live_pid(8004) is None and stranger.poll() is None,
        )
        write_pid(8005, stranger.pid)
        sent = signal_recorded(8005, signal.SIGTERM, group=False)
        check(
            "the process recorded is signalled",
            sent and stranger.wait(timeout=30) == -signal.SIGTERM,
            str(stranger.poll()),
        )
        pid_path(8005).unlink(missing_ok=True)
    finally:
        if stranger.poll() is None:
            stranger.kill()
            stranger.wait()


def check_supervised_server_writes_nothing(runtime: Path) -> None:
    print("\n── a server a harness started, killed with SIGKILL ──")
    before = _files_naming(ROOT, SUPERVISED)
    runner = AppRunner(
        APP,
        host=HOST,
        port=SUPERVISED,
        readiness_path="/",
        env={"HYPER_RUNTIME_DIR": str(runtime)},
    )
    with runner:
        runner.send_signal(signal.SIGKILL)
        runner.wait_exit(10.0)
    check(
        "nothing named for its port appeared where it ran",
        _files_naming(ROOT, SUPERVISED) == before,
        f"{before} -> {_files_naming(ROOT, SUPERVISED)}",
    )
    check(
        "nor in RUNTIME_DIR (only a launcher writes there)",
        _files_naming(runtime, SUPERVISED) == [],
        str(_files_naming(runtime, SUPERVISED)),
    )


def check_launcher_round_trip(runtime: Path) -> None:
    print("\n── hyper start / status / stop ──")
    env = {
        **os.environ,
        "HYPER_RUNTIME_DIR": str(runtime),
        "HYPER_DEBUG": "1",
        "HYPER_CPU_BUDGET": "8",
    }
    before = _files_naming(ROOT, LAUNCHED)
    started = _hyper(
        "start", "--app", APP, "--host", HOST, "--port", str(LAUNCHED), env=env
    )
    try:
        pid_file = runtime / f"{LAUNCHED}.pid"
        check(
            "hyper start keeps its pid file and log in RUNTIME_DIR",
            started.returncode == 0
            and pid_file.is_file()
            and (runtime / f"{LAUNCHED}.log").is_file(),
            f"{started.returncode} {_files_naming(runtime, LAUNCHED)} "
            f"{started.stderr[-400:]}",
        )
        status = _hyper("status", "--port", str(LAUNCHED), env=env)
        check(
            "hyper status finds the server through it",
            status.returncode == 0,
            status.stderr[-400:],
        )
        stopped = _hyper("stop", "--port", str(LAUNCHED), env=env)
        check(
            "hyper stop stops it and removes the pid file",
            stopped.returncode == 0 and not pid_file.exists(),
            f"{stopped.returncode} {stopped.stderr[-400:]}",
        )
        check(
            "nothing named for its port appeared in the project root",
            _files_naming(ROOT, LAUNCHED) == before,
            f"{before} -> {_files_naming(ROOT, LAUNCHED)}",
        )
    finally:
        # A server `hyper start` left running: signalled as the launcher does,
        # only while its pid is still the process the pid file recorded.
        with override_setting("RUNTIME_DIR", str(runtime)):
            signal_recorded(LAUNCHED, signal.SIGKILL, group=True)


def main() -> bool:
    runtime = scratch_dir("runtime_files")
    shutil.rmtree(runtime, ignore_errors=True)
    try:
        check_live_pid(runtime / "unit")
        check_supervised_server_writes_nothing(runtime / "supervised")
        check_launcher_round_trip(runtime / "launched")
    finally:
        shutil.rmtree(runtime, ignore_errors=True)
    return finish()


if __name__ == "__main__":
    run_main(main)
