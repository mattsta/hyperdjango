"""The recurring scheduler's promises, fired and misfired for real.

TROUBLESHOOTING.md § "A schedule is not firing" names the ways a schedule
stops and how each one announces itself: the circuit breaker disables it
with a documented ERROR line and `schedules enable` (after fixing the job)
arms it again; a due schedule with no scheduler behind it is doctor's
overdue WARN; a scheduler that was down backfills missed fires only if the
schedule asked for it, and then only as many as it asked for; and a
max_active_runs skip is recorded as skipped, not failed. (That a due schedule
fires exactly once even with two schedulers racing is test_multi_instance.py's;
the backfill window's arithmetic is tests/test_cron_semantics.py's and its
per-tick bookkeeping tests/test_scheduler_correctness.py's.)
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from pyjobby_tests.ops.conftest import every_firer_passed, wait_until
from pyjobby_tests.utils.cli import doctor_findings

pytestmark = [pytest.mark.ops, pytest.mark.slow, pytest.mark.e2e]


async def add_schedule(admin, db_pool, name: str, queue: str, *args: str) -> int:
    added = admin(
        "schedules",
        "add",
        name,
        "pyjobby_tests.dxe_jobs.OkJob",
        "* * * * *",
        "--queue",
        queue,
        *args,
    )
    assert added.returncode == 0, added.stdout + added.stderr
    return await db_pool.query_val("SELECT id FROM jorb_schedule WHERE name = $1", name)


async def make_due(db_pool, schedule_id: int, minutes_ago: float = 0.1) -> None:
    await db_pool.execute(
        "UPDATE jorb_schedule SET next_run_at = now() - ($2 * interval '1 minute') "
        "WHERE id = $1",
        schedule_id,
        minutes_ago,
    )


class TestCircuitBreaker:
    async def test_threshold_disables_with_the_documented_error_and_enable_rearms(
        self, fleet, admin, db_pool, unique_queue, test_id
    ):
        name = f"sched_{test_id}"
        schedule_id = await add_schedule(admin, db_pool, name, unique_queue)
        # At the threshold: five consecutive fire failures already recorded.
        await db_pool.execute(
            "UPDATE jorb_schedule SET consecutive_failures = 5 WHERE id = $1",
            schedule_id,
        )
        await make_due(db_pool, schedule_id)

        scheduler = fleet.scheduler(scheduler_interval_seconds=1)
        await wait_until(
            lambda: db_pool.query_val(
                "SELECT 1 FROM jorb_schedule WHERE id = $1 AND NOT enabled",
                schedule_id,
            ),
            describe="circuit breaker disabled the schedule",
            timeout=20,
        )
        # The line is logged after the UPDATE commits, through the logger's
        # background writer: the row can be visible before the line is in the
        # file, so the test waits for the line rather than reading once.
        expected = (
            f"Schedule '{name}' disabled: Disabled after "
            "5 consecutive failures (threshold: 5)"
        )

        async def logged() -> bool:
            return expected in scheduler.log_text()

        await wait_until(logged, describe="the documented error logged", timeout=20)
        assert (
            await db_pool.query_val(
                "SELECT count(*) FROM jorb WHERE schedule_id = $1", schedule_id
            )
            == 0
        ), "a tripped breaker must mint nothing"

        # The documented remedy: fix the job, then `schedules enable` -- which
        # must also reset the failure count, or the very next fire re-trips.
        enabled = admin("schedules", "enable", name)
        assert enabled.returncode == 0
        row = await db_pool.query_one(
            "SELECT enabled, consecutive_failures FROM jorb_schedule WHERE id = $1",
            schedule_id,
        )
        assert row["enabled"] and row["consecutive_failures"] == 0

        await make_due(db_pool, schedule_id)
        await wait_until(
            lambda: db_pool.query_val(
                "SELECT 1 FROM jorb WHERE schedule_id = $1", schedule_id
            ),
            describe="re-enabled schedule fired",
            timeout=20,
        )


class TestOverdueWarn:
    async def test_a_due_schedule_with_no_scheduler_is_doctors_overdue_warn(
        self, admin, db_pool, unique_queue, test_id
    ):
        schedule_id = await add_schedule(
            admin, db_pool, f"sched_{test_id}", unique_queue
        )
        await make_due(db_pool, schedule_id, minutes_ago=6)

        report = admin("doctor", "--json")
        assert report.returncode == 0, "overdue is a WARN; exit stays 0"
        schedules = doctor_findings(report.stdout)["schedules"]
        assert schedules.status == "WARN"
        assert "overdue by >5m" in schedules.message
        assert (
            "is a scheduler running: `hyper jobs scheduler`, or an application's <queue>.housekeeping?"
            in schedules.message
        )


class TestNoBackfill:
    """The default: `backfill_limit` 0, and missed ticks stay missed."""

    async def test_a_long_outage_yields_one_fire_not_one_per_missed_tick(
        self, fleet, admin, db_pool, unique_queue, test_id
    ):
        # max-active-runs 1 makes "exactly 1" a FACT rather than a race with
        # the next minute, as in TestBoundedBackfill: nothing drains the
        # queue, so the fired job fills the allowance and the next tick is
        # refused however long this test then looks. Without it, a pass after
        # the next minute boundary fired that tick and the count read 2.
        schedule_id = await add_schedule(
            admin,
            db_pool,
            f"sched_{test_id}",
            unique_queue,
            "--max-active-runs",
            "1",
        )
        # Ten missed every-minute ticks.
        await make_due(db_pool, schedule_id, minutes_ago=10)

        fleet.scheduler(scheduler_interval_seconds=1)
        await wait_until(
            lambda: db_pool.query_val(
                "SELECT 1 FROM jorb WHERE schedule_id = $1", schedule_id
            ),
            describe="schedule fired after the outage",
            timeout=20,
        )
        # The firing and any backfill commit in one transaction; a pass
        # begun since it was seen has judged the schedule again.
        await every_firer_passed(db_pool, firers=1)
        assert (
            await db_pool.query_val(
                "SELECT count(*) FROM jorb WHERE schedule_id = $1", schedule_id
            )
            == 1
        ), "at backfill_limit 0, missed ticks are skipped and never backfilled"
        # Advanced from the firing, not from the missed ticks: past the job the
        # firing made. (Not "> now()": an every-minute schedule's next tick can
        # come due during the wait above; the allowance refuses it, and the
        # count above says no second tick fired.)
        assert await db_pool.query_val(
            "SELECT s.next_run_at > j.created_at FROM jorb_schedule s "
            "JOIN jorb j ON j.schedule_id = s.id WHERE s.id = $1",
            schedule_id,
        ), "next_run_at advances from the firing, past the missed ticks"


class TestBoundedBackfill:
    """The opt-in: `--backfill-limit N`, and never more than N + 1 fires.

    The bound is checked through the real `hyper jobs scheduler` process because that
    is where an unbounded backfill would do its damage -- a burst of jobs
    landing on a queue that is already behind, from a process nobody is
    watching at the moment it recovers.
    """

    async def test_a_recovery_fires_the_bound_and_records_what_it_dropped(
        self, fleet, admin, db_pool, unique_queue, test_id
    ):
        name = f"sched_{test_id}"
        # max-active-runs 3 is what makes "exactly 3" a FACT rather than a race
        # with the next minute: the recovery burst fills the allowance, so the
        # tick after it is refused however long this test then looks.
        schedule_id = await add_schedule(
            admin,
            db_pool,
            name,
            unique_queue,
            "--backfill-limit",
            "2",
            "--max-active-runs",
            "3",
        )
        # Ten missed every-minute ticks, of which two may be caught up on.
        await make_due(db_pool, schedule_id, minutes_ago=10)

        fleet.scheduler(scheduler_interval_seconds=1)
        await wait_until(
            lambda: db_pool.query_val(
                "SELECT count(*) = 3 FROM jorb WHERE schedule_id = $1", schedule_id
            ),
            describe="the due tick and two backfilled ticks fired",
            timeout=20,
        )
        # ...and a pass begun since has had its chance to mint a fourth.
        await every_firer_passed(db_pool, firers=1)
        assert (
            await db_pool.query_val(
                "SELECT count(*) FROM jorb WHERE schedule_id = $1", schedule_id
            )
            == 3
        ), "backfill_limit 2 must never mint more than 2 + 1 jobs on recovery"

        # The dropped ticks are RECORDED, as one row -- silence about them is
        # how an unbounded backfill hides, and a bound set too low hides the
        # same way if nobody can see what it cost.
        summaries = await db_pool.query(
            "SELECT * FROM jorb_schedule_log WHERE schedule_id = $1 "
            "AND skip_reason = 'backfill_limit'",
            schedule_id,
        )
        assert len(summaries) == 1
        assert "not backfilled (backfill_limit=2)" in summaries[0]["error_message"]

        # and it is in the operator-facing view the docs point at
        history = admin("schedules", "history", name, "--result", "skipped")
        assert history.returncode == 0
        assert "backfill_limit" in history.stdout

        # A backfilled fire is logged against the tick it was FOR, never
        # against the moment it really ran, so the three rows name three
        # different ticks and every one of them ran after its own instant.
        fires = await db_pool.query(
            "SELECT scheduled_at, fired_at FROM jorb_schedule_log "
            "WHERE schedule_id = $1 AND result = 'fired' ORDER BY scheduled_at",
            schedule_id,
        )
        assert len(fires) == 3
        assert (
            fires[0]["scheduled_at"]
            < fires[1]["scheduled_at"]
            < fires[2]["scheduled_at"]
        )
        assert all(r["fired_at"] > r["scheduled_at"] for r in fires)
        # And they are the MOST RECENT missed ticks, not the oldest: the
        # freshest one is within a couple of minutes of the recovery, which it
        # could not be had the bound kept the head of a ten-minute window.
        assert fires[2]["fired_at"] - fires[2]["scheduled_at"] < timedelta(minutes=3)


class TestMaxConcurrentSkip:
    async def test_a_blocked_fire_is_recorded_as_skipped_not_failed(
        self, fleet, admin, db_pool, unique_queue, test_id
    ):
        name = f"sched_{test_id}"
        schedule_id = await add_schedule(
            admin, db_pool, name, unique_queue, "--max-active-runs", "1"
        )
        scheduler = fleet.scheduler(scheduler_interval_seconds=1)

        # First fire mints a job; with no workers it sits queued, which
        # counts against max_active_runs.
        await make_due(db_pool, schedule_id)
        await wait_until(
            lambda: db_pool.query_val(
                "SELECT 1 FROM jorb WHERE schedule_id = $1", schedule_id
            ),
            describe="first fire minted its job",
            timeout=20,
        )
        # Second fire must skip, and say so.
        await make_due(db_pool, schedule_id)
        await wait_until(
            lambda: db_pool.query_val(
                "SELECT 1 FROM jorb_schedule_log WHERE schedule_id = $1 "
                "AND result = 'skipped'",
                schedule_id,
            ),
            describe="blocked fire recorded as skipped",
            timeout=20,
        )
        assert (
            await db_pool.query_val(
                "SELECT count(*) FROM jorb WHERE schedule_id = $1", schedule_id
            )
            == 1
        )
        # The operator-facing view the docs point at: the skipped fire is
        # listed (rendered as the "-" icon) with its reason in Details.
        # As many skips as the log recorded: the forced fire is a few seconds
        # before the cron's own next tick, which -- landing first or not --
        # is a blocked fire too (the first job is still queued). The scheduler
        # is stopped first: left running, the cron's tick can land between
        # the count below and the history read after it, and the two then
        # disagree by that one skip.
        scheduler.destroy()
        skipped = await db_pool.query_val(
            "SELECT count(*) FROM jorb_schedule_log WHERE schedule_id = $1 "
            "AND result = 'skipped'",
            schedule_id,
        )
        history = admin("schedules", "history", name, "--result", "skipped")
        assert history.returncode == 0
        assert "max_active_runs" in history.stdout
        assert f"Total: {skipped} execution(s)" in history.stdout
