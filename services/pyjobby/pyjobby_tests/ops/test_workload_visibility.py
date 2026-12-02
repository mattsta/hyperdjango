"""Work the fleet cannot see, and the controls that steer it -- live.

TROUBLESHOOTING.md's hardest promise is about jobs that fail silently by
never failing: queued, runnable, and invisible to every live worker. Its
claims -- doctor's unclaimable sweep names the cause per queue, `jobs why`
answers with a stable reason code and the numbers, the documented remedy
un-hides the work -- plus the live queue controls (pause stops claims
sub-second without touching the running job; max-active-jobs is exact, not
approximate) all get induced here against real workers.
"""

# hyper-test-timeout: 600
# (drives real worker processes and benchmark rounds: measured 150-170 s alone)

from __future__ import annotations

import asyncio
import json

import pytest
from hyperdjango.jobs.client import JobClient

from pyjobby_tests.conftest import wait_for_job_state
from pyjobby_tests.ops.conftest import registered_workers, wait_until
from pyjobby_tests.utils.cli import Finding, doctor_findings

pytestmark = [pytest.mark.ops, pytest.mark.slow, pytest.mark.e2e]


def unclaimable(admin) -> Finding:
    """The `unclaimable` finding of a real `hyper jobs doctor --json` run; the
    run's exit code is 0, because unclaimable work is a WARN, never a FAIL."""
    report = admin("doctor", "--json")
    assert report.returncode == 0, "unclaimable is a WARN, never a FAIL"
    return doctor_findings(report.stdout)["unclaimable"]


def unclaimable_status(admin) -> str:
    return unclaimable(admin).status


async def raw_enqueue(
    db_pool, queue: str, priority: int = 100, capability=None, app_version=None
) -> int:
    """The back door the docs blame: a row that arrived without JobClient,
    so nothing could refuse it at the caller."""
    return await db_pool.query_val(
        "INSERT INTO jorb (queue, job_name, kwargs, priority, capability, state, "
        "app_version) "
        "VALUES ($1, 'pyjobby_tests.dxe_jobs.OkJob', '{\"x\": 1}'::jsonb, $2, $3, "
        "'queued', $4) RETURNING id",
        queue,
        priority,
        capability,
        app_version,
    )


class TestPauseWithWorkInFlight:
    async def test_pause_stops_claims_but_not_the_running_job(
        self, fleet, admin, db_pool, unique_queue
    ):
        fleet.worker(unique_queue)
        client = JobClient(db_pool)
        running_id = await client.enqueue(
            "pyjobby_tests.dxe_jobs.SlowJob", queue=unique_queue, seconds=4
        )
        await wait_for_job_state(db_pool, running_id, ("running",), timeout=30)
        parked = [
            await client.enqueue(
                "pyjobby_tests.dxe_jobs.OkJob", queue=unique_queue, x=n
            )
            for n in range(3)
        ]

        paused = admin("queues", "pause", unique_queue)
        assert paused.returncode == 0

        show = admin("queues", "show", unique_queue)
        assert "yes" in show.stdout.lower(), show.stdout

        # The running job is not touched by a pause...
        row = await wait_for_job_state(db_pool, running_id, ("finished",), timeout=30)
        assert row["result"] == "done"

        # ...and with the queue paused, the worker's next claim pass takes
        # nothing. A worker publishes ``idle`` only after a claim found
        # nothing it may take (cleared again by a claim that takes a job), so
        # seeing it set after the running job finished means the paused queue
        # was looked at and passed over. This slept 2 s and read the rows: on
        # a slow host the worker had not looked yet, and the check proved
        # nothing.
        async def passed_over() -> bool:
            live = await registered_workers(db_pool, unique_queue)
            return bool(live) and all(row["idle"] for row in live)

        await wait_until(
            passed_over,
            describe="the worker found the paused queue empty",
            timeout=30,
        )
        states = [
            r["state"]
            for r in await db_pool.query(
                "SELECT state FROM jorb WHERE id = ANY($1)", parked
            )
        ]
        assert states == ["queued", "queued", "queued"]

        assert admin("queues", "resume", unique_queue).returncode == 0
        await wait_until(
            lambda: db_pool.query_val(
                "SELECT count(*) = 3 FROM jorb WHERE id = ANY($1) "
                "AND state = 'finished'",
                parked,
            ),
            describe="parked jobs drained after resume",
            timeout=30,
        )


