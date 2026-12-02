"""App-version pinning: `jorb.app_version` and `jorb_worker.app_version`.

A rolling deploy replaces the code under jobs that are already in flight. Most
of the time that is fine -- DXE's NondeterminismError catches a resumed job
whose step sequence really did change -- but a deployment that cannot accept
the risk needs to say "this job's remaining work belongs to THIS build". That
is a pin: the job carries a version, and only a worker advertising the same one
may claim it.

What this file pins, in the order the claim path meets it:

* **The gate is OPT-IN PER JOB, and one rule.** An unpinned job (the default)
  is claimable by EVERY worker, versioned ones included; a pinned job is
  claimable only by a worker advertising its version. There is no worker-side
  "require a match" flag, so there is no matrix -- and the cell such a flag
  would add (a versioned worker refusing unpinned work) is asserted NOT to
  exist, because it would stop a fleet draining its own backlog mid-deploy.
* **Both claim branches enforce it**, plain and lane_limited: the lane_limited
  claim is a separate statement (see hyperdjango/jobs/sql/functions/jorb_claim.plpgsql) and a gate added
  to only one of them would be off for every queue with per-lane limits.
* **Stranding is loud**, which is the whole difference between this and a pin
  nobody can find: doctor's unclaimable sweep and `jobs why` are covered in
  tests/test_jobs_why.py against the same fixtures as the other two causes, and
  the live fleet's version of all three is in
  tests/ops/test_workload_visibility.py.
* **Both remedies actually free the job**: repin it to a version that IS
  running, or clear the pin.
* **The stamp reaches the row from every enqueue path**, survives what reuses
  the row (retry, rerun) and is NOT inherited by a fork -- a fork is how work
  is re-run under new code, so inheriting the old pin would strand it.
"""

from __future__ import annotations

import pytest
from hyperdjango.audit import SYSTEM_ACTOR
from hyperdjango.jobs.admin_api import AdminAPI
from hyperdjango.jobs.client import JobClient
from hyperdjango.jobs.config import KNOWN_TOP_LEVEL_KEYS
from hyperdjango.jobs.db import fork_job, retry_job
from hyperdjango.jobs.enqueue_rules import MAX_APP_VERSION_LENGTH, validate_app_version
from hyperdjango.jobs.operating import JobNotFound, OperatingRefused
from hyperdjango.jobs.pj import STMTS, resolve_app_version

from pyjobby_tests.utils.cli import run_cli
from pyjobby_tests.utils.logs import captured_log

pytestmark = pytest.mark.asyncio


async def claim_as(
    conn,
    queue: str,
    *,
    app_version: str | None = None,
    caps: tuple[str, ...] = ("test",),
    priority: int = 1000,
    worker_pid: int = 4242,
):
    """Claim through the REAL claim statement a worker uses.

    ``app_version`` is what the claiming worker advertises, which is the only
    thing these tests vary -- everything else is the ordinary claim, so a job
    refused here is refused for the version and nothing else.
    """
    return await conn.query_one(
        STMTS["claim"],
        worker_pid,
        "app-version-test",
        queue,
        list(caps),
        priority,
        None,
        app_version,
    )


async def pinned_job(conn, queue: str, version: str | None, **cols) -> int:
    """One claimable job on `queue`, pinned to `version` (None = unpinned)."""
    values: dict = {
        "job_name": "pyjobby_tests.dxe_jobs.OkJob",
        "kwargs": {},
        "queue": queue,
        "capability": "test",
        "state": "queued",
        "app_version": version,
    }
    values.update(cols)
    names = list(values)
    placeholders = ", ".join(f"${i}" for i in range(1, len(names) + 1))
    return await conn.query_val(
        f"INSERT INTO jorb ({', '.join(names)}) VALUES ({placeholders}) RETURNING id",
        *values.values(),
    )


async def version_of(conn, job_id: int) -> str | None:
    return await conn.query_val("SELECT app_version FROM jorb WHERE id = $1", job_id)


# ============================================================================
# The rule: the JOB decides whether it is pinned
# ============================================================================


