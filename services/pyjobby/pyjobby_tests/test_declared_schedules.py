"""Schedules declared in code (``JobQueue.schedule``) and the embedded scheduler.

- ``every_seconds=`` is an interval schedule at ANY positive seconds -- sub-second,
  uneven, days -- counted from an anchor (the epoch by default), and a
  non-positive one is refused by name; ``cron=`` keeps its five fields and
  takes a sixth (seconds); ``args=`` bind to the task's parameters by
  position, a parameter with no name to store them under is refused;
- ``sync_schedules`` creates a declared schedule, leaves a matching one
  alone, brings a changed one to its declaration (a cron schedule becomes an
  interval one in place), never re-enables one an operator disabled, and never
  touches a schedule it did not declare;
- ``run_schedule_now`` makes an enabled schedule due (the next pass fires
  it) and refuses a disabled or unknown one by name; ``fire_schedule`` fires
  one of the queue's own and returns its job, and refuses another queue's;
- an embedded fleet's housekeeping thread fires a due schedule as a job its
  workers run -- and fires it while every worker is busy, which is why the
  scheduler runs on a thread of its own and not as idle work.
"""

from __future__ import annotations

import asyncio
import threading
import time
from datetime import UTC, datetime

import pytest
from hyperdjango.audit import SYSTEM_ACTOR
from hyperdjango.jobs import Job, job
from hyperdjango.jobs import db as pjdb
from hyperdjango.jobs.admin_api import AdminAPI, ScheduleNotFound
from hyperdjango.jobs.client import JobClient, enqueue_statement
from hyperdjango.jobs.queue import JobQueue
from hyperdjango.jobs.schedule_spec import ScheduleSpec
from hyperdjango.jobs.timing import EPOCH_ANCHOR, ScheduleTiming

from .conftest import wait_for_job_state

HERE = "pyjobby_tests.test_declared_schedules"


class Tick(Job):
    def task(self, label: str = "") -> str:
        return f"tick {label}"


class Hold(Job):
    def task(self, seconds: float) -> str:
        time.sleep(seconds)
        return "held"


class Pair(Job):
    def task(self, first: str, second: int = 0, **extra: int) -> str:
        return f"{first}/{second}/{sorted(extra)}"


async def spread(*values: int) -> int:
    return sum(values)


async def positional(value: int, /) -> int:
    return value


@pytest.mark.parametrize("seconds", [0.5, 1, 15, 90, 420, 7 * 3600, 2 * 86400])
def test_every_is_an_interval_at_any_positive_seconds(database, seconds):
    queue = _queue(database, "every-any")
    name = queue.schedule(Tick, every_seconds=seconds)
    declared = queue.declared[0]
    assert declared.timing == ScheduleTiming.from_every(seconds)
    assert declared.timing.anchor == EPOCH_ANCHOR
    assert declared.timing.cron is None
    assert name == f"{HERE}.Tick@{declared.timing.label()}"


@pytest.mark.parametrize("seconds", [0, -5, float("nan"), float("inf"), 1e-9])
def test_an_interval_that_is_no_interval_is_refused_by_name(database, seconds):
    with pytest.raises(ValueError, match="positive|microsecond"):
        _queue(database, "every-bad").schedule(Tick, every_seconds=seconds)


def test_every_takes_an_anchor_and_refuses_one_that_names_no_instant(database):
    queue = _queue(database, "anchored")
    anchor = datetime(2026, 1, 1, 2, tzinfo=UTC)
    queue.schedule(Tick, every_seconds=7 * 3600, anchor=anchor)
    assert queue.declared[0].timing.anchor == anchor
    with pytest.raises(ValueError, match="aware"):
        queue.schedule(
            Tick, every_seconds=60, anchor=datetime(2026, 1, 1), name="naive"
        )
    with pytest.raises(ValueError, match="anchor"):
        queue.schedule(Tick, cron="0 * * * *", anchor=anchor, name="cron-anchor")
    with pytest.raises(ValueError, match="timezone"):
        queue.schedule(Tick, every_seconds=60, timezone="Europe/Paris", name="zoned")


def test_cron_keeps_five_fields_and_takes_seconds_as_a_sixth(database):
    queue = _queue(database, "cron-forms")
    queue.schedule(Tick, cron="0 * * * *")
    queue.schedule(Tick, cron="30 4 * * * 15")
    assert [d.timing.cron for d in queue.declared] == [
        "0 * * * *",
        "30 4 * * * 15",
    ]
    with pytest.raises(ValueError, match="malformed"):
        queue.schedule(Tick, cron="not cron", name="bad")


