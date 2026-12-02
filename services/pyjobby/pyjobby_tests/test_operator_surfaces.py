"""The job engine's operator and consumer surfaces an operator was missing.

* ``hyper jobs jobs enqueue NAME --queue Q --kwargs JSON`` writes one job by
  name through the client every application uses, and prints its id;
* ``hyper jobs jobs list --owner`` filters by whose pending work it is;
* ``hyper jobs dead-letters retry|purge`` act on ids, a queue and job class,
  or ``--all`` (never on an empty command line), ``--dry-run`` changes
  nothing, the requeue is ONE statement, and an id that is not dead-lettered
  is named and exits 1; ``jobs retry`` (the duplicate verb) is gone;
  ``AdminAPI.retry_jobs`` answers per id from one statement;
* ``hyper jobs schedules run NAME`` fires the schedule now and prints the id
  of the job that runs it;
* ``hyper jobs keys mint|list|revoke`` manage an account's jobs API keys;
* ``JobQueue.enqueue`` passes every enqueue option through, and a JobQueue
  takes its monitor policy (``monitor=``, ``monitor_interval_seconds=``),
  the default read from the deployment's ``./jobs.toml``.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from hyperdjango.audit import SYSTEM_ACTOR
from hyperdjango.auth.user import User
from hyperdjango.jobs import db as jobs_db
from hyperdjango.jobs.admin_api import AdminAPI
from hyperdjango.jobs.embed import configured_monitor_policy
from hyperdjango.jobs.monitor import MonitorPolicy
from hyperdjango.jobs.pj import Job
from hyperdjango.jobs.queue import JobQueue, job_name_of

from pyjobby_tests.utils.cli import run_cli

pytestmark = pytest.mark.asyncio


class SurfaceJob(Job):
    """A job the queue's enqueue test writes (never run)."""

    async def task(self, n: int = 0) -> int:
        return n


async def _dead_letters(database, queue: str, job_name: str, n: int) -> list[int]:
    ids = []
    for i in range(n):
        ids.append(
            await database.query_val(
                "INSERT INTO jorb (job_name, queue, state, kwargs, error_count) "
                "VALUES ($1, $2, 'dead_lettered', $3::jsonb, 3) RETURNING id",
                job_name,
                queue,
                json.dumps({"i": i}),
            )
        )
    return ids


async def _state(database, job_id: int) -> str | None:
    return await database.query_val("SELECT state FROM jorb WHERE id = $1", job_id)


class TestEnqueueAndList:
    async def test_enqueue_by_name_and_list_by_owner(
        self, database, database_url, unique_queue
    ):
        enqueued = await run_cli(
            "--database",
            database_url,
            "jobs",
            "enqueue",
            "pyjobby_tests.dxe_jobs.OkJob",
            "--queue",
            unique_queue,
            "--kwargs",
            '{"n": 7}',
            "--priority",
            "5",
            "--owner",
            "acct-7",
            "--tag",
            "batch=3",
            "--json",
        )
        assert enqueued.exit_code == 0, enqueued.output
        job_id = json.loads(enqueued.stdout)["job_id"]
        row = await database.query_one(
            "SELECT queue, priority, owner, kwargs FROM jorb WHERE id = $1", job_id
        )
        assert row["queue"] == unique_queue
        assert row["priority"] == 5
        assert row["owner"] == "acct-7"

        listed = await run_cli(
            "--database", database_url, "jobs", "list", "--owner", "acct-7", "--json"
        )
        assert listed.exit_code == 0, listed.output
        assert [j["id"] for j in json.loads(listed.stdout)] == [job_id]
        other = await run_cli(
            "--database", database_url, "jobs", "list", "--owner", "nobody", "--json"
        )
        assert json.loads(other.stdout) == []

    async def test_enqueue_refuses_kwargs_that_are_not_an_object(self, database_url):
        refused = await run_cli(
            "--database", database_url, "jobs", "enqueue", "x.Y", "--kwargs", "[1]"
        )
        assert refused.exit_code == 2
        assert "JSON object" in refused.output