class TestTheClaimGate:
    async def test_unpinned_work_is_claimable_by_an_unversioned_worker(
        self, db_connection, unique_queue
    ):
        job = await pinned_job(db_connection, unique_queue, None)

        claimed = await claim_as(db_connection, unique_queue)

        assert claimed is not None and claimed["id"] == job

    async def test_unpinned_work_is_claimable_by_a_VERSIONED_worker(
        self, db_connection, unique_queue
    ):
        """The cell a worker-side "require a match" flag would break.

        A fleet mid-deploy runs versioned workers, and the queue is full of
        ordinary unpinned work. If advertising a version narrowed what a worker
        accepts, the deploy would stop the fleet draining its own backlog --
        so the pin is the JOB's to declare and this must claim.
        """
        job = await pinned_job(db_connection, unique_queue, None)

        claimed = await claim_as(db_connection, unique_queue, app_version="v2")

        assert claimed is not None and claimed["id"] == job

    async def test_pinned_work_is_claimable_by_the_matching_worker(
        self, db_connection, unique_queue
    ):
        job = await pinned_job(db_connection, unique_queue, "v2")

        claimed = await claim_as(db_connection, unique_queue, app_version="v2")

        assert claimed is not None and claimed["id"] == job

    async def test_pinned_work_is_refused_to_a_MISMATCHED_worker(
        self, db_connection, unique_queue
    ):
        await pinned_job(db_connection, unique_queue, "v2")

        assert await claim_as(db_connection, unique_queue, app_version="v1") is None

    async def test_pinned_work_is_refused_to_an_UNVERSIONED_worker(
        self, db_connection, unique_queue
    ):
        """The state a fleet is in BEFORE anybody sets --app-version, and the
        one that strands work: an unversioned worker advertises no version, so
        it matches no pin."""
        await pinned_job(db_connection, unique_queue, "v2")

        assert await claim_as(db_connection, unique_queue) is None

    async def test_a_mismatched_worker_takes_the_unpinned_work_beside_it(
        self, db_connection, unique_queue
    ):
        """The pin holds back the pinned row and NOTHING else. A gate that
        stopped the claim at the first refused row would hide the whole queue
        behind one job -- the failure mode that made lane_limits a
        separate statement."""
        pinned = await pinned_job(db_connection, unique_queue, "v2", priority=1)
        free = await pinned_job(db_connection, unique_queue, None, priority=2)

        claimed = await claim_as(db_connection, unique_queue, app_version="v1")

        assert claimed is not None and claimed["id"] == free
        assert await version_of(db_connection, pinned) == "v2"

    async def test_the_lane_claim_enforces_it_too(self, db_connection, unique_queue):
        """The lane-limited claim is a SECOND statement (30_claim.sql), so the
        gate has to be in both -- otherwise it is silently off for every queue
        with per-lane limits."""
        await AdminAPI(db_connection).set_queue_control(
            unique_queue, max_active_jobs=4, lane_limits=True
        )
        pinned = await pinned_job(db_connection, unique_queue, "v2", lane="tenant-a")

        assert await claim_as(db_connection, unique_queue, app_version="v1") is None

        claimed = await claim_as(db_connection, unique_queue, app_version="v2")
        assert claimed is not None and claimed["id"] == pinned

    async def test_an_empty_string_pin_waits_for_a_worker_that_cannot_exist(
        self, db_connection, unique_queue
    ):
        """Why validate_app_version refuses '': it is a value, not the absence
        of one.

        The claim gate treats it like any other version -- a worker
        advertising exactly '' takes the job, which is the second assertion
        and is what makes this a real pin rather than a broken one. The
        problem is the other half: NO SUCH WORKER CAN BE STARTED.
        ``hyper jobs worker --app-version ""`` resolves to None (resolve_app_version warns
        and advertises nothing), so the row is pinned to a version that exists
        only in the job table -- queued forever, never failing.

        Named for that, not for "claimable by nobody", which the second
        assertion here contradicts. Written through raw SQL because the client
        will not let a caller create this row.
        """
        await pinned_job(db_connection, unique_queue, "")

        assert await claim_as(db_connection, unique_queue) is None
        assert await claim_as(db_connection, unique_queue, app_version="") is not None
        # ...and the launcher cannot produce that worker
        assert resolve_app_version("", None) is None


# ============================================================================
# Live workers: a mismatched fleet idles, a matching one drains
# ============================================================================


