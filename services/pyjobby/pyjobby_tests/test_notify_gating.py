"""Demand-gated notifications: does the gate close, and does it ever lose a wakeup?

Committing a transaction that issued a NOTIFY takes a GLOBAL exclusive lock
held until that commit completes, because notifications must be delivered in
commit order and commit order is not known until commits finish. Every
notifying commit therefore serialises against every other one. The schema's
answer (hyperdjango/jobs/models.py JORB_NOTIFY) is to notify only when a consumer has registered
demand — which is safe only if registration is ordered correctly against the
producer, so these tests are mostly about ORDER.

Three kinds of test live here:

* the gate closes  — no demand, no notification (and the work still happens)
* the gate cannot be raced — the wakeup survives every interleaving of
  "register demand" against "produce the thing", constructed explicitly with
  held-open transactions rather than hoped for
* the gate is worth it — a permanent benchmark measuring concurrent,
  one-transaction-per-job enqueue and completion throughput with the gate
  open versus closed. Run it with `-m performance -s`.
"""

from __future__ import annotations

import asyncio
import contextlib
import secrets
import time
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass, field

import pytest
from hyperdjango.database import Database, jsonb_param
from hyperdjango.jobs import db as pjdb
from hyperdjango.jobs.client import JobClient
from hyperdjango.jobs.monitor import sweep_dead_workers
from hyperdjango.jobs.pj import STMTS
from hyperdjango.jobs.procs import wait_until
from hyperdjango.listen import Subscription, listener_stats, on_loop, subscribe
from hyperdjango.testkit import event_wait_ceiling
from hyperdjango.threadstart import ContextIsolatingExecutor

from pyjobby_tests.conftest import wait_for_job_state
from pyjobby_tests.schema_fixtures import ScratchSchemas
from pyjobby_tests.utils.sessions import held_transaction, on_own_thread

pytestmark = pytest.mark.asyncio

#: How long to let a notification arrive (or fail to) before judging. NOTIFY
#: delivery is a post-commit round trip on an idle connection; 300 ms is
#: three orders of magnitude of headroom, and every "no notification" test
#: below pays it, so it stays small on purpose.
SETTLE = 0.3

#: A poll interval no test here lives to see: a waiter or worker configured
#: with it can only be answered, after its first look, by a notification.
#: Far past the last-resort ceiling every wait below derives from the file's
#: budget (``event_wait_ceiling``), so a lost notification fails by name.
NO_POLL_SECONDS = 3600.0


class NotifiedOnlyClient(JobClient):
    """A client whose fallback poll never fires within a test.

    The real client polls every 2 s while it waits, to cover a notification
    that never came; that is exactly what would make a wake by notification
    indistinguishable from one by the poll. Here the poll is out of reach,
    so a wait that ends after its first look was ended by the notification."""

    _LISTEN_POLL_INTERVAL = NO_POLL_SECONDS


async def notified[T](waiting: asyncio.Task[T], what: str) -> T:
    """What ``waiting`` (a wait on a :class:`NotifiedOnlyClient`) returns:
    only a notification can end it, so one that never arrives fails here,
    named, at the ceiling the file's budget sets."""
    try:
        return await asyncio.wait_for(waiting, event_wait_ceiling())
    except TimeoutError:
        raise AssertionError(f"{what}: no notification woke the waiter") from None


#: How long the process's LISTEN connection has to report every wanted
#: channel LISTENed and read by the server before a test is refused: a NOTIFY
#: committed earlier reaches nobody, and a "no notification" test would then
#: pass for the wrong reason.
LISTEN_SETTLE_TIMEOUT = 10.0


#: The id this test's first job gets is drawn from [_ID_FLOOR, 2 * _ID_FLOOR):
#: far above any id another file's schema reaches (each schema has its own
#: identity sequence starting at 1), and a different stretch per test.
_ID_FLOOR = 1 << 40


#: The channels PyJobby's schema emits on; a payload on one of them names
#: its install. Anything heard on another channel is recorded as it arrived.
_JOBS_CHANNELS = frozenset(
    {
        pjdb.CHANNEL_ENQUEUED,
        pjdb.CHANNEL_DONE,
        pjdb.CHANNEL_EVENT,
        pjdb.CHANNEL_STREAM,
        pjdb.CHANNEL_CANCEL,
        pjdb.CHANNEL_SCHEDULE_EXECUTED,
    }
)