def test_args_bind_to_the_tasks_parameters_by_position(database):
    queue = _queue(database, "args")
    queue.schedule(Pair, every_seconds=60, args=("a", 2), kwargs={"z": 1}, name="pair")
    assert dict(queue.declared[0].kwargs) == {"first": "a", "second": 2, "z": 1}
    with pytest.raises(TypeError, match="do not fit"):
        queue.schedule(Pair, every_seconds=60, args=("a", 2, 3), name="too-many")
    with pytest.raises(TypeError, match="do not fit"):
        queue.schedule(
            Pair, every_seconds=60, args=("a",), kwargs={"first": "b"}, name="twice"
        )
    with pytest.raises(TypeError, match="takes no name"):
        queue.schedule(spread, every_seconds=60, args=(1, 2), name="varargs")
    # A positional-only parameter is no job at all: the registry refuses the
    # function by name before any argument is bound.
    with pytest.raises(TypeError, match="positional-only"):
        queue.schedule(positional, every_seconds=60, args=(1,), name="positional-only")


def _queue(database, name: str, **kw) -> JobQueue:
    return JobQueue(database, name=name, workers=1, poll_interval_seconds=0.1, **kw)


async def _row(database, name: str):
    return await database.query_one("SELECT * FROM jorb_schedule WHERE name = $1", name)


async def test_sync_creates_leaves_updates_and_respects_the_operator(
    database, unique_queue
):
    queue = _queue(database, unique_queue)
    name = queue.schedule(Tick, every_seconds=300, kwargs={"label": "a"})
    assert name == f"{HERE}.Tick@every 300s"

    report = await queue.sync_schedules()
    row = await _row(database, name)
    assert report.created == (name,)
    assert row["job_name"] == f"{HERE}.Tick" and row["queue"] == unique_queue
    assert row["cron"] is None and row["every_seconds"] == 300.0
    assert row["anchor"] == EPOCH_ANCHOR and row["kwargs"] == {"label": "a"}
    assert (row["next_run_at"] - EPOCH_ANCHOR).total_seconds() % 300 == 0, (
        "the first tick is the anchor plus a whole number of intervals"
    )

    again = await queue.sync_schedules()
    assert again.unchanged == (name,) and not again.created and not again.updated

    # an operator pauses it; the code changes its arguments
    await database.execute(
        "UPDATE jorb_schedule SET enabled = false WHERE name = $1", name
    )
    changed = _queue(database, unique_queue)
    changed.schedule(Tick, every_seconds=300, kwargs={"label": "b"}, name=name)
    report = await changed.sync_schedules()
    row = await _row(database, name)
    assert report.updated == (name,)
    assert row["kwargs"] == {"label": "b"}
    assert row["enabled"] is False, "a sync never re-enables a disabled schedule"

    # an operator's own schedule is not the code's to touch
    await database.execute(
        "INSERT INTO jorb_schedule (name, job_name, cron, queue, next_run_at) "
        "VALUES ($1, $2, '0 3 * * *', $3, now() + interval '1 day')",
        f"{unique_queue}:operator",
        f"{HERE}.Tick",
        unique_queue,
    )
    await changed.sync_schedules()
    operator = await _row(database, f"{unique_queue}:operator")
    assert operator["cron"] == "0 3 * * *"


def _insert_and_hold(
    url: str, name: str, queue: str, inserted: threading.Event
) -> None:
    """Another writer of the same schedule name -- a replica booting beside
    this one, or an operator's ``schedules add`` -- on a thread and loop of its
    own: INSERT the row inside a transaction and commit only once another
    backend is waiting on it (the sync's own INSERT, blocked on the unique
    name) -- a condition read from PostgreSQL, never a delay."""

    async def run() -> None:
        other = await pjdb.open_database(url, min_size=1, max_size=2)
        try:
            async with other.transaction():
                await other.execute(
                    "INSERT INTO jorb_schedule (name, job_name, cron, queue, "
                    "next_run_at) VALUES ($1, $2, '0 3 * * *', $3, "
                    "now() + interval '1 day')",
                    name,
                    f"{HERE}.Tick",
                    queue,
                )
                inserted.set()
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    waiting = await other.query_val(
                        "SELECT count(*) FROM pg_stat_activity "
                        "WHERE pg_backend_pid() = ANY(pg_blocking_pids(pid))"
                    )
                    if waiting:
                        break
                    await asyncio.sleep(0.02)
        finally:
            await other.disconnect()

    asyncio.run(run())