class TestUnclaimablePriority:
    async def test_doctor_names_it_why_explains_it_and_set_priority_frees_it(
        self, fleet, admin, db_pool, unique_queue
    ):
        fleet.worker(unique_queue)  # ceiling 1000
        await wait_until(
            lambda: registered_workers(db_pool, unique_queue),
            describe="worker registered",
            timeout=30,
        )
        job_id = await raw_enqueue(db_pool, unique_queue, priority=5000)

        found = unclaimable(admin)
        assert found.status == "WARN"
        assert "above every live worker's ceiling" in found.message
        assert "jobs why" in found.hint

        why = admin("jobs", "why", str(job_id), "--json")
        answer = json.loads(why.stdout)
        assert answer["reason"] == "above_worker_ceiling"

        # The worker with nothing to do says what is hiding above it.
        await wait_until(
            lambda: asyncio.sleep(
                0, "ABOVE this worker's priority ceiling" in fleet.procs[0].log_text()
            ),
            describe="idle worker logged the hidden work",
            timeout=90,
        )

        # The documented remedy, then the job actually runs.
        fixed = admin("jobs", "set-priority", str(job_id), "900")
        assert fixed.returncode == 0
        await wait_for_job_state(db_pool, job_id, ("finished",), timeout=30)


class TestUnclaimableCapability:
    async def test_doctor_names_the_missing_capability_and_a_capable_worker_frees_it(
        self, fleet, admin, db_pool, unique_queue
    ):
        fleet.worker(unique_queue, "--capabilities", "cpu")
        await wait_until(
            lambda: registered_workers(db_pool, unique_queue),
            describe="worker registered",
            timeout=30,
        )
        job_id = await raw_enqueue(db_pool, unique_queue, capability="gpu")

        found = unclaimable(admin)
        assert found.status == "WARN"
        assert "needing capability 'gpu'" in found.message
        assert "they advertise: cpu" in found.message

        why = admin("jobs", "why", str(job_id), "--json")
        answer = json.loads(why.stdout)
        assert answer["reason"] == "capability_unmet"

        # The documented remedy: start a worker advertising it.
        fleet.worker(unique_queue, "--capabilities", "gpu")
        await wait_for_job_state(db_pool, job_id, ("finished",), timeout=30)
        assert unclaimable_status(admin) == "PASS"