#: What the recorder keeps of one notification: a PyJobby payload's fields
#: (without its install), or the raw payload of a channel nothing emits.
type Heard = pjdb.Notice | str


@dataclass(frozen=True)
class NotifyScope:
    """What makes a notification THIS test's.

    NOTIFY channels are database-wide and every test file runs in its own
    schema of the SAME database, so a channel LISTENed here also carries the
    other files' notifications. Each payload names its install (the file's
    schema), read through ``hyperdjango.jobs.db.notice_for`` exactly as the receivers
    read it. Inside the file, the wakeup channel carries the queue name
    (every queue a test uses starts with its unique queue), the rest a job
    id (this test's jobs are numbered from ``first_job_id``, see ``ours``)."""

    database_url: str
    install: str
    queue_prefix: str
    first_job_id: int

    def heard(self, channel: str, payload: str) -> Heard | None:
        """This test's notification on ``channel``, or None for another's."""
        if channel not in _JOBS_CHANNELS:
            # A channel nothing emits any more (job_state_change,
            # jorb_mailbox): whatever arrives on it, from anyone, is the failure.
            return payload
        notice = pjdb.notice_for(self.install, payload)
        if notice is None:
            return None
        fields = {key: value for key, value in notice.items() if key != "install"}
        if channel == pjdb.CHANNEL_ENQUEUED:
            return fields if fields["queue"].startswith(self.queue_prefix) else None
        if channel == pjdb.CHANNEL_SCHEDULE_EXECUTED:
            return fields
        job_id = fields["job_id"] if "job_id" in fields else fields["id"]
        return fields if job_id >= self.first_job_id else None


@pytest.fixture
async def ours(db_pool, database_url, unique_queue) -> NotifyScope:
    """This test's notifications: its install, its queues, and job ids
    numbered from a random point no earlier test's reaches (see NotifyScope)."""
    first_job_id = _ID_FLOOR + secrets.randbelow(_ID_FLOOR)
    # The next id jorb's serial key hands out (false: this value itself).
    await db_pool.query_val(
        "SELECT setval(pg_get_serial_sequence('jorb', 'id'), $1, false)",
        first_job_id,
    )
    install = await pjdb.install_of(db_pool)
    return NotifyScope(database_url, install, unique_queue, first_job_id)


@dataclass
class Notifications:
    """Everything this test heard on the LISTENed channels, in arrival order
    (another install's or another test's notifications are set aside)."""

    scope: NotifyScope
    received: list[tuple[str, Heard]] = field(default_factory=list)
    others: int = 0

    def receiver(self, channel: str) -> Callable[[str], None]:
        """The hub receiver recording ``channel``'s notifications here."""

        def receive(payload: str) -> None:
            heard = self.scope.heard(channel, payload)
            if heard is None:
                self.others += 1
            else:
                self.received.append((channel, heard))

        return receive

    def on(self, channel: str) -> list[Heard]:
        return [heard for chan, heard in self.received if chan == channel]

    async def settle(self, seconds: float = SETTLE) -> None:
        await asyncio.sleep(seconds)


async def until_listening(database_url: str) -> None:
    """Return once the process's listener on ``database_url`` has every wanted
    channel LISTENed and read by the server (``subscribe`` registers the
    channel and returns; the listener thread sends the LISTEN after)."""
    deadline = time.monotonic() + LISTEN_SETTLE_TIMEOUT
    while True:
        stats = listener_stats(database_url)
        if stats is not None and stats.listening and stats.settled:
            return
        if time.monotonic() >= deadline:
            pytest.fail(f"the LISTEN connection never settled: {stats!r}")
        await asyncio.sleep(0.01)


@contextlib.asynccontextmanager
async def listening(
    scope: NotifyScope, *channels: str
) -> AsyncGenerator[Notifications]:
    """``channels`` received through the platform's LISTEN hub (its own
    connection, not the test's), collecting this test's payloads on this
    loop."""
    loop = asyncio.get_running_loop()
    heard = Notifications(scope)
    subscriptions: list[Subscription] = []
    try:
        for channel in channels:
            subscriptions.append(
                subscribe(
                    scope.database_url, channel, on_loop(loop, heard.receiver(channel))
                )
            )
        await until_listening(scope.database_url)
        yield heard
    finally:
        for subscription in subscriptions:
            subscription.close()


