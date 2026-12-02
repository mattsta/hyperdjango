"""`hyper jobs jobs why ID` — one command for "why is this job not running?".

The verb's contract is that its answers are exactly the ways `jorb_claim()`
(hyperdjango/jobs/sql/functions/jorb_claim.plpgsql) can decline a row, plus the states a row can
be in before it is a candidate at all. So this file is organised by REASON
CODE: one test per entry in `admin_api.EXPLAIN_REASONS`, each constructing the
state directly — a job inserted in that state, a paused queue, a filled
concurrency cap, a worker registered with a low ceiling — and asserting both
the code and that the DETAILS name the right thing. A reason code that comes
out right while its details name the wrong job, the wrong capability or the
wrong cap is worse than no answer: the operator acts on the details.

It is a file of its own rather than another class in tests/test_admin_api*.py
because the reason table, the fixtures that build each blocked state, and the
CLI surface that prints them are one subject; the admin_api files are already
split by API area (jobs, queues, schedules) and this cuts across all three.

The exhaustiveness test at the bottom is the one that keeps the set honest:
every job state must get SOME reason from the table. A state that
falls through to an empty answer is the silence this verb exists to end.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from hyperdjango.jobs.admin_api import EXPLAIN_REASONS, UNCLAIMABLE_REASONS, AdminAPI
from hyperdjango.jobs.enqueue_rules import DEFAULT_PRIORITY_CEILING
from hyperdjango.jobs.lifecycle import JOB_STATES

from .utils.cli import run_cli

pytestmark = pytest.mark.asyncio


@pytest.fixture
def admin_api(db_connection) -> AdminAPI:
    return AdminAPI(db_connection)


async def make_job(conn, queue: str, **cols) -> int:
    """Insert one job row with exactly the columns a test names.

    Built from the caller's kwargs rather than from a fixed column list: the
    states this file constructs differ by which columns are set (waitfor_job,
    worker_id, run_at, timeout_at), and a positional helper covering all
    of them is unreadable at every call site.
    """
    values: dict = {
        "job_name": "pyjobby_tests.dxe_jobs.OkJob",
        "queue": queue,
        "state": "queued",
        "priority": 100,
    }
    values.update(cols)
    names = list(values)
    placeholders = ", ".join(f"${i}" for i in range(1, len(names) + 1))
    return await conn.query_val(
        f"INSERT INTO jorb ({', '.join(names)}) VALUES ({placeholders}) RETURNING id",
        *values.values(),
    )


async def make_worker(
    conn,
    queue: str,
    *,
    capabilities: tuple[str, ...] = ("test",),
    priority_ceiling: int = DEFAULT_PRIORITY_CEILING,
    app_version: str | None = None,
    host: str = "worker-host",
    pid: int = 4242,
) -> int:
    """Register a live worker on `queue`, as pj.py's WORKER_REGISTER_SQL does."""
    return await conn.query_val(
        """INSERT INTO jorb_worker (host, pid, queue, capabilities, priority_ceiling,
                                    app_version)
           VALUES ($1, $2, $3, $4, $5, $6) RETURNING id""",
        host,
        pid,
        queue,
        list(capabilities),
        priority_ceiling,
        app_version,
    )


async def pause(conn, queue: str) -> None:
    await conn.execute("INSERT INTO jorb_queue (name, paused) VALUES ($1, TRUE)", queue)


# ============================================================================
# The pre-claim states: a row jorb_claim never looks at
# ============================================================================


class TestTerminal:
    async def test_finished_says_when(self, admin_api, db_connection, unique_queue):
        job = await make_job(
            db_connection,
            unique_queue,
            state="finished",
            finished_at=datetime.now(UTC),
            attempts=1,
        )
        answer = await admin_api.explain_job(job)

        assert answer["reason"] == "finished"
        assert answer["details"]["terminal_at"] is not None
        assert answer["details"]["attempts"] == 1

    async def test_crashed_carries_the_error(
        self, admin_api, db_connection, unique_queue
    ):
        job = await make_job(
            db_connection,
            unique_queue,
            state="dead_lettered",
            finished_at=datetime.now(UTC),
            error_message="ZeroDivisionError: division by zero",
            error_count=3,
            attempts=3,
        )
        answer = await admin_api.explain_job(job)

        assert answer["reason"] == "dead_lettered"
        assert answer["details"]["error_message"] == (
            "ZeroDivisionError: division by zero"
        )
        assert answer["details"]["error_count"] == 3
        assert "division by zero" in answer["summary"]

    async def test_cancelled(self, admin_api, db_connection, unique_queue):
        job = await make_job(
            db_connection,
            unique_queue,
            state="cancelled",
            finished_at=datetime.now(UTC),
        )
        answer = await admin_api.explain_job(job)

        assert answer["reason"] == "cancelled"
        assert answer["details"]["terminal_at"] is not None


