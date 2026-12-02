"""The per-owner pending limit: `jorb.owner` and `jorb_queue.max_pending_per_owner`.

A queue shared by many callers needs a bound on any ONE of them: a user who
asks for a thousand reports must not queue a thousand jobs. The limit is a
fact of the queue (its control row, read by every process alike), and it is
decided at ENQUEUE, by `jorb_admit_owners`, under a transaction-scoped
advisory lock keyed by (queue, owner) -- the lock is taken BEFORE the count,
and the count is a statement of its own, so it sees every enqueue for the
owner that committed before the lock was granted. Without that, two processes
counting at once each see one below the limit and both insert.

What this file pins:

* **Exact under contention**: concurrent enqueuers for one owner, on separate
  sessions on separate threads, never put the owner past its limit, and one
  that must wait for another's uncommitted enqueue provably waits on the lock
  and then counts it.
* **A refusal writes nothing**: no job row, no tag row; the error names the
  queue, the owner, the limit and the count.
* **Scoped**: other owners are unaffected, a job with no owner is never
  counted or refused, a queue with no limit admits everything.
* **Live work only**: a finished or cancelled job frees its owner's capacity.
* **Batches count their rows**: a batch for an owner is admitted whole or
  refused whole, per owner.
* **The owner is kept** by retry and rerun (the same row) and inherited by a
  fork.
* **READ COMMITTED only**: an owned enqueue on a limited queue inside a
  REPEATABLE READ or SERIALIZABLE transaction is refused by name, writing
  nothing -- the count's per-statement snapshot is what makes it exact.
* **Every surface**: JobQueue declares the limit and writes it on start,
  AdminAPI and the CLI set and report it, the count rides its index.

Measured peak RSS: 233 MB (one Database, a handful of rows per test).
"""

from __future__ import annotations

import asyncio

import pytest
from hyperdjango.database import Database
from hyperdjango.jobs import db as pjdb
from hyperdjango.jobs.admin_api import AdminAPI
from hyperdjango.jobs.bench import run_concurrent_flows
from hyperdjango.jobs.client import (
    ENQUEUE_OWNED_BATCH_SQL,
    JobClient,
    OwnerAdmissionIsolation,
    OwnerAdmissionTimeout,
    OwnerLimitExceeded,
    enqueue_statement,
)
from hyperdjango.jobs.queue import JobQueue, job_name_of
from hyperdjango.tasks import TaskOwnerLimitExceeded
from hyperdjango.testkit import event_wait_ceiling, override_setting
from hyperdjango.threadstart import ContextIsolatingExecutor

from .dxe_jobs import OkJob
from .utils.cli import run_cli
from .utils.faults import wait_until_blocked_on_an_advisory_lock
from .utils.sessions import held_transaction, on_own_thread

pytestmark = pytest.mark.asyncio

OK = "pyjobby_tests.dxe_jobs.OkJob"

#: Concurrent enqueuers in the race test, each asking for more than the limit.
RACERS = 6
ATTEMPTS_PER_RACER = 5
RACE_LIMIT = 4


async def limit(database: Database, queue: str, n: int | None) -> None:
    await AdminAPI(database).set_queue_control(queue, max_pending_per_owner=n)


async def owned(database: Database, queue: str, owner: str | None) -> int:
    count: int = await database.query_val(
        "SELECT count(*) FROM jorb WHERE queue = $1 AND owner IS NOT DISTINCT FROM $2",
        queue,
        owner,
    )
    return count