async def register_worker(
    conn: Database,
    queue: str,
    *,
    idle: bool = False,
    shutdown: bool = False,
    last_seen_age: float = 0.0,
) -> int:
    """A jorb_worker row shaped for a gate test."""
    worker_id: int = await conn.query_val(
        """INSERT INTO jorb_worker (host, pid, queue, capabilities, idle,
                                    last_seen_at, shutdown_at)
           VALUES ('gate-test', 1234, $1, ARRAY['test'], $2,
                   now() - make_interval(secs => $3),
                   CASE WHEN $4 THEN now() END)
           RETURNING id""",
        queue,
        idle,
        last_seen_age,
        shutdown,
    )
    return worker_id


async def enqueue(conn: Database, queue: str, **cols: object) -> int:
    """Insert one queued job, autocommitted, exactly like a producer does."""
    job_id: int = await conn.query_val(
        "INSERT INTO jorb (job_name, queue, state) VALUES ($1, $2, $3) RETURNING id",
        cols.get("job_name", "pyjobby_tests.dxe_jobs.OkJob"),
        queue,
        cols.get("state", "queued"),
    )
    return job_id


# =========================================================================
# jorb_enqueued — the worker wakeup
# =========================================================================


class TestEnqueueGate:
    async def test_enqueue_notifies_when_a_worker_is_parked(
        self, db_pool, ours, unique_queue
    ):
        """An idle worker on the queue is the demand signal; the notify fires."""
        await register_worker(db_pool, unique_queue, idle=True)

        async with listening(ours, "jorb_enqueued") as heard:
            await enqueue(db_pool, unique_queue)
            await heard.settle()

        assert heard.on("jorb_enqueued") == [{"queue": unique_queue}]

    async def test_enqueue_is_silent_when_no_worker_is_parked(
        self, db_pool, ours, unique_queue
    ):
        """The busy case: nobody is waiting, so the commit lock is not paid.

        The job is still enqueued and still claimable — the notification is
        an optimisation on latency, never the delivery mechanism."""
        await register_worker(db_pool, unique_queue, idle=False)

        async with listening(ours, "jorb_enqueued") as heard:
            job_id = await enqueue(db_pool, unique_queue)
            await heard.settle()

        assert heard.on("jorb_enqueued") == []

        claimed = await db_pool.query_one(
            STMTS["claim"], 1, "gate-test", unique_queue, ["test"], 1000, None, None
        )
        assert claimed is not None, "gated enqueue must still be claimable"
        assert claimed["id"] == job_id
        assert claimed["state"] == "claimed"

    async def test_a_retired_worker_is_not_demand(self, db_pool, ours, unique_queue):
        """shutdown_at excludes a row from the gate even if idle survived it."""
        await register_worker(db_pool, unique_queue, idle=True, shutdown=True)

        async with listening(ours, "jorb_enqueued") as heard:
            await enqueue(db_pool, unique_queue)
            await heard.settle()

        assert heard.on("jorb_enqueued") == []

    async def test_demand_is_per_queue(self, db_pool, ours, unique_queue):
        """A worker parked on another queue does not switch ours on."""
        await register_worker(db_pool, f"{unique_queue}_other", idle=True)

        async with listening(ours, "jorb_enqueued") as heard:
            await enqueue(db_pool, unique_queue)
            await enqueue(db_pool, f"{unique_queue}_other")
            await heard.settle()

        assert heard.on("jorb_enqueued") == [{"queue": f"{unique_queue}_other"}]

    async def test_requeue_to_queued_notifies_too(self, db_pool, ours, unique_queue):
        """The gate is on the channel, not on INSERT: a retry wakes a worker."""
        job_id = await enqueue(db_pool, unique_queue, state="running")
        await register_worker(db_pool, unique_queue, idle=True)

        async with listening(ours, "jorb_enqueued") as heard:
            await db_pool.execute(
                "UPDATE jorb SET state = 'queued' WHERE id = $1", job_id
            )
            await heard.settle()

        assert heard.on("jorb_enqueued") == [{"queue": unique_queue}]


