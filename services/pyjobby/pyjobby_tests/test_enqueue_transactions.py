"""Which transaction an enqueue's row is part of: ``after_commit`` and ``using``.

By default an enqueue rides the transaction this flow has open (the
transactional outbox): the job exists if and only if that transaction
commits, and a transaction on another database is refused
(``CrossDatabaseEnqueue``). Two options choose otherwise, on every enqueue
surface (``JobClient.enqueue`` / ``enqueue_batch``, ``JobQueue.enqueue`` /
``enqueue_many``, a ``@job`` class's typed ``enqueue``):

* ``after_commit=False`` writes the row NOW, on its own connection: it is
  visible to every other session before the caller's transaction ends, and it
  is kept when that transaction rolls back -- also when the caller's handle
  shares the client's pool, and also when the caller's transaction is on
  another database (the escape from ``CrossDatabaseEnqueue``). It is refused
  by name while the client's OWN handle has a transaction open in the flow,
  writing nothing: a statement through that handle cannot be outside it.
* ``using=handle`` rides the transaction open on THAT handle rather than the
  flow's innermost one: rolled back with it while the innermost block (on
  another handle) commits, and committed with it while the innermost block
  rolls back. A ``using`` handle in a transaction on another database is
  refused by name; one with no transaction open names none, and the row is
  written now; a non-Database is a TypeError.

Every check is a row count read after the transactions ended (or, for
"visible before COMMIT", read from inside the caller's still-open
transaction, where READ COMMITTED sees only what another transaction
committed).

Measured peak RSS: 230 MB (three Database handles, a handful of rows).
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from hyperdjango.connparams import merge_connection_parameters
from hyperdjango.database import Database
from hyperdjango.jobs import Job, job
from hyperdjango.jobs import db as pjdb
from hyperdjango.jobs.client import CrossDatabaseEnqueue, JobClient
from hyperdjango.jobs.queue import JobQueue, job_name_of

pytestmark = pytest.mark.asyncio

OK = "pyjobby_tests.dxe_jobs.OkJob"

#: The schema the "another database" handle points at: never created, and
#: never written -- every enqueue against it is refused before a statement.
ELSEWHERE_SCHEMA = "pj_enqueue_elsewhere"


@job
class TxProbe(Job):
    """A typed-enqueue target; only its rows are under test, it never runs."""

    async def task(self, label: str) -> str:
        return label


class Rollback(Exception):
    """Raised inside a transaction block to roll it back."""


@pytest_asyncio.fixture(params=["shared-pool", "own-pool"])
async def caller(request, database_url: str) -> AsyncIterator[Database]:
    """A second handle onto the client's database, as an application's own
    Database beside the client's: on the SAME native pool as the client's
    handle (same locator and bounds) or on a pool of its own."""
    size = 10 if request.param == "shared-pool" else 3
    handle = await pjdb.open_database(database_url, min_size=1, max_size=size)
    try:
        yield handle
    finally:
        await handle.disconnect()


@pytest_asyncio.fixture
async def elsewhere(database_url: str) -> AsyncIterator[Database]:
    """A handle on another schema: not the client's database."""
    handle = Database(database_url, max_size=2, search_path=ELSEWHERE_SCHEMA)
    await handle.connect()
    try:
        yield handle
    finally:
        await handle.disconnect()


async def jobs_on(database: Database, queue: str) -> int:
    count: int = await database.query_val(
        "SELECT count(*) FROM jorb WHERE queue = $1", queue
    )
    return count