class TestTheLimit:
    async def test_past_the_limit_is_refused_by_name_and_writes_nothing(
        self, db_pool, job_client: JobClient, unique_queue
    ):
        await limit(db_pool, unique_queue, 2)
        for _ in range(2):
            await job_client.enqueue(OK, queue=unique_queue, owner="alice")

        with pytest.raises(OwnerLimitExceeded) as refused:
            await job_client.enqueue(
                OK, queue=unique_queue, owner="alice", tags={"report": "q3"}
            )
        error = refused.value
        assert (error.queue, error.owner, error.limit, error.pending) == (
            unique_queue,
            "alice",
            2,
            2,
        )
        assert error.requested == 1
        # The platform's "one caller's pending quota" refusal, as the
        # in-process queue raises it, catches this one too.
        assert isinstance(error, TaskOwnerLimitExceeded)

        assert await owned(db_pool, unique_queue, "alice") == 2
        assert (
            await db_pool.query_val(
                "SELECT count(*) FROM jorb_tag t JOIN jorb j ON j.id = t.job_id "
                "WHERE j.queue = $1",
                unique_queue,
            )
            == 0
        ), "the refused enqueue wrote its tag rows"

    async def test_other_owners_and_ownerless_jobs_are_unaffected(
        self, db_pool, job_client: JobClient, unique_queue
    ):
        await limit(db_pool, unique_queue, 1)
        await job_client.enqueue(OK, queue=unique_queue, owner="alice")
        with pytest.raises(OwnerLimitExceeded):
            await job_client.enqueue(OK, queue=unique_queue, owner="alice")

        await job_client.enqueue(OK, queue=unique_queue, owner="bob")
        for _ in range(3):
            await job_client.enqueue(OK, queue=unique_queue)
        assert await owned(db_pool, unique_queue, "bob") == 1
        assert await owned(db_pool, unique_queue, None) == 3

    async def test_a_queue_without_a_limit_admits_any_number(
        self, db_pool, job_client: JobClient, unique_queue
    ):
        for _ in range(5):
            await job_client.enqueue(OK, queue=unique_queue, owner="alice")
        assert await owned(db_pool, unique_queue, "alice") == 5

        # ...and the limit is per QUEUE: another queue's limit is not this one's.
        await limit(db_pool, f"{unique_queue}_other", 1)
        await job_client.enqueue(OK, queue=unique_queue, owner="alice")
        assert await owned(db_pool, unique_queue, "alice") == 6

    async def test_finished_and_cancelled_jobs_free_capacity(
        self, db_pool, job_client: JobClient, unique_queue
    ):
        await limit(db_pool, unique_queue, 2)
        first = await job_client.enqueue(OK, queue=unique_queue, owner="alice")
        second = await job_client.enqueue(OK, queue=unique_queue, owner="alice")
        with pytest.raises(OwnerLimitExceeded):
            await job_client.enqueue(OK, queue=unique_queue, owner="alice")

        assert (await job_client.cancel_job(first)).state.value == "cancelled"
        await job_client.enqueue(OK, queue=unique_queue, owner="alice")

        await db_pool.execute(
            "UPDATE jorb SET state = 'finished', finished_at = now() WHERE id = $1",
            second,
        )
        await job_client.enqueue(OK, queue=unique_queue, owner="alice")
        assert await job_client.pending_for_owner(unique_queue, "alice") == 2

    async def test_claimed_running_and_waiting_jobs_count(
        self, db_pool, job_client: JobClient, unique_queue
    ):
        """Live is every non-terminal state, not just 'queued': a running job
        is still the owner's pending work."""
        await limit(db_pool, unique_queue, 3)
        ids = [
            await job_client.enqueue(OK, queue=unique_queue, owner="alice")
            for _ in range(3)
        ]
        for job_id, state in zip(ids, ("claimed", "running", "waiting"), strict=True):
            await db_pool.execute(
                "UPDATE jorb SET state = $2 WHERE id = $1", job_id, state
            )
        with pytest.raises(OwnerLimitExceeded):
            await job_client.enqueue(OK, queue=unique_queue, owner="alice")

    async def test_a_limit_lowered_below_the_backlog_refuses_until_it_drains(
        self, db_pool, job_client: JobClient, unique_queue
    ):
        for _ in range(3):
            await job_client.enqueue(OK, queue=unique_queue, owner="alice")
        await limit(db_pool, unique_queue, 1)
        with pytest.raises(OwnerLimitExceeded) as refused:
            await job_client.enqueue(OK, queue=unique_queue, owner="alice")
        assert refused.value.pending == 3

        await limit(db_pool, unique_queue, None)
        await job_client.enqueue(OK, queue=unique_queue, owner="alice")