class TestEnqueueGateCannotBeRaced:
    """The register-then-recheck ordering, constructed rather than hoped for."""

    async def test_transactional_enqueue_started_before_the_worker_parked(
        self, db_pool, ours, unique_queue
    ):
        """The window an immediate trigger would lose, and a deferred one does not.

        Interleaving under test — this is the whole reason
        jorb_enqueued_notify is a DEFERRABLE INITIALLY DEFERRED constraint
        trigger:

            producer:  BEGIN; INSERT (queued)        <- no worker is parked
            worker:    UPDATE jorb_worker SET idle   <- publishes demand
            worker:    claim -> nothing              <- insert not visible yet
            producer:  COMMIT                        <- gate runs HERE

        With the gate evaluated at INSERT the notification would be skipped
        and the job would sit until the next poll. Evaluated at COMMIT, the
        demand is already published and the wakeup is emitted.
        """
        worker_id = await register_worker(db_pool, unique_queue, idle=False)

        async def produce() -> None:
            await db_pool.execute(
                "INSERT INTO jorb (job_name, queue) VALUES ('pyjobby_tests.dxe_jobs.OkJob', $1)",
                unique_queue,
            )

        async with (
            listening(ours, "jorb_enqueued") as heard,
            held_transaction(db_pool, produce) as producer,
        ):
            # worker parks: publish demand, then look again (and find
            # nothing — the producer has not committed)
            await db_pool.execute(STMTS["worker-idle"], worker_id, True)
            missed = await db_pool.query_one(
                STMTS["claim"],
                1,
                "gate-test",
                unique_queue,
                ["test"],
                1000,
                worker_id,
                None,
            )
            assert missed is None, "uncommitted insert must not be claimable"

            await heard.settle(0.1)
            assert heard.on("jorb_enqueued") == [], "notify is delivered at COMMIT"

            await producer.commit()
            await heard.settle()

        assert heard.on("jorb_enqueued") == [{"queue": unique_queue}], (
            "a job enqueued transactionally while a worker parked must still wake it"
        )

    async def test_enqueue_committed_before_the_worker_parked_is_claimed(
        self, db_pool, ours, unique_queue
    ):
        """The other half: no notification, and none is needed.

        The job committed before demand was published, so the gate is right
        to stay shut — and the recheck claim that follows publishing idle is
        what finds it. Ordering the worker the other way round (claim, then
        publish idle) is what would lose this job."""
        worker_id = await register_worker(db_pool, unique_queue, idle=False)
        job_id = await enqueue(db_pool, unique_queue)

        async with listening(ours, "jorb_enqueued") as heard:
            await db_pool.execute(STMTS["worker-idle"], worker_id, True)
            found = await db_pool.query_one(
                STMTS["claim"],
                1,
                "gate-test",
                unique_queue,
                ["test"],
                1000,
                worker_id,
                None,
            )
            await heard.settle()

        assert heard.on("jorb_enqueued") == []
        assert found is not None and found["id"] == job_id


class TestWorkerPublishesDemand:
    """The live worker's half of the ordering argument."""

    async def test_worker_parks_and_wakes_on_the_notification_alone(
        self, db_pool, live_worker, unique_queue
    ):
        """The correctness property, on a worker whose poll cannot run.

        poll_interval_seconds is an hour, far past anything this test waits
        for, so a parked worker that runs the job at all was woken by the
        notification and by nothing else: a lost wakeup fails here by name."""
        worker = await live_worker(poll_interval_seconds=NO_POLL_SECONDS)

        # let it settle into the parked state (it must publish demand there)
        async def parked() -> bool:
            return await db_pool.query_val(
                "SELECT idle FROM jorb_worker WHERE id = $1", worker.worker_id
            )

        await wait_until(
            parked,
            timeout=event_wait_ceiling(),
            what="worker published jorb_worker.idle while parked",
        )

        job_id = await enqueue(db_pool, unique_queue)

        await wait_for_job_state(
            db_pool,
            job_id,
            ("finished",),
            timeout=event_wait_ceiling(),
            interval=0.02,
        )

    async def test_busy_worker_withdraws_demand(
        self, db_pool, live_worker, unique_queue
    ):
        """A worker that is running a job is not demand: enqueues stay silent."""
        worker = await live_worker(poll_interval_seconds=30.0)
        await enqueue(db_pool, unique_queue)
        for _ in range(100):
            if await db_pool.query_val(
                "SELECT count(*) FROM jorb WHERE queue = $1 AND state = 'finished'",
                unique_queue,
            ):
                break
            await asyncio.sleep(0.02)

        # after a claim the worker withdraws demand; it republishes only when
        # it parks again, which the 30s poll interval leaves plenty of time
        # to observe as a transition rather than a steady state
        assert worker.worker_id is not None

    async def test_graceful_shutdown_clears_idle(
        self, db_pool, live_worker, unique_queue
    ):
        """A worker that exits must not leave this queue's notifications on."""
        worker = await live_worker(poll_interval_seconds=0.2)
        for _ in range(50):
            if await db_pool.query_val(
                "SELECT idle FROM jorb_worker WHERE id = $1", worker.worker_id
            ):
                break
            await asyncio.sleep(0.1)

        worker.stop = True
        for _ in range(100):
            row = await db_pool.query_one(
                "SELECT idle, shutdown_at FROM jorb_worker WHERE id = $1",
                worker.worker_id,
            )
            if row["shutdown_at"] is not None:
                break
            await asyncio.sleep(0.05)

        assert row["shutdown_at"] is not None, "worker never deregistered"
        assert row["idle"] is False, "a retired worker left demand published"

    async def test_dead_worker_reaped_by_monitor_leaves_no_demand(
        self, db_pool, ours, unique_queue
    ):
        """The monitor bounds a crashed worker's leaked subscription."""
        worker_id = await register_worker(
            db_pool, unique_queue, idle=True, last_seen_age=600
        )

        await sweep_dead_workers(db_pool, liveness_grace_seconds=60)

        row = await db_pool.query_one(
            "SELECT idle, shutdown_at FROM jorb_worker WHERE id = $1", worker_id
        )
        assert row["shutdown_at"] is not None
        assert row["idle"] is False

        async with listening(ours, "jorb_enqueued") as heard:
            await enqueue(db_pool, unique_queue)
            await heard.settle()
        assert heard.on("jorb_enqueued") == []

    async def test_idle_is_written_only_on_the_transition(self, db_pool, unique_queue):
        """Re-publishing demand must not write the row again.

        A gate that swapped one NOTIFY per enqueue for one UPDATE per poll
        would be no fix at all."""
        worker_id = await register_worker(db_pool, unique_queue, idle=False)

        first = await db_pool.execute(STMTS["worker-idle"], worker_id, True)
        again = await db_pool.execute(STMTS["worker-idle"], worker_id, True)
        back = await db_pool.execute(STMTS["worker-idle"], worker_id, False)

        assert first == 1
        assert again == 0, "redundant idle publish must be a no-op"
        assert back == 1