async def test_a_sync_that_loses_the_name_to_another_writer_compares_instead(
    database, installed_schema, unique_queue
):
    """Two replicas booting together both read the schedule as absent; the
    second one's INSERT used to raise ScheduleNameTaken out of the queue's
    startup, and that replica failed to start. The lost race is now the row
    the other wrote, read and brought to this declaration."""
    queue = _queue(database, unique_queue)
    name = queue.schedule(Tick, every_seconds=300, kwargs={"label": "mine"})
    inserted = threading.Event()
    holder = asyncio.create_task(
        asyncio.to_thread(
            _insert_and_hold, installed_schema, name, unique_queue, inserted
        )
    )
    assert await asyncio.to_thread(inserted.wait, 30), "the other writer inserted"
    report = await queue.sync_schedules()
    await holder
    assert report.updated == (name,) and not report.created
    row = await _row(database, name)
    assert row["every_seconds"] == 300.0 and row["cron"] is None
    assert row["kwargs"] == {"label": "mine"}


async def test_replicas_syncing_the_same_declarations_together_all_start(
    database, installed_schema, unique_queue
):
    """Every replica syncs every declaration at boot: one creates each, the
    rest find it as declared."""
    replicas = [
        await pjdb.open_database(installed_schema, min_size=1, max_size=2)
        for _ in range(4)
    ]
    try:
        queues = [_queue(replica, unique_queue) for replica in replicas]
        for q in queues:
            q.schedule(Tick, every_seconds=600, kwargs={"label": "fleet"})
        reports = await asyncio.gather(*(q.sync_schedules() for q in queues))
    finally:
        for replica in replicas:
            await replica.disconnect()
    assert sum(len(r.created) for r in reports) == 1
    assert sum(len(r.unchanged) for r in reports) == len(replicas) - 1


async def test_a_declaration_moving_between_cron_and_interval_is_synced_in_place(
    database, unique_queue
):
    """The same name declared as a cron, then as an interval, then as a cron
    again: one row, its timing switched each time (the other form cleared,
    next_run_at recomputed on the database clock) -- the CHECK that a row has
    exactly one timing holds throughout."""
    name = f"{unique_queue}:moving"
    first = _queue(database, unique_queue)
    first.schedule(Tick, cron="0 3 * * *", name=name)
    await first.sync_schedules()
    cron_row = await _row(database, name)

    second = _queue(database, unique_queue)
    second.schedule(Tick, every_seconds=90, name=name)
    assert (await second.sync_schedules()).updated == (name,)
    interval_row = await _row(database, name)
    assert interval_row["id"] == cron_row["id"]
    assert interval_row["cron"] is None
    assert interval_row["every_seconds"] == 90.0
    assert interval_row["anchor"] == EPOCH_ANCHOR
    assert (interval_row["next_run_at"] - EPOCH_ANCHOR).total_seconds() % 90 == 0

    third = _queue(database, unique_queue)
    third.schedule(Tick, cron="0 3 * * *", name=name)
    assert (await third.sync_schedules()).updated == (name,)
    back = await _row(database, name)
    assert back["cron"] == "0 3 * * *"
    assert back["every_seconds"] is None and back["anchor"] is None


async def tidy() -> int:
    return 0


def test_a_schedule_fires_a_job_or_an_async_function(database):
    queue = _queue(database, "targets")
    name = queue.schedule(tidy, every_seconds=3600)
    assert name == f"{HERE}.tidy@every 3600s"
    assert queue.declared[0].job_name == f"{HERE}.tidy"

    def not_async() -> int:
        return 0

    with pytest.raises(TypeError, match="async function"):
        queue.schedule(not_async, every_seconds=3600)


@job(name="declared_schedule_named_job")
class NamedTick(Job):
    """A job with a stable name: its rows and its schedules carry the name."""

    def task(self) -> str:
        return "named"


