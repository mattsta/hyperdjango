"""The in-process scheduler fires a cron expression where the platform's cron does.

What was wrong: ``TaskScheduler.add(cron=...)`` translated the expression by
hand into the ``scheduler`` library's cyclic/hourly/daily/weekly triggers. The
translation kept another meaning: ``30 */2 * * *`` became "every two hours from
whenever the queue started" (minute 30 dropped), ``*/7 * * * *`` became "every
420 s" (drifting across the hour, where cron fires at :56 then :00), ``5/10``
lost its offset 5, and ``0 9 1 * *`` (monthly) was refused. The job engine's
schedules evaluate the same strings with croniter (``hyperdjango.jobs.cron``),
so the two schedulers fired one expression at different instants.

What the fix is: every wall-clock timing (cron, daily, hourly, weekly,
minutely) is a cron expression the platform's cron evaluates in UTC, and the
scheduler's timer reads its due times off the platform clock.

This proves, with the platform clock moved forward tick by tick: each probe
expression fires at exactly the instants ``jobs.cron.next_cron_run`` names,
four ticks running; each instant has the minute the expression names; a
daily/weekly/hourly/minutely time compiles to the cron with the same ticks; a
fraction of a second or a non-UTC time is refused by name; the timer thread
itself fires a tick once the moved clock passes it.

Measured peak RSS: ~150 MB.

# hyper-test: unit
"""

import datetime
import threading
from datetime import UTC, timedelta

from hyperdjango.civil import Weekday
from hyperdjango.clock import utc_now
from hyperdjango.jobs.cron import next_cron_run
from hyperdjango.jobs.timing import ScheduleTiming
from hyperdjango.tasks import TaskQueue, TaskScheduler, WeeklyAt, task
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.clock import ShiftedClock, shifted_wall_clock

_FIRES: list[datetime.datetime] = []
_FIRED = threading.Event()


@task
def record() -> None:
    _FIRES.append(utc_now())
    _FIRED.set()


#: Set only by the yearly schedule's own task (check_timer_thread).
_YEARLY_FIRED = threading.Event()


@task
def record_yearly() -> None:
    _YEARLY_FIRED.set()


def _ticks(
    scheduler: TaskScheduler, sid: str, clock: ShiftedClock, n: int
) -> list[datetime.datetime]:
    """The next ``n`` instants the schedule fires at, reached by moving the
    platform clock past each and letting the scheduler fire and re-arm."""
    seen: list[datetime.datetime] = []
    for _ in range(n):
        due = scheduler.next_run_at(sid)
        seen.append(due)
        clock.advance_past(due)
        fired = scheduler.run_due()
        check(f"the tick at {due.isoformat()} fired", fired >= 1, str(fired))
    return seen


def _cron_series(
    expr: str, after: datetime.datetime, n: int
) -> list[datetime.datetime]:
    out: list[datetime.datetime] = []
    moment = after
    for _ in range(n):
        moment = next_cron_run(expr, "UTC", after=moment)
        out.append(moment)
    return out


def check_probe(clock: ShiftedClock, expr: str, minute_rule: str) -> None:
    print(f"\n── {expr!r} ──")
    scheduler = TaskScheduler(task_queue=TaskQueue(workers=1))
    sid = scheduler.add(record, cron=expr, name=expr)
    first = scheduler.next_run_at(sid)
    ticks = _ticks(scheduler, sid, clock, 4)
    want = [first, *_cron_series(expr, first, 3)]
    check(
        f"{expr}: four ticks are the platform cron's",
        ticks == want,
        f"{ticks} vs {want}",
    )
    minutes = [t.astimezone(UTC).minute for t in ticks]
    if minute_rule == "30-even-hour":
        ok = all(t.minute == 30 and t.hour % 2 == 0 for t in ticks)
    elif minute_rule == "mod7":
        ok = all(m % 7 == 0 for m in minutes)
    elif minute_rule == "mod10-5":
        ok = all(m % 10 == 5 for m in minutes)
    elif minute_rule == "monthly-9":
        ok = all(t.day == 1 and t.hour == 9 and t.minute == 0 for t in ticks)
    else:
        ok = all(t.weekday() < 5 and t.hour == 9 and t.minute == 0 for t in ticks)
    check(f"{expr}: every tick is on the minute the expression names", ok, str(ticks))
    scheduler.remove(sid)