class TestInFlight:
    async def test_claimed_names_the_worker_and_its_deadline(
        self, admin_api, db_connection, unique_queue
    ):
        worker = await make_worker(db_connection, unique_queue, host="host-a", pid=99)
        now = datetime.now(UTC)
        job = await make_job(
            db_connection,
            unique_queue,
            state="claimed",
            worker_id=worker,
            worker_host="host-a",
            worker_pid=99,
            claimed_at=now,
            timeout_at=now + timedelta(seconds=3600),
        )
        answer = await admin_api.explain_job(job)

        assert answer["reason"] == "claimed"
        assert answer["details"]["worker_id"] == worker
        assert answer["details"]["worker_host"] == "host-a"
        assert answer["details"]["worker_pid"] == 99
        assert answer["details"]["worker_live"] is True
        assert answer["details"]["timeout_at"] is not None

    async def test_running_since_when(self, admin_api, db_connection, unique_queue):
        worker = await make_worker(db_connection, unique_queue)
        now = datetime.now(UTC)
        job = await make_job(
            db_connection,
            unique_queue,
            state="running",
            worker_id=worker,
            worker_host="worker-host",
            worker_pid=4242,
            claimed_at=now,
            started_at=now,
        )
        answer = await admin_api.explain_job(job)

        assert answer["reason"] == "running"
        assert answer["details"]["started_at"] is not None
        assert answer["details"]["worker_live"] is True

    async def test_a_dead_worker_is_named_as_dead(
        self, admin_api, db_connection, unique_queue
    ):
        """The answer to "claimed an hour ago and nothing happened"."""
        worker = await db_connection.query_val(
            """INSERT INTO jorb_worker (host, pid, queue, last_seen_at)
               VALUES ('gone', 1, $1, now() - interval '1 hour') RETURNING id""",
            unique_queue,
        )
        job = await make_job(
            db_connection,
            unique_queue,
            state="running",
            worker_id=worker,
            worker_host="gone",
            worker_pid=1,
            claimed_at=datetime.now(UTC),
            started_at=datetime.now(UTC),
        )
        answer = await admin_api.explain_job(job)

        assert answer["reason"] == "running"
        assert answer["details"]["worker_live"] is False
        assert "NOT heartbeating" in answer["summary"]


class TestWaiting:
    async def test_waiting_on_job_names_the_blocker_and_its_state(
        self, admin_api, db_connection, unique_queue
    ):
        upstream = await make_job(db_connection, unique_queue, state="running")
        job = await make_job(
            db_connection, unique_queue, state="waiting", waitfor_job=upstream
        )
        answer = await admin_api.explain_job(job)

        assert answer["reason"] == "waiting_on_job"
        assert answer["details"]["blocking_job_id"] == upstream
        assert answer["details"]["blocking_job_state"] == "running"

    async def test_waiting_on_a_crashed_job_says_it_will_never_wake(
        self, admin_api, db_connection, unique_queue
    ):
        """Both wakes fire only on 'finished', so a dead-lettered upstream is fatal."""
        upstream = await make_job(db_connection, unique_queue, state="dead_lettered")
        job = await make_job(
            db_connection, unique_queue, state="waiting", waitfor_job=upstream
        )
        answer = await admin_api.explain_job(job)

        assert answer["reason"] == "waiting_on_job"
        assert answer["details"]["blocking_job_state"] == "dead_lettered"
        assert "never start" in answer["summary"]

    async def test_waiting_on_a_job_that_no_longer_exists(
        self, admin_api, db_connection, unique_queue
    ):
        """Retention deleted the upstream, or it was never real (a typo'd
        waitfor_job). Nothing can ever wake this row: the wake fires from the
        upstream's own terminal transition, and there is no upstream."""
        # Written while its upstream ran (one written after it finished is
        # born queued), then the upstream deleted.
        ghost = await make_job(db_connection, unique_queue, state="running")
        job = await make_job(
            db_connection, unique_queue, state="waiting", waitfor_job=ghost
        )
        await db_connection.execute("DELETE FROM jorb WHERE id = $1", ghost)

        answer = await admin_api.explain_job(job)

        assert answer["reason"] == "waiting_on_job"
        assert answer["details"]["blocking_job_id"] == ghost
        assert answer["details"]["blocking_job_state"] is None
        assert "NO LONGER EXISTS" in answer["summary"]

    async def test_waiting_on_an_already_finished_job_is_a_missed_wake(
        self, admin_api, db_connection, unique_queue
    ):
        """The upstream finished but this row is still waiting -- the wake was
        lost (a worker died between its terminal write and the wake). The
        monitor's stranded-waiter sweep repairs it, but an operator looking
        right now needs to be told that, not left reading 'waiting'."""
        # Written while its upstream ran, then the upstream's terminal write
        # with no wake after it -- the lost edge. (A waiter written after its
        # upstream finished is born queued: jorb_waiter_born_ready.)
        upstream = await make_job(db_connection, unique_queue, state="running")
        job = await make_job(
            db_connection, unique_queue, state="waiting", waitfor_job=upstream
        )
        await db_connection.execute(
            "UPDATE jorb SET state = 'finished' WHERE id = $1", upstream
        )

        answer = await admin_api.explain_job(job)

        assert answer["reason"] == "waiting_on_job"
        assert answer["details"]["blocking_job_state"] == "finished"
        assert "wake was missed" in answer["summary"]

    async def test_waiting_on_group_counts_the_unfinished_members(
        self, admin_api, db_connection, unique_queue
    ):
        group = 7717
        await make_job(db_connection, unique_queue, state="finished", run_group=group)
        await make_job(db_connection, unique_queue, state="running", run_group=group)
        await make_job(db_connection, unique_queue, state="queued", run_group=group)
        job = await make_job(
            db_connection, unique_queue, state="waiting", waitfor_group=group
        )
        answer = await admin_api.explain_job(job)

        assert answer["reason"] == "waiting_on_group"
        assert answer["details"]["blocking_group"] == group
        assert answer["details"]["unfinished_members"] == 2
        assert answer["details"]["unfinished_members_capped"] is False

    async def test_waiting_on_nothing_is_reported_as_unwakeable(
        self, admin_api, db_connection, unique_queue
    ):
        job = await make_job(db_connection, unique_queue, state="waiting")
        answer = await admin_api.explain_job(job)

        assert answer["reason"] == "waiting_unblocked"
        assert "no completion anywhere can wake it" in answer["summary"]