async def test_a_job_with_a_stable_name_is_scheduled_by_that_name(
    database, unique_queue
):
    """A schedule for a job declared ``@job(name=...)`` carries the name, as
    its rows do -- the schedule writers accept a name a class in this process
    declared beside a dotted path (they refused it: a declared schedule of a
    named job could not sync), and still refuse a bare name no class
    declared, and what is neither."""
    queue = _queue(database, unique_queue, scheduler_interval_seconds=None)
    name = queue.schedule(NamedTick, every_seconds=3600, name=f"{unique_queue}:named")
    assert queue.declared[0].job_name == "declared_schedule_named_job"
    report = await queue.sync_schedules()
    assert report.created == (name,)
    assert (await _row(database, name))["job_name"] == "declared_schedule_named_job"
    job_id = await queue.fire_schedule(name)
    assert (
        await database.query_val("SELECT job_name FROM jorb WHERE id = $1", job_id)
        == "declared_schedule_named_job"
    )

    api = AdminAPI(database)
    created = await api.create_schedule(
        ScheduleSpec(
            name=f"{unique_queue}:by-hand",
            job_name="declared_schedule_named_job",
            every_seconds=600,
            queue=unique_queue,
        ),
        created_by=SYSTEM_ACTOR,
    )
    assert created["job_name"] == "declared_schedule_named_job"
    # a bare name no class in this process declared is refused like junk
    for junk in ("no_class_declares_this", "", "has space", "a/b", "x" * 300, "a..b"):
        with pytest.raises(ValueError, match="invalid job_name"):
            await api.create_schedule(
                ScheduleSpec(
                    name=f"{unique_queue}:junk", job_name=junk, every_seconds=600
                ),
                created_by=SYSTEM_ACTOR,
            )


def test_a_schedule_is_declared_once_with_one_timing(database):
    queue = _queue(database, "declare-once")
    queue.schedule(Tick, cron="0 * * * *")
    with pytest.raises(ValueError, match="already declared"):
        queue.schedule(Tick, cron="0 * * * *")
    with pytest.raises(ValueError, match="exactly one"):
        queue.schedule(Tick, cron="0 * * * *", every_seconds=3600, name="both")


async def test_run_now_fires_now_and_refuses_disabled_or_unknown(
    database, installed_schema, unique_queue
):
    queue = _queue(database, unique_queue)
    name = queue.schedule(Tick, cron="0 3 * * *", name=f"{unique_queue}:nightly")
    await queue.sync_schedules()
    api = AdminAPI(database)
    row = await _row(database, name)
    fired = await api.run_schedule_now(row["name"])
    assert fired["name"] == row["name"]
    assert (
        await database.query_val(
            "SELECT schedule_id FROM jorb WHERE id = $1", fired["job_id"]
        )
        == row["id"]
    )

    await api.disable_schedule(row["name"])
    with pytest.raises(ValueError, match="disabled"):
        await api.run_schedule_now(row["name"])
    with pytest.raises(ScheduleNotFound):
        await api.run_schedule_now(f"{row['name']}:no-such-schedule")


async def test_fire_schedule_runs_the_queues_own_only(
    database, installed_schema, unique_queue
):
    queue = _queue(database, unique_queue, scheduler_interval_seconds=None)
    name = queue.schedule(Tick, cron="0 3 * * *", kwargs={"label": "now"})
    other = _queue(database, f"{unique_queue}-other", scheduler_interval_seconds=None)
    await queue.sync_schedules()
    queue.start()
    try:
        job_id = await queue.fire_schedule(name)
        assert await queue.client.wait_for_result(job_id, timeout=20) == "tick now"
        row = await _row(database, name)
        assert row["next_run_at"] > await database.query_val("SELECT now()"), (
            "fired, then moved on to its following tick"
        )
        with pytest.raises(LookupError, match="no schedule"):
            await other.fire_schedule(name)
    finally:
        await asyncio.to_thread(queue.stop, 10)


def _hold_and_fire(
    url: str, schedule_id: int, queue: str, locked: threading.Event
) -> int:
    """Another scheduler, on a thread and loop of its own: lock the schedule's
    row, fire its job inside that transaction, and commit only once another
    backend is waiting on that lock (fire_schedule's UPDATE) -- a condition
    read from PostgreSQL, never a delay."""

    async def run() -> int:
        other = await pjdb.open_database(url, min_size=1, max_size=2)
        try:
            async with other.transaction():
                await other.query_val(
                    "SELECT id FROM jorb_schedule WHERE id = $1 FOR UPDATE",
                    schedule_id,
                )
                statement, params = enqueue_statement(
                    JobClient.build_enqueue_row(
                        f"{HERE}.Tick",
                        queue=queue,
                        schedule_id=schedule_id,
                        job_kwargs={"label": "theirs"},
                    )
                )
                theirs = int(await other.query_val(statement, *params))
                locked.set()
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    waiting = await other.query_val(
                        "SELECT count(*) FROM pg_stat_activity "
                        "WHERE pg_backend_pid() = ANY(pg_blocking_pids(pid))"
                    )
                    if waiting:
                        break
                    await asyncio.sleep(0.02)
            return theirs
        finally:
            await other.disconnect()

    return asyncio.run(run())