class TestBatches:
    async def test_a_batch_counts_each_owners_rows(
        self, db_pool, job_client: JobClient, unique_queue
    ):
        await limit(db_pool, unique_queue, 3)
        await job_client.enqueue(OK, queue=unique_queue, owner="alice")

        with pytest.raises(OwnerLimitExceeded) as refused:
            await job_client.enqueue_batch(
                [(OK, {"n": i}) for i in range(3)], queue=unique_queue, owner="alice"
            )
        assert (refused.value.pending, refused.value.requested) == (1, 3)
        assert await owned(db_pool, unique_queue, "alice") == 1

        ids = await job_client.enqueue_batch(
            [(OK, {"n": i}) for i in range(2)], queue=unique_queue, owner="alice"
        )
        assert len(ids) == 2 and ids == sorted(ids)
        assert await owned(db_pool, unique_queue, "alice") == 3

    async def test_one_owner_over_refuses_the_whole_batch(
        self, db_pool, job_client: JobClient, unique_queue
    ):
        await limit(db_pool, unique_queue, 1)
        batch = [
            (OK, {"n": 1}, {"owner": "alice"}),
            (OK, {"n": 2}, {"owner": "bob"}),
            (OK, {"n": 3}, {"owner": "bob"}),
            (OK, {"n": 4}),
        ]
        with pytest.raises(OwnerLimitExceeded) as refused:
            await job_client.enqueue_batch(batch, queue=unique_queue)
        assert (refused.value.owner, refused.value.requested) == ("bob", 2)
        assert (
            await db_pool.query_val(
                "SELECT count(*) FROM jorb WHERE queue = $1", unique_queue
            )
            == 0
        ), "a refused batch wrote some of its rows"

        ids = await job_client.enqueue_batch(batch[:2] + batch[3:], queue=unique_queue)
        assert len(ids) == 3
        owners = await db_pool.query(
            "SELECT owner FROM jorb WHERE id = ANY($1::bigint[]) ORDER BY id", ids
        )
        assert [r["owner"] for r in owners] == ["alice", "bob", None]

    async def test_job_queue_enqueue_many_counts_the_whole_call(
        self, db_pool, unique_queue
    ):
        queue = JobQueue(db_pool, name=unique_queue, workers=1)
        await limit(db_pool, unique_queue, 2)
        with pytest.raises(OwnerLimitExceeded):
            await queue.enqueue_many(OkJob, [{}, {}, {}], owner="team-a")
        assert await queue.enqueue_many(OkJob, [{}, {}], owner="team-a")
        with pytest.raises(OwnerLimitExceeded):
            await queue.enqueue(OkJob, owner="team-a")


class TestConcurrency:
    async def test_concurrent_enqueuers_never_pass_the_limit(
        self, db_pool, unique_queue
    ):
        """Every racer on its own session and thread, all for one owner, each
        asking for more than the limit: exactly the limit is admitted, the
        rest are refused, and no interleaving admits one more."""
        await limit(db_pool, unique_queue, RACE_LIMIT)
        executor = ContextIsolatingExecutor(
            max_workers=RACERS, thread_name_prefix="owner-race"
        )

        async def racer(_: int) -> tuple[int, int]:
            client = JobClient(db_pool)
            admitted = refused = 0
            for _ in range(ATTEMPTS_PER_RACER):
                try:
                    await client.enqueue(OK, queue=unique_queue, owner="carol")
                    admitted += 1
                except OwnerLimitExceeded:
                    refused += 1
            return admitted, refused

        try:
            results = await asyncio.wait_for(
                run_concurrent_flows(executor, RACERS, racer),
                timeout=event_wait_ceiling(share=0.9),
            )
        finally:
            executor.shutdown()
        assert sum(a for a, _ in results) == RACE_LIMIT
        assert sum(r for _, r in results) == RACERS * ATTEMPTS_PER_RACER - RACE_LIMIT
        assert await owned(db_pool, unique_queue, "carol") == RACE_LIMIT

    async def test_an_uncommitted_enqueue_is_waited_for_then_counted(
        self, db_pool, unique_queue
    ):
        """The interleave the lock exists for, pinned rather than raced. One
        session enqueues for the owner inside a transaction it holds open;
        a second session's enqueue for the same owner must WAIT on the
        owner's lock (its count could not see the uncommitted row), and once
        the first commits it counts that row and is refused."""
        await limit(db_pool, unique_queue, 1)

        async def first() -> int:
            return await JobClient(db_pool).enqueue(
                OK, queue=unique_queue, owner="dave"
            )

        executor = ContextIsolatingExecutor(max_workers=1, thread_name_prefix="second")
        try:
            async with held_transaction(db_pool, first) as holder:

                async def second() -> str:
                    try:
                        await JobClient(db_pool).enqueue(
                            OK, queue=unique_queue, owner="dave"
                        )
                    except OwnerLimitExceeded as exc:
                        return f"refused at {exc.pending}"
                    return "admitted"

                waiting = on_own_thread(executor, second)
                await wait_until_blocked_on_an_advisory_lock(db_pool)
                assert not waiting.done()
                await holder.commit()
            assert await waiting == "refused at 1"
        finally:
            executor.shutdown()
        assert await owned(db_pool, unique_queue, "dave") == 1

    async def test_a_rolled_back_enqueue_frees_its_slot(self, db_pool, unique_queue):
        await limit(db_pool, unique_queue, 1)

        async def enqueue() -> int:
            return await JobClient(db_pool).enqueue(
                OK, queue=unique_queue, owner="erin"
            )

        async with held_transaction(db_pool, enqueue, commit=False):
            pass
        await enqueue()
        assert await owned(db_pool, unique_queue, "erin") == 1