# ============================================================================
# The queued row: every condition jorb_claim applies to it
# ============================================================================


class TestQueuedRowPredicate:
    async def test_deferred_says_how_long(self, admin_api, db_connection, unique_queue):
        job = await make_job(
            db_connection,
            unique_queue,
            run_at=datetime.now(UTC) + timedelta(seconds=900),
        )
        answer = await admin_api.explain_job(job)

        assert answer["reason"] == "deferred"
        # Bounded rather than exact: run_at is computed by this process and
        # the remaining span by the database, so the two clocks differ by the
        # round trip. 900 +/- 10s is the assertion that means "it reported the
        # deferral, in seconds" without pinning a clock skew.
        assert 890 < answer["details"]["seconds_until_run_at"] < 910

    async def test_above_every_live_workers_ceiling(
        self, admin_api, db_connection, unique_queue
    ):
        """The silent one: healthy row, live fleet, and nobody can see it."""
        await make_worker(db_connection, unique_queue, priority_ceiling=50)
        await make_worker(db_connection, unique_queue, priority_ceiling=200, pid=4243)
        job = await make_job(db_connection, unique_queue, priority=900)
        answer = await admin_api.explain_job(job)

        assert answer["reason"] == "above_worker_ceiling"
        assert answer["details"]["priority"] == 900
        assert answer["details"]["live_priority_ceiling"] == 200
        assert answer["details"]["workers_live"] == 2
        assert answer["details"]["workers_at_or_above_prio"] == 0

    async def test_capability_nobody_advertises_names_what_is_advertised(
        self, admin_api, db_connection, unique_queue
    ):
        await make_worker(db_connection, unique_queue, capabilities=("cpu", "test"))
        await make_worker(db_connection, unique_queue, capabilities=("cpu",), pid=4243)
        job = await make_job(db_connection, unique_queue, capability="gpu")
        answer = await admin_api.explain_job(job)

        assert answer["reason"] == "capability_unmet"
        assert answer["details"]["capability"] == "gpu"
        assert answer["details"]["workers_with_capability"] == 0
        assert answer["details"]["advertised_capabilities"] == ["cpu", "test"]

    async def test_a_capability_that_IS_advertised_does_not_block(
        self, admin_api, db_connection, unique_queue
    ):
        await make_worker(db_connection, unique_queue, capabilities=("gpu",))
        job = await make_job(db_connection, unique_queue, capability="gpu")
        answer = await admin_api.explain_job(job)

        assert answer["reason"] == "claimable"

    async def test_an_app_version_nobody_runs_names_what_is_running(
        self, admin_api, db_connection, unique_queue
    ):
        """The deploy-shaped silence: the pin was right when the job was
        enqueued and the fleet moved past it."""
        await make_worker(db_connection, unique_queue, app_version="v3")
        await make_worker(db_connection, unique_queue, app_version="v4", pid=4243)
        job = await make_job(db_connection, unique_queue, app_version="v2")
        answer = await admin_api.explain_job(job)

        assert answer["reason"] == "app_version_unmet"
        assert answer["app_version"] == "v2"
        assert answer["details"]["app_version"] == "v2"
        assert answer["details"]["workers_with_app_version"] == 0
        assert answer["details"]["advertised_app_versions"] == ["v3", "v4"]
        assert answer["details"]["workers_live"] == 2
        # Both documented remedies are in the answer, not only one of them
        assert "--app-version v2" in answer["summary"]
        assert "set-app-version" in answer["summary"]

    async def test_an_unversioned_fleet_advertises_nothing_and_says_so(
        self, admin_api, db_connection, unique_queue
    ):
        """A different mistake with a different fix: nobody was started with
        --app-version at all, so there is no deploy to wait for."""
        await make_worker(db_connection, unique_queue)
        job = await make_job(db_connection, unique_queue, app_version="v2")
        answer = await admin_api.explain_job(job)

        assert answer["reason"] == "app_version_unmet"
        assert answer["details"]["advertised_app_versions"] == []
        assert "they advertise: nothing" in answer["summary"]

    async def test_an_app_version_that_IS_advertised_does_not_block(
        self, admin_api, db_connection, unique_queue
    ):
        await make_worker(db_connection, unique_queue, app_version="v2")
        job = await make_job(db_connection, unique_queue, app_version="v2")
        answer = await admin_api.explain_job(job)

        assert answer["reason"] == "claimable"

    async def test_unpinned_work_is_never_blocked_by_a_versioned_fleet(
        self, admin_api, db_connection, unique_queue
    ):
        """The rule the whole feature rests on: the JOB opts in. A versioned
        fleet claims unpinned work exactly as an unversioned one does, so
        `jobs why` must not invent a reason for it."""
        await make_worker(db_connection, unique_queue, app_version="v3")
        job = await make_job(db_connection, unique_queue)
        answer = await admin_api.explain_job(job)

        assert answer["reason"] == "claimable"
        assert answer["app_version"] is None


