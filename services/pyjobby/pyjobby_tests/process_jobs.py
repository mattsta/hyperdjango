"""Job classes that do what only a process boundary survives.

Run by the process-fleet tests (``ops/test_process_isolation.py``): a job
that ends its interpreter with ``os._exit`` -- what a segfault in an
extension or an OOM kill does to a worker, without needing either -- and a
pair that write and read module state, which a thread fleet's workers share
and a process fleet's do not.
"""

from __future__ import annotations

import os

from hyperdjango.jobs.pj import Job

#: The exit status the exiting jobs end their process with, so a test can
#: tell their death from any other in the supervisor's log.
EXIT_STATUS = 13

#: Module state a job writes and another reads. Mutable on purpose -- it IS
#: the state under test -- so not a frozendict.
STATE: dict[str, str] = {}


class ExitOnFirstRunJob(Job):
    """Ends its worker's interpreter on its first run; succeeds on the next.

    Idempotent (the default), so the monitor requeues it when it finds the
    worker dead, and the retry -- on a restarted or another worker
    process -- finishes it."""

    async def task(self) -> dict[str, int]:
        if self.job["attempts"] == 1:
            os._exit(EXIT_STATUS)
        return {"pid": os.getpid(), "attempts": self.job["attempts"]}


class ExitNotIdempotentJob(Job):
    """Ends its worker's interpreter, and may not be run twice: the monitor
    dead-letters it rather than run it again."""

    idempotent = False

    async def task(self) -> None:
        os._exit(EXIT_STATUS)


class SetStateJob(Job):
    """Writes ``value`` into this module's :data:`STATE`."""

    async def task(self, value: str) -> dict[str, int | str]:
        STATE["value"] = value
        return {"pid": os.getpid(), "value": value}


class ReadStateJob(Job):
    """Reads this module's :data:`STATE` back: what this worker's process
    holds, set by any job that ran in it."""

    async def task(self) -> dict[str, int | str | None]:
        return {"pid": os.getpid(), "value": STATE.get("value")}