class TestAfterCommitFalse:
    async def test_the_row_is_visible_before_commit_and_survives_rollback(
        self, job_client: JobClient, caller: Database, unique_queue
    ):
        seen_inside = -1
        with pytest.raises(Rollback):
            async with caller.transaction():
                await job_client.enqueue(OK, queue=unique_queue, after_commit=False)
                # READ COMMITTED: inside the caller's own open transaction a
                # row is visible only if another transaction committed it.
                seen_inside = await jobs_on(caller, unique_queue)
                raise Rollback
        assert seen_inside == 1, "the row was not committed on its own"
        assert await jobs_on(job_client.db, unique_queue) == 1, (
            "the caller's ROLLBACK took the row with it"
        )

    async def test_by_default_the_row_rides_the_callers_transaction(
        self, job_client: JobClient, caller: Database, unique_queue
    ):
        seen_inside_by_others = -1
        with pytest.raises(Rollback):
            async with caller.transaction():
                await job_client.enqueue(OK, queue=unique_queue)
                seen_inside_by_others = await jobs_on(job_client.db, unique_queue)
                raise Rollback
        assert seen_inside_by_others == 0
        assert await jobs_on(job_client.db, unique_queue) == 0

    async def test_a_handle_labelled_for_its_sessions_is_the_same_database(
        self, job_client: JobClient, database_url: str, unique_queue
    ):
        """A handle whose URL differs only in how its sessions are named --
        the housekeeping process's ``fallback_application_name`` -- reaches
        the client's rows: the row rides its transaction. Compared as URL text
        these were "another database", and a deadline that enqueued inside
        the sweeper's transaction was refused on every attempt."""
        labelled = Database(
            merge_connection_parameters(
                database_url, {"fallback_application_name": "pj-label-probe"}
            ),
            max_size=2,
        )
        await labelled.connect()
        try:
            assert labelled.url != job_client.db.url
            assert labelled.same_database_as(job_client.db)
            with pytest.raises(Rollback):
                async with labelled.transaction():
                    await job_client.enqueue(OK, queue=unique_queue)
                    raise Rollback
            assert await jobs_on(job_client.db, unique_queue) == 0
        finally:
            await labelled.disconnect()

    async def test_it_escapes_a_transaction_on_another_database(
        self, job_client: JobClient, elsewhere: Database, unique_queue
    ):
        with pytest.raises(Rollback):
            async with elsewhere.transaction():
                with pytest.raises(CrossDatabaseEnqueue) as refused:
                    await job_client.enqueue(OK, queue=unique_queue)
                assert "after_commit=False" in str(refused.value)
                await job_client.enqueue(OK, queue=unique_queue, after_commit=False)
                raise Rollback
        assert await jobs_on(job_client.db, unique_queue) == 1

    async def test_refused_inside_a_transaction_on_the_clients_own_handle(
        self, job_client: JobClient, unique_queue
    ):
        async with job_client.db.transaction():
            with pytest.raises(ValueError, match="after_commit=False") as refused:
                await job_client.enqueue(OK, queue=unique_queue, after_commit=False)
            assert "own handle" in str(refused.value)
            with pytest.raises(ValueError, match="after_commit=False"):
                await job_client.enqueue_batch(
                    [(OK, {})], queue=unique_queue, after_commit=False
                )
        assert await jobs_on(job_client.db, unique_queue) == 0

    async def test_every_enqueue_surface_takes_it(
        self, database: Database, caller: Database, unique_queue
    ):
        queue = JobQueue(database, name=unique_queue)
        client = queue.client
        with pytest.raises(Rollback):
            async with caller.transaction():
                await client.enqueue_batch(
                    [(OK, {}), (OK, {"x": 2})], queue=unique_queue, after_commit=False
                )
                await queue.enqueue(TxProbe, label="queue", after_commit=False)
                await queue.enqueue_many(
                    TxProbe, [{"label": "a"}, {"label": "b"}], after_commit=False
                )
                await TxProbe.enqueue(
                    client, queue=unique_queue, label="typed", after_commit=False
                )
                await client.enqueue_identified(
                    OK,
                    idempotency_key=f"{unique_queue}:identified",
                    queue=unique_queue,
                    after_commit=False,
                )
                raise Rollback
        assert await jobs_on(database, unique_queue) == 7
        probes: int = await database.query_val(
            "SELECT count(*) FROM jorb WHERE queue = $1 AND job_name = $2",
            unique_queue,
            job_name_of(TxProbe),
        )
        assert probes == 4

    async def test_a_per_job_option_cannot_split_the_batch(
        self, job_client: JobClient, unique_queue
    ):
        with pytest.raises(ValueError, match="after_commit"):
            await job_client.enqueue_batch(
                [(OK, {}, {"after_commit": False})], queue=unique_queue
            )
        assert await jobs_on(job_client.db, unique_queue) == 0