class TestDeadLetters:
    async def test_retry_by_filter_is_one_statement_and_dry_run_changes_nothing(
        self, database, database_url, unique_queue
    ):
        ids = await _dead_letters(database, unique_queue, "pkg.Failing", 3)
        other = await _dead_letters(database, unique_queue, "pkg.Other", 1)
        dry = await run_cli(
            "--database",
            database_url,
            "dead-letters",
            "retry",
            "--queue",
            unique_queue,
            "--job-name",
            "pkg.Failing",
            "--dry-run",
            "--json",
        )
        assert dry.exit_code == 0, dry.output
        assert json.loads(dry.stdout)["taken"] == sorted(ids)
        assert {await _state(database, i) for i in ids} == {"dead_lettered"}

        done = await run_cli(
            "--database",
            database_url,
            "dead-letters",
            "retry",
            "--queue",
            unique_queue,
            "--job-name",
            "pkg.Failing",
            "--json",
        )
        assert done.exit_code == 0, done.output
        assert json.loads(done.stdout)["taken"] == sorted(ids)
        assert {await _state(database, i) for i in ids} == {"queued"}
        assert await _state(database, other[0]) == "dead_lettered"
        assert (
            await database.query_val(
                "SELECT max(error_count) FROM jorb WHERE id = ANY($1::bigint[])", ids
            )
            == 0
        )

    async def test_retry_names_an_id_that_is_not_dead_lettered(
        self, database, database_url, unique_queue
    ):
        (dead,) = await _dead_letters(database, unique_queue, "pkg.Failing", 1)
        queued = await database.query_val(
            "INSERT INTO jorb (job_name, queue) VALUES ('pkg.Q', $1) RETURNING id",
            unique_queue,
        )
        run = await run_cli(
            "--database", database_url, "dead-letters", "retry", str(dead), str(queued)
        )
        assert run.exit_code == 1
        assert f"job {queued} is queued, not a dead letter" in run.output
        assert await _state(database, dead) == "queued"

    async def test_an_empty_selection_is_a_usage_error(self, database_url):
        run = await run_cli("--database", database_url, "dead-letters", "retry")
        assert run.exit_code == 2
        assert "--all" in run.output

    async def test_purge_deletes_only_the_selection(
        self, database, database_url, unique_queue
    ):
        ids = await _dead_letters(database, unique_queue, "pkg.Gone", 2)
        keep = await _dead_letters(database, unique_queue, "pkg.Keep", 1)
        run = await run_cli(
            "--database",
            database_url,
            "dead-letters",
            "purge",
            "--job-name",
            "pkg.Gone",
            "-y",
        )
        assert run.exit_code == 0, run.output
        assert [await _state(database, i) for i in ids] == [None, None]
        assert await _state(database, keep[0]) == "dead_lettered"

    async def test_list_filters_by_queue_and_job_name(
        self, database, database_url, unique_queue
    ):
        ids = await _dead_letters(database, unique_queue, "pkg.Listed", 2)
        run = await run_cli(
            "--database",
            database_url,
            "dead-letters",
            "list",
            "--queue",
            unique_queue,
            "--job-name",
            "pkg.Listed",
            "--json",
        )
        assert sorted(j["id"] for j in json.loads(run.stdout)) == sorted(ids)

    async def test_the_duplicate_jobs_retry_verb_is_gone(self, database_url):
        run = await run_cli("--database", database_url, "jobs", "retry", "1")
        assert run.exit_code == 2

    async def test_admin_api_retry_jobs_answers_per_id(self, database, unique_queue):
        (dead,) = await _dead_letters(database, unique_queue, "pkg.Failing", 1)
        answers = await AdminAPI(database).retry_jobs(
            [dead, 999_999_999], actor=SYSTEM_ACTOR
        )
        assert answers.to_json() == {
            "outcomes": [{"job_id": dead, "state": "queued", "fresh": False}],
            "refused": [{"job_id": 999_999_999, "detail": "Job 999999999 not found"}],
        }

    async def test_one_statement_requeues_by_selection(self, database, unique_queue):
        ids = await _dead_letters(database, unique_queue, "pkg.Sel", 2)
        requeued = await jobs_db.requeue_dead_letters(
            database, jobs_db.DeadLetterSelection(queue=unique_queue)
        )
        assert requeued == sorted(ids)


