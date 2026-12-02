"""Operator surface for DAG runs: `hyper jobs dags runs | show | visualize`.

DAG orchestration is a headline feature whose only operator view is these
three commands, so what they report has to be true: the progress percentage,
the state a partly-dead-lettered DAG is in, the topological levels, and -- the one
that matters under pressure -- whether a broken DAG is reported as broken or
quietly rendered as if it were fine.

Rows are inserted directly rather than built through the DAG API: these tests
are about what the commands REPORT, so the data they report on is fixed and
visible in the test. A job is inserted running and then moved to the state
the test names, so the run's stored state (``jorb_dag.state``, kept by the
``jorb_dag_complete`` trigger on that move) is the one the commands report.
"""

from __future__ import annotations

import json

import pytest

from pyjobby_tests.utils.cli import run_cli

pytestmark = pytest.mark.asyncio

MISSING_ID = 999_999_999


async def make_dag(pool, name: str) -> int:
    return await pool.query_val(
        "INSERT INTO jorb_dag (name) VALUES ($1) RETURNING id", name
    )


async def make_dag_job(
    pool,
    dag_id: int,
    queue: str,
    state: str,
    job_name: str = "pyjobby_tests.dxe_jobs.OkJob",
) -> int:
    job_id = await pool.query_val(
        """INSERT INTO jorb (job_name, kwargs, queue, state, priority, dag_id)
           VALUES ($1, '{}', $2, 'running', 100, $3) RETURNING id""",
        job_name,
        queue,
        dag_id,
    )
    if state != "running":
        await pool.execute("UPDATE jorb SET state = $2 WHERE id = $1", job_id, state)
    return job_id


async def add_edge(pool, job_id: int, depends_on: int) -> None:
    await pool.execute(
        "INSERT INTO jorb_dependency (job_id, depends_on) VALUES ($1, $2)",
        job_id,
        depends_on,
    )


class TestDagList:
    """`dags runs` -- the fleet view."""

    async def test_empty_is_not_an_error(self, database_url):
        """No DAGs is a normal state, not a failure."""
        result = await run_cli("--database", database_url, "dags", "runs")

        assert result.exit_code == 0, result.output
        assert "No DAG runs found" in result.output

    async def test_reports_progress_and_counts(
        self, database_url, db_pool, unique_queue
    ):
        dag_id = await make_dag(db_pool, "etl-nightly")
        # the live jobs first: a run whose only job finishes is a finished run
        await make_dag_job(db_pool, dag_id, unique_queue, "queued")
        await make_dag_job(db_pool, dag_id, unique_queue, "running")
        await make_dag_job(db_pool, dag_id, unique_queue, "finished")
        await make_dag_job(db_pool, dag_id, unique_queue, "finished")

        result = await run_cli("--database", database_url, "dags", "runs")

        assert result.exit_code == 0, result.output
        assert "etl-nightly" in result.output
        assert "2/4" in result.output
        assert "50%" in result.output
        assert "running" in result.output
        assert "Showing 1 run(s)" in result.output

    async def test_a_dag_with_a_crashed_job_reads_as_failed(
        self, database_url, db_pool, unique_queue
    ):
        """A DAG that lost a job is failed, not merely incomplete.

        'dead_lettered' is terminal, so nothing will move this DAG forward on its
        own -- reporting it as still running would tell an operator to wait
        for something that is never going to happen.
        """
        dag_id = await make_dag(db_pool, "with-a-crash")
        await make_dag_job(db_pool, dag_id, unique_queue, "finished")
        await make_dag_job(db_pool, dag_id, unique_queue, "dead_lettered")

        result = await run_cli("--database", database_url, "dags", "runs")

        assert result.exit_code == 0, result.output
        assert "failed" in result.output

    async def test_json_output_is_machine_readable(
        self, database_url, db_pool, unique_queue
    ):
        dag_id = await make_dag(db_pool, "json-dag")
        await make_dag_job(db_pool, dag_id, unique_queue, "finished")

        result = await run_cli("--database", database_url, "dags", "runs", "--json")

        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        assert [d["name"] for d in payload] == ["json-dag"]
        assert payload[0]["total_jobs"] == 1
        assert payload[0]["finished_jobs"] == 1

    async def test_limit_bounds_the_result_set(
        self, database_url, db_pool, unique_queue
    ):
        for n in range(3):
            dag_id = await make_dag(db_pool, f"dag-{n}")
            await make_dag_job(db_pool, dag_id, unique_queue, "queued")

        result = await run_cli(
            "--database", database_url, "dags", "runs", "--limit", "2", "--json"
        )

        assert result.exit_code == 0, result.output
        assert len(json.loads(result.output)) == 2