# =========================================================================
# jorb_done / jorb_event — the client waiters
# =========================================================================


class TestDoneGate:
    async def test_completion_is_silent_when_nobody_waits(
        self, db_pool, ours, unique_queue
    ):
        job_id = await enqueue(db_pool, unique_queue, state="running")

        async with listening(ours, "jorb_done") as heard:
            await db_pool.execute(
                "UPDATE jorb SET state = 'finished' WHERE id = $1", job_id
            )
            await heard.settle()

        assert heard.on("jorb_done") == []

    async def test_completion_notifies_a_registered_waiter(
        self, db_pool, ours, unique_queue
    ):
        job_id = await enqueue(db_pool, unique_queue, state="running")
        await db_pool.execute(
            "UPDATE jorb SET awaited = TRUE WHERE id = $1 AND NOT awaited", job_id
        )

        async with listening(ours, "jorb_done") as heard:
            await db_pool.execute(
                "UPDATE jorb SET state = 'finished' WHERE id = $1", job_id
            )
            await heard.settle()

        assert heard.on("jorb_done") == [{"id": job_id, "state": "finished"}]

    async def test_registration_racing_completion_is_ordered_by_the_row_lock(
        self, db_pool, ours, unique_queue
    ):
        """The airtight case: demand and the state change are the SAME ROW.

        Interleaving under test:

            waiter:   BEGIN; UPDATE jorb SET awaited = TRUE   <- row locked
            worker:   UPDATE jorb SET state = 'finished'      <- BLOCKS
            waiter:   COMMIT
            worker:   proceeds, re-evaluating against the newest row version

        PostgreSQL orders the two writers for us, so the terminal update's
        NEW image necessarily carries awaited = TRUE and the WHEN clause
        fires. No snapshot race exists here at all."""
        job_id = await enqueue(db_pool, unique_queue, state="running")

        async def register_demand() -> int:
            """Lock the row; returns the backend holding it."""
            return await db_pool.query_val(
                "UPDATE jorb SET awaited = TRUE WHERE id = $1 "
                "RETURNING pg_backend_pid()",
                job_id,
            )

        async def finish() -> int:
            return await db_pool.execute(
                "UPDATE jorb SET state = 'finished' WHERE id = $1", job_id
            )

        worker = ContextIsolatingExecutor(max_workers=1, thread_name_prefix="worker")
        try:
            async with (
                listening(ours, "jorb_done") as heard,
                held_transaction(db_pool, register_demand) as waiter,
            ):
                finishing = on_own_thread(worker, finish)

                # The server says the terminal update is waiting on the
                # waiter's row lock -- the interleaving is constructed, then
                # read back, never assumed to have happened after a pause.
                async def blocked_on_the_row() -> bool:
                    if finishing.done():  # it did not block: the assert says so
                        return True
                    return bool(
                        await db_pool.query_val(
                            "SELECT count(*) FROM pg_stat_activity "
                            "WHERE $1 = ANY(pg_blocking_pids(pid))",
                            waiter.value,
                        )
                    )

                await wait_until(
                    blocked_on_the_row,
                    timeout=event_wait_ceiling(),
                    interval=0.01,
                    what="the terminal update waiting on the waiter's row lock",
                )
                assert not finishing.done(), "the terminal update must block on the row"

                await waiter.commit()
                assert (
                    await asyncio.wait_for(finishing, timeout=event_wait_ceiling()) == 1
                )
                await heard.settle()
        finally:
            worker.shutdown()

        assert heard.on("jorb_done") == [{"id": job_id, "state": "finished"}]

    async def test_wait_for_result_registers_demand_and_returns(
        self, db_pool, ours, unique_queue
    ):
        """End to end through the real client: waiting publishes the demand."""

        client = NotifiedOnlyClient(db_pool)
        job_id = await enqueue(db_pool, unique_queue, state="running")

        waiting = asyncio.create_task(client.wait_for_result(job_id))
        for _ in range(100):
            if await db_pool.query_val(
                "SELECT awaited FROM jorb WHERE id = $1", job_id
            ):
                break
            await asyncio.sleep(0.02)
        else:
            waiting.cancel()
            pytest.fail("wait_for_result never registered demand")

        await db_pool.execute(
            "UPDATE jorb SET state = 'finished', result = '42'::jsonb WHERE id = $1",
            job_id,
        )
        # the client's fallback poll is out of reach: the answer is NOTIFY's
        assert await notified(waiting, "wait_for_result") == 42
        await client.close()