class TestLiveWorkers:
    async def test_a_worker_publishes_the_version_it_advertises(
        self, live_worker, db_connection, unique_queue
    ):
        """Registered like capabilities and priority_ceiling, and for the same reason:
        nothing else in the platform could answer "does any live worker here
        run v2?"."""
        worker = await live_worker(app_version="v2")

        row = await db_connection.query_one(
            "SELECT app_version, version FROM jorb_worker WHERE id = $1",
            worker.worker_id,
        )
        assert row["app_version"] == "v2"
        # NOT the same column as the pyjobby library version beside it
        assert row["version"] != "v2"

    async def test_the_wrong_version_idles_while_the_right_one_drains(
        self, live_worker, db_pool, unique_queue
    ):
        """The whole feature, with real workers: a v1 worker sits on a v2 job
        for as long as it is the only worker, and a v2 worker started beside it
        runs the job -- so the refusal is the claim path's, not a scheduling
        coincidence."""
        from pyjobby_tests.conftest import wait_for_job_state

        await live_worker(app_version="v1")
        client = JobClient(db_pool)
        job_id = await client.enqueue(
            "pyjobby_tests.dxe_jobs.OkJob", queue=unique_queue, app_version="v2", x=1
        )

        await _the_fleet_looked_and_left_it(db_pool, unique_queue, job_id)

        await live_worker(app_version="v2")
        row = await wait_for_job_state(db_pool, job_id, ("finished",), timeout=30)
        assert row["app_version"] == "v2", "the pin is not consumed by the claim"

    async def test_clearing_the_pin_frees_it_for_the_worker_already_running(
        self, live_worker, db_pool, unique_queue
    ):
        """Remedy B, live: nothing about the fleet changes and the job runs."""
        from pyjobby_tests.conftest import wait_for_job_state

        await live_worker(app_version="v1")
        client = JobClient(db_pool)
        job_id = await client.enqueue(
            "pyjobby_tests.dxe_jobs.OkJob", queue=unique_queue, app_version="v2", x=1
        )
        # No "did it stay queued?" wait here: that the v1 worker refuses a v2
        # job is the test above's subject, and repeating it costs a second of
        # wall clock to re-establish a premise. What THIS test is for is that
        # clearing the pin frees the job for a fleet nothing else changed
        # about -- and the fleet is already up.
        assert (await client.update_job_app_version(job_id, None)).app_version is None

        await wait_for_job_state(db_pool, job_id, ("finished",), timeout=30)


async def _the_fleet_looked_and_left_it(pool, queue: str, job_id: int) -> None:
    """Wait until a live worker on `queue` has DEMONSTRABLY claimed nothing,
    then assert the job is still 'queued'.

    Evidence, not elapsed time. The previous version of this helper polled the
    job's state for a fixed two seconds and concluded the pin held -- which
    proves nothing on a loaded box, where two seconds can pass before the
    worker's first poll, and which spends two seconds on every run of a test
    that has an answer in milliseconds.

    ``jorb_worker.idle`` is the worker's OWN statement that it looked. The run
    loop sets it only after a claim returned no rows (and then claims once
    more under it, clearing it again if anything turns up), so a committed
    ``idle = TRUE`` beside a still-queued job is the claim path refusing this
    job, observed rather than inferred. See ``Worker._set_idle``.
    """
    import asyncio
    import time

    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        parked = await pool.query_val(
            """SELECT bool_or(idle) FROM jorb_worker
                WHERE queue = $1 AND shutdown_at IS NULL""",
            queue,
        )
        state = await pool.query_val("SELECT state FROM jorb WHERE id = $1", job_id)
        assert state == "queued", (
            f"a pinned job was claimed by a worker on another version (state {state!r})"
        )
        if parked:
            return
        await asyncio.sleep(0.02)
    raise AssertionError(
        f"no live worker on {queue!r} published idle within 30s: the test "
        f"never observed a poll, so 'the job stayed queued' is not evidence "
        f"that the claim refused it"
    )


# ============================================================================
# The remedies
# ============================================================================


