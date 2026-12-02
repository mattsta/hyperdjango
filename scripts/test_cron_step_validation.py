"""Cron step values on the in-process scheduler (finding N9, on the platform cron).

A step of 0 (``*/0``) or a negative step (``*/-1``) in the minute or hour
field names no schedule: an interval of zero busy-loops a timer, a negative one
is garbage. ``TaskScheduler.add(cron=...)`` evaluates every expression through
the platform's cron (``hyperdjango.jobs.cron``), which refuses both where the
schedule is added, with ``ValueError`` naming the expression -- before the
scheduler has a timer to spin.

A valid step fires where cron says: ``*/2`` on even minutes, ``0 */3`` on the
hour every third hour, ``0 */1`` every hour on the hour -- each next instant
read from the scheduler equals the platform cron's own answer.

Every add runs under a SIGALRM watchdog, so a regression that reintroduced an
actual loop fails the test instead of hanging the suite.

Run:  uv run hyper-test cron_step_validation
"""

# hyper-test: unit

import signal
from collections.abc import Iterator
from contextlib import contextmanager

from hyperdjango.clock import utc_now
from hyperdjango.jobs.cron import next_cron_run
from hyperdjango.tasks import TaskQueue, TaskScheduler, task
from hyperdjango.testkit import check, finish, run_main


class _Timeout(Exception):
    pass


@contextmanager
def watchdog(seconds: int = 3) -> Iterator[None]:
    """Abort a call that runs longer than `seconds` (catches infinite loops)."""

    def _handler(signum: int, frame: object) -> None:
        raise _Timeout(f"call exceeded {seconds}s -- possible infinite loop")

    old = signal.signal(signal.SIGALRM, _handler)
    signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)


@task
def tick() -> None:
    return None


def _expect_reject(name: str, expr: str) -> None:
    """A bad step is refused promptly with ValueError naming the expression."""
    scheduler = TaskScheduler(task_queue=TaskQueue(workers=1))
    try:
        with watchdog():
            sid = scheduler.add(tick, cron=expr, name=name)
    except ValueError as e:
        check(f"{name}: refused", True)
        check(f"{name}: the refusal names the expression", expr in str(e), str(e))
    except _Timeout as e:
        check(name, False, f"HUNG: {e}")
    else:
        check(name, False, f"expected ValueError, got schedule {sid}")


def _expect_fires_like_cron(name: str, expr: str, minute_ok: int) -> None:
    scheduler = TaskScheduler(task_queue=TaskQueue(workers=1))
    before = utc_now()
    with watchdog():
        sid = scheduler.add(tick, cron=expr, name=name)
    due = scheduler.next_run_at(sid)
    want = next_cron_run(expr, "UTC", after=before)
    # add() read the clock after `before`; a tick may have passed in between.
    check(
        f"{name}: next instant is the platform cron's",
        due in (want, next_cron_run(expr, "UTC", after=want)),
        f"{due} vs {want}",
    )
    check(
        f"{name}: fires on a minute the step names",
        due.minute % minute_ok == 0 and due.second == 0,
        due.isoformat(),
    )


def main() -> bool:
    print("\n=== hour field: */0 and */-1 refused ===")
    _expect_reject("hour */0", "0 */0 * * *")
    _expect_reject("hour */-1", "0 */-1 * * *")
    print("\n=== minute field: */0 and */-1 refused ===")
    _expect_reject("minute */0", "*/0 * * * *")
    _expect_reject("minute */-1", "*/-1 * * * *")
    print("\n=== valid steps fire where cron says ===")
    _expect_fires_like_cron("minute */2", "*/2 * * * *", 2)
    _expect_fires_like_cron("hour */3", "0 */3 * * *", 60)
    _expect_fires_like_cron("hour */1", "0 */1 * * *", 60)
    return finish()


if __name__ == "__main__":
    run_main(main)