class TestTheAdmissionNeedsReadCommitted:
    """The count is exact because each statement takes its own snapshot --
    true at READ COMMITTED alone. Above it the count reads the transaction's
    snapshot, taken before the owner's lock was granted, and misses an
    enqueue for the owner that committed while this one waited: both were
    admitted past the limit. Refused by name instead, writing nothing."""

    @pytest.mark.parametrize("level", ["repeatable_read", "serializable"])
    async def test_an_owned_enqueue_above_read_committed_is_refused(
        self, db_pool, unique_queue, level
    ):
        await limit(db_pool, unique_queue, 3)
        async with db_pool.transaction(isolation_level=level):
            with pytest.raises(OwnerAdmissionIsolation) as refused:
                await JobClient(db_pool).enqueue(OK, queue=unique_queue, owner="gil")
            # a refusal raises nothing in SQL: the caller's transaction goes on
            assert await db_pool.query_val("SELECT 1") == 1
        error = refused.value
        assert (error.queue, error.owner) == (unique_queue, "gil")
        assert error.isolation == level.replace("_", " ")
        assert await owned(db_pool, unique_queue, "gil") == 0

    async def test_a_queue_without_a_limit_has_nothing_to_admit(
        self, db_pool, unique_queue
    ):
        async with db_pool.transaction(isolation_level="repeatable_read"):
            await JobClient(db_pool).enqueue(OK, queue=unique_queue, owner="hal")
        assert await owned(db_pool, unique_queue, "hal") == 1

    async def test_read_committed_admits(self, db_pool, unique_queue):
        await limit(db_pool, unique_queue, 1)
        async with db_pool.transaction(isolation_level="read_committed"):
            await JobClient(db_pool).enqueue(OK, queue=unique_queue, owner="ivy")
        assert await owned(db_pool, unique_queue, "ivy") == 1


#: The waiter's admission bound in the tests that must see it run out: short,
#: because the refusal is the proof and the wait is only what it costs.
SHORT_BOUND = 0.2
#: ...and in the ones that must see a wait GRANTED: far longer than the
#: interleave takes, so only the holder's commit can end it.
LONG_BOUND = 60.0
#: A lock_timeout the waiter's own transaction sets for itself, which the
#: admission must leave exactly as it found it.
CALLERS_LOCK_TIMEOUT = "7s"


async def lock_timeout(database: Database) -> str:
    value: str = await database.query_val("SELECT current_setting('lock_timeout')")
    return value


