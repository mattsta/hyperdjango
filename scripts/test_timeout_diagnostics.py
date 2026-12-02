#!/usr/bin/env python3
"""The runner reports WHERE a timed-out test hung, not merely that it did.

A file killed by the per-file ceiling used to finalize no subprocess log at
all, so on CI it was simply absent from the uploaded artifact — the only
evidence a timeout left was the word TIMEOUT. That was the one failure mode
with no diagnosis attached, and it cost a full cycle to learn nothing more than
"it hung". The runner now files a timed-out child's output like any other
failure, under that child's own working directory.

Children run under ``-X faulthandler``, whose default SIGABRT handler dumps
every thread's stack. The runner therefore aborts a hung child first and keeps
that dump with the failure. This pins that behaviour against a child that
really does hang.

A timed-out file was also filed with STDOUT (empty) however much it had
printed, for two reasons at once: the child's stdout is a pipe, so Python
block-buffered it and the abort killed the buffer with the process; and the
runner read the pipes with ``wait_for(proc.communicate())``, whose cancellation
at the ceiling discarded everything already read. A file still making
progress, only slowly, therefore read exactly like a stuck one. The runner now
hands its children unbuffered stdout and keeps one shielded reader for the
child's whole life; this proves a line printed before the timeout is in the
filed log (with the ambient PYTHONUNBUFFERED removed, so the runner's own
setting is what is tested).

Usage:
    uv run hyper-test timeout_diagnostics
"""

# hyper-test: unit

import asyncio
import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

from hyperdjango.test_runner import _exec_subprocess, _hang_excerpt
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.hangreport import NATIVE_MARKER, native_stacks

_HANGING_CHILD = """
import threading, time

def parked_in_a_named_function():
    threading.Event().wait()      # never set: a real, unkillable-by-timeout park

threading.Thread(target=parked_in_a_named_function, daemon=True).start()
print("child is up")
time.sleep(3600)                  # the main thread's park, which the dump shows
"""


_FRAMELESS_CHILD = """
import faulthandler, time

# No Python frame will be dumped at the abort: the shape of a hang past
# interpreter finalization, where faulthandler is already uninstalled.
faulthandler.disable()
print("child is up", flush=True)
time.sleep(3600)
"""


def check_excerpt_formatting() -> None:
    check("empty stderr yields no excerpt", _hang_excerpt("") == "")
    check("whitespace-only stderr yields no excerpt", _hang_excerpt("  \n\n") == "")
    text = _hang_excerpt('Thread 0x1:\n  File "x.py", line 3 in parked\n')
    check("excerpt is labelled as thread stacks", "where it hung" in text)
    check("excerpt keeps the python frames", "parked" in text)
    check("excerpt is indented as evidence", "    │ " in text)
    long_dump = "Stack (most recent call first):\n" + "\n".join(
        f'  File "x.py", line {i} in f{i}' for i in range(500)
    )
    kept = _hang_excerpt(long_dump).count("│")
    check("excerpt is bounded", kept <= 60, f"kept {kept} lines")
    # faulthandler prints Python frames FIRST and a long binary C stack LAST.
    # Tailing it keeps "Binary file ..." and throws away the only lines that
    # name the hung test — the mistake this asserts against.
    c_stack = (
        "Stack (most recent call first):\n"
        '  File "hung_test.py", line 42 in the_hung_check\n'
        "Current thread's C stack trace (most recent call first):\n"
        + "\n".join(f'  Binary file "python" [0x{i:x}]' for i in range(200))
    )
    excerpt = _hang_excerpt(c_stack)
    check("excerpt keeps the python frame", "the_hung_check" in excerpt)
    check("excerpt drops the binary C stack", "Binary file" not in excerpt)


