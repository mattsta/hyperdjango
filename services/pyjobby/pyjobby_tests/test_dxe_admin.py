"""Admin API + CLI tests for the schema-v1 operator control plane.

Exercises the AdminAPI queue controls (pause/resume/limits), the
jorb_worker registry views, the dead-lettered-state dead letters, the jorb_history /
jorb_step introspection methods, checkpoint-aware requeue (resume vs
--fresh), and the `hyper jobs doctor` health checks — all against live
Workers where claiming behavior matters.
"""

from __future__ import annotations

import asyncio
import datetime
import uuid

import pytest
from hyperdjango.audit import SYSTEM_ACTOR
from hyperdjango.jobs import db
from hyperdjango.jobs.admin_api import AdminAPI
from hyperdjango.jobs.operating import OperatingRefused

from .conftest import wait_for_job_state
from .utils.claims import claim_once
from .utils.cli import doctor_findings, jobs_cli
from .utils.factories import enqueue


async def _insert_job(
    pool, queue: str, job_name: str, kwargs: dict, policy: dict | None = None
) -> int:
    """A queued job; ``policy`` sets its retry / timeout columns by name."""
    return await enqueue(pool, queue, job_name, kwargs, policy)


# ============================================================================
# Queue control plane
# ============================================================================


async def test_admin_pause_blocks_claims_then_resume_completes(
    live_worker, unique_queue, db_pool
):
    await live_worker()

    conn = db_pool
    api = AdminAPI(conn)

    control = await api.pause_queue(unique_queue)
    assert control.paused is True

    job_id = await _insert_job(
        db_pool, unique_queue, "pyjobby_tests.dxe_jobs.OkJob", {"x": 5}
    )

    # The claim the live worker makes, made here: it finds nothing on a
    # paused queue -- a refusal read off the claim itself, not inferred from
    # how long the worker happened to leave the row alone.
    assert await claim_once(db_pool, unique_queue) is None, (
        "paused queue must not be claimed from"
    )
    state = await db_pool.query_val("SELECT state FROM jorb WHERE id=$1", job_id)
    assert state == "queued", "paused queue must not be claimed from"

    control = await api.resume_queue(unique_queue)
    assert control.paused is False

    row = await wait_for_job_state(db_pool, job_id, ("finished",))
    assert row["result"] == {"doubled": 10}


async def test_queue_control_upsert_updates_only_provided_fields(db_pool, unique_queue):
    conn = db_pool
    api = AdminAPI(conn)

    # absent row = defaults
    assert await api.get_queue_control(unique_queue) is None

    control = await api.set_queue_control(
        unique_queue, max_active_jobs=2, rate_limit=5, rate_period_seconds=30.0
    )
    assert control.name == unique_queue
    assert control.paused is False
    assert control.max_active_jobs == 2
    assert control.rate_limit == 5
    assert control.rate_period_seconds == 30.0

    # pausing must not clobber the limits
    control = await api.set_queue_control(unique_queue, paused=True)
    assert control.paused is True
    assert control.max_active_jobs == 2
    assert control.rate_limit == 5
    assert control.rate_period_seconds == 30.0

    # explicit None clears one limit, leaves the rest alone
    control = await api.set_queue_control(unique_queue, max_active_jobs=None)
    assert control.max_active_jobs is None
    assert control.rate_limit == 5
    assert control.paused is True

    controls = await api.list_queue_controls()
    assert unique_queue in [c["name"] for c in controls]

    # queue_stats joins the control plane (even with zero jobs)
    stats = await api.queue_stats(queue=unique_queue)
    assert len(stats) == 1
    assert stats[0]["queue"] == unique_queue
    assert stats[0]["paused"] is True
    assert stats[0]["rate_limit"] == 5
    assert stats[0]["total"] == 0

    # list_queues surfaces control-only queues too
    queues = await api.list_queues()
    mine = next(q for q in queues if q["name"] == unique_queue)
    assert mine["paused"] is True
    assert mine["rate_limit"] == 5


# ============================================================================
# Worker registry
# ============================================================================