class TestTheAdmissionWaitIsBounded:
    """jorb_admit_owners waits for the owner's lock at most the client's
    `owner_admission_timeout_seconds`: a caller holding an owned enqueue's transaction
    open cannot stall every other enqueue for that owner. Each test pins the
    interleave -- the holder's transaction is open, the waiter provably
    waits -- and proves the bound by the refusal, never by a clock."""

    async def test_a_held_owner_lock_refuses_by_name_and_writes_nothing(
        self, db_pool, unique_queue
    ):
        await limit(db_pool, unique_queue, 5)

        async def first() -> int:
            return await JobClient(db_pool).enqueue(OK, queue=unique_queue, owner="mia")

        async def second() -> OwnerAdmissionTimeout | int:
            try:
                return await JobClient(
                    db_pool, owner_admission_timeout_seconds=SHORT_BOUND
                ).enqueue(OK, queue=unique_queue, owner="mia", tags={"r": "x"})
            except OwnerAdmissionTimeout as refused:
                return refused

        executor = ContextIsolatingExecutor(max_workers=1, thread_name_prefix="second")
        try:
            async with held_transaction(db_pool, first) as holder:
                # Another owner's lock is another lock: admitted meanwhile.
                await JobClient(db_pool).enqueue(OK, queue=unique_queue, owner="noah")
                refused = await on_own_thread(executor, second)
                assert not isinstance(refused, int), (
                    "an enqueue was admitted while another enqueue for the same "
                    "owner held the owner's lock"
                )
                # The holder's own transaction is untouched by the refusal.
                await holder.commit()
        finally:
            executor.shutdown()

        assert (refused.queue, refused.owner, refused.bound_ms) == (
            unique_queue,
            "mia",
            int(SHORT_BOUND * 1000),
        )
        assert isinstance(refused, TimeoutError)
        assert not isinstance(refused, OwnerLimitExceeded), (
            "a lock wait is not a verdict on the owner's limit"
        )
        assert "JOB_ENGINE_OWNER_ADMISSION_TIMEOUT_SECONDS" in str(refused)
        assert await owned(db_pool, unique_queue, "mia") == 1, (
            "the holder's commit was lost, or the refused enqueue wrote its row"
        )
        assert await owned(db_pool, unique_queue, "noah") == 1
        assert (
            await db_pool.query_val(
                "SELECT count(*) FROM jorb_tag t JOIN jorb j ON j.id = t.job_id "
                "WHERE j.queue = $1",
                unique_queue,
            )
            == 0
        ), "the refused enqueue wrote its tag rows"

    async def test_a_refused_waiters_transaction_goes_on_with_its_own_settings(
        self, db_pool, unique_queue
    ):
        """The refusal is an answer, not an error: the waiter's transaction is
        still usable afterwards, and its own lock_timeout is the one it set,
        not the admission's bound."""
        await limit(db_pool, unique_queue, 5)

        async def first() -> int:
            return await JobClient(db_pool).enqueue(
                OK, queue=unique_queue, owner="olga"
            )

        async def second() -> tuple[str, bool, str, int]:
            client = JobClient(db_pool, owner_admission_timeout_seconds=SHORT_BOUND)
            async with db_pool.transaction():
                await db_pool.execute(
                    f"SET LOCAL lock_timeout = '{CALLERS_LOCK_TIMEOUT}'"
                )
                before = await lock_timeout(db_pool)
                try:
                    await client.enqueue(OK, queue=unique_queue, owner="olga")
                    refused = False
                except OwnerAdmissionTimeout:
                    refused = True
                after = await lock_timeout(db_pool)
                ownerless = await client.enqueue(OK, queue=unique_queue)
            return before, refused, after, ownerless

        executor = ContextIsolatingExecutor(max_workers=1, thread_name_prefix="second")
        try:
            async with held_transaction(db_pool, first):
                before, refused, after, ownerless = await on_own_thread(
                    executor, second
                )
        finally:
            executor.shutdown()

        assert refused
        assert (before, after) == (CALLERS_LOCK_TIMEOUT, CALLERS_LOCK_TIMEOUT)
        assert await db_pool.query_val(
            "SELECT owner IS NULL FROM jorb WHERE id = $1", ownerless
        ), "the waiter's transaction did not commit its later statements"
        assert await owned(db_pool, unique_queue, "olga") == 1

    async def test_a_granted_wait_leaves_no_bound_on_the_callers_transaction(
        self, db_pool, unique_queue
    ):
        """The other half: a wait that IS granted (the holder commits in time)
        admits the enqueue, and the admission's lock_timeout does not outlive
        it -- set_config's is_local would otherwise carry it to the end of
        the caller's transaction."""
        await limit(db_pool, unique_queue, 2)

        async def first() -> int:
            return await JobClient(db_pool).enqueue(OK, queue=unique_queue, owner="pia")

        async def second() -> tuple[str, int, str]:
            client = JobClient(db_pool, owner_admission_timeout_seconds=LONG_BOUND)
            async with db_pool.transaction():
                await db_pool.execute(
                    f"SET LOCAL lock_timeout = '{CALLERS_LOCK_TIMEOUT}'"
                )
                before = await lock_timeout(db_pool)
                job_id = await client.enqueue(OK, queue=unique_queue, owner="pia")
                after = await lock_timeout(db_pool)
            return before, job_id, after

        executor = ContextIsolatingExecutor(max_workers=1, thread_name_prefix="second")
        try:
            async with held_transaction(db_pool, first) as holder:
                waiting = on_own_thread(executor, second)
                await wait_until_blocked_on_an_advisory_lock(db_pool)
                assert not waiting.done()
                await holder.commit()
            before, job_id, after = await waiting
        finally:
            executor.shutdown()

        assert (before, after) == (CALLERS_LOCK_TIMEOUT, CALLERS_LOCK_TIMEOUT), (
            "the admission's lock bound leaked onto the caller's transaction"
        )
        assert await owned(db_pool, unique_queue, "pia") == 2
        assert await db_pool.query_val(
            "SELECT owner FROM jorb WHERE id = $1", job_id
        ) == ("pia")

    async def test_the_bound_is_a_setting_a_client_may_override(self, db_pool):
        assert JobClient(db_pool).owner_admission_timeout_seconds == 5.0
        with override_setting("JOB_ENGINE_OWNER_ADMISSION_TIMEOUT_SECONDS", 0.75):
            assert JobClient(db_pool).owner_admission_timeout_seconds == 0.75
            assert (
                JobClient(
                    db_pool, owner_admission_timeout_seconds=2.0
                ).owner_admission_timeout_seconds
                == 2.0
            )
        for unbounded in (0.0, -1.0, float("inf"), float("nan")):
            with pytest.raises(ValueError, match="owner_admission_timeout_seconds"):
                JobClient(db_pool, owner_admission_timeout_seconds=unbounded)


