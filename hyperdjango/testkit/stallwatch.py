"""A child is hung when it stops making progress, not when a clock runs out.

The runner used to bound every slow child it starts — ``hyper setup``, the psql
that resets a slot database — with a total wall-clock ceiling. Under a full
parallel suite both kinds of child get slow and keep working: a ``hyper setup``
of hyperticket was caught at its 76 s ceiling in the middle of a DDL batch that
was running, not waiting (no lock waits, the statement two seconds old), and a
slot whose reset had ~566 schemas to drop was killed at 180 s while it was
dropping them. A ceiling long enough never to kill a slow child is too long to
report a stuck one in any useful time, and one short enough to report a stuck
child kills slow ones — so the ceiling is the wrong detector for both.

What separates "slow" from "stuck" is whether the child is still moving. Here
the child writes its progress to an append-only file — one line per step it
completes (a statement, a batch of schemas, a phase) — and :func:`watch` waits
for it to exit, declaring it stalled only when the file has not grown for
``stall_s`` seconds. A child that keeps writing is never killed, however long it
takes; a child that stops is reported after one quiet interval, with the last
line it wrote naming the step it was inside.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Final

from hyperdjango.testkit.naming import scratch_dir

#: How often a watched child is looked at. Only the resolution of the stall
#: bound: a child that exits is noticed at once, since this is a wait on it.
POLL_S: Final[float] = 0.25

#: Largest single read of a progress file. A child that wrote more than this
#: between two looks is read in several pieces, never in one allocation sized by
#: whatever it wrote.
READ_CHUNK: Final[int] = 1 << 20


def scratch_file(prefix: str) -> IO[bytes]:
    """An anonymous file for a child's output, in this process's scratch.

    Unlinked at creation, so nothing is left behind however the run ends.
    """
    root = scratch_dir("stallwatch")
    root.mkdir(parents=True, exist_ok=True)
    return tempfile.TemporaryFile(prefix=prefix, dir=root)


def scratch_path(prefix: str) -> Path:
    """A fresh, empty file a child can open BY NAME, in this process's scratch.

    For a child that cannot be handed a descriptor (``uv run`` stands between
    this process and the one that writes). The caller removes it.
    """
    root = scratch_dir("stallwatch")
    root.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=prefix, dir=root)
    os.close(fd)
    return Path(name)


@dataclass(slots=True)
class ProgressStream:
    """An append-only file a child writes; its growth is the child's progress.

    ``fd`` is this process's own descriptor on the file, so it can be read
    while the child is still writing it.
    """

    fd: int
    offset: int = 0
    pending: bytes = b""
    lines: int = 0
    last: str = ""

    @classmethod
    def open(cls, path: Path) -> ProgressStream:
        return cls(os.open(path, os.O_RDONLY))

    def size(self) -> int:
        return os.fstat(self.fd).st_size

    def new_lines(self) -> list[str]:
        """Every complete line written since the last call."""
        found: list[str] = []
        size = self.size()
        while self.offset < size:
            chunk = os.pread(self.fd, min(size - self.offset, READ_CHUNK), self.offset)
            if not chunk:
                break
            self.offset += len(chunk)
            *complete, self.pending = (self.pending + chunk).split(b"\n")
            found.extend(line.decode("utf-8", "replace") for line in complete)
        for line in found:
            if line.strip():
                self.lines += 1
                self.last = line.strip()
        return found

    def rest(self) -> str:
        """Whatever follows the last complete line (a line cut off mid-write)."""
        return self.pending.decode("utf-8", "replace").strip()

    def text(self) -> str:
        """The whole file, from the start."""
        size = self.size()
        parts: list[bytes] = []
        offset = 0
        while offset < size:
            chunk = os.pread(self.fd, min(size - offset, READ_CHUNK), offset)
            if not chunk:
                break
            parts.append(chunk)
            offset += len(chunk)
        return b"".join(parts).decode("utf-8", "replace")

    def close(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1


@dataclass(frozen=True, slots=True)
class Watched:
    """How a watched child ended."""

    #: The child's exit status; None when it was still running at a stall.
    returncode: int | None
    #: True when the watch ended because the progress file stopped growing.
    stalled: bool
    elapsed_s: float
    #: How long the progress file had been unchanged when the watch ended.
    quiet_s: float


def watch(
    proc: subprocess.Popen[bytes] | subprocess.Popen[str],
    stream: ProgressStream,
    *,
    stall_s: float,
    on_line: Callable[[str], None] | None = None,
    poll_s: float = POLL_S,
) -> Watched:
    """Wait for ``proc`` to exit, or for ``stream`` to stop growing.

    The bound is on SILENCE, never on the total: each time the file grows the
    quiet interval starts again. A stalled child is left running — the caller
    decides what evidence to take before ending it. ``on_line`` sees every
    complete line as it arrives.
    """
    if stall_s <= 0:
        raise ValueError(f"stall_s must be positive, got {stall_s!r}")
    started = time.monotonic()
    last_size = stream.size()
    last_change = started
    while True:
        try:
            code = proc.wait(timeout=poll_s)
        except subprocess.TimeoutExpired:
            code = None
        lines = stream.new_lines()
        if on_line is not None:
            for line in lines:
                on_line(line)
        now = time.monotonic()
        if code is not None:
            return Watched(code, False, now - started, now - last_change)
        size = stream.size()
        if size != last_size:
            last_size = size
            last_change = now
        elif now - last_change >= stall_s:
            return Watched(None, True, now - started, now - last_change)
