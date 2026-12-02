"""Running a ``hyper`` command in-process, as a test does.

``invoke_command(["jobs", "queues", "list", "--json"])`` runs exactly what
``hyper jobs queues list --json`` runs -- :func:`hyperdjango.commands.dispatch`
on those words -- with stdout, stderr and stdin replaced for the call, and
returns what a terminal would have shown: each stream on its own, both
interleaved in the order they were written, the exit code, and the exception
that ended the command (``SystemExit`` included). A test about the real process
(signals, a fleet of children, the installed script) runs the ``hyper`` script
instead.

The streams are process-wide, as they are for the interpreter: the call is made
on one thread at a time, and from a thread with no running event loop (the
dispatcher runs the command's coroutine on a loop of its own) -- an async test
hands it to ``asyncio.to_thread``.
"""

from __future__ import annotations

import contextlib
import io
import sys
from collections.abc import Iterator
from dataclasses import dataclass, field

from hyperdjango.commands import dispatch


@dataclass(frozen=True, slots=True)
class CommandRun:
    """What one in-process command run showed and how it ended."""

    exit_code: int
    stdout: str
    stderr: str
    output: str
    exception: BaseException | None


@dataclass(slots=True)
class _Capture:
    """One captured stream: its own text, and its share of the interleaved
    transcript both streams write to.

    It is a terminal to nobody (``isatty`` is False), so colour codes are left
    out the way a pipe would see them.
    """

    combined: list[str]
    own: list[str] = field(default_factory=list)
    encoding: str = "utf-8"

    def write(self, text: str) -> int:
        self.own.append(text)
        self.combined.append(text)
        return len(text)

    def flush(self) -> None:
        return None

    def isatty(self) -> bool:
        return False


class _TerminalInput(io.StringIO):
    """Input typed at a terminal: what a person answers at a prompt. A
    destructive verb asks only a terminal
    (:func:`hyperdjango.cliflags.confirm_destructive`)."""

    def isatty(self) -> bool:
        return True


def invoke_command(
    argv: list[str], *, input: str | None = None, terminal: bool = False
) -> CommandRun:
    """Run ``hyper <argv>`` in-process; ``input`` is what stdin reads, typed
    at a terminal when ``terminal`` (else a pipe: nobody to answer a prompt)."""
    combined: list[str] = []
    out = _Capture(combined)
    err = _Capture(combined)
    with (
        contextlib.redirect_stdout(out),
        contextlib.redirect_stderr(err),
        _stdin(_TerminalInput(input or "") if terminal else io.StringIO(input or "")),
    ):
        outcome = dispatch(list(argv))
    return CommandRun(
        exit_code=outcome.exit_code,
        stdout="".join(out.own),
        stderr="".join(err.own),
        output="".join(combined),
        exception=outcome.exception,
    )


@contextlib.contextmanager
def _stdin(stream: io.StringIO) -> Iterator[None]:
    saved = sys.stdin
    sys.stdin = stream
    try:
        yield
    finally:
        sys.stdin = saved