class TestScheduleRunNow:
    async def test_schedules_run_fires_now_and_prints_the_job(
        self, database, database_url, test_id, unique_queue
    ):
        schedule_id = await database.query_val(
            "INSERT INTO jorb_schedule (name, job_name, cron, queue, next_run_at) "
            "VALUES ($1, 'pyjobby_tests.dxe_jobs.OkJob', '0 0 1 1 *', $2, "
            "now() + interval '30 days') RETURNING id",
            test_id,
            unique_queue,
        )
        run = await run_cli(
            "--database", database_url, "schedules", "run", test_id, "--json"
        )
        assert run.exit_code == 0, run.output
        fired = json.loads(run.stdout)
        assert fired["name"] == test_id
        assert (
            await database.query_val(
                "SELECT schedule_id FROM jorb WHERE id = $1", fired["job_id"]
            )
            == schedule_id
        )

    async def test_a_paused_schedule_is_refused(self, database, database_url, test_id):
        await database.execute(
            "INSERT INTO jorb_schedule (name, job_name, cron, enabled, next_run_at) "
            "VALUES ($1, 'x.Y', '* * * * *', false, now())",
            test_id,
        )
        run = await run_cli("--database", database_url, "schedules", "run", test_id)
        assert run.exit_code == 1
        assert "paused" in run.output


class TestKeys:
    async def test_mint_list_revoke(self, database, database_url, test_id):
        account = User(username=f"keys-{test_id}"[:60], email=f"{test_id}@example.test")
        await account.save(db=database)
        common = ("--accounts-database", database_url)
        minted = await run_cli(
            "keys",
            "mint",
            *common,
            "--user",
            account.username,
            "--scopes",
            "jobs.view",
            "--expires-in-seconds",
            "3600",
            "--json",
        )
        assert minted.exit_code == 0, minted.output
        key = json.loads(minted.stdout)
        assert key["key"].startswith("sk_jobs_") and key["scopes"] == ["jobs.view"]

        listed = await run_cli(
            "keys", "list", *common, "--user", account.username, "--json"
        )
        assert [k["id"] for k in json.loads(listed.stdout)] == [key["id"]]
        assert "key" not in json.loads(listed.stdout)[0]

        revoked = await run_cli(
            "keys", "revoke", *common, "--user", account.username, "--key", key["id"]
        )
        assert revoked.exit_code == 0, revoked.output
        again = await run_cli(
            "keys", "list", *common, "--user", account.username, "--json"
        )
        assert json.loads(again.stdout) == []

    async def test_a_scope_outside_the_set_is_refused(
        self, database, database_url, test_id
    ):
        account = User(username=f"kx-{test_id}"[:60], email=f"x{test_id}@example.test")
        await account.save(db=database)
        run = await run_cli(
            "keys",
            "mint",
            "--accounts-database",
            database_url,
            "--user",
            account.username,
            "--scopes",
            "orgs.admin",
        )
        assert run.exit_code == 1


class TestJobQueue:
    async def test_enqueue_passes_every_option_through(self, database, unique_queue):
        queue = JobQueue(database, name=unique_queue, monitor=None)
        job_id = await queue.enqueue(
            SurfaceJob,
            priority=7,
            timeout_seconds=30,
            pending_key=f"p-{unique_queue}",
            lane="tenant-a",
            tags={"region": "eu"},
            app_version="v9",
            capability="gpu",
            after_commit=False,
            n=3,
        )
        row = await database.query_one(
            "SELECT job_name, priority, timeout_seconds, pending_key, lane, "
            "app_version, capability FROM jorb WHERE id = $1",
            job_id,
        )
        assert row["job_name"] == job_name_of(SurfaceJob)
        assert (row["priority"], row["timeout_seconds"]) == (7, 30)
        assert row["pending_key"] == f"p-{unique_queue}"
        assert (row["lane"], row["app_version"], row["capability"]) == (
            "tenant-a",
            "v9",
            "gpu",
        )
        same = await queue.enqueue(
            SurfaceJob, idempotency_key=f"i-{unique_queue}", after_commit=False
        )
        again = await queue.enqueue(
            SurfaceJob, idempotency_key=f"i-{unique_queue}", after_commit=False
        )
        assert same == again

    async def test_monitor_policy_is_the_queues(self, database, unique_queue):
        policy = MonitorPolicy(retention_days=3.0, claimed_grace_seconds=60)
        queue = JobQueue(
            database, name=unique_queue, monitor=policy, monitor_interval_seconds=2.5
        )
        assert queue._workers.monitor is policy
        assert queue._workers.monitor_interval_seconds == 2.5

    async def test_the_default_policy_reads_the_deployments_jobs_toml(
        self, tmp_path: Path
    ):
        (tmp_path / "jobs.toml").write_text("liveness_grace_seconds = 90.0\n")
        here = Path.cwd()
        os.chdir(tmp_path)
        try:
            policy = configured_monitor_policy()
        finally:
            os.chdir(here)
        assert policy.liveness_grace_seconds == 90.0