class TestTheOwnerTravels:
    async def test_retry_rerun_and_fork_keep_the_owner(
        self, db_pool, job_client: JobClient, unique_queue
    ):
        job_id = await job_client.enqueue(OK, queue=unique_queue, owner="frank")
        await db_pool.execute(
            "UPDATE jorb SET state = 'dead_lettered', finished_at = now() WHERE id = $1",
            job_id,
        )
        assert (await job_client.retry_job(job_id)).state.value == "queued"
        await db_pool.execute(
            "UPDATE jorb SET state = 'finished', finished_at = now() WHERE id = $1",
            job_id,
        )
        assert (await job_client.rerun_job(job_id)).state.value == "queued"
        assert await owned(db_pool, unique_queue, "frank") == 1

        fork = await pjdb.fork_job(db_pool, job_id)
        assert (
            await db_pool.query_val(
                "SELECT owner FROM jorb WHERE id = $1", fork["job_id"]
            )
            == "frank"
        )

    async def test_owner_is_refused_beside_identity_and_debounce(
        self, job_client: JobClient, unique_queue
    ):
        with pytest.raises(ValueError, match="owner cannot be combined"):
            await job_client.enqueue(
                OK, queue=unique_queue, owner="gina", idempotency_key="once"
            )
        with pytest.raises(ValueError, match="owner cannot be combined"):
            await job_client.debounce(
                OK, key="burst", period_seconds=5.0, queue=unique_queue, owner="gina"
            )

    async def test_an_owner_is_a_bounded_non_empty_string(
        self, job_client: JobClient, unique_queue
    ):
        with pytest.raises(ValueError, match="owner is empty"):
            await job_client.enqueue(OK, queue=unique_queue, owner="  ")
        with pytest.raises(TypeError, match="owner is a key"):
            await job_client.enqueue(OK, queue=unique_queue, owner=42)

    async def test_the_plain_statement_refuses_an_owned_row(self, unique_queue):
        """The scheduler and every caller of enqueue_statement write the plain
        INSERT, which would put an owned row past its limit: refused there."""
        row = JobClient.build_enqueue_row(OK, queue=unique_queue, owner="hal")
        with pytest.raises(ValueError, match="max_pending_per_owner"):
            enqueue_statement(row)


