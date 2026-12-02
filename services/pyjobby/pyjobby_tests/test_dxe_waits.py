"""Waiting without a worker: parked DXE waits, and sensors.

- a parked wait (``wait_message``, ``wait_event``, ``wait_jobs``,
  ``wait_dag_run``) leaves its attempt for 'waiting' with what it waits on in
  its own columns, holding no worker, and the WRITER of that thing -- the
  mailbox insert, the event publish, a job's terminal transition, a run's
  outcome -- moves it back to 'queued' in its own transaction (rolled back
  with it); a message of another topic wakes nothing;
- the woken job replays to its wait and answers it from what is there,
  consuming a message and recording it in one statement: a spurious wake
  parks it again and two messages are consumed exactly once each;
- a wait's timeout is measured from the first time its call site ran
  (checkpointed), answered when the monitor's sweep queues the parked row
  past it, raised as ``WaitTimedOut`` at the same call site on every replay,
  and a message sent after it is the next wait's;
- the park and the wake meet on one advisory lock on the thing waited on: a
  send that commits while the job is parking wakes it through the park's
  re-check, and a send during a park not yet committed waits for it and then
  wakes it -- held open on the lock itself, not on sleeps;
- an edge two commits raced past is caught by the monitor's level sweep,
  which ``hyper jobs doctor`` reports when nobody runs it; ``jobs why``
  names what a parked job waits on;
- a parked DAG node is the wait's to wake, never its run's gate; a requeue
  clears a parked wait;
- a wait naming a job that does not exist is refused by name;
- a Sensor pokes on its interval holding no worker between pokes (each poke
  a step), finishes with the value its condition gave, and on its timeout
  dead-letters once (``fail``) or ends skipped (``skip``) -- a DAG node's
  downstream following its trigger rules; its arguments are its poke's.
"""

from __future__ import annotations

import asyncio
import time

import pytest
from hyperdjango.audit import SYSTEM_ACTOR
from hyperdjango.jobs import (
    Job,
    Sensor,
    SensorResult,
    SensorTimeout,
    WaitTimedOut,
    dag,
    job,
)
from hyperdjango.jobs import db as pjdb
from hyperdjango.jobs.admin_api import AdminAPI
from hyperdjango.jobs.client import JobClient
from hyperdjango.jobs.dxe import ParkedOnWait, wake_lock_text
from hyperdjango.jobs.monitor import sweep_parked_waits
from hyperdjango.jobs.pj import STMTS
from hyperdjango.jobs.procs import wait_until
from hyperdjango.jobs.queue import JobQueue
from hyperdjango.locks import advisory_key_sql

from pyjobby_tests.conftest import wait_for_job_state
from pyjobby_tests.utils.cli import doctor_findings, run_doctor
from pyjobby_tests.utils.dxe import bound_job

#: How long a job may take on the test's worker before the test calls it stuck.
JOB_TIMEOUT_SECONDS = 30.0

# =============================================================================
# The jobs
# =============================================================================


@job(name="twait_message")
class WaitsForMessage(Job):
    """One message on topic ``go``, or the timeout's marker."""

    async def task(self, patience_seconds: float | None = 600.0) -> object:
        try:
            return {
                "got": await self.wait_message("go", timeout_seconds=patience_seconds)
            }
        except WaitTimedOut as expired:
            return {"timed_out": expired.what}


@job(name="twait_two_messages")
class WaitsForTwoMessages(Job):
    """Two messages, one wait each."""

    async def task(self) -> list:
        first = await self.wait_message(timeout_seconds=600)
        second = await self.wait_message(timeout_seconds=600)
        return [first, second]


@job(name="twait_publisher")
class Publisher(Job):
    """Waits for a message, then publishes it as event ``ready``."""

    async def task(self) -> None:
        value = await self.wait_message("go", timeout_seconds=600)
        await self.set_event("ready", value)


