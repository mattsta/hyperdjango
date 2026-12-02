"""One host, one full suite at a time.

A full run of this suite can take tens of gigabytes on its own — a native
server per e2e file, a hundred processes in flight — and two of them on one
host, or a run overlapping a native build, has taken the machine into swap
until PostgreSQL had to be killed by hand. The runner and the build script
therefore share one host-wide lock: a full run and a build hold it
exclusively, a targeted run holds it shared (targeted runs may overlap each
other, never a full run or a build).

A run that the holder itself spawns — a detector driving a nested runner —
finds ``HYPER_TEST_HOST_LOCK_HELD`` in its environment and takes nothing;
otherwise the nested run would wait on its own parent forever.
``HYPER_TEST_NO_HOST_LOCK=1`` opts a container out.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import pathlib
import time
from dataclasses import dataclass, field

from hyperdjango.conf import env_flag

HELD_ENV = "HYPER_TEST_HOST_LOCK_HELD"
DISABLE_ENV = "HYPER_TEST_NO_HOST_LOCK"
LOCK_PATH = pathlib.Path.home() / ".hyper-test.lock"
POLL_S = 2.0


@dataclass(slots=True)
class HostLock:
    """The host-wide lock, held exclusively by a full run or a build."""

    kind: str
    exclusive: bool
    path: pathlib.Path = LOCK_PATH
    log: object = None
    _fd: int = -1
    waited_s: float = 0.0
    inherited: bool = field(default=False)

    def acquire(self) -> None:
        # env-boundary: the holder tells its own children they are inside it.
        if env_flag(DISABLE_ENV) or os.environ.get(HELD_ENV):
            self.inherited = True
            return
        self._fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
        mode = fcntl.LOCK_EX if self.exclusive else fcntl.LOCK_SH
        started = time.monotonic()
        announced = False
        while True:
            try:
                fcntl.flock(self._fd, mode | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if not announced and self.log is not None:
                    self.log(f"waiting for the host lock ({self.holder()})")
                    announced = True
                time.sleep(POLL_S)
        self.waited_s = time.monotonic() - started
        if self.exclusive:
            os.ftruncate(self._fd, 0)
            os.write(self._fd, f"{self.kind} pid={os.getpid()}\n".encode())
        os.environ[HELD_ENV] = str(os.getpid())

    def try_exclusive(self) -> bool:
        """Whether this holder is, right now, the only run on the host.

        True when the lock is already exclusive, or when a shared hold could be
        turned exclusive without waiting — nobody else holds it, so no other
        run or build is in progress and none can start until this holder
        releases. The exclusive hold is kept until :meth:`release`, so whatever
        the caller does next (the post-run database drops, each of which
        forces a server-wide checkpoint) cannot land on another run.

        False for an inherited hold (a nested run is inside another run by
        definition) and when somebody else holds the lock. ``flock`` converts
        by releasing first, so a refused conversion may have given up the
        shared hold; it is re-taken without waiting, and losing it is harmless
        at the point this is asked — every file of the run has finished.

        A host opted out of the lock (``HYPER_TEST_NO_HOST_LOCK=1``, a
        container) coordinates nothing and answers True: a run there is alone
        as far as anything here can know.
        """
        # env-boundary: a container's opt-out of host coordination.
        if env_flag(DISABLE_ENV) and self._fd < 0:
            return True
        if self._fd < 0:
            return False
        if self.exclusive:
            return True
        try:
            fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            with contextlib.suppress(BlockingIOError):
                fcntl.flock(self._fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            return False
        self.exclusive = True
        return True

    def holder(self) -> str:
        try:
            return self.path.read_text(encoding="utf-8").strip() or "a shared holder"
        except OSError:
            return "unknown"

    def release(self) -> None:
        if self._fd < 0:
            return
        fcntl.flock(self._fd, fcntl.LOCK_UN)
        os.close(self._fd)
        self._fd = -1
        # env-boundary: the holder clears the mark it set for its own children.
        if os.environ.get(HELD_ENV) == str(os.getpid()):
            # env-boundary: same mark, cleared on release.
            del os.environ[HELD_ENV]

    def __enter__(self) -> HostLock:
        self.acquire()
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()