async def test_workers_list_and_stats_from_registry(live_worker, unique_queue, db_pool):
    system = await live_worker()

    conn = db_pool
    api = AdminAPI(conn)

    workers = await api.list_workers()
    mine = [w for w in workers if w["queue"] == unique_queue]
    assert len(mine) == 1
    worker = mine[0]
    assert worker["live"] is True
    assert worker["pid"] == system.pid
    assert worker["host"]
    assert worker["shutdown_at"] is None
    assert worker["last_seen_age_seconds"] < 60
    assert worker["capabilities"] == ["test"]
    assert worker["current_job_id"] is None

    # a claimed/running job shows up via the worker_id join
    job_id = await _insert_job(
        db_pool, unique_queue, "pyjobby_tests.dxe_jobs.SlowJob", {"seconds": 30}
    )
    await wait_for_job_state(db_pool, job_id, ("running",))

    workers = await api.list_workers()
    worker = next(w for w in workers if w["queue"] == unique_queue)
    assert worker["current_job_id"] == job_id
    assert worker["current_job_name"] == "pyjobby_tests.dxe_jobs.SlowJob"
    assert worker["current_job_state"] == "running"

    stats = await api.worker_stats()
    assert stats["workers_live"] >= 1
    assert stats["total_registered"] >= 1
    assert stats["per_queue"][unique_queue] == 1

    # don't leave the worker stuck in a 30s sleep at teardown
    await db.cancel_job(db_pool, job_id)
    await wait_for_job_state(db_pool, job_id, ("cancelled",), timeout=5)


# ============================================================================
# dead letters (state = 'dead_lettered', no error-count heuristic)
# ============================================================================


async def test_dead_letters_lists_crashed_job_and_retry_resets(
    live_worker, unique_queue, db_pool
):
    await live_worker()

    job_id = await _insert_job(
        db_pool,
        unique_queue,
        "pyjobby_tests.dxe_jobs.FailJob",
        {},
        {"max_attempts": 1, "retry_delay_seconds": 0},
    )
    row = await wait_for_job_state(db_pool, job_id, ("dead_lettered",))
    assert row["error_count"] >= 1

    conn = db_pool
    api = AdminAPI(conn)

    dead_letters = [j.to_json() for j in await api.dead_letters.list()]
    entry = next(j for j in dead_letters if j["id"] == job_id)
    # far below the old >=10 heuristic: dead-lettered alone is the dead letters now
    assert entry["error_count"] < 10
    assert "intentional failure" in entry["error_message"]

    # the audit trail recorded the terminal crash with its error
    history = await api.get_job_history(job_id)
    dead_lettered = [h for h in history if h["event"] == "dead_lettered"]
    assert dead_lettered
    assert "intentional failure" in (dead_lettered[-1]["detail"].get("error") or "")

    # pause first so the requeued state is observable (FailJob would
    # otherwise be instantly reclaimed by the live worker)
    await api.pause_queue(unique_queue)
    result = (await api.dead_letters.retry([job_id], actor=SYSTEM_ACTOR)).taken
    assert result == (job_id,)

    row = await db_pool.query_one("SELECT * FROM jorb WHERE id=$1", job_id)
    assert row["state"] == "queued"
    assert row["error_count"] == 0
    assert row["error_message"] is None


# ============================================================================
# History & steps introspection
# ============================================================================


async def test_job_history_returns_ordered_serialized_trail(
    live_worker, unique_queue, db_pool
):
    await live_worker()

    job_id = await _insert_job(
        db_pool, unique_queue, "pyjobby_tests.dxe_jobs.OkJob", {"x": 3}
    )
    await wait_for_job_state(db_pool, job_id, ("finished",))

    conn = db_pool
    api = AdminAPI(conn)
    history = await api.get_job_history(job_id)

    events = [h["event"] for h in history]
    assert events == ["enqueued", "claimed", "running", "finished"]

    for h in history:
        assert h["job_id"] == job_id
        # datetimes serialized to ISO strings
        datetime.datetime.fromisoformat(h["created_at"])
        assert isinstance(h["detail"], dict)

    assert history[0]["detail"]["queue"] == unique_queue
    running = next(h for h in history if h["event"] == "running")
    assert running["detail"]["run_epoch"] == 1