@job(name="twait_event")
class WaitsForEvent(Job):
    async def task(self, publisher: int) -> object:
        return await self.wait_event(publisher, "ready", timeout_seconds=600)


@job(name="twait_jobs")
class WaitsForJobs(Job):
    async def task(self, ids: list[int]) -> dict:
        states = await self.wait_jobs(ids, timeout_seconds=600)
        return {str(job_id): state.value for job_id, state in states.items()}


@job(name="twait_dag_run")
class WaitsForDagRun(Job):
    async def task(self, awaited: int) -> str:
        return (await self.wait_dag_run(awaited, timeout_seconds=600)).value


@job(name="twait_held")
async def held() -> int:
    """A node no worker on the test's queue runs (it names another queue)."""
    return 1


#: What each sensor's pokes saw, by sensor: the condition is "poked N times".
_POKES: dict[str, int] = {}


@job(name="twait_sensor_counts")
class CountingSensor(Sensor):
    """Holds on its third poke, answering how many it took."""

    poke_interval_seconds = 0.2

    async def poke(self, label: str) -> bool | SensorResult:
        _POKES[label] = _POKES.get(label, 0) + 1
        return SensorResult(done=_POKES[label] >= 3, value=_POKES[label])


@job(name="twait_sensor_never_fails")
class NeverFails(Sensor):
    """Never holds; fails when its one-second timeout passes."""

    poke_interval_seconds = 0.2
    timeout_seconds = 1

    def poke(self) -> bool:
        return False


@job(name="twait_sensor_never_skips")
class NeverSkips(Sensor):
    """Never holds; ends skipped when its one-second timeout passes."""

    poke_interval_seconds = 0.2
    timeout_seconds = 1
    on_timeout = SensorTimeout.SKIP

    def poke(self) -> bool:
        return False


@job(name="twait_after")
async def after() -> str:
    return "ran"


@dag(name="twait.sensor_skip")
def sensor_skip() -> None:
    sensed = NeverSkips.node(node_name="sensed")
    sensed >> after.node(node_name="strict")
    sensed >> after.node(node_name="cleanup", trigger_rule="all_done")


@dag(name="twait.parked_node")
def parked_node() -> None:
    held.node(node_name="root", queue="twait_nobody") >> WaitsForMessage.node(
        node_name="waits"
    )


# =============================================================================
# Helpers
# =============================================================================


async def _row(database, job_id: int) -> dict:
    return await database.query_one("SELECT * FROM jorb WHERE id = $1", job_id)


async def _parked(database, job_id: int) -> dict:
    """The job once it is parked on a wait (the worker's attempt is over)."""
    deadline = time.monotonic() + JOB_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        row = await _row(database, job_id)
        if row["state"] == "waiting" and row["wake_on"] is not None:
            return row
        await asyncio.sleep(0.05)
    raise AssertionError(f"job {job_id} never parked: {await _row(database, job_id)}")


async def _parked_after(database, job_id: int, steps: list[str]) -> dict:
    """The job once it is parked with exactly ``steps`` recorded: parked at
    the call site after them."""
    deadline = time.monotonic() + JOB_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        row = await _row(database, job_id)
        if (
            row["state"] == "waiting"
            and row["wake_on"] is not None
            and await _steps(database, job_id) == steps
        ):
            return row
        await asyncio.sleep(0.05)
    raise AssertionError(
        f"job {job_id} never parked after {steps}: {await _steps(database, job_id)}"
    )


async def _park_by_hand(
    database, *, wake_on: str, target: int | None = None, key: str | None = None
) -> int:
    """A job row parked as a wait leaves one -- on a queue no worker runs, so
    only a wake moves it."""
    return await database.query_val(
        "INSERT INTO jorb (queue, job_name, state, wake_on, wake_target, wake_key, "
        "wake_at, attempts) VALUES ('twait_nobody', 'twait_message', 'waiting', $1, "
        "$2, $3, now() + interval '1 hour', 1) RETURNING id",
        wake_on,
        target,
        key,
    )