async def test_fire_schedule_waits_for_a_concurrent_firing_and_returns_its_job(
    database, installed_schema, unique_queue
):
    """Another scheduler holds the schedule row mid-firing: fire_schedule
    waits for it and answers with the job it made -- never "fired no job"
    because its own pass skipped the locked row."""
    queue = _queue(database, unique_queue, scheduler_interval_seconds=None)
    name = queue.schedule(Tick, cron="0 3 * * *", kwargs={"label": "theirs"})
    await queue.sync_schedules()
    schedule_id = int((await _row(database, name))["id"])
    locked = threading.Event()
    holder = asyncio.create_task(
        asyncio.to_thread(
            _hold_and_fire, installed_schema, schedule_id, unique_queue, locked
        )
    )
    assert await asyncio.to_thread(locked.wait, 30), "the other firing took the row"
    ours = await queue.fire_schedule(name)
    theirs = await holder
    assert ours == theirs


async def test_fire_schedule_yields_to_the_job_already_in_flight(
    database, installed_schema, unique_queue
):
    """A schedule running one job at a time, with its job still queued (no
    worker here): firing it now answers with that job, not an error."""
    queue = _queue(database, unique_queue, scheduler_interval_seconds=None)
    name = queue.schedule(Tick, cron="0 3 * * *")
    await queue.sync_schedules()
    first = await queue.fire_schedule(name)
    again = await queue.fire_schedule(name)
    assert again == first
    count = await database.query_val(
        "SELECT count(*) FROM jorb WHERE schedule_id = $1",
        int((await _row(database, name))["id"]),
    )
    assert count == 1


async def _make_due(database, name: str) -> None:
    await database.execute(
        "UPDATE jorb_schedule SET next_run_at = now() - interval '1 second' "
        "WHERE name = $1",
        name,
    )


async def _fired(database, job_name: str, timeout: float = 20.0) -> int:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job_id = await database.query_val(
            "SELECT id FROM jorb WHERE job_name = $1 ORDER BY id DESC LIMIT 1",
            job_name,
        )
        if job_id is not None:
            return int(job_id)
        await asyncio.sleep(0.1)
    raise AssertionError(f"no {job_name} job was fired within {timeout}s")


async def test_a_due_declared_schedule_fires_and_runs(
    database, installed_schema, unique_queue
):
    # a short scheduler pass for the test
    queue = JobQueue(
        database,
        name=unique_queue,
        workers=1,
        poll_interval_seconds=0.1,
        scheduler_interval_seconds=0.2,
    )
    name = queue.schedule(Tick, every_seconds=60, kwargs={"label": "due"})
    await queue.sync_schedules()
    await _make_due(database, name)
    queue.start()
    try:
        job_id = await _fired(database, f"{HERE}.Tick")
        row = await wait_for_job_state(database, job_id, ("finished",))
        assert row["result"] == "tick due"
    finally:
        await asyncio.to_thread(queue.stop, 10)


async def test_a_schedule_fires_while_every_worker_is_busy(
    database, installed_schema, unique_queue
):
    queue = JobQueue(
        database,
        name=unique_queue,
        workers=1,
        poll_interval_seconds=0.1,
        scheduler_interval_seconds=0.2,
    )
    name = queue.schedule(Tick, every_seconds=60, name=f"{unique_queue}:busy")
    await queue.sync_schedules()
    queue.start()
    try:
        held = await queue.enqueue(Hold, tenant=None, seconds=6)
        await wait_for_job_state(database, held, ("running",))
        await _make_due(database, name)
        fired = await _fired(database, f"{HERE}.Tick", timeout=5.0)
        state = await database.query_val("SELECT state FROM jorb WHERE id = $1", held)
        assert state == "running", "the schedule fired while the one worker was busy"
        assert fired != held
    finally:
        await asyncio.to_thread(queue.stop, 15)