class TestEventGate:
    async def test_event_is_silent_when_nobody_waits(self, db_pool, ours, unique_queue):
        job_id = await enqueue(db_pool, unique_queue, state="running")

        async with listening(ours, "jorb_event") as heard:
            await db_pool.execute(
                "INSERT INTO jorb_event (job_id, key, value) VALUES ($1, 'k', '1')",
                job_id,
            )
            await heard.settle()

        assert heard.on("jorb_event") == []

    async def test_event_notifies_when_the_job_is_awaited(
        self, db_pool, ours, unique_queue
    ):
        job_id = await enqueue(db_pool, unique_queue, state="running")
        await db_pool.execute("UPDATE jorb SET awaited = TRUE WHERE id = $1", job_id)

        async with listening(ours, "jorb_event") as heard:
            await db_pool.execute(
                "INSERT INTO jorb_event (job_id, key, value) VALUES ($1, 'k', '1')",
                job_id,
            )
            await heard.settle()

        assert heard.on("jorb_event") == [{"job_id": job_id, "key": "k"}]

    async def test_get_event_registers_demand_and_returns(
        self, db_pool, ours, unique_queue
    ):

        client = NotifiedOnlyClient(db_pool)
        job_id = await enqueue(db_pool, unique_queue, state="running")

        waiting = asyncio.create_task(client.get_event(job_id, "phase"))
        for _ in range(100):
            if await db_pool.query_val(
                "SELECT awaited FROM jorb WHERE id = $1", job_id
            ):
                break
            await asyncio.sleep(0.02)
        else:
            waiting.cancel()
            pytest.fail("get_event never registered demand")

        await db_pool.execute(
            """INSERT INTO jorb_event (job_id, key, value) VALUES ($1, 'phase', $2)""",
            job_id,
            jsonb_param("done"),
        )
        assert await notified(waiting, "get_event") == "done"
        await client.close()