async def _steps(database, job_id: int) -> list[str]:
    rows = await database.query(
        "SELECT name FROM jorb_step WHERE job_id = $1 ORDER BY step_seq", job_id
    )
    return [row["name"] for row in rows]


# =============================================================================
# The writer wakes it
# =============================================================================


async def test_a_parked_message_wait_holds_no_worker_and_the_send_wakes_it(
    database, unique_queue, live_worker, job_client
):
    worker = await live_worker()
    job_id = await WaitsForMessage.enqueue(job_client, queue=unique_queue)
    parked = await _parked(database, job_id)
    assert (parked["wake_on"], parked["wake_target"], parked["wake_key"]) == (
        "message",
        None,
        "go",
    )
    assert parked["wake_at"] is not None
    assert worker._current_job_id is None  # the attempt is over: no worker held
    await job_client.send_message(job_id, {"n": 7}, topic="go")
    assert await job_client.wait_for_result(job_id, timeout=JOB_TIMEOUT_SECONDS) == {
        "got": {"n": 7}
    }
    assert await _steps(database, job_id) == [
        "dxe.wait-deadline:message:go",
        "dxe.wait:message:go",
    ]


async def test_the_wake_is_the_writers_transaction(database, job_client):
    parked = await _park_by_hand(database, wake_on="message", key="go")
    async with database.transaction():
        await job_client.send_message(parked, "hello", topic="go")
        inside = await _row(database, parked)
        assert (inside["state"], inside["wake_on"]) == ("queued", None)
    assert (await _row(database, parked))["state"] == "queued"

    rolled = await _park_by_hand(database, wake_on="message", key="go")
    with pytest.raises(RuntimeError, match="undo the send"):
        async with database.transaction():
            await job_client.send_message(rolled, "hello", topic="go")
            raise RuntimeError("undo the send")
    still = await _row(database, rolled)
    assert (still["state"], still["wake_on"]) == ("waiting", "message")


async def test_a_message_of_another_topic_wakes_nothing(database, job_client):
    parked = await _park_by_hand(database, wake_on="message", key="go")
    await job_client.send_message(parked, "elsewhere", topic="other")
    assert (await _row(database, parked))["state"] == "waiting"
    any_topic = await _park_by_hand(database, wake_on="message")
    await job_client.send_message(any_topic, "anything", topic="other")
    assert (await _row(database, any_topic))["state"] == "queued"


async def test_a_spurious_wake_parks_again_and_each_message_is_consumed_once(
    database, unique_queue, live_worker, job_client
):
    await live_worker()
    job_id = await WaitsForTwoMessages.enqueue(job_client, queue=unique_queue)
    await _parked(database, job_id)
    await job_client.send_message(job_id, "first")
    # Parked again, on the second wait, with the first answered.
    second_wait = [
        "dxe.wait-deadline:message:*",
        "dxe.wait:message:*",
        "dxe.wait-deadline:message:*",
    ]
    await _parked_after(database, job_id, second_wait)
    # A wake with nothing to answer: the job replays, finds no message, parks.
    attempts = (await _row(database, job_id))["attempts"]
    await database.execute(
        "UPDATE jorb SET state = 'queued', run_at = now(), wake_on = NULL, "
        "wake_target = NULL, wake_key = NULL, wake_at = NULL WHERE id = $1",
        job_id,
    )
    reparked = await _parked_after(database, job_id, second_wait)
    assert reparked["attempts"] == attempts + 1
    await job_client.send_message(job_id, "second")
    assert await job_client.wait_for_result(job_id, timeout=JOB_TIMEOUT_SECONDS) == [
        "first",
        "second",
    ]
    consumed = await database.query_val(
        "SELECT count(*) FROM jorb_mailbox WHERE dest_job_id = $1 "
        "AND consumed_at IS NOT NULL",
        job_id,
    )
    assert consumed == 2