class TestRemedies:
    async def test_repinning_makes_it_claimable_by_the_new_version(
        self, db_connection, unique_queue
    ):
        api = AdminAPI(db_connection)
        job = await pinned_job(db_connection, unique_queue, "v2")

        assert (
            await api.update_job_app_version(job, "v3", actor=SYSTEM_ACTOR)
        ).app_version == "v3"

        assert await claim_as(db_connection, unique_queue, app_version="v2") is None
        claimed = await claim_as(db_connection, unique_queue, app_version="v3")
        assert claimed is not None and claimed["id"] == job

    async def test_clearing_makes_it_claimable_by_everyone(
        self, db_connection, unique_queue
    ):
        api = AdminAPI(db_connection)
        job = await pinned_job(db_connection, unique_queue, "v2")

        assert (
            await api.update_job_app_version(job, None, actor=SYSTEM_ACTOR)
        ).app_version is None

        claimed = await claim_as(db_connection, unique_queue)
        assert claimed is not None and claimed["id"] == job

    async def test_only_queued_and_waiting_rows_can_be_repinned(
        self, db_connection, unique_queue
    ):
        """The same states `set-priority` refuses, for the same reason: a
        claimed job has already been matched to a worker, so the gate it passed
        through decides nothing now."""
        api = AdminAPI(db_connection)
        for state in ("claimed", "running", "finished", "dead_lettered", "cancelled"):
            job = await pinned_job(db_connection, unique_queue, "v2", state=state)
            with pytest.raises(OperatingRefused, match=f"Job {job} is {state}"):
                await api.update_job_app_version(job, None, actor=SYSTEM_ACTOR)
            assert await version_of(db_connection, job) == "v2", state

        waiting = await pinned_job(
            db_connection, unique_queue, "v2", state="waiting", waitfor_job=1
        )
        assert (
            await api.update_job_app_version(waiting, None, actor=SYSTEM_ACTOR)
        ).app_version is None

    async def test_a_missing_job_is_job_not_found(self, db_connection):
        with pytest.raises(JobNotFound):
            await AdminAPI(db_connection).update_job_app_version(
                999_999_999, "v2", actor=SYSTEM_ACTOR
            )

    async def test_the_cli_verb_pins_clears_and_refuses_both_at_once(
        self, db_pool, database_url, unique_queue
    ):
        # The pool, not db_connection: the CLI opens its own connection, and a
        # row written inside this test's rolled-back transaction is invisible
        # to it.
        job = await pinned_job(db_pool, unique_queue, "v2")
        dsn = database_url

        pinned = await run_cli(
            "--database", dsn, "jobs", "set-app-version", str(job), "v3"
        )
        assert pinned.exit_code == 0, pinned.output
        assert await version_of(db_pool, job) == "v3"

        cleared = await run_cli(
            "--database", dsn, "jobs", "set-app-version", str(job), "--clear"
        )
        assert cleared.exit_code == 0, cleared.output
        assert await version_of(db_pool, job) is None

        both = await run_cli(
            "--database", dsn, "jobs", "set-app-version", str(job), "v4", "--clear"
        )
        assert both.exit_code == 2
        assert "not both" in both.output

        neither = await run_cli("--database", dsn, "jobs", "set-app-version", str(job))
        assert neither.exit_code == 2
        assert "--clear" in neither.output

    async def test_the_cli_verb_refuses_a_job_that_has_left_the_queue(
        self, db_pool, database_url, unique_queue
    ):
        job = await pinned_job(db_pool, unique_queue, "v2", state="running")

        result = await run_cli(
            "--database", database_url, "jobs", "set-app-version", str(job), "v3"
        )

        assert result.exit_code != 0
        assert "only a queued or waiting job" in result.output

    async def test_workers_list_shows_the_version_each_worker_advertises(
        self, live_worker, database_url, unique_queue
    ):
        await live_worker(app_version="v2")

        result = await run_cli("--database", database_url, "workers", "list")

        assert result.exit_code == 0, result.output
        assert "App Version" in result.output
        assert "v2" in result.output


# ============================================================================
# Where the stamp comes from, and what keeps it
# ============================================================================