class TestFleet:
    async def test_no_live_workers_on_the_queue(
        self, admin_api, db_connection, unique_queue
    ):
        # A live worker on ANOTHER queue must not count as capacity here.
        await make_worker(db_connection, f"{unique_queue}_other")
        job = await make_job(db_connection, unique_queue)
        answer = await admin_api.explain_job(job)

        assert answer["reason"] == "no_live_workers"
        assert answer["details"]["queue"] == unique_queue
        assert answer["details"]["workers_live"] == 0

    async def test_a_stale_heartbeat_is_not_a_live_worker(
        self, admin_api, db_connection, unique_queue
    ):
        await db_connection.execute(
            """INSERT INTO jorb_worker (host, pid, queue, last_seen_at)
               VALUES ('stale', 1, $1, now() - interval '1 hour')""",
            unique_queue,
        )
        job = await make_job(db_connection, unique_queue)
        answer = await admin_api.explain_job(job)

        assert answer["reason"] == "no_live_workers"


class TestQueueControlPlane:
    async def test_paused(self, admin_api, db_connection, unique_queue):
        await pause(db_connection, unique_queue)
        await make_worker(db_connection, unique_queue)
        job = await make_job(db_connection, unique_queue)
        answer = await admin_api.explain_job(job)

        assert answer["reason"] == "queue_paused"
        assert answer["details"]["paused"] is True
        assert answer["details"]["queue"] == unique_queue

    async def test_at_max_active_jobs_reports_the_cap_numbers(
        self, admin_api, db_connection, unique_queue
    ):
        await db_connection.execute(
            "INSERT INTO jorb_queue (name, max_active_jobs) VALUES ($1, 2)",
            unique_queue,
        )
        await make_worker(db_connection, unique_queue)
        await make_job(db_connection, unique_queue, state="running")
        await make_job(db_connection, unique_queue, state="claimed")
        job = await make_job(db_connection, unique_queue)
        answer = await admin_api.explain_job(job)

        assert answer["reason"] == "queue_at_max_active_jobs"
        assert answer["details"]["max_active_jobs"] == 2
        assert answer["details"]["inflight"] == 2

    async def test_rate_limited_reports_the_window_and_admissions(
        self, admin_api, db_connection, unique_queue
    ):
        await db_connection.execute(
            """INSERT INTO jorb_queue (name, rate_limit, rate_period_seconds)
               VALUES ($1, 1, 30)""",
            unique_queue,
        )
        await make_worker(db_connection, unique_queue)
        # An admission, counted by claimed_at exactly as jorb_claim counts it
        # -- the job it belonged to has already finished.
        await make_job(
            db_connection,
            unique_queue,
            state="finished",
            claimed_at=datetime.now(UTC),
        )
        job = await make_job(db_connection, unique_queue)
        answer = await admin_api.explain_job(job)

        assert answer["reason"] == "rate_limited"
        assert answer["details"]["rate_limit"] == 1
        assert answer["details"]["rate_period_seconds"] == 30.0
        assert answer["details"]["recent_admissions"] == 1

    async def test_an_admission_outside_the_window_does_not_limit(
        self, admin_api, db_connection, unique_queue
    ):
        await db_connection.execute(
            """INSERT INTO jorb_queue (name, rate_limit, rate_period_seconds)
               VALUES ($1, 1, 30)""",
            unique_queue,
        )
        await make_worker(db_connection, unique_queue)
        await db_connection.execute(
            """INSERT INTO jorb (job_name, queue, state, claimed_at)
               VALUES ('x.Y', $1, 'finished', now() - interval '10 minutes')""",
            unique_queue,
        )
        job = await make_job(db_connection, unique_queue)
        answer = await admin_api.explain_job(job)

        assert answer["reason"] == "claimable"