async def test_an_event_publish_wakes_the_job_parked_on_it(
    database, unique_queue, live_worker, job_client
):
    await live_worker()
    publisher = await Publisher.enqueue(job_client, queue=unique_queue)
    waiter = await WaitsForEvent.enqueue(
        job_client, queue=unique_queue, publisher=publisher
    )
    parked = await _parked(database, waiter)
    assert (parked["wake_on"], parked["wake_target"], parked["wake_key"]) == (
        "event",
        publisher,
        "ready",
    )
    await _parked(database, publisher)
    await job_client.send_message(publisher, {"v": [1, 2]}, topic="go")
    assert await job_client.wait_for_result(waiter, timeout=JOB_TIMEOUT_SECONDS) == {
        "v": [1, 2]
    }


async def test_jobs_ending_wake_the_job_waiting_on_all_of_them(
    database, unique_queue, live_worker, job_client
):
    await live_worker()
    first = await WaitsForMessage.enqueue(job_client, queue=unique_queue)
    second = await WaitsForMessage.enqueue(job_client, queue=unique_queue)
    waiter = await WaitsForJobs.enqueue(
        job_client, queue=unique_queue, ids=[first, second]
    )
    parked = await _parked(database, waiter)
    assert (parked["wake_on"], parked["wake_target"]) == ("job", first)
    assert (await _row(database, first))["awaited"] is True
    await _parked(database, first)
    await job_client.send_message(first, 1, topic="go")
    await wait_for_job_state(
        database, first, ("finished",), timeout=JOB_TIMEOUT_SECONDS
    )
    reparked = await _parked(database, waiter)
    while (await _row(database, waiter))["wake_target"] != second:
        await asyncio.sleep(0.05)
        reparked = await _row(database, waiter)
    assert reparked["wake_on"] == "job"
    await _parked(database, second)
    await job_client.send_message(second, 2, topic="go")
    assert await job_client.wait_for_result(waiter, timeout=JOB_TIMEOUT_SECONDS) == {
        str(first): "finished",
        str(second): "finished",
    }


async def test_a_run_reaching_its_outcome_wakes_the_job_waiting_on_it(
    database, unique_queue, live_worker, job_client
):
    queue = JobQueue(database, name=unique_queue, workers=1)
    queue.dag(parked_node)
    await queue.sync_dags()
    dag_id = (await queue.trigger(parked_node)).dag_id
    await live_worker()
    waiter = await WaitsForDagRun.enqueue(
        job_client, queue=unique_queue, awaited=dag_id
    )
    parked = await _parked(database, waiter)
    assert (parked["wake_on"], parked["wake_target"]) == ("dag_run", dag_id)
    jobs = {
        row["dag_node"]: row
        for row in await database.query("SELECT * FROM jorb WHERE dag_id = $1", dag_id)
    }
    # The run's root is on a queue nobody serves: cancel the run's jobs by
    # hand, which stores its outcome and wakes the waiter in that statement.
    await database.execute(
        "UPDATE jorb SET state = 'cancelled', finished_at = now() WHERE id = $1",
        jobs["root"]["id"],
    )
    assert await job_client.wait_for_result(waiter, timeout=JOB_TIMEOUT_SECONDS) == (
        "cancelled"
    )


async def test_a_wait_on_a_job_that_does_not_exist_is_refused_by_name(
    database, unique_queue, live_worker, job_client
):
    await live_worker()
    job_id = await WaitsForJobs.enqueue(
        job_client, queue=unique_queue, ids=[987654321], max_attempts=1
    )
    row = await wait_for_job_state(
        database, job_id, ("dead_lettered",), timeout=JOB_TIMEOUT_SECONDS
    )
    assert "names jobs [987654321], which do not exist" in row["error_message"]


# =============================================================================
# Timeouts, the level sweep, the doctor, jobs why
# =============================================================================