class TestEnqueuePaths:
    async def test_a_per_call_pin(self, db_pool, unique_queue):
        client = JobClient(db_pool)
        job_id = await client.enqueue(
            "pyjobby_tests.dxe_jobs.OkJob", queue=unique_queue, app_version="v2", x=1
        )

        assert await version_of(db_pool, job_id) == "v2"

    async def test_a_client_wide_pin_reaches_every_path(self, db_pool, unique_queue):
        """A deployment that pins EVERYTHING declares it once on the client, so
        every path has to apply it -- a path that forgot would write unpinned
        work indistinguishable from a deliberate choice."""
        client = JobClient(db_pool, app_version="v2")

        plain = await client.enqueue(
            "pyjobby_tests.dxe_jobs.OkJob", queue=unique_queue, x=1
        )
        identified, created = await client.enqueue_identified(
            "pyjobby_tests.dxe_jobs.OkJob",
            idempotency_key=f"{unique_queue}:ident",
            queue=unique_queue,
            x=1,
        )
        debounced, _ = await client.debounce(
            "pyjobby_tests.dxe_jobs.OkJob",
            key=f"{unique_queue}:debounce",
            period_seconds=60.0,
            queue=unique_queue,
            x=1,
        )
        batched = await client.enqueue_batch(
            [("pyjobby_tests.dxe_jobs.OkJob", {"x": n}) for n in range(2)],
            queue=unique_queue,
        )

        assert created is True
        for job_id in [plain, identified, debounced, *batched]:
            assert await version_of(db_pool, job_id) == "v2", job_id

    async def test_a_per_call_pin_overrides_the_clients(self, db_pool, unique_queue):
        client = JobClient(db_pool, app_version="v2")

        job_id = await client.enqueue(
            "pyjobby_tests.dxe_jobs.OkJob", queue=unique_queue, app_version="v3", x=1
        )
        batched = await client.enqueue_batch(
            [("pyjobby_tests.dxe_jobs.OkJob", {"x": 1}, {"app_version": "v4"})],
            queue=unique_queue,
            app_version="v3",
        )

        assert await version_of(db_pool, job_id) == "v3"
        assert await version_of(db_pool, batched[0]) == "v4"

    async def test_an_unversioned_client_pins_nothing(self, db_pool, unique_queue):
        client = JobClient(db_pool)

        job_id = await client.enqueue(
            "pyjobby_tests.dxe_jobs.OkJob", queue=unique_queue, x=1
        )

        assert await version_of(db_pool, job_id) is None

    async def test_the_callers_own_transaction_carries_the_pin(
        self, db_pool, unique_queue
    ):
        """An enqueue inside the caller's open transaction (the outbox: it
        joins that transaction) is an ordinary client enqueue: it stamps the
        client's pin, and a per-call pin still overrides it."""
        client = JobClient(db_pool, app_version="v1")
        async with db_pool.transaction():
            clients = await client.enqueue(
                "pyjobby_tests.dxe_jobs.OkJob", queue=unique_queue, x=1
            )
            named = await client.enqueue(
                "pyjobby_tests.dxe_jobs.OkJob",
                queue=unique_queue,
                app_version="v2",
                x=1,
            )

        assert await version_of(db_pool, clients) == "v1"
        assert await version_of(db_pool, named) == "v2"

    async def test_a_pipeline_carries_the_clients_pin(self, db_pool, unique_queue):
        client = JobClient(db_pool, app_version="v2")

        job_ids = await client.create_pipeline(
            [
                ("pyjobby_tests.dxe_jobs.OkJob", {"x": 1}),
                ("pyjobby_tests.dxe_jobs.OkJob", {"x": 2}),
            ],
            queue=unique_queue,
        )

        for job_id in job_ids:
            assert await version_of(db_pool, job_id) == "v2"

    async def test_a_schedule_mints_unpinned_jobs(self, db_connection, unique_queue):
        """Out of scope on purpose: a schedule describes recurring work, not a
        deployment, so a firing long after that version stopped running must
        not be stranded by it. The scheduler goes through the same
        build_enqueue_row as every client, which is why this is a real risk
        rather than a hypothetical -- it names no app_version, so it gets
        none."""
        from datetime import UTC, datetime

        from hyperdjango.jobs.scheduler import Scheduler

        schedule_id = await db_connection.query_val(
            """INSERT INTO jorb_schedule (name, job_name, cron, queue,
                                          next_run_at)
               VALUES ($1, 'pyjobby_tests.dxe_jobs.OkJob', '* * * * *', $2, now())
               RETURNING id""",
            f"{unique_queue}-sched",
            unique_queue,
        )
        schedule = dict(
            await db_connection.query_one(
                "SELECT * FROM jorb_schedule WHERE id = $1", schedule_id
            )
        )

        job_id = await Scheduler(db_connection).create_scheduled_job(
            schedule, datetime.now(UTC), jitter_seconds=0
        )

        assert job_id is not None
        assert await version_of(db_connection, job_id) is None