class TestClaimable:
    async def test_claimable_counts_the_jobs_ahead_of_it(
        self, admin_api, db_connection, unique_queue
    ):
        await make_worker(db_connection, unique_queue)
        await make_job(db_connection, unique_queue, priority=10)
        await make_job(db_connection, unique_queue, priority=50)
        # Same priority but enqueued later, so it sorts BEHIND: claim order is
        # (priority, run_at), which is what "ahead" has to mean.
        await make_job(
            db_connection,
            unique_queue,
            priority=100,
            run_at=datetime.now(UTC) + timedelta(seconds=-1),
        )
        job = await make_job(db_connection, unique_queue, priority=100)
        answer = await admin_api.explain_job(job)

        assert answer["reason"] == "claimable"
        assert answer["details"]["jobs_ahead"] == 3
        assert answer["details"]["jobs_ahead_capped"] is False
        assert answer["details"]["workers_live"] == 1
        assert answer["details"]["queue_serialised"] is False

    async def test_the_head_of_an_empty_queue_is_next(
        self, admin_api, db_connection, unique_queue
    ):
        await make_worker(db_connection, unique_queue)
        job = await make_job(db_connection, unique_queue)
        answer = await admin_api.explain_job(job)

        assert answer["reason"] == "claimable"
        assert answer["details"]["jobs_ahead"] == 0
        assert "next in claim order" in answer["summary"]

    async def test_a_controlled_queue_says_claims_are_serialised(
        self, admin_api, db_connection, unique_queue
    ):
        """The advisory lock and SKIP LOCKED are not reasons; they are here."""
        await db_connection.execute(
            "INSERT INTO jorb_queue (name, max_active_jobs) VALUES ($1, 10)",
            unique_queue,
        )
        await make_worker(db_connection, unique_queue)
        job = await make_job(db_connection, unique_queue)
        answer = await admin_api.explain_job(job)

        assert answer["reason"] == "claimable"
        assert answer["details"]["queue_serialised"] is True


# ============================================================================
# The fleet-wide sweep: `unclaimable_jobs`
# ============================================================================
# The proactive counterpart to the two reason codes above. `explain_job`
# answers for ONE job somebody already suspects; this one FINDS them, so it
# belongs to the same subject and is tested against the same fixtures and the
# same reason vocabulary. What it must never do is disagree with `explain_job`
# about which cause a job has -- the two send the operator to different
# remedies -- so several of these assert both verbs on the same row.