class TestUnclaimableAppVersion:
    """A job pinned to a build the fleet has moved past, with real processes.

    The reference design this parallels strands such jobs silently. Ours must
    make that impossible to miss, so all three loud surfaces are induced here
    against a live fleet -- doctor's sweep, `jobs why`, and the idle worker's
    own log -- and then BOTH documented remedies are shown actually draining
    the work (the second one in its own test, because a remedy that only works
    after the other one has been tried is not a remedy).
    """

    async def test_doctor_names_it_why_explains_it_and_a_matching_worker_frees_it(
        self, fleet, admin, db_pool, unique_queue
    ):
        fleet.worker(unique_queue, "--app-version", "v1")
        await wait_until(
            lambda: registered_workers(db_pool, unique_queue),
            describe="worker registered",
            timeout=30,
        )
        job_id = await raw_enqueue(db_pool, unique_queue, app_version="v2")

        found = unclaimable(admin)
        assert found.status == "WARN"
        assert "needing app version 'v2'" in found.message
        assert "they advertise: v1" in found.message
        assert "jobs why" in found.hint

        why = admin("jobs", "why", str(job_id), "--json")
        answer = json.loads(why.stdout)
        assert answer["reason"] == "app_version_unmet"
        assert answer["details"]["advertised_app_versions"] == ["v1"]

        # The worker with nothing to do says what is hiding behind the pin --
        # the same once-a-minute report that names work above its ceiling.
        await wait_until(
            lambda: asyncio.sleep(
                0, "PINNED to an app version" in fleet.procs[0].log_text()
            ),
            describe="idle worker logged the hidden work",
            timeout=90,
        )

        # Remedy A: run the version the job asked for. Nothing about the job
        # changes, and the v1 worker is still running beside it.
        fleet.worker(unique_queue, "--app-version", "v2")
        await wait_for_job_state(db_pool, job_id, ("finished",), timeout=30)
        assert unclaimable_status(admin) == "PASS"

    async def test_clearing_the_pin_frees_it_for_the_fleet_already_running(
        self, fleet, admin, db_pool, unique_queue
    ):
        """Remedy B: the deploy the job was waiting for is never coming, so the
        job stops waiting for it. No new process, and the worker that had been
        refusing the job runs it."""
        fleet.worker(unique_queue, "--app-version", "v1")
        await wait_until(
            lambda: registered_workers(db_pool, unique_queue),
            describe="worker registered",
            timeout=30,
        )
        job_id = await raw_enqueue(db_pool, unique_queue, app_version="v2")

        # It really is stuck first: otherwise the remedy proves nothing. The
        # operator's own question answers it -- still queued, and held back
        # by the pin, against the version the live worker advertises.
        why = admin("jobs", "why", str(job_id), "--json")
        answer = json.loads(why.stdout)
        assert answer["reason"] == "app_version_unmet", answer
        assert answer["details"]["advertised_app_versions"] == ["v1"]
        assert (
            await db_pool.query_val("SELECT state FROM jorb WHERE id = $1", job_id)
            == "queued"
        )

        cleared = admin("jobs", "set-app-version", str(job_id), "--clear")
        assert cleared.returncode == 0, cleared.stdout + cleared.stderr

        await wait_for_job_state(db_pool, job_id, ("finished",), timeout=30)

    async def test_a_versioned_fleet_still_drains_unpinned_work(
        self, fleet, admin, db_pool, unique_queue
    ):
        """The rule that keeps a rolling deploy from stopping the queue: only
        the JOB opts in, so a worker advertising a version is not a narrower
        worker. If this ever fails, turning the feature on anywhere halts every
        queue's ordinary backlog."""
        fleet.worker(unique_queue, "--app-version", "v1")
        client = JobClient(db_pool)
        job_ids = [
            await client.enqueue(
                "pyjobby_tests.dxe_jobs.OkJob", queue=unique_queue, x=n
            )
            for n in range(3)
        ]

        await wait_until(
            lambda: db_pool.query_val(
                "SELECT count(*) = 3 FROM jorb WHERE id = ANY($1) "
                "AND state = 'finished'",
                job_ids,
            ),
            describe="unpinned work drained by a versioned fleet",
            timeout=30,
        )
        assert unclaimable_status(admin) == "PASS"


class TestExactConcurrencyLimit:
    async def test_max_active_jobs_one_is_never_exceeded_by_a_racing_fleet(
        self, fleet, admin, db_pool, unique_queue
    ):
        limits = admin("queues", "limits", unique_queue, "--max-active-jobs", "1")
        assert limits.returncode == 0, limits.stdout + limits.stderr

        fleet.worker(unique_queue, workers=4)
        client = JobClient(db_pool)
        job_ids = [
            await client.enqueue(
                "pyjobby_tests.dxe_jobs.SlowJob", queue=unique_queue, seconds=0.5
            )
            for _ in range(6)
        ]

        # Sample the in-flight count the whole way down the drain. "Exact,
        # not approximate" means the cap holds at every observation.
        max_seen = 0
        for _ in range(600):
            in_flight = await db_pool.query_val(
                "SELECT count(*) FROM jorb WHERE id = ANY($1) "
                "AND state IN ('claimed', 'running')",
                job_ids,
            )
            max_seen = max(max_seen, in_flight)
            assert max_seen <= 1, f"cap of 1 exceeded: {max_seen} in flight"
            done = await db_pool.query_val(
                "SELECT count(*) = 6 FROM jorb WHERE id = ANY($1) "
                "AND state = 'finished'",
                job_ids,
            )
            if done:
                break
            await asyncio.sleep(0.05)
        else:
            pytest.fail("queue did not drain under the cap")