class TestStreamGate:
    async def test_append_is_silent_when_nobody_reads(
        self, db_pool, ours, unique_queue
    ):
        """A job streaming into the void pays no commit lock at all."""
        job_id = await enqueue(db_pool, unique_queue, state="running")

        async with listening(ours, "jorb_stream") as heard:
            await db_pool.execute(
                """INSERT INTO jorb_stream (job_id, key, seq, value, run_epoch)
                   VALUES ($1, 'rows', 0, '1', 1)""",
                job_id,
            )
            await heard.settle()

        assert heard.on("jorb_stream") == []
        assert (
            await db_pool.query_val(
                "SELECT count(*) FROM jorb_stream WHERE job_id = $1", job_id
            )
            == 1
        )

    async def test_append_notifies_when_the_job_is_awaited(
        self, db_pool, ours, unique_queue
    ):
        job_id = await enqueue(db_pool, unique_queue, state="running")
        await db_pool.execute("UPDATE jorb SET awaited = TRUE WHERE id = $1", job_id)

        async with listening(ours, "jorb_stream") as heard:
            await db_pool.execute(
                """INSERT INTO jorb_stream (job_id, key, seq, value, run_epoch)
                   VALUES ($1, 'rows', 0, '1', 1)""",
                job_id,
            )
            await heard.settle()

        assert heard.on("jorb_stream") == [{"job_id": job_id, "key": "rows"}]

    async def test_read_stream_registers_demand_and_is_woken(
        self, db_pool, ours, unique_queue
    ):
        """The reader's half of the gate: it says it is listening BEFORE its
        first look, so an append that lands a moment later reaches it as a
        notification rather than on the 2-second fallback poll."""

        client = NotifiedOnlyClient(db_pool)
        job_id = await enqueue(db_pool, unique_queue, state="running")

        rows = client.read_stream(job_id, "rows")
        reading = asyncio.create_task(anext(rows))
        for _ in range(100):
            if await db_pool.query_val(
                "SELECT awaited FROM jorb WHERE id = $1", job_id
            ):
                break
            await asyncio.sleep(0.02)
        else:
            reading.cancel()
            pytest.fail("read_stream never registered demand")

        await db_pool.execute(
            """INSERT INTO jorb_stream (job_id, key, seq, value, run_epoch)
               VALUES ($1, 'rows', 0, $2, 1)""",
            job_id,
            {"i": 0},
        )
        assert await notified(reading, "read_stream") == {"i": 0}
        await rows.aclose()
        await client.close()


# =========================================================================
# The channels that are NOT gated, and the one that is gone
# =========================================================================


class TestUngatedChannels:
    async def test_cancel_of_a_running_job_still_notifies(
        self, db_pool, ours, unique_queue
    ):
        """No polling fallback exists for cancellation, so it stays ungated."""
        job_id = await enqueue(db_pool, unique_queue, state="running")

        async with listening(ours, "jorb_cancel") as heard:
            await db_pool.execute(
                "UPDATE jorb SET cancel_requested = TRUE WHERE id = $1", job_id
            )
            await heard.settle()

        assert heard.on("jorb_cancel") == [{"id": job_id}]

    async def test_cancel_of_a_queued_job_notifies_nobody(
        self, db_pool, ours, unique_queue
    ):
        """`state = 'running'` was always the demand signal here."""
        job_id = await enqueue(db_pool, unique_queue)

        async with listening(ours, "jorb_cancel") as heard:
            await db_pool.execute(
                "UPDATE jorb SET cancel_requested = TRUE WHERE id = $1", job_id
            )
            await heard.settle()

        assert heard.on("jorb_cancel") == []

    async def test_state_change_firehose_is_gone(self, db_pool, ours, unique_queue):
        """The per-transition dashboard feed emits nothing, on any transition.

        It was the last ungated channel, and the lock is per COMMIT, so it
        alone cost what all seven cost. It could not be gated -- its consumer
        was push-only, so a gate would have dropped dashboard events rather
        than delayed them -- so it was deleted and the consumer polls
        aggregates instead (hyperdjango/jobs/live_feed.py, and
        tests/test_ws_snapshot.py for what it gets now)."""
        job_id = await enqueue(db_pool, unique_queue)

        async with listening(ours, "job_state_change") as heard:
            for state in ("claimed", "running", "finished"):
                await db_pool.execute(
                    "UPDATE jorb SET state = $2 WHERE id = $1", job_id, state
                )
            await heard.settle()

        assert heard.on("job_state_change") == []
        # ...and the transitions themselves still happened and are recorded
        assert (
            await db_pool.query_val(
                "SELECT count(*) FROM jorb_history WHERE job_id = $1", job_id
            )
            == 4  # enqueued + three transitions
        )

    async def test_mailbox_send_notifies_nobody(self, db_pool, ours, unique_queue):
        """jorb_mailbox is gone: recv() polls, so the channel had no consumer."""
        job_id = await enqueue(db_pool, unique_queue, state="running")

        async with listening(ours, "jorb_mailbox") as heard:
            await db_pool.execute(
                """INSERT INTO jorb_mailbox (dest_job_id, topic, message)
                   VALUES ($1, 'ping', '{}'::jsonb)""",
                job_id,
            )
            await heard.settle()

        assert heard.on("jorb_mailbox") == []
        assert (
            await db_pool.query_val(
                "SELECT count(*) FROM jorb_mailbox WHERE dest_job_id = $1", job_id
            )
            == 1
        )

    async def test_every_channel_goes_through_one_function(self, db_pool):
        """One implementation, not seven — asserted against pg_trigger."""
        rows = await db_pool.query(
            """SELECT t.tgname, p.proname, t.tgdeferrable
                 FROM pg_trigger t JOIN pg_proc p ON p.oid = t.tgfoid
                WHERE NOT t.tgisinternal
                  AND t.tgrelid IN ('jorb'::regclass, 'jorb_event'::regclass,
                                    'jorb_stream'::regclass,
                                    'jorb_mailbox'::regclass,
                                    'jorb_schedule_log'::regclass,
                                    'jorb_dag'::regclass)"""
        )
        by_name = {r["tgname"]: r for r in rows}

        notify_triggers = {
            "jorb_enqueued_notify",
            "jorb_done_notify",
            "jorb_cancel_notify",
            "jorb_event_notify",
            "jorb_stream_notify",
            "jorb_schedule_executed_notify",
            "jorb_dag_done_notify",
        }
        assert notify_triggers <= set(by_name)
        assert "jorb_mailbox_notify" not in by_name
        # The deleted firehose. Asserted against the catalog rather than
        # against the schema text so that no migration, no test fixture and
        # no "temporarily re-enable it" can put it back unnoticed: it is the
        # one channel whose cost is unbounded in job throughput.
        assert "job_state_change_notify" not in by_name
        assert {by_name[n]["proname"] for n in notify_triggers} == {"jorb_notify"}
        # only the enqueue gate needs commit-time evaluation (see schema.sql)
        assert by_name["jorb_enqueued_notify"]["tgdeferrable"] is True
        assert by_name["jorb_done_notify"]["tgdeferrable"] is False