class TestUnclaimableSweep:
    async def test_a_job_above_every_live_ceiling_is_found(
        self, admin_api, db_connection, unique_queue
    ):
        await make_worker(db_connection, unique_queue, priority_ceiling=50)
        await make_worker(db_connection, unique_queue, priority_ceiling=200, pid=4243)
        low = await make_job(db_connection, unique_queue, priority=300)
        high = await make_job(db_connection, unique_queue, priority=900)

        report = await admin_api.unclaimable_jobs()

        assert len(report) == 1
        (entry,) = report
        assert entry["queue"] == unique_queue
        assert entry["reason"] == "above_worker_ceiling"
        assert entry["count"] == 2
        assert entry["count_capped"] is False
        assert entry["workers_live"] == 2
        assert entry["sample_job_ids"] == [low, high]  # claim order: priority, id
        assert entry["details"] == {
            "live_priority_ceiling": 200,
            "lowest_blocked_prio": 300,
            "highest_blocked_prio": 900,
        }
        # and the per-job verb agrees about the cause
        assert (await admin_api.explain_job(high))["reason"] == entry["reason"]

    async def test_a_capability_nobody_advertises_is_found(
        self, admin_api, db_connection, unique_queue
    ):
        await make_worker(db_connection, unique_queue, capabilities=("cpu", "test"))
        job = await make_job(db_connection, unique_queue, capability="gpu")

        report = await admin_api.unclaimable_jobs()

        (entry,) = report
        assert entry["queue"] == unique_queue
        assert entry["reason"] == "capability_unmet"
        assert entry["count"] == 1
        assert entry["sample_job_ids"] == [job]
        assert entry["details"] == {
            "missing_capabilities": ["gpu"],
            "advertised_capabilities": ["cpu", "test"],
        }
        assert (await admin_api.explain_job(job))["reason"] == entry["reason"]

    async def test_an_app_version_nobody_runs_is_found(
        self, admin_api, db_connection, unique_queue
    ):
        await make_worker(db_connection, unique_queue, app_version="v3")
        job = await make_job(db_connection, unique_queue, app_version="v2")

        report = await admin_api.unclaimable_jobs()

        (entry,) = report
        assert entry["queue"] == unique_queue
        assert entry["reason"] == "app_version_unmet"
        assert entry["count"] == 1
        assert entry["sample_job_ids"] == [job]
        assert entry["details"] == {
            "missing_app_versions": ["v2"],
            "advertised_app_versions": ["v3"],
        }
        assert (await admin_api.explain_job(job))["reason"] == entry["reason"]

    async def test_unpinned_work_beside_a_versioned_fleet_is_not_reported(
        self, admin_api, db_connection, unique_queue
    ):
        """A versioned fleet is not a narrower fleet: unpinned work is
        claimable by it, so a sweep that reported it would WARN through every
        deploy in the install."""
        await make_worker(db_connection, unique_queue, app_version="v3")
        await make_job(db_connection, unique_queue)
        await make_job(db_connection, unique_queue, app_version="v3")

        assert await admin_api.unclaimable_jobs() == []

    async def test_the_three_causes_are_disjoint_and_ordered_like_jobs_why(
        self, admin_api, db_connection, unique_queue
    ):
        """A job that trips all three is counted ONCE, under the cause
        `explain_job` headlines -- otherwise the two verbs disagree and the
        operator is pointed at the wrong fix."""
        await make_worker(
            db_connection,
            unique_queue,
            priority_ceiling=100,
            capabilities=("cpu",),
            app_version="v3",
        )
        every = await make_job(
            db_connection,
            unique_queue,
            priority=900,
            capability="gpu",
            app_version="v2",
        )
        # ... and one that trips only the last two, to prove the second arm
        # does not swallow the third either
        capped = await make_job(
            db_connection, unique_queue, capability="gpu", app_version="v2"
        )
        pinned = await make_job(db_connection, unique_queue, app_version="v2")

        report = await admin_api.unclaimable_jobs()

        assert [(e["reason"], e["count"]) for e in report] == [
            ("above_worker_ceiling", 1),
            ("capability_unmet", 1),
            ("app_version_unmet", 1),
        ]
        assert report[0]["sample_job_ids"] == [every]
        assert report[1]["sample_job_ids"] == [capped]
        assert report[2]["sample_job_ids"] == [pinned]
        assert (await admin_api.explain_job(every))["reason"] == "above_worker_ceiling"
        assert (await admin_api.explain_job(capped))["reason"] == "capability_unmet"
        assert (await admin_api.explain_job(pinned))["reason"] == "app_version_unmet"

    async def test_claimable_work_is_not_reported(
        self, admin_api, db_connection, unique_queue
    ):
        await make_worker(
            db_connection, unique_queue, capabilities=("gpu",), priority_ceiling=100
        )
        await make_job(db_connection, unique_queue, priority=100, capability="gpu")
        await make_job(db_connection, unique_queue, priority=1)

        assert await admin_api.unclaimable_jobs() == []

    async def test_prio_equal_to_the_ceiling_is_claimable(
        self, admin_api, db_connection, unique_queue
    ):
        """jorb_claim admits priority <= ceiling, so the boundary is not blocked."""
        await make_worker(db_connection, unique_queue, priority_ceiling=100)
        await make_job(db_connection, unique_queue, priority=100)

        assert await admin_api.unclaimable_jobs() == []

    async def test_an_idle_database_is_empty(self, admin_api):
        assert await admin_api.unclaimable_jobs() == []

    async def test_a_queue_with_no_live_workers_is_not_this_checks_business(
        self, admin_api, db_connection, unique_queue
    ):
        """The deliberate exclusion (see AdminAPI.unclaimable_jobs).

        Every job on a workerless queue is trivially unclaimable, so including
        them would restate the worker check for every idle queue in the
        install and bury the condition this verb exists to find. The remedies
        differ too: start a worker vs. change what the running ones accept.
        `explain_job` still answers for the individual job.
        """
        job = await make_job(
            db_connection, unique_queue, priority=900, capability="gpu"
        )

        assert await admin_api.unclaimable_jobs() == []
        assert (await admin_api.explain_job(job))["reason"] == "no_live_workers"

    async def test_a_stale_heartbeat_is_not_a_live_worker(
        self, admin_api, db_connection, unique_queue
    ):
        """Same liveness grace as the rest of the platform: a queue whose only
        worker stopped heartbeating has no live fleet, so it drops out by the
        rule above rather than reporting every job on it."""
        await db_connection.execute(
            """INSERT INTO jorb_worker (host, pid, queue, priority_ceiling, last_seen_at)
               VALUES ('stale', 1, $1, 10, now() - interval '1 hour')""",
            unique_queue,
        )
        await make_job(db_connection, unique_queue, priority=900)

        assert await admin_api.unclaimable_jobs() == []

    async def test_deferred_work_is_not_unclaimable_yet(
        self, admin_api, db_connection, unique_queue
    ):
        """CLAIMABLE-NOW only: a job on retry backoff or a scheduled batch is
        invisible on purpose, and its ceiling stops mattering until it is
        due."""
        await make_worker(db_connection, unique_queue, priority_ceiling=10)
        await make_job(
            db_connection,
            unique_queue,
            priority=900,
            run_at=datetime.now(UTC) + timedelta(hours=1),
        )

        assert await admin_api.unclaimable_jobs() == []

    async def test_only_queued_rows_count(self, admin_api, db_connection, unique_queue):
        """A dead-lettered row above the ceiling is in the dead letters, not silent."""
        await make_worker(db_connection, unique_queue, priority_ceiling=10)
        for state in ("dead_lettered", "cancelled", "finished", "running", "waiting"):
            await make_job(db_connection, unique_queue, state=state, priority=900)

        assert await admin_api.unclaimable_jobs() == []

    async def test_the_two_causes_are_disjoint_and_ordered_like_jobs_why(
        self, admin_api, db_connection, unique_queue
    ):
        """A job that is BOTH is counted once, under the cause `explain_job`
        headlines -- otherwise the two verbs disagree and the operator is
        pointed at the wrong fix."""
        await make_worker(
            db_connection, unique_queue, priority_ceiling=100, capabilities=("cpu",)
        )
        both = await make_job(
            db_connection, unique_queue, priority=900, capability="gpu"
        )

        report = await admin_api.unclaimable_jobs()

        assert [(e["reason"], e["count"]) for e in report] == [
            ("above_worker_ceiling", 1)
        ]
        assert report[0]["sample_job_ids"] == [both]
        assert (await admin_api.explain_job(both))["reason"] == "above_worker_ceiling"

    async def test_each_queue_and_cause_is_its_own_record(
        self, admin_api, db_connection, unique_queue
    ):
        other = f"{unique_queue}_b"
        await make_worker(
            db_connection, unique_queue, priority_ceiling=100, capabilities=("cpu",)
        )
        await make_worker(db_connection, other, priority_ceiling=100, pid=4243)
        await make_job(db_connection, unique_queue, priority=900)
        await make_job(db_connection, unique_queue, capability="gpu")
        await make_job(db_connection, other, priority=900)

        report = await admin_api.unclaimable_jobs()

        assert [(e["queue"], e["reason"], e["count"]) for e in report] == [
            (unique_queue, "above_worker_ceiling", 1),
            (unique_queue, "capability_unmet", 1),
            (other, "above_worker_ceiling", 1),
        ]

    async def test_a_worker_on_another_queue_is_not_capacity_here(
        self, admin_api, db_connection, unique_queue
    ):
        """The fleet is read per queue: a generous ceiling elsewhere must not
        make this queue's work look claimable."""
        await make_worker(db_connection, unique_queue, priority_ceiling=10)
        await make_worker(db_connection, f"{unique_queue}_other", priority_ceiling=9999)
        await make_job(db_connection, unique_queue, priority=900)

        report = await admin_api.unclaimable_jobs()

        assert len(report) == 1
        assert report[0]["details"]["live_priority_ceiling"] == 10

    async def test_the_count_and_the_sample_are_both_bounded(
        self, admin_api, db_connection, unique_queue
    ):
        """The operator needs examples and a magnitude, not a dump: past the
        scan limit the count is reported as capped."""
        await make_worker(db_connection, unique_queue, priority_ceiling=10)
        for _ in range(6):
            await make_job(db_connection, unique_queue, priority=900)

        report = await admin_api.unclaimable_jobs(scan_limit=4, sample_limit=2)

        (entry,) = report
        assert entry["count"] == 4
        assert entry["count_capped"] is True
        assert len(entry["sample_job_ids"]) == 2

    async def test_every_reason_it_emits_is_in_the_reason_table(
        self, admin_api, db_connection, unique_queue
    ):
        """The vocabulary is shared with `jobs why`, not parallel to it -- and
        the REPORT ORDER is UNCLAIMABLE_REASONS' own order, which is also the
        order the arms are made disjoint in. One cause per entry, all of them
        induced, so a cause added to the tuple without a report arm (or
        reported in a different order) fails here."""
        await make_worker(
            db_connection,
            unique_queue,
            priority_ceiling=100,
            capabilities=("cpu",),
            app_version="v3",
        )
        await make_job(db_connection, unique_queue, priority=900)
        await make_job(db_connection, unique_queue, capability="gpu")
        await make_job(db_connection, unique_queue, app_version="v2")

        report = await admin_api.unclaimable_jobs()

        assert [e["reason"] for e in report] == list(UNCLAIMABLE_REASONS)
        assert all(e["reason"] in EXPLAIN_REASONS for e in report)

    async def test_the_report_is_json_serialisable(
        self, admin_api, db_connection, unique_queue
    ):
        await make_worker(db_connection, unique_queue, capabilities=("cpu",))
        await make_job(db_connection, unique_queue, capability="gpu")

        report = await admin_api.unclaimable_jobs()

        assert json.loads(json.dumps(report)) == report