def check_compiled_timings(clock: ShiftedClock) -> None:
    print("\n── daily / hourly / weekly / minutely compile to the platform cron ──")
    scheduler = TaskScheduler(task_queue=TaskQueue(workers=1))
    cases = {
        "daily": (
            scheduler.add(record, daily=datetime.time(4, 30), name="d"),
            "30 4 * * *",
        ),
        "hourly": (
            scheduler.add(record, hourly=datetime.time(minute=15, second=5), name="h"),
            "15 * * * * 5",
        ),
        "weekly": (
            scheduler.add(
                record, weekly=WeeklyAt(Weekday.MONDAY, datetime.time(3, 0)), name="w"
            ),
            "0 3 * * 1",
        ),
        "minutely": (
            scheduler.add(record, minutely=datetime.time(second=20), name="m"),
            "* * * * * 20",
        ),
    }
    listed = {info.schedule_id: info for info in scheduler.entries()}
    for label, (sid, expr) in cases.items():
        check(
            f"{label} lists its cron {expr!r}",
            listed[sid].cron == expr,
            str(listed[sid].cron),
        )
        due = scheduler.next_run_at(sid)
        check(
            f"{label}: next instant is the platform cron's",
            due == next_cron_run(expr, "UTC", after=due - timedelta(seconds=1)),
            due.isoformat(),
        )
        check(f"{label}: listed next_run_at", listed[sid].next_run_at == due)
    for label, kwargs in (
        ("a fraction of a second", {"daily": datetime.time(4, 30, 0, 500)}),
        (
            "a non-UTC time",
            {
                "daily": datetime.time(
                    4, 30, tzinfo=datetime.timezone(timedelta(hours=-5))
                )
            },
        ),
        ("a cron croniter refuses", {"cron": "61 * * * *"}),
        ("an interval of zero", {"every_seconds": 0.0}),
    ):
        try:
            scheduler.add(record, name=label, **kwargs)
            refused = False
        except ValueError:
            refused = True
        check(f"{label} is refused", refused)


def check_interval_anchor(clock: ShiftedClock) -> None:
    print("\n── every_seconds ticks on the job engine's epoch anchor ──")
    scheduler = TaskScheduler(task_queue=TaskQueue(workers=1))
    # A clock that reads 17 minutes past an hour: an interval counted from
    # add() would fire at 17 past; the engine's ticks fire on the hour.
    now = utc_now()
    clock.advance(
        now.replace(minute=0, second=0, microsecond=0)
        + timedelta(hours=1, minutes=17)
        - now
    )
    added_at = utc_now()
    sid = scheduler.add(record, every_seconds=3600, name="hourly-interval")
    due = scheduler.next_run_at(sid)
    expected = ScheduleTiming.from_every(3600).next_after(added_at)
    check(
        "the first tick is the engine's next tick, on the hour",
        due == expected and (due.minute, due.second, due.microsecond) == (0, 0, 0),
        f"{due.isoformat()} (added {added_at.isoformat()})",
    )
    ticks = _ticks(scheduler, sid, clock, 3)
    check(
        "every later tick is on the hour, an hour apart",
        all(t.minute == 0 and t.second == 0 for t in ticks)
        and all(b - a == timedelta(hours=1) for a, b in zip(ticks, ticks[1:])),
        str([t.isoformat() for t in ticks]),
    )


def check_timer_thread(clock: ShiftedClock) -> None:
    print("\n── the timer thread fires once the moved clock passes a tick ──")
    queue = TaskQueue(workers=1)
    scheduler = TaskScheduler(task_queue=queue)
    # Its own task and event: the earlier sections' run_due() calls queue
    # `record` on task queues that are still running, and one of those can
    # set the shared _FIRED after a clear -- the wait then returned before
    # this scheduler fired, and next_run_at had not moved yet.
    sid = scheduler.add(record_yearly, cron="0 0 1 1 *", name="yearly")
    due = scheduler.next_run_at(sid)
    scheduler.start()
    try:
        clock.advance_past(due)
        fired = _YEARLY_FIRED.wait(timeout=30)
        check("the yearly tick fired without waiting a year", fired)
        check(
            "and re-armed to the next year",
            scheduler.next_run_at(sid).year == due.year + 1,
        )
    finally:
        scheduler.stop()
        queue.stop()


def main() -> bool:
    with shifted_wall_clock() as clock:
        check_probe(clock, "30 */2 * * *", "30-even-hour")
        check_probe(clock, "*/7 * * * *", "mod7")
        check_probe(clock, "5/10 * * * *", "mod10-5")
        check_probe(clock, "0 9 1 * *", "monthly-9")
        check_probe(clock, "0 9 * * 1-5", "weekday-9")
        check_compiled_timings(clock)
        check_interval_anchor(clock)
        check_timer_thread(clock)
    return finish()


if __name__ == "__main__":
    run_main(main)