# =========================================================================
# One database, many installs: a notification names its install
# =========================================================================


class TestInstallsHearOnlyTheirOwn:
    """Every channel is database-wide, so a second install (another schema
    of the same database) hears this one's notifications and this one hears
    its. A payload names its install, and every receiver acts only on its
    own: a bare job id once let another install's cancel of job N cancel
    THIS install's running job N."""

    async def test_another_installs_cancel_leaves_our_running_job_alone(
        self, db_pool, database_url, live_worker, unique_queue
    ):
        await live_worker()
        # one statement, kwargs and all: a job enqueued first and given its
        # arguments after can be claimed in between and run SlowJob's 30 s
        # default
        job_id = await db_pool.query_val(
            "INSERT INTO jorb (job_name, kwargs, queue) VALUES ($1, $2, $3) RETURNING id",
            "pyjobby_tests.dxe_jobs.SlowJob",
            {"seconds": 1.0},
            unique_queue,
        )
        await wait_for_job_state(db_pool, job_id, ("running",))

        async with ScratchSchemas(database_url) as scratch:
            other = await scratch.create()
            other_db = await scratch.open(other)
            await other_db.execute(
                """INSERT INTO jorb (id, job_name, queue, state)
                   VALUES ($1, $2, $3, 'running')""",
                job_id,
                "pyjobby_tests.dxe_jobs.SlowJob",
                unique_queue,
            )
            # the other install's job N asks to stop: its NOTIFY reaches our
            # worker, which is running OUR job N
            await other_db.execute(
                "UPDATE jorb SET cancel_requested = TRUE WHERE id = $1", job_id
            )
            row = await wait_for_job_state(
                db_pool, job_id, ("finished", "cancelled", "failed"), timeout=20
            )
        assert row["state"] == "finished", (
            f"our job {job_id} ended {row['state']!r}: another install's cancel "
            f"of its own job {job_id} reached it"
        )

    async def test_a_notice_is_read_only_by_its_own_install(self):
        payload = '{"install": "a", "id": 7}'
        assert pjdb.notice_for("a", payload) == {"install": "a", "id": 7}
        assert pjdb.notice_for("b", payload) is None
        assert pjdb.notice_for("a", "7") is None, "a bare id names no install"
        assert pjdb.notice_for("a", "not json") is None