class TestUsing:
    async def test_rides_that_handles_transaction_not_the_innermost(
        self, database: Database, database_url: str, caller: Database, unique_queue
    ):
        """The innermost block is on another handle onto the same database:
        ``using=caller`` puts the row in caller's transaction, so it goes
        with caller's ROLLBACK although the innermost block committed."""
        other = await pjdb.open_database(database_url, min_size=1, max_size=4)
        queue = JobQueue(database, name=unique_queue)
        try:
            with pytest.raises(Rollback):
                async with caller.transaction():
                    async with other.transaction():
                        await queue.enqueue(TxProbe, label="using", using=caller)
                        await queue.enqueue_many(
                            TxProbe, [{"label": "many"}], using=caller
                        )
                        await TxProbe.enqueue(
                            queue.client, queue=unique_queue, label="t", using=caller
                        )
                    raise Rollback
            assert await jobs_on(database, unique_queue) == 0

            # ...and the control: without using=, the same rows ride the
            # innermost block (other's), which committed.
            with pytest.raises(Rollback):
                async with caller.transaction():
                    async with other.transaction():
                        await queue.enqueue(TxProbe, label="innermost")
                    raise Rollback
            assert await jobs_on(database, unique_queue) == 1

            # ...and the converse: the innermost block rolls back, the row
            # rides caller's transaction, which commits.
            async with caller.transaction():
                with pytest.raises(Rollback):
                    async with other.transaction():
                        await queue.client.enqueue_batch(
                            [(OK, {})], queue=unique_queue, using=caller
                        )
                        raise Rollback
            assert await jobs_on(database, unique_queue) == 2
        finally:
            await other.disconnect()

    async def test_a_handle_on_another_database_is_refused(
        self,
        job_client: JobClient,
        caller: Database,
        elsewhere: Database,
        unique_queue,
    ):
        """The innermost block (caller's) is on the client's database, so a
        plain enqueue rides it; ``using=elsewhere`` names the outer block on
        another database, and that is refused by name, writing nothing."""
        with pytest.raises(Rollback):
            async with elsewhere.transaction():
                async with caller.transaction():
                    with pytest.raises(CrossDatabaseEnqueue) as refused:
                        await job_client.enqueue(
                            OK, queue=unique_queue, using=elsewhere
                        )
                    await job_client.enqueue(OK, queue=unique_queue)
                raise Rollback
        assert "after_commit=False" in str(refused.value)
        assert await jobs_on(job_client.db, unique_queue) == 1

    async def test_a_handle_with_no_transaction_writes_now(
        self, job_client: JobClient, caller: Database, unique_queue
    ):
        idle = await pjdb.open_database(job_client.db.url, min_size=1, max_size=2)
        try:
            with pytest.raises(Rollback):
                async with caller.transaction():
                    await job_client.enqueue(OK, queue=unique_queue, using=idle)
                    raise Rollback
            assert await jobs_on(job_client.db, unique_queue) == 1

            async with job_client.db.transaction():
                with pytest.raises(ValueError, match="no transaction open"):
                    await job_client.enqueue(OK, queue=unique_queue, using=idle)
            assert await jobs_on(job_client.db, unique_queue) == 1
        finally:
            await idle.disconnect()

    async def test_using_takes_a_database(self, job_client: JobClient, unique_queue):
        with pytest.raises(TypeError, match="using="):
            await job_client.enqueue(OK, queue=unique_queue, using="primary")  # type: ignore[arg-type]
        assert await jobs_on(job_client.db, unique_queue) == 0