class TestSurfaces:
    async def test_job_queue_declares_the_limit_and_writes_it_on_start(
        self, db_pool, unique_queue
    ):
        queue = JobQueue(db_pool, name=unique_queue, workers=1, max_pending_per_owner=1)
        assert await queue.sync_controls() is not None
        assert (
            await db_pool.query_val(
                "SELECT max_pending_per_owner FROM jorb_queue WHERE name = $1",
                unique_queue,
            )
            == 1
        )
        await queue.enqueue(OkJob, owner="ivy")
        with pytest.raises(OwnerLimitExceeded):
            await queue.enqueue(OkJob, owner="ivy")

        # A queue declaring nothing leaves an operator's setting alone.
        assert (
            await JobQueue(db_pool, name=unique_queue, workers=1).sync_controls()
            is None
        )
        assert job_name_of(OkJob) == OK

    async def test_admin_api_sets_reports_and_validates_it(
        self, db_pool, job_client: JobClient, unique_queue
    ):
        api = AdminAPI(db_pool)
        control = await api.set_queue_control(unique_queue, max_pending_per_owner=5)
        assert control.max_pending_per_owner == 5
        await job_client.enqueue(OK, queue=unique_queue, owner="jo")
        assert await api.pending_for_owner(unique_queue, "jo") == {
            "queue": unique_queue,
            "owner": "jo",
            "pending": 1,
            "limit": 5,
        }
        stats = await api.queue_stats(unique_queue)
        assert stats[0]["max_pending_per_owner"] == 5
        with pytest.raises(ValueError, match="positive"):
            await api.set_queue_control(unique_queue, max_pending_per_owner=0)
        # leaving it out leaves it alone; None clears it
        await api.set_queue_control(unique_queue, paused=False)
        assert (await api.get_queue_control(unique_queue))["max_pending_per_owner"] == 5
        await api.set_queue_control(unique_queue, max_pending_per_owner=None)
        assert (await api.get_queue_control(unique_queue))[
            "max_pending_per_owner"
        ] is None

    async def test_the_cli_sets_it_and_reports_an_owner(
        self, db_pool, database_url, job_client: JobClient, unique_queue
    ):
        set_it = await run_cli(
            "--database",
            database_url,
            "queues",
            "limits",
            unique_queue,
            "--max-pending-per-owner",
            "2",
        )
        assert set_it.exit_code == 0, set_it.output
        assert "Max pending/owner:   2" in set_it.output

        await job_client.enqueue(OK, queue=unique_queue, owner="kim")
        await job_client.enqueue(OK, queue=unique_queue, owner="kim")
        shown = await run_cli(
            "--database", database_url, "queues", "pending", unique_queue, "kim"
        )
        assert shown.exit_code == 0, shown.output
        assert "2 live job(s) of 2 allowed" in shown.output
        assert "next enqueue for this owner is refused" in shown.output

        bad = await run_cli(
            "--database",
            database_url,
            "queues",
            "limits",
            unique_queue,
            "--max-pending-per-owner",
            "0",
        )
        assert bad.exit_code == 2, bad.output

    async def test_the_count_rides_the_owner_index(self, db_pool, unique_queue):
        """The admission counts inside the owner's lock: an index-only count
        of that owner's live rows, never a walk of the queue."""
        async with db_pool.transaction():
            await db_pool.execute("SET LOCAL enable_seqscan = off")
            plan = await db_pool.query(
                f"EXPLAIN {pjdb.PENDING_FOR_OWNER_SQL}", unique_queue, "lee"
            )
        text = "\n".join(r["QUERY PLAN"] for r in plan)
        assert "jorb_owner_live_idx" in text, text

    async def test_the_owned_statement_is_its_own(self):
        """An enqueue with no owner keeps the statement it always had: only
        the owned form calls the admission."""
        row = JobClient.build_enqueue_row(OK, queue="q")
        sql, _ = enqueue_statement(row)
        assert "jorb_admit_owners" not in sql
        assert "jorb_admit_owners" in ENQUEUE_OWNED_BATCH_SQL