async def test_a_wait_times_out_at_the_same_call_site_and_leaves_the_message(
    database, unique_queue, live_worker, job_client
):
    await live_worker()
    job_id = await WaitsForMessage.enqueue(
        job_client, queue=unique_queue, patience_seconds=0.5
    )
    parked = await _parked(database, job_id)

    async def patience_spent() -> bool:
        return await database.query_val(
            "SELECT now() >= $1::timestamptz", parked["wake_at"]
        )

    await wait_until(
        patience_spent,
        timeout=JOB_TIMEOUT_SECONDS,
        interval=0.05,
        what=f"the database clock passed job {job_id}'s wake_at",
    )
    assert await sweep_parked_waits(database) == 1
    assert await job_client.wait_for_result(job_id, timeout=JOB_TIMEOUT_SECONDS) == {
        "timed_out": "message:go"
    }
    answer = await database.query_val(
        "SELECT output FROM jorb_step WHERE job_id = $1 AND name = $2",
        job_id,
        "dxe.wait:message:go",
    )
    assert answer == {"timed_out": True}
    # A message sent after the timeout is not this wait's: it stays unread.
    await job_client.send_message(job_id, "late", topic="go")
    assert (
        await database.query_val(
            "SELECT count(*) FROM jorb_mailbox WHERE dest_job_id = $1 "
            "AND consumed_at IS NULL",
            job_id,
        )
        == 1
    )


async def test_an_edge_two_commits_raced_past_is_the_sweeps_and_the_doctors(
    database, database_url, job_client
):
    # The message is there before the row parks: the send's wake found nothing
    # parked, exactly as when the two commits race.
    target = await database.query_val(
        "INSERT INTO jorb (queue, job_name, state) VALUES ('twait_nobody', "
        "'twait_message', 'running') RETURNING id"
    )
    await job_client.send_message(target, "early", topic="go")
    await database.execute(
        "UPDATE jorb SET state = 'waiting', wake_on = 'message', wake_key = 'go', "
        "wake_at = now() + interval '1 hour', updated_at = now() - interval '1 hour' "
        "WHERE id = $1",
        target,
    )
    findings = doctor_findings((await run_doctor(database_url)).stdout)
    assert findings["parked_waits"].status == "WARN"
    assert "1 already answered" in findings["parked_waits"].message
    assert await sweep_parked_waits(database) == 1
    woken = await _row(database, target)
    assert (woken["state"], woken["wake_on"], woken["wake_at"]) == (
        "queued",
        None,
        None,
    )
    findings = doctor_findings((await run_doctor(database_url)).stdout)
    assert findings["parked_waits"].status == "PASS"


async def test_jobs_why_names_what_a_parked_job_waits_on(database):
    parked = await _park_by_hand(database, wake_on="event", target=42, key="ready")
    answer = await AdminAPI(database).explain_job(parked)
    assert answer["reason"] == "waiting_parked"
    assert "event 'ready' of job 42" in answer["summary"]
    assert answer["details"]["wake_on"] == "event"


# =============================================================================
# DAG nodes and requeues
# =============================================================================


async def test_a_parked_dag_node_is_its_waits_never_its_gates(database, unique_queue):
    queue = JobQueue(database, name=unique_queue, workers=1)
    queue.dag(parked_node)
    await queue.sync_dags()
    dag_id = (await queue.trigger(parked_node)).dag_id
    jobs = {
        row["dag_node"]: row
        for row in await database.query("SELECT * FROM jorb WHERE dag_id = $1", dag_id)
    }
    await database.execute(
        "UPDATE jorb SET state = 'finished', finished_at = now() WHERE id = $1",
        jobs["root"]["id"],
    )
    waits = jobs["waits"]["id"]
    assert (await _row(database, waits))["state"] == "queued"
    # The node runs and parks on its message (written as the park writes it).
    await database.execute(
        "UPDATE jorb SET state = 'waiting', wake_on = 'message', wake_key = 'go', "
        "wake_at = now() + interval '1 hour' WHERE id = $1",
        waits,
    )
    verdict = await database.query_val(
        "SELECT verdict FROM jorb_dag_node_verdict WHERE id = $1", waits
    )
    assert verdict == "parked"
    await database.query_val("SELECT jorb_release_dag($1)", dag_id)
    assert (await _row(database, waits))["state"] == "waiting"
    # A cancel and a retry: the requeue clears the wait, and the gate releases
    # the node again.
    await database.execute(
        "UPDATE jorb SET state = 'cancelled', finished_at = now() WHERE id = $1", waits
    )
    await AdminAPI(database).retry_job(waits, actor=SYSTEM_ACTOR)
    retried = await _row(database, waits)
    assert (retried["state"], retried["wake_on"], retried["wake_at"]) == (
        "queued",
        None,
        None,
    )


