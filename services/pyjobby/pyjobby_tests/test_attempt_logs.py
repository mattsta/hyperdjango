"""Per-attempt logs: what a job logs while an attempt of it runs.

- on a live worker, each attempt's lines are its own: a job that fails its
  first attempt and finishes its second shows two logs, the first ending with
  the worker's note of how it failed; a synchronous task on a job thread is
  captured like an async one; ``self.log`` is the platform logger bound to
  the job and its attempt;
- a flood is cut at ``JOB_ENGINE_LOG_MAX_LINES_PER_ATTEMPT``: the newest lines
  kept, the count of earlier ones dropped reported by every reader;
- a line past ``MAX_LINE_CHARS`` is cut and says so; a record below
  ``JOB_ENGINE_LOG_LEVEL`` is not kept; nothing logged outside an attempt is;
- the lines a periodic write made survive an attempt that never ended (a
  crash), and a write whose job row is gone is counted, not raised;
- the lines are deleted with the job, and a job that never terminates has
  them aged out at the retention window (``monitor.sweep_job_logs``);
- ``hyper jobs jobs logs`` prints an attempt (``--attempt``, ``--json``) and
  ``--follow`` stops when the job ends.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator

import pytest
from hyperdjango import telemetry
from hyperdjango.jobs import Job, job
from hyperdjango.jobs.admin_api import AdminAPI
from hyperdjango.jobs.attempt_logs import (
    MAX_LINE_CHARS,
    AttemptLog,
    bind_attempt_log,
    bounded_line,
    install_capture,
    read_attempt_log,
)
from hyperdjango.jobs.metrics import ATTEMPT_LOG_WRITE_FAILURES
from hyperdjango.jobs.monitor import sweep_job_logs
from hyperdjango.logging import logger
from hyperdjango.testkit import override_setting

from pyjobby_tests.utils.cli import run_cli

RESULT_TIMEOUT_SECONDS = 30.0


@job(name="tlogs_flaky")
class Flaky(Job):
    """Logs, then fails its first attempt; finishes its second."""

    async def task(self) -> str:
        self.log.info("starting attempt {}", self.job["attempts"])
        logger.warning("a plain logger call inside the attempt")
        if self.job["attempts"] == 1:
            raise RuntimeError("the first attempt fails")
        return "ok"


@job(name="tlogs_flood")
async def flood(lines: int) -> int:
    for i in range(lines):
        logger.info("line {}", i)
    return lines


@job(name="tlogs_hang")
async def hang() -> None:
    """Logs, then runs until cancelled."""
    logger.info("before the hang")
    await asyncio.sleep(3600)


@job(name="tlogs_sync")
class SyncLogger(Job):
    """A synchronous task: it runs on a job thread."""

    def task(self) -> str:
        logger.info("from the job thread")
        logger.debug("below the capture level")
        return "done"


async def _run(job_client, name: str, queue: str, **kwargs) -> int:
    job_id = await job_client.enqueue(
        name, queue=queue, retry_delay_seconds=0.0, **kwargs
    )
    await job_client.wait_for_result(job_id, timeout=RESULT_TIMEOUT_SECONDS)
    return job_id


async def test_each_attempt_keeps_its_own_lines(
    database, unique_queue, live_worker, job_client
):
    await live_worker()
    job_id = await _run(job_client, "tlogs_flaky", unique_queue, max_attempts=2)
    second = await read_attempt_log(database, job_id)
    assert second.attempt == 2
    assert [summary.attempt for summary in second.attempts] == [2, 1]
    assert [(line.level, line.message) for line in second.entries] == [
        ("INFO", "starting attempt 2"),
        ("WARNING", "a plain logger call inside the attempt"),
    ]
    first = await read_attempt_log(database, job_id, attempt=1)
    assert [line.message for line in first.entries[:2]] == [
        "starting attempt 1",
        "a plain logger call inside the attempt",
    ]
    failure = first.entries[2]
    assert failure.level == "ERROR"
    assert failure.message.startswith(
        "attempt failed: RuntimeError: the first attempt fails"
    )
    assert [line.seq for line in first.entries] == [1, 2, 3]
    assert first.dropped == 0


async def test_a_sync_task_on_a_job_thread_is_captured_at_the_level(
    database, unique_queue, live_worker, job_client
):
    await live_worker()
    job_id = await _run(job_client, "tlogs_sync", unique_queue)
    page = await read_attempt_log(database, job_id)
    assert [line.message for line in page.entries] == ["from the job thread"]


async def test_a_flood_is_cut_at_the_cap_and_the_drop_is_counted(
    database, unique_queue, live_worker, job_client
):
    with override_setting("JOB_ENGINE_LOG_MAX_LINES_PER_ATTEMPT", 5):
        await live_worker()
        job_id = await _run(job_client, "tlogs_flood", unique_queue, lines=12)
    page = await read_attempt_log(database, job_id)
    assert page.dropped == 7
    assert [line.message for line in page.entries] == [
        f"line {i}" for i in range(7, 12)
    ]
    assert [line.seq for line in page.entries] == list(range(8, 13))
    assert (
        await database.query_val(
            "SELECT count(*) FROM jorb_log WHERE job_id = $1", job_id
        )
        == 5
    )


async def test_lines_past_the_cap_are_dropped_across_periodic_writes(
    database, job_client
):
    """The cap holds in the table, not only in one buffer: lines written by
    an earlier write are deleted when later ones pass the cap."""
    job_id = await job_client.enqueue("tlogs_flood", queue="tlogs_nobody", lines=0)
    log = AttemptLog(job_id=job_id, attempt=1, max_lines=3)
    for i in range(2):
        log.note("INFO", f"early {i}")
    assert await log.write(database) == 2
    for i in range(4):
        log.note("INFO", f"late {i}")
    assert await log.write(database) == 3  # the buffer kept its newest 3
    page = await read_attempt_log(database, job_id)
    assert [line.message for line in page.entries] == ["late 1", "late 2", "late 3"]
    assert page.dropped == 3


async def test_a_running_attempts_lines_are_written_before_it_ends(
    database, unique_queue, live_worker, job_client
):
    """The worker writes a running attempt's lines every
    JOB_ENGINE_LOG_FLUSH_INTERVAL_SECONDS: an attempt that never ends (a crash, a
    hang) keeps what was written."""
    with override_setting("JOB_ENGINE_LOG_FLUSH_INTERVAL_SECONDS", 0.1):
        await live_worker()
    job_id = await job_client.enqueue("tlogs_hang", queue=unique_queue)
    deadline = asyncio.get_running_loop().time() + RESULT_TIMEOUT_SECONDS
    page = await read_attempt_log(database, job_id)
    while page.attempt is None and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.05)
        page = await read_attempt_log(database, job_id)
    assert (
        await database.query_val("SELECT state FROM jorb WHERE id = $1", job_id)
        == "running"
    )
    assert [line.message for line in page.entries] == ["before the hang"]
    await job_client.cancel_job(job_id)


@pytest.fixture
def telemetry_on() -> Iterator[None]:
    was_enabled = telemetry.is_enabled()
    telemetry.enable()
    try:
        yield
    finally:
        if not was_enabled:
            telemetry.disable()


async def test_a_write_for_a_job_that_is_gone_is_counted_not_raised(
    database, job_client, telemetry_on
):
    job_id = await job_client.enqueue("tlogs_flood", queue="tlogs_nobody", lines=0)
    await database.execute("DELETE FROM jorb WHERE id = $1", job_id)
    before = ATTEMPT_LOG_WRITE_FAILURES.value() or 0
    log = AttemptLog(job_id=job_id, attempt=1, max_lines=10)
    log.note("INFO", "nobody to keep this")
    assert await log.write(database) == 0
    assert ATTEMPT_LOG_WRITE_FAILURES.value() == before + 1


async def test_only_records_inside_an_attempt_are_captured(database, job_client):
    job_id = await job_client.enqueue("tlogs_flood", queue="tlogs_nobody", lines=0)
    install_capture()
    log = AttemptLog(job_id=job_id, attempt=1, max_lines=10)
    logger.info("outside every attempt")

    async def inside() -> None:
        bind_attempt_log(log)
        logger.info("inside the attempt")

    await asyncio.create_task(inside())
    logger.info("outside again")
    await log.write(database)
    page = await read_attempt_log(database, job_id)
    assert [line.message for line in page.entries] == ["inside the attempt"]


def test_a_long_line_is_cut_and_says_so():
    line = bounded_line("x" * (MAX_LINE_CHARS + 100))
    assert len(line) == MAX_LINE_CHARS
    assert line.endswith("[cut: 100 chars]")
    assert bounded_line("short") == "short"


async def test_lines_go_with_the_job_and_age_out_of_a_live_one(database, job_client):
    gone = await job_client.enqueue("tlogs_flood", queue="tlogs_nobody", lines=0)
    live = await job_client.enqueue("tlogs_flood", queue="tlogs_nobody", lines=0)
    for job_id in (gone, live):
        log = AttemptLog(job_id=job_id, attempt=1, max_lines=10)
        log.note("INFO", "kept")
        await log.write(database)
    await database.execute("DELETE FROM jorb WHERE id = $1", gone)
    assert (
        await database.query_val(
            "SELECT count(*) FROM jorb_log WHERE job_id = $1", gone
        )
        == 0
    )
    assert await sweep_job_logs(database, retention_days=30) == 0
    await database.execute(
        "UPDATE jorb_log SET created_at = now() - interval '31 days' WHERE job_id = $1",
        live,
    )
    assert await sweep_job_logs(database, retention_days=30) == 1
    assert (await read_attempt_log(database, live)).attempt is None


async def test_the_cli_prints_an_attempts_log_and_follows_until_the_end(
    database, database_url, unique_queue, live_worker, job_client
):
    await live_worker()
    job_id = await _run(job_client, "tlogs_flaky", unique_queue, max_attempts=2)
    shown = await run_cli("--database", database_url, "jobs", "logs", str(job_id))
    assert shown.exit_code == 0, shown.output
    assert "attempt 2" in shown.stdout and "starting attempt 2" in shown.stdout
    first = await run_cli(
        "--database", database_url, "jobs", "logs", str(job_id),
        "--attempt", "1", "--json",
    )  # fmt: skip
    assert first.exit_code == 0, first.output
    document = json.loads(first.stdout)
    assert document["attempt"] == 1
    assert [a["attempt"] for a in document["attempts"]] == [2, 1]
    followed = await run_cli(
        "--database", database_url, "jobs", "logs", str(job_id), "--follow"
    )
    assert followed.exit_code == 0, followed.output
    assert "starting attempt 2" in followed.stdout
    api = AdminAPI(database)
    following = await api.get_job_logs(job_id, attempt=1, after=2)
    assert following.entries[0].seq == 3
    assert following.next_after == following.entries[-1].seq
    missing = await run_cli("--database", database_url, "jobs", "logs", "0")
    assert missing.exit_code == 1
