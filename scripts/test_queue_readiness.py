# hyper-test: unit
"""A task queue's readiness says whether it can run what it is handed.

What was wrong. ``TaskScheduler.is_running`` existed, so a stopped scheduler
was visible to readiness, but a ``TaskQueue`` had no such check: a queue
whose worker threads had died ran nothing it was handed while every probe
stayed green. The task_queue service runs its work on one, and marketplace's
book job thread and two schedulers were not checked at all. (The services'
durable work is on the job engine, whose ``JobQueue`` reports its own
readiness: below.)

What the fix is. ``TaskQueue.is_running()`` — started, and every worker
alive — and ``JobQueue.is_running()`` (its workers and housekeeping too),
registered as readiness checks by the services that depend on them;
marketplace's ``install_book`` / ``install_perf_board`` /
``install_lag_readings`` register their own.

What this proves, on a real queue: not started is not running; started is;
a worker that died makes it not running; stopped is not.

Peak RSS: about 70 MB.
"""

import threading

from hyperdjango.tasks import TaskQueue
from hyperdjango.testkit import check, finish, run_main


def main() -> int:
    print("\n── TaskQueue.is_running ──")
    queue = TaskQueue(workers=2, max_queue_size=8)
    check("a queue never started is not running", not queue.is_running())
    queue.start()
    check("a started queue is running", queue.is_running())
    dead = threading.Thread(target=lambda: None, name="dead-worker")
    dead.start()
    dead.join()
    live = queue._workers
    queue._workers = [*live, dead]
    check("a queue with a dead worker is not running", not queue.is_running())
    queue._workers = live
    queue.stop()
    check("a stopped queue is not running", not queue.is_running())
    return finish()


if __name__ == "__main__":
    run_main(main)