class TestExactLaneConcurrencyLimit:
    async def test_each_lane_gets_its_own_cap_against_a_racing_fleet(
        self, fleet, admin, db_pool, unique_queue, tmp_path
    ):
        """The same exactness promise, re-scoped: one in flight PER LANE.

        Queue-wide, four workers on a cap of 1 share one slot and the three
        tenants take turns. With `--lane-limits` the same cap means one
        slot EACH, so the fleet runs three jobs at once and no lane ever holds
        two -- both halves sampled here, because either alone is satisfiable
        by a bug: a cap that never binds passes the exactness check, and a cap
        that binds queue-wide passes the concurrency check.

        The third lane is deliberately the NULL one. Unlabelled work is the
        case a per-key scheme silently loses, and a fleet is where it would
        show up as jobs that simply never run.
        """
        limits = admin(
            "queues",
            "limits",
            unique_queue,
            "--max-active-jobs",
            "1",
            "--lane-limits",
        )
        assert limits.returncode == 0, limits.stdout + limits.stderr

        fleet.worker(unique_queue, workers=4)
        await wait_until(
            lambda: registered_workers(db_pool, unique_queue),
            describe="workers registered",
            timeout=30,
        )
        client = JobClient(db_pool)
        lanes: tuple[str | None, ...] = ("tenant-a", "tenant-b", None)
        # Two per lane, each HELD until the test releases it: the first of
        # each lane holds its lane's one slot for exactly as long as the
        # assertions below take, so `jobs why` (a subprocess, which a busy
        # host starts slowly) asks about a state that is still true when it
        # answers.
        release = tmp_path / "release"
        job_ids = [
            await client.enqueue(
                "pyjobby_tests.dxe_jobs.HeldUntilReleasedJob",
                queue=unique_queue,
                release=str(release),
                lane=lane,
            )
            for lane in lanes
            for _ in range(2)
        ]

        max_per_lane: dict[str | None, int] = {}
        lanes_at_once = 0

        async def sample() -> int:
            """One reading of in-flight jobs per lane; the lanes in flight."""
            nonlocal lanes_at_once
            rows = await db_pool.query(
                "SELECT lane, count(*) AS n FROM jorb "
                "WHERE id = ANY($1) AND state IN ('claimed', 'running') "
                "GROUP BY lane",
                job_ids,
            )
            for row in rows:
                lane, n = row["lane"], row["n"]
                max_per_lane[lane] = max(max_per_lane.get(lane, 0), n)
                assert n <= 1, f"lane {lane!r} held {n} jobs against a cap of 1"
            lanes_at_once = max(lanes_at_once, len(rows))
            return len(rows)

        async def every_lane_busy() -> bool:
            return await sample() == len(lanes)

        # Every lane saturated: one held in flight each, the other queued.
        await wait_until(
            every_lane_busy, describe="one job in flight in every lane", timeout=60
        )
        waiting = await db_pool.query_val(
            "SELECT id FROM jorb WHERE id = ANY($1) AND state = 'queued' "
            "ORDER BY id LIMIT 1",
            job_ids,
        )
        assert waiting is not None, "every job was claimed past its lane's cap"
        held_back = json.loads(admin("jobs", "why", str(waiting), "--json").stdout)
        assert held_back["reason"] == "queue_at_max_active_jobs", held_back
        # A lane at its cap is BACKLOG, not work the fleet cannot see:
        # doctor's unclaimable sweep must stay silent while lanes are full.
        assert unclaimable_status(admin) == "PASS"
        await sample()

        # Released: the holders finish, the second job of each lane takes its
        # slot and finishes at once, and no lane ever holds two.
        release.touch()

        async def drained() -> bool:
            await sample()
            return bool(
                await db_pool.query_val(
                    "SELECT count(*) = $2 FROM jorb WHERE id = ANY($1) "
                    "AND state = 'finished'",
                    job_ids,
                    len(job_ids),
                )
            )

        await wait_until(
            drained,
            describe="the lane-limited queue drained under the caps",
            timeout=60,
        )

        assert lanes_at_once > 1, (
            "never more than one lane ran at a time: the cap is still being "
            "counted queue-wide, so lane limits bought nothing"
        )
        assert set(max_per_lane) == set(lanes), (
            f"only {sorted(max_per_lane, key=str)} ever ran -- a lane was "
            f"starved for the whole drain (the NULL lane is a lane)"
        )

        assert held_back["details"]["lane_limits"] is True
        assert held_back["details"]["inflight"] == 1, (
            f"the count reported is the queue's, not the lane's: {held_back}"
        )