class TestWhatKeepsTheStamp:
    async def test_a_retry_keeps_it(self, db_connection, unique_queue):
        """Retry requeues the SAME row to re-execute the same code, so the pin
        stands; clearing it is the operator's move, never a side effect."""
        job = await pinned_job(db_connection, unique_queue, "v2", state="dead_lettered")

        assert await retry_job(db_connection, job) == job

        assert await version_of(db_connection, job) == "v2"

    async def test_a_rerun_keeps_it(self, db_connection, unique_queue):
        api = AdminAPI(db_connection)
        job = await pinned_job(db_connection, unique_queue, "v2", state="finished")

        await api.rerun_job(job, actor=SYSTEM_ACTOR)

        assert await version_of(db_connection, job) == "v2"

    async def test_a_fork_is_unpinned_by_default(self, db_connection, unique_queue):
        """Not inherited, unlike lane: a fork's main use is re-running
        the work under NEW code, so inheriting the old pin would strand the
        fork on the build the operator just replaced."""
        source = await pinned_job(db_connection, unique_queue, "v2")

        forked = await fork_job(db_connection, source)

        assert await version_of(db_connection, forked["job_id"]) is None
        assert await version_of(db_connection, source) == "v2"

    async def test_a_fork_pins_what_the_caller_asks_for(
        self, db_connection, unique_queue
    ):
        source = await pinned_job(db_connection, unique_queue, "v2")

        forked = await fork_job(db_connection, source, app_version="v3")

        assert await version_of(db_connection, forked["job_id"]) == "v3"

    async def test_the_cli_fork_pins_it(self, db_pool, database_url, unique_queue):
        source = await pinned_job(db_pool, unique_queue, "v2")

        result = await run_cli(
            "--database",
            database_url,
            "jobs",
            "fork",
            str(source),
            "--app-version",
            "v3",
        )

        assert result.exit_code == 0, result.output
        forked = await db_pool.query_val(
            "SELECT id FROM jorb WHERE forked_from = $1", source
        )
        assert await version_of(db_pool, forked) == "v3"


# ============================================================================
# What the platform refuses to write
# ============================================================================


class TestValidation:
    # `async def` throughout, including the tests that touch no database: this
    # file's pytestmark makes every test an asyncio one, and a sync test under
    # it is a pytest warning rather than a passing test.
    async def test_none_is_the_absence_of_a_pin(self):
        assert validate_app_version(None) is None

    @pytest.mark.parametrize("empty", ["", "   ", "\t\n"])
    async def test_an_empty_version_is_refused(self, empty):
        with pytest.raises(ValueError, match="app_version is empty"):
            validate_app_version(empty)

    async def test_the_length_is_bounded(self):
        assert validate_app_version("v" * MAX_APP_VERSION_LENGTH)
        with pytest.raises(ValueError, match="above the"):
            validate_app_version("v" * (MAX_APP_VERSION_LENGTH + 1))

    async def test_the_enqueue_paths_refuse_it_too(self, db_pool, unique_queue):
        """One validator, called from the ONE construction path every writer
        goes through -- so a build variable that came back empty is refused at
        the call site instead of becoming a job nothing can claim."""
        client = JobClient(db_pool)

        with pytest.raises(ValueError, match="app_version is empty"):
            await client.enqueue(
                "pyjobby_tests.dxe_jobs.OkJob", queue=unique_queue, app_version="", x=1
            )
        with pytest.raises(ValueError, match="app_version is empty"):
            await client.enqueue_batch(
                [("pyjobby_tests.dxe_jobs.OkJob", {"x": 1})],
                queue=unique_queue,
                app_version="",
            )

    async def test_repinning_refuses_it_too(self, db_connection, unique_queue):
        job = await pinned_job(db_connection, unique_queue, "v2")

        with pytest.raises(ValueError, match="app_version is empty"):
            await AdminAPI(db_connection).update_job_app_version(
                job, "", actor=SYSTEM_ACTOR
            )
        assert await version_of(db_connection, job) == "v2"

    @pytest.mark.parametrize(
        "not_a_string",
        [20260728, 1.5, True, ["v1"]],
        ids=str,  # noqa: FBT003
    )
    async def test_a_version_that_is_not_a_string_is_REFUSED_not_coerced(
        self, not_a_string
    ):
        """``app_version = 20260728`` in a TOML file is an integer, and it is
        the natural way to write a date-stamped version without thinking about
        quotes.

        Coerced with ``str()`` it becomes a pin whose only claim of being right
        is that ``str()`` happened to produce it -- and the two halves of the
        pin have to agree EXACTLY, because the claim compares them for
        equality. Refused, the caller sees the missing quotes at the one moment
        they can fix them. Before this the client AttributeError'd on ``.strip``
        (a traceback, not a refusal) while ``hyper jobs worker`` coerced -- so the two
        surfaces disagreed about the same config value.
        """
        with pytest.raises(ValueError, match="must be a string"):
            validate_app_version(not_a_string)