async def test_requeue_resume_keeps_checkpoints_fresh_wipes_them(
    live_worker, unique_queue, db_pool
):
    await live_worker()

    job_id = await _insert_job(
        db_pool,
        unique_queue,
        "pyjobby_tests.dxe_jobs.StepPipelineJob",
        {},
        {"max_attempts": 3, "retry_delay_seconds": 0},
    )
    row = await wait_for_job_state(db_pool, job_id, ("finished",), timeout=15)
    assert row["result"] == {"final": 14}

    conn = db_pool
    api = AdminAPI(conn)

    steps = await api.get_job_steps(job_id)
    assert [s["step_seq"] for s in steps] == [1, 2, 3]
    assert [s["name"] for s in steps] == ["fetch", "maybe-explode", "double"]
    for s in steps:
        assert s["error"] is None
        assert s["duration_seconds"] is not None
        datetime.datetime.fromisoformat(s["started_at"])

    # --- resume-style rerun: checkpoints survive ---
    await api.pause_queue(unique_queue)
    result = await api.rerun_job(job_id, fresh=False, actor=SYSTEM_ACTOR)
    assert result.to_json() == {"job_id": job_id, "state": "queued", "fresh": False}

    assert (
        await db_pool.query_val("SELECT state FROM jorb WHERE id=$1", job_id)
        == "queued"
    )
    assert (
        await db_pool.query_val(
            "SELECT count(*) FROM jorb_step WHERE job_id=$1", job_id
        )
        == 3
    )

    # a queued job cannot be rerun again
    with pytest.raises(OperatingRefused, match=f"Job {job_id} is queued"):
        await api.rerun_job(job_id, actor=SYSTEM_ACTOR)

    await api.resume_queue(unique_queue)
    row = await wait_for_job_state(db_pool, job_id, ("finished",), timeout=15)
    assert row["result"] == {"final": 14}

    # --- fresh rerun (the default): checkpoints wiped, restart from step 1
    await api.pause_queue(unique_queue)
    result = await api.rerun_job(job_id, actor=SYSTEM_ACTOR)
    assert result.fresh is True
    assert (
        await db_pool.query_val(
            "SELECT count(*) FROM jorb_step WHERE job_id=$1", job_id
        )
        == 0
    )

    await api.resume_queue(unique_queue)
    # error budget was reset, so step 2 explodes once again and the
    # retry completes the pipeline from scratch
    row = await wait_for_job_state(db_pool, job_id, ("finished",), timeout=20)
    assert row["result"] == {"final": 14}

    steps = await api.get_job_steps(job_id)
    assert [s["step_seq"] for s in steps] == [1, 2, 3]


async def test_rerun_job_wipes_checkpoints_by_default_but_fresh_false_keeps(
    unique_queue, db_pool
):
    """db.rerun_job is the "do it again, repeat side effects" verb: a durable
    job replays its checkpoints with no epoch filter, so a rerun that kept
    them would fast-forward over the work and repeat nothing. Default wipes;
    fresh=False is the explicit RESUME opt-out that keeps them."""
    for keep in (False, True):
        job_id = await _insert_job(
            db_pool, unique_queue, "pyjobby_tests.dxe_jobs.OkJob", {}
        )
        await db_pool.execute(
            "UPDATE jorb SET state = 'finished', finished_at = now() WHERE id = $1",
            job_id,
        )
        await db_pool.execute(
            """INSERT INTO jorb_step (job_id, step_seq, name, output, run_epoch)
               VALUES ($1, 1, 'did-it', '"done"'::jsonb, 0)""",
            job_id,
        )

        requeued = await db.rerun_job(db_pool, job_id, fresh=not keep)

        assert requeued == job_id
        steps = await db_pool.query_val(
            "SELECT count(*) FROM jorb_step WHERE job_id = $1", job_id
        )
        assert steps == (1 if keep else 0)
        assert (
            await db_pool.query_val("SELECT state FROM jorb WHERE id = $1", job_id)
            == "queued"
        )


async def test_update_job_priority_only_touches_queued_and_waiting(
    unique_queue, db_pool
):
    """The operator re-prioritise verb: queued/waiting jobs move, a running
    one does not (its priority no longer decides anything), and a priority
    above the worker ceiling is refused before it becomes an unclaimable
    black hole."""
    conn = db_pool
    api = AdminAPI(conn)

    queued = await _insert_job(
        db_pool, unique_queue, "pyjobby_tests.dxe_jobs.OkJob", {}
    )
    assert (await api.set_priority(queued, 5, actor=SYSTEM_ACTOR)).priority == 5
    assert (
        await db_pool.query_val("SELECT priority FROM jorb WHERE id = $1", queued) == 5
    )

    running = await _insert_job(
        db_pool, unique_queue, "pyjobby_tests.dxe_jobs.OkJob", {}
    )
    await db_pool.execute("UPDATE jorb SET state = 'running' WHERE id = $1", running)
    with pytest.raises(OperatingRefused, match=f"Job {running} is running"):
        await api.set_priority(running, 5, actor=SYSTEM_ACTOR)

    with pytest.raises(ValueError):
        await api.set_priority(queued, api.priority_ceiling + 1, actor=SYSTEM_ACTOR)