# =============================================================================
# Sensors
# =============================================================================


async def test_a_sensor_pokes_on_its_interval_and_finishes_with_its_value(
    database, unique_queue, live_worker, job_client
):
    await live_worker()
    job_id = await CountingSensor.enqueue(job_client, queue=unique_queue, label="a")
    assert await job_client.wait_for_result(job_id, timeout=JOB_TIMEOUT_SECONDS) == 3
    assert await _steps(database, job_id) == [
        "sensor.start",
        "sensor.poke",
        "dxe.sleep",
        "sensor.poke",
        "dxe.sleep",
        "sensor.poke",
    ]
    row = await _row(database, job_id)
    # Each sleep ended an attempt: a worker held it for one poke at a time.
    assert row["attempts"] == 3
    assert row["error_count"] == 0


async def test_a_sensor_that_times_out_fails_once_by_name(
    database, unique_queue, live_worker, job_client
):
    await live_worker()
    job_id = await NeverFails.enqueue(job_client, queue=unique_queue)
    row = await wait_for_job_state(
        database, job_id, ("dead_lettered",), timeout=JOB_TIMEOUT_SECONDS
    )
    assert "did not hold within its timeout_seconds of 1" in row["error_message"]
    assert row["error_count"] == 1


async def test_a_sensor_that_skips_on_timeout_skips_its_strict_downstream(
    database, unique_queue, live_worker, job_client
):
    queue = JobQueue(database, name=unique_queue, workers=1)
    queue.dag(sensor_skip)
    await queue.sync_dags()
    await live_worker()
    dag_id = (await queue.trigger(sensor_skip)).dag_id
    assert await job_client.wait_for_dag(dag_id, timeout=JOB_TIMEOUT_SECONDS)
    states = {
        row["dag_node"]: (row["state"], row["result"])
        for row in await database.query("SELECT * FROM jorb WHERE dag_id = $1", dag_id)
    }
    assert states == {
        "sensed": ("skipped", None),
        "strict": ("skipped", None),
        "cleanup": ("finished", "ran"),
    }


def test_a_sensors_arguments_are_its_pokes():
    with pytest.raises(TypeError, match=r"unknown parameters \['lable'\]"):

        @dag(name="twait.sensor_typo")
        def typo() -> None:
            CountingSensor.node(lable="x")

    with pytest.raises(TypeError, match=r"missing required parameters \['label'\]"):

        @dag(name="twait.sensor_missing")
        def missing() -> None:
            CountingSensor.node()


def test_a_sensors_interval_is_refused_when_it_is_not_one():
    with pytest.raises(ValueError, match="poke_interval_seconds is a number above 0"):

        class Never(Sensor):
            poke_interval_seconds = 0

            def poke(self) -> bool:
                return False


def test_a_wait_timeout_is_refused_when_it_is_not_one():
    probe = WaitsForMessage(s=None, job={"id": 1, "run_epoch": 0})
    with pytest.raises(ValueError, match="takes timeout_seconds above 0"):
        asyncio.run(probe.wait_message(timeout_seconds=0))


# =============================================================================
# The park and the wake meet on one lock: neither ordering loses the wake
# =============================================================================