# ============================================================================
# The config file declares it once, for both halves
# ============================================================================


class TestConfigDeclaration:
    async def test_the_created_client_takes_the_declared_version(self, database_url):
        """The client half of the declaration: the version the deployment
        declares is the one a client it creates stamps, and one the enqueue
        side would refuse is refused at creation instead."""
        client = await JobClient.create(
            database_url, min_size=1, max_size=2, app_version="v9"
        )
        try:
            assert client.app_version == "v9"
        finally:
            await client.close()

        with pytest.raises(ValueError):
            await JobClient.create(database_url, min_size=1, max_size=2, app_version="")

    async def test_the_flag_wins_over_the_file_and_the_file_over_nothing(self):
        assert resolve_app_version("v2", "v1") == "v2"
        assert resolve_app_version(None, "v1") == "v1"
        assert resolve_app_version(None, None) is None

    @pytest.mark.parametrize("empty", ["", "   "])
    async def test_an_empty_version_advertises_none_rather_than_the_empty_string(
        self, empty
    ):
        """`hyper jobs worker --app-version "$GIT_SHA"` with the variable unset. A worker
        advertising '' would claim only jobs pinned to '' -- which nothing can
        enqueue -- so the whole fleet would come up healthy and claim nothing.
        The launcher has no caller to raise at, so it warns and runs unpinned
        instead of refusing to boot over a blank template variable."""
        assert resolve_app_version(empty, None) is None
        assert resolve_app_version(None, empty) is None

    @pytest.mark.parametrize(
        "unusable",
        ["v" * (MAX_APP_VERSION_LENGTH + 1), 20260728, 1.5],
        ids=["too-long", "unquoted-int", "float"],
    )
    async def test_a_version_no_enqueue_could_write_advertises_none(self, unusable):
        """The launcher side refuses EXACTLY what the enqueue side refuses, and
        it advertises nothing rather than advertising it anyway.

        The enqueue side is the definition of what a pin may be, so a fleet
        advertising a version outside it is advertising something no job can
        ever carry: every worker comes up healthy, matches nothing, and claims
        only unpinned work -- silently, forever. The over-long case and the
        unquoted-integer case both reached that state, one by escaping the
        bound and one by being coerced with ``str()`` into a version the client
        would have refused. A flag has no caller to raise at and refusing to
        boot would take a whole fleet down over a bad template variable, so it
        warns and runs unpinned -- which is the state an operator can see.
        """
        assert resolve_app_version(unusable, None) is None
        assert resolve_app_version(None, unusable) is None

    async def test_the_warning_names_the_reason_the_version_was_refused(self):
        """The whole value of warning instead of exiting is the message.

        A fleet that came up unpinned prints ONE line about it, and that line
        has to say which of the three rules the version broke -- too long, not
        a string, blank -- because the operator's next move is different for
        each. It was written printf-style (``"... (%s)", refused``) and the platform logger
        formats with ``str.format``, so the placeholder rendered literally and
        the reason never reached the log at all: the line said a version was
        refused and would not say why.
        """
        with captured_log("WARNING") as said:
            assert resolve_app_version("v" * (MAX_APP_VERSION_LENGTH + 1), None) is None

        assert len(said) == 1, said
        assert "%s" not in said[0], said[0]
        # the reason, verbatim from the enqueue side's own refusal
        assert str(MAX_APP_VERSION_LENGTH) in said[0], said[0]
        assert "app_version" in said[0], said[0]

    async def test_a_usable_version_is_still_advertised_verbatim(self):
        """The positive control: the refusals above must not have turned into
        a launcher that advertises nothing at all."""
        assert resolve_app_version("2026.07.29+a1b2c3d", None) == "2026.07.29+a1b2c3d"
        assert resolve_app_version(None, "v" * MAX_APP_VERSION_LENGTH) == (
            "v" * MAX_APP_VERSION_LENGTH
        )

    async def test_app_version_is_a_known_config_key(self):
        """A key outside KNOWN_TOP_LEVEL_KEYS is refused rather than skipped,
        so this is what makes the file's declaration reachable at all."""
        assert "app_version" in KNOWN_TOP_LEVEL_KEYS