async def check_live_hang(tmp: Path) -> None:
    """A child that genuinely hangs must come back with its stacks."""
    script = tmp / "hanging_child.py"
    script.write_text(textwrap.dedent(_HANGING_CHILD))
    result = await _exec_subprocess(
        name="hanging_child",
        cmd=[sys.executable, "-X", "faulthandler", str(script)],
        cwd=str(tmp),
        # Without the ambient PYTHONUNBUFFERED this file itself inherits from
        # the runner, so the child's buffering is what _exec_subprocess makes it.
        env={k: v for k, v in os.environ.items() if k != "PYTHONUNBUFFERED"},
        timeout=3,
    )
    check("hung child is reported as a failure", result.failed == 1)
    check("hung child exits with the timeout code", result.exit_code == -1)
    check("failure still says TIMEOUT", "TIMEOUT" in result.error)
    check(
        "failure carries the thread dump",
        "where it hung" in result.error,
        result.error[:200],
    )
    # Free-threaded CPython prints "<Cannot show all threads while the GIL is
    # disabled>" and dumps only the CURRENT thread. That is still the answer
    # worth having — the main thread's frame says which check the file was
    # sitting in when the ceiling hit, which is the question a bare TIMEOUT
    # cannot answer. Background-thread stacks need a different mechanism.
    check(
        "the dump locates the main thread in the child's own source",
        "hanging_child.py" in result.error,
        result.error[-400:],
    )
    check(
        "the dump gives a line to look at",
        " line " in result.error,
        result.error[-200:],
    )
    # The child printed before it parked, into a pipe, and the abort kills it
    # without flushing. Block-buffered, that line died with the process and
    # the file was filed with STDOUT (empty) — which made a file that was
    # still printing passing checks, only slowly, look exactly like one that
    # was stuck. The runner hands its children unbuffered stdout, so what was
    # printed before the timeout is in the filed log.
    filed = Path(result.output_log).read_text() if result.output_log else ""
    stdout_part = filed.split("=== STDOUT ===", 1)[-1].split("=== STDERR ===", 1)[0]
    check(
        "what the child printed before the timeout is in the filed log",
        "child is up" in stdout_part,
        stdout_part[:200],
    )


async def check_frameless_hang(tmp: Path) -> None:
    """A hang faulthandler cannot report still comes back with where it was:
    every thread's native stack, sampled before the abort."""
    script = tmp / "frameless_child.py"
    script.write_text(textwrap.dedent(_FRAMELESS_CHILD))
    result = await _exec_subprocess(
        name="frameless_child",
        cmd=[sys.executable, "-X", "faulthandler", str(script)],
        cwd=str(tmp),
        env=dict(os.environ),
        timeout=3,
    )
    check("the frameless hang is a TIMEOUT failure", "TIMEOUT" in result.error)
    check(
        "it carries the native stacks section",
        NATIVE_MARKER in result.error,
        result.error[:300],
    )
    if sys.platform == "darwin":
        # Whether `sample` can read a process on THIS host is a property of
        # the host (GitHub's macOS runners: it never finishes), so it is
        # probed on a child of our own first. Where it can, the report must
        # carry its per-thread summary; where it cannot, the report must say
        # why rather than carry nothing.
        sleeper = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(120)"]
        )
        try:
            probe = native_stacks(sleeper.pid)
        finally:
            sleeper.kill()
            sleeper.wait()
        if "Sort by top of stack" in probe:
            check(
                "on darwin the section is the sampler's per-thread summary",
                "Sort by top of stack" in result.error,
                result.error[-600:],
            )
        else:
            check(
                "where the sampler cannot read a process, the section says why",
                "did not finish within" in result.error
                or "could not read pid" in result.error,
                result.error[-600:],
            )


def main() -> bool:
    check_excerpt_formatting()
    tmp = Path(__file__).resolve().parent.parent / "logs" / "timeout_diag_tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    try:
        asyncio.run(check_live_hang(tmp))
        asyncio.run(check_frameless_hang(tmp))
    finally:
        # A TREE, not a list of files. The runner files a timed-out child's
        # output under that child's own working directory — which is this
        # temporary one — so what it leaves behind is
        # logs/test_runs/subprocess/<file>.log, several directories deep.
        # Unlinking the top entry of that as though it were a file raises
        # PermissionError and fails this file for its own cleanup.
        shutil.rmtree(tmp, ignore_errors=True)
    return finish()


if __name__ == "__main__":
    run_main(main)