class TestDagShow:
    """`dags show` -- one DAG in detail."""

    async def test_unknown_dag_fails(self, database_url):
        result = await run_cli(
            "--database", database_url, "dags", "show", str(MISSING_ID)
        )

        assert result.exit_code == 1, result.output
        assert f"DAG run {MISSING_ID} not found" in result.output + result.stderr

    async def test_reports_every_count_and_lists_the_jobs(
        self, database_url, db_pool, unique_queue
    ):
        dag_id = await make_dag(db_pool, "detailed")
        second = await make_dag_job(db_pool, dag_id, unique_queue, "queued")
        first = await make_dag_job(db_pool, dag_id, unique_queue, "finished")
        await add_edge(db_pool, second, first)
        await make_dag_job(db_pool, dag_id, unique_queue, "dead_lettered")
        await make_dag_job(db_pool, dag_id, unique_queue, "cancelled")

        result = await run_cli("--database", database_url, "dags", "show", str(dag_id))

        assert result.exit_code == 0, result.output
        assert f"DAG run: detailed (ID: {dag_id})" in result.output
        # the stored outcome: a dead letter fails the run
        assert "State:         failed" in result.output
        assert (
            "4 total, 1 finished, 1 pending, 1 dead-lettered, 1 cancelled"
            in result.output
        )
        # the dependency edge is visible, so an operator can see what is
        # holding a queued job back
        # The row whose FIRST column is the job id: a substring match also
        # hit a timestamp whose day equals the id (2026-11-11 for job 11).
        row = next(
            line.split()
            for line in result.output.splitlines()
            if line.split() and line.split()[0] == str(second)
        )
        assert str(first) in row[1:], row

    async def test_json_output_carries_dag_and_jobs(
        self, database_url, db_pool, unique_queue
    ):
        dag_id = await make_dag(db_pool, "json-detail")
        job_id = await make_dag_job(db_pool, dag_id, unique_queue, "finished")

        result = await run_cli(
            "--database", database_url, "dags", "show", str(dag_id), "--json"
        )

        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        assert payload["dag_id"] == dag_id
        assert payload["state"] == "finished"
        assert [j["job_id"] for j in payload["jobs"]] == [job_id]


class TestDagVisualize:
    """`dags visualize` -- the structure, level by level."""

    async def test_unknown_dag_fails(self, database_url):
        result = await run_cli(
            "--database", database_url, "dags", "visualize", str(MISSING_ID)
        )

        assert result.exit_code == 1, result.output
        assert "not found or has no jobs" in result.output + result.stderr

    async def test_levels_follow_the_dependency_edges(
        self, database_url, db_pool, unique_queue
    ):
        """A → B → C must render as three levels in order."""
        dag_id = await make_dag(db_pool, "chain")
        a = await make_dag_job(db_pool, dag_id, unique_queue, "finished")
        b = await make_dag_job(db_pool, dag_id, unique_queue, "queued")
        c = await make_dag_job(db_pool, dag_id, unique_queue, "queued")
        await add_edge(db_pool, b, a)
        await add_edge(db_pool, c, b)

        result = await run_cli(
            "--database", database_url, "dags", "visualize", str(dag_id)
        )

        assert result.exit_code == 0, result.output
        assert "Total: 3 level(s), 3 job(s)" in result.output
        # each job appears under a later level than the one it depends on
        positions = {job: result.output.index(f"Job {job}:") for job in (a, b, c)}
        assert positions[a] < positions[b] < positions[c]
        assert "Depends on: none" in result.output

    async def test_independent_jobs_share_one_level(
        self, database_url, db_pool, unique_queue
    ):
        dag_id = await make_dag(db_pool, "fan")
        for _ in range(3):
            await make_dag_job(db_pool, dag_id, unique_queue, "queued")

        result = await run_cli(
            "--database", database_url, "dags", "visualize", str(dag_id)
        )

        assert result.exit_code == 0, result.output
        assert "Total: 1 level(s), 3 job(s)" in result.output

    async def test_a_cycle_is_reported_as_a_failure(
        self, database_url, db_pool, unique_queue
    ):
        """A cyclic DAG can never run, so visualize must FAIL on it.

        The command detects the cycle either way; the point is the exit
        status. Rendering the acyclic part and exiting 0 tells a script the
        DAG is fine, and tells an operator scanning output that the levels
        shown are the whole picture.
        """
        dag_id = await make_dag(db_pool, "cyclic")
        a = await make_dag_job(db_pool, dag_id, unique_queue, "queued")
        b = await make_dag_job(db_pool, dag_id, unique_queue, "queued")
        await add_edge(db_pool, b, a)
        await add_edge(db_pool, a, b)

        result = await run_cli(
            "--database", database_url, "dags", "visualize", str(dag_id)
        )

        assert result.exit_code == 1, result.output
        combined = result.output + result.stderr
        assert "Cycle detected" in combined
        # and it names the jobs still stuck in the cycle, which is what an
        # operator needs in order to break it
        assert str(a) in combined and str(b) in combined

    async def test_json_emits_the_same_levels_as_data(
        self, database_url, db_pool, unique_queue
    ):
        """The rendering is a topological sort, not a diagram language, so
        the JSON form is the levels themselves."""
        dag_id = await make_dag(db_pool, "chain-json")
        a = await make_dag_job(db_pool, dag_id, unique_queue, "finished")
        b = await make_dag_job(db_pool, dag_id, unique_queue, "queued")
        await add_edge(db_pool, b, a)

        result = await run_cli(
            "--database", database_url, "dags", "visualize", str(dag_id), "--json"
        )

        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["dag_id"] == dag_id
        assert payload["name"] == "chain-json"
        assert [[j["job_id"] for j in level] for level in payload["levels"]] == [
            [a],
            [b],
        ]
        assert payload["levels"][1][0]["depends_on"] == [a]
        assert payload["levels"][0][0]["depends_on"] == []

    async def test_json_on_an_unknown_dag_still_fails(self, database_url):
        result = await run_cli(
            "--database",
            database_url,
            "dags",
            "visualize",
            str(MISSING_ID),
            "--json",
        )

        assert result.exit_code == 1
        assert result.stdout.strip() == ""