def test_cli_jobs_set_priority(database_url):
    queue = f"setprio_{uuid.uuid4().hex[:8]}"

    async def _seed() -> int:
        database = await db.open_database(database_url, min_size=1, max_size=2)
        try:
            jid: int = await database.query_val(
                """INSERT INTO jorb (job_name, kwargs, queue, state)
                   VALUES ('pyjobby_tests.dxe_jobs.OkJob', '{}', $1, 'queued')
                   RETURNING id""",
                queue,
            )
            return jid
        finally:
            await database.disconnect()

    async def _read_prio(jid: int) -> int:
        database = await db.open_database(database_url, min_size=1, max_size=2)
        try:
            priority: int = await database.query_val(
                "SELECT priority FROM jorb WHERE id = $1", jid
            )
            return priority
        finally:
            await database.disconnect()

    job_id = asyncio.run(_seed())

    result = jobs_cli(
        ["--database", database_url, "jobs", "set-priority", str(job_id), "7"],
    )
    assert result.exit_code == 0, result.output
    assert "priority set to 7" in result.output
    assert asyncio.run(_read_prio(job_id)) == 7


# ============================================================================
# CLI (sync tests: the command dispatcher drives its own event loop)
# ============================================================================


def test_doctor_healthy_database_exits_zero(database_url):
    result = jobs_cli(["--database", database_url, "doctor", "--json"])
    assert result.exit_code == 0, result.output
    found = doctor_findings(result.stdout)
    assert found["database"].pair == ("PASS", "database connected")
    assert found["schema"].status == "PASS"
    assert found["triggers"].status == "PASS"
    assert "FAIL" not in {f.status for f in found.values()}


def test_doctor_thresholds_accept_options(database_url):
    result = jobs_cli(
        [
            "--database",
            database_url,
            "doctor",
            "--max-depth",
            "1",
            "--max-age-seconds",
            "60",
            "--json",
        ],
    )
    # thresholds only produce WARNs, never FAILs
    assert result.exit_code == 0, result.output
    found = doctor_findings(result.stdout)
    assert found["queues"].pair == ("PASS", "no queued jobs")
    assert "FAIL" not in {f.status for f in found.values()}


def test_cli_queue_controls_roundtrip(database_url):
    qname = f"cliq_{uuid.uuid4().hex[:8]}"

    result = jobs_cli(["--database", database_url, "queues", "pause", qname])
    assert result.exit_code == 0, result.output
    assert "paused" in result.output

    result = jobs_cli(
        [
            "--database",
            database_url,
            "queues",
            "limits",
            qname,
            "--max-active-jobs",
            "4",
            "--rate-limit",
            "none",
            "--rate-period-seconds",
            "30",
        ],
    )
    assert result.exit_code == 0, result.output

    result = jobs_cli(["--database", database_url, "queues", "show", qname])
    assert result.exit_code == 0, result.output
    assert "yes" in result.output  # paused
    assert "4" in result.output  # max concurrency

    result = jobs_cli(["--database", database_url, "queues", "resume", qname])
    assert result.exit_code == 0, result.output

    result = jobs_cli(["--database", database_url, "queues", "list"])
    assert result.exit_code == 0, result.output
    assert qname in result.output


def test_cli_workers_and_jobs_commands_run(database_url):

    result = jobs_cli(["--database", database_url, "workers", "list"])
    assert result.exit_code == 0, result.output

    result = jobs_cli(["--database", database_url, "workers", "stats"])
    assert result.exit_code == 0, result.output
    assert "Live workers" in result.output

    # rerunning a nonexistent job fails cleanly
    result = jobs_cli(["--database", database_url, "jobs", "rerun", "999999999"])
    assert result.exit_code == 1
    assert "not found" in result.output
