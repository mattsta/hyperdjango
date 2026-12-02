# hyper-test: unit
"""A buffer a draining task writes into is flushed after the drain.

What was wrong. Shutdown ran the ``on_shutdown`` hooks, THEN drained the task
subsystem. The platform's buffered writers flush from hooks — a
``BatchWriter``'s pending rows, a ``MeterEngine``'s buffered events, the
telemetry ring — so a task still draining recorded into a buffer that had
already been flushed, and those rows were lost. marketplace's seed lost its
own request's attempt timing exactly so once a redundant hook that had
happened to stop its queues early was removed: the rating task drained after
the timing writer's last flush.

What the fix is. ``app.on_shutdown(fn, after_task_drain=True)`` (or
``@app.on_shutdown(after_task_drain=True)``) runs ``fn`` after the drain and
before the pools disconnect; ``BatchWriter.install``, the organization
layer's meter engine and the telemetry bootstrap register there.

What this proves, with no clock: jobs that wait on an event the ordinary hook
sets cannot have finished when it runs, and have all finished when the
after-drain hook runs; the phases run in that order; both registration forms
work and return the function; a plain hook is unchanged.
"""

import asyncio
import threading
from dataclasses import dataclass, field

from hyperdjango import HyperApp
from hyperdjango.tasks import TaskQueue
from hyperdjango.testkit import check, finish, run_main

JOBS = 6


@dataclass(slots=True)
class _Ledger:
    completed: list[int] = field(default_factory=list)
    phases: list[tuple[str, int]] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def done(self, n: int) -> None:
        with self.lock:
            self.completed.append(n)

    def seen(self, phase: str) -> None:
        with self.lock:
            self.phases.append((phase, len(self.completed)))


def main() -> int:
    ledger = _Ledger()
    gate = threading.Event()
    queue = TaskQueue(workers=2, max_queue_size=64)
    app = HyperApp(title="after-task-drain")

    @app.on_startup
    async def _start() -> None:
        queue.start()

    def ordinary() -> None:
        ledger.seen("hook")
        gate.set()  # the jobs may finish only after this hook has run

    returned = app.on_shutdown(ordinary)

    @app.on_shutdown(after_task_drain=True)
    async def flush() -> None:
        ledger.seen("after")

    def also_after() -> None:
        ledger.seen("after-call")

    returned_call = app.on_shutdown(also_after, after_task_drain=True)

    asyncio.run(app.startup())

    def job(n: int) -> None:
        gate.wait()
        ledger.done(n)

    for n in range(JOBS):
        queue.enqueue(job, n)

    asyncio.run(app.shutdown())

    check(
        "the ordinary hook runs before the drain (no job could have finished)",
        ledger.phases[0] == ("hook", 0),
        str(ledger.phases),
    )
    check(
        "the after-drain hooks run after it, in order, seeing every job done",
        ledger.phases[1:] == [("after", JOBS), ("after-call", JOBS)],
        str(ledger.phases),
    )
    check(
        "both registration forms return the function",
        returned is ordinary
        and returned_call is also_after
        and flush.__name__ == "flush",
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