async def _blocked_on_wake_lock(database, text: str, mode: str) -> None:
    """Return once a backend is WAITING for the park/wake lock named ``text``
    in ``mode`` (``ExclusiveLock``: a parker; ``ShareLock``: a writer) -- the
    instant the race is held open, read from pg_locks rather than slept on."""
    key = await database.query_val(f"SELECT {advisory_key_sql('$1')}", text)
    deadline = time.monotonic() + JOB_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        waiting = await database.query_val(
            "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' "
            "AND NOT granted AND mode = $2 AND objsubid = 1 "
            "AND classid = (($1::bigint >> 32) & 4294967295)::oid "
            "AND objid = ($1::bigint & 4294967295)::oid",
            key,
            mode,
        )
        if waiting:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"nothing ever waited for {mode} on {text}")


async def _running_job(database) -> dict:
    return await database.query_one(
        "INSERT INTO jorb (queue, job_name, state, run_epoch, attempts) VALUES "
        "('twait_nobody', 'twait_message', 'running', 1, 1) RETURNING *"
    )


async def test_a_send_committing_during_the_park_wakes_it_through_the_parks_recheck(
    database, database_url
):
    """The writer first: a message is inserted (its wake finds nothing parked)
    and its transaction is still open when the job parks. The park waits on
    the lock the send holds, and its re-check -- after the send's commit --
    finds the message and wakes the job itself. The parker runs on a thread
    of its own: its statement blocks, and the test's loop must stay free to
    see it blocked and commit the send."""
    row = await _running_job(database)

    async def park() -> None:
        own = await pjdb.open_database(database_url, min_size=1, max_size=2)
        try:
            waiter = await bound_job(own, row, cls=WaitsForMessage)
            with pytest.raises(ParkedOnWait):
                await waiter.wait_message("go", timeout_seconds=None)
        finally:
            await own.disconnect()

    sender = await pjdb.open_database(database_url, min_size=1, max_size=2)
    try:
        async with sender.transaction():
            await sender.execute(
                "INSERT INTO jorb_mailbox (dest_job_id, topic, message) "
                "VALUES ($1, 'go', '1'::jsonb)",
                row["id"],
            )
            parking = asyncio.create_task(asyncio.to_thread(asyncio.run, park()))
            await _blocked_on_wake_lock(
                database,
                wake_lock_text("message", row["id"], None, None),
                "ExclusiveLock",
            )
        await parking
    finally:
        await sender.disconnect()
    woken = await _row(database, row["id"])
    assert (woken["state"], woken["wake_on"]) == ("queued", None)


async def test_a_send_during_an_uncommitted_park_waits_for_it_then_wakes_it(
    database, database_url
):
    """The parker first: the job has parked (lock held, row 'waiting') and not
    committed when a message is sent. The send's wake waits on the lock the
    park holds, and after the park's commit finds the row parked and moves
    it -- where it used to read the row as running and wake nothing. The
    sender runs on a thread of its own, for the reason the test above says."""
    row = await _running_job(database)
    lock = wake_lock_text("message", row["id"], None, None)

    async def send() -> None:
        own = await pjdb.open_database(database_url, min_size=1, max_size=2)
        try:
            await JobClient(own).send_message(row["id"], {"n": 1}, topic="go")
        finally:
            await own.disconnect()

    parker = await pjdb.open_database(database_url, min_size=1, max_size=2)
    try:
        async with parker.transaction():
            await parker.query_val(STMTS["park-lock"], lock)
            assert await parker.query_one(
                STMTS["park"], row["id"], 1, "message", None, "go", None
            )
            sending = asyncio.create_task(asyncio.to_thread(asyncio.run, send()))
            await _blocked_on_wake_lock(database, lock, "ShareLock")
        await sending
    finally:
        await parker.disconnect()
    woken = await _row(database, row["id"])
    assert (woken["state"], woken["wake_on"]) == ("queued", None)