# ============================================================================
# The shape of the answer
# ============================================================================


class TestAnswerShape:
    async def test_a_missing_job_is_None(self, admin_api):
        assert await admin_api.explain_job(999_999_999) is None

    async def test_every_state_gets_a_reason_from_the_table(
        self, admin_api, db_connection, unique_queue
    ):
        """No job state falls through to an empty or unknown answer.

        This is the exhaustiveness that matters: the verb may not have a hole
        for a state the platform can actually put a job in, and every code it
        emits must be one the reason table documents against a jorb_claim
        condition.
        """
        for state in JOB_STATES:
            job = await make_job(db_connection, unique_queue, state=state)
            answer = await admin_api.explain_job(job)

            assert answer is not None, state
            assert answer["state"] == state
            assert answer["reason"] in EXPLAIN_REASONS, (
                f"state {state!r} answered with an undocumented reason "
                f"{answer['reason']!r}"
            )
            assert answer["summary"].strip(), state

    async def test_the_answer_carries_the_identifying_facts(
        self, admin_api, db_connection, unique_queue
    ):
        await make_worker(db_connection, unique_queue, capabilities=("gpu",))
        job = await make_job(db_connection, unique_queue, priority=42, capability="gpu")
        answer = await admin_api.explain_job(job)

        assert answer["job_id"] == job
        assert answer["state"] == "queued"
        assert answer["queue"] == unique_queue
        assert answer["job_name"] == "pyjobby_tests.dxe_jobs.OkJob"
        assert answer["priority"] == 42
        assert answer["capability"] == "gpu"
        assert answer["run_at"] and answer["created_at"] and answer["updated_at"]

    async def test_the_whole_answer_is_json_serialisable(
        self, admin_api, db_connection, unique_queue
    ):
        """--json is the point of the structured form; no default=str rescue."""
        worker = await make_worker(db_connection, unique_queue)
        job = await make_job(
            db_connection,
            unique_queue,
            state="running",
            worker_id=worker,
            claimed_at=datetime.now(UTC),
            started_at=datetime.now(UTC),
            timeout_at=datetime.now(UTC) + timedelta(hours=1),
        )
        answer = await admin_api.explain_job(job)

        assert json.loads(json.dumps(answer))["reason"] == "running"


# ============================================================================
# `hyper jobs jobs why` — the CLI surface
# ============================================================================


class TestCLI:
    async def test_text_and_json_agree_on_the_reason(
        self, db_pool, database_url, unique_queue
    ):
        job = await make_job(
            db_pool,
            unique_queue,
            state="dead_lettered",
            error_message="boom",
            finished_at=datetime.now(UTC),
        )

        text = await run_cli("--database", database_url, "jobs", "why", str(job))
        assert text.exit_code == 0, text.output
        assert "dead_lettered" in text.output
        assert "boom" in text.output

        as_json = await run_cli(
            "--database", database_url, "jobs", "why", str(job), "--json"
        )
        assert as_json.exit_code == 0, as_json.output
        answer = json.loads(as_json.output)
        assert answer["reason"] == "dead_lettered"
        assert answer["job_id"] == job
        assert answer["details"]["error_message"] == "boom"

    async def test_the_details_are_printed_as_an_indented_block(
        self, db_pool, database_url, unique_queue
    ):
        await make_worker(db_pool, unique_queue, priority_ceiling=10)
        job = await make_job(db_pool, unique_queue, priority=999)

        result = await run_cli("--database", database_url, "jobs", "why", str(job))

        assert result.exit_code == 0, result.output
        assert "above_worker_ceiling" in result.output
        assert "    live_priority_ceiling:" in result.output

    async def test_a_missing_job_exits_1(self, database_url):
        result = await run_cli("--database", database_url, "jobs", "why", "999999999")

        assert result.exit_code == 1
        assert "not found" in result.output

    async def test_a_missing_job_exits_1_with_json_too(self, database_url):
        """--json must not turn a missing job into a zero exit and no output."""
        result = await run_cli(
            "--database", database_url, "jobs", "why", "999999999", "--json"
        )

        assert result.exit_code == 1
        assert "not found" in result.output
