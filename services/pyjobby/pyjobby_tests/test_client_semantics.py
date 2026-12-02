"""Client-library semantics that only show up with real jobs and real state.

Every test here pins down a behavior the client library got wrong at some
point, so they are written from the application developer's side: enqueue
through the client, let a REAL worker run the job, and read the answer back
through the same client API an application would use.

Covered:

- results are whatever the job returned — falsy values and plain strings are
  results, not "no result"
- get_job_result() and wait_for_result() must agree about the same job
- cancel_jobs() is cancel_job() applied to a list (running jobs included)
- cancel/retry/rerun answer the operator verb's outcome and refuse by name —
  a missing job is JobNotFound, a state they will not touch OperatingRefused
- a closed client opens nothing new (no leaked LISTEN connection)
- an unstorable argument is the enqueuer's error, not a worker's
- a priority above the workers' claim ceiling is refused at every door
  rather than becoming a job nothing will ever claim
"""

from __future__ import annotations

import asyncio
import gc

import pytest
import pytest_asyncio
from hyperdjango.audit import Actor, ActorVia
from hyperdjango.db import ProgrammingError
from hyperdjango.jobs import Job, JobClient, schema
from hyperdjango.jobs.client import SyncJobClient
from hyperdjango.jobs.db import JobState
from hyperdjango.jobs.enqueue_rules import DEFAULT_PRIORITY_CEILING
from hyperdjango.jobs.operating import JobNotFound, OperatingRefused
from hyperdjango.urlsafe import redact_url_password

from pyjobby_tests.schema_fixtures import ScratchSchemas

from .conftest import reserved_unused_port, wait_for_job_state

pytestmark = pytest.mark.asyncio


# ---------------------------------------------------------------------------
# Jobs whose results are legitimately falsy / non-dict. Module scope so the
# worker resolves them by dotted path (tests.test_client_semantics.<Name>).
# ---------------------------------------------------------------------------


class CountJob(Job):
    """Returns a number — which may legitimately be 0."""

    async def task(self, n: int = 0) -> int:
        return n


class FlagJob(Job):
    """Returns a bool — which may legitimately be False."""

    async def task(self, flag: bool = False) -> bool:
        return flag


class ListJob(Job):
    """Returns a list — which may legitimately be empty."""

    async def task(self, items: list | None = None) -> list:
        return items or []


class StringJob(Job):
    """Returns a bare string (not a JSON document)."""

    async def task(self, text: str = "done") -> str:
        return text


@pytest_asyncio.fixture
async def client(db_pool):
    return JobClient(db_pool)


async def run_to_completion(client: JobClient, db_pool, queue: str, **options) -> int:
    """Enqueue, wait for the worker to finish it, return the job id."""
    job_id = await client.enqueue(queue=queue, **options)
    await wait_for_job_state(db_pool, job_id, ("finished",), timeout=20)
    return job_id


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------


class TestJobResults:
    async def test_zero_is_a_result_not_a_missing_one(
        self, client, db_pool, live_worker, unique_queue
    ):
        """A job that returns 0 has a result of 0. Reporting None here made
        every falsy return value indistinguishable from 'nothing stored'."""
        await live_worker()
        job_id = await run_to_completion(
            client,
            db_pool,
            unique_queue,
            job_name="pyjobby_tests.test_client_semantics.CountJob",
            n=0,
        )

        assert await client.get_job_result(job_id) == 0
        # ...and the waiting API must not disagree with the reading one
        assert await client.wait_for_result(job_id, timeout=10) == 0

    @pytest.mark.parametrize(
        ("job_name", "kwargs", "expected"),
        [
            ("FlagJob", {"flag": False}, False),
            ("ListJob", {"items": []}, []),
            ("StringJob", {"text": ""}, ""),
        ],
    )
    async def test_falsy_results_survive_the_round_trip(
        self, client, db_pool, live_worker, unique_queue, job_name, kwargs, expected
    ):
        await live_worker()
        job_id = await run_to_completion(
            client,
            db_pool,
            unique_queue,
            job_name=f"pyjobby_tests.test_client_semantics.{job_name}",
            **kwargs,
        )

        assert await client.get_job_result(job_id) == expected
        assert await client.wait_for_result(job_id, timeout=10) == expected

    async def test_string_result_is_returned_verbatim(
        self, client, db_pool, live_worker, unique_queue
    ):
        """A string result is the job's string. Re-parsing it as JSON blew up
        (JSONDecodeError) on every job that returned plain text."""
        await live_worker()
        job_id = await run_to_completion(
            client,
            db_pool,
            unique_queue,
            job_name="pyjobby_tests.test_client_semantics.StringJob",
            text="woke",
        )

        assert await client.get_job_result(job_id) == "woke"
        assert await client.wait_for_result(job_id, timeout=10) == "woke"

    async def test_unfinished_and_missing_jobs_have_no_result(
        self, client, unique_queue
    ):
        job_id = await client.enqueue(
            "pyjobby_tests.test_client_semantics.CountJob", queue=unique_queue
        )
        assert await client.get_job_result(job_id) is None
        assert await client.get_job_result(job_id + 10_000_000) is None


# ---------------------------------------------------------------------------
# Cancel over a list
# ---------------------------------------------------------------------------


class TestCancelJobs:
    async def test_running_jobs_get_a_cancellation_request(
        self, client, db_pool, live_worker, unique_queue
    ):
        """cancel_jobs is cancel_job for a list: a running job is asked to
        stop, not silently skipped."""
        await live_worker()
        running = await client.enqueue(
            "pyjobby_tests.dxe_jobs.SlowJob", queue=unique_queue, seconds=30
        )
        await wait_for_job_state(db_pool, running, ("running",))
        queued = await client.enqueue(
            "pyjobby_tests.dxe_jobs.SlowJob",
            queue=unique_queue,
            seconds=30,
            priority=200,
        )

        outcome = await client.cancel_jobs([queued, running])

        assert [o.job_id for o in outcome.outcomes] == [queued, running]
        assert outcome.outcomes[0].state is JobState.CANCELLED
        assert outcome.outcomes[1].cancel_requested
        assert outcome.refused == ()
        assert (await client.get_job(queued)).state == "cancelled"
        row = await wait_for_job_state(db_pool, running, ("cancelled",))
        assert row["state"] == "cancelled"

    async def test_cancelled_job_is_stamped_finished(
        self, client, db_pool, unique_queue
    ):
        """The single-job verb records when the job stopped; the list one
        must not leave a terminal job with finished_at IS NULL."""
        job_id = await client.enqueue(
            "pyjobby_tests.dxe_jobs.OkJob", queue=unique_queue, x=1
        )

        assert len((await client.cancel_jobs([job_id])).outcomes) == 1

        row = await db_pool.query_one(
            "SELECT state, finished_at FROM jorb WHERE id = $1", job_id
        )
        assert row["state"] == "cancelled"
        assert row["finished_at"] is not None

    async def test_terminal_and_missing_jobs_are_refused_by_name(
        self, client, db_pool, unique_queue
    ):
        job_id = await client.enqueue(
            "pyjobby_tests.dxe_jobs.OkJob", queue=unique_queue, x=1
        )
        await db_pool.execute(
            "UPDATE jorb SET state = 'finished' WHERE id = $1", job_id
        )
        missing = job_id + 10_000_000

        outcome = await client.cancel_jobs([job_id, missing])

        assert outcome.outcomes == ()
        assert outcome.refused == (
            (job_id, f"Job {job_id} is finished: it already has its outcome"),
            (missing, f"Job {missing} not found"),
        )
        assert (await client.get_job(job_id)).state == "finished"


# ---------------------------------------------------------------------------
# Refused cancel/retry/rerun
# ---------------------------------------------------------------------------


class TestRefusedVerbsRaiseByName:
    """cancel/retry/rerun answer the operator verb's outcome, and refuse with
    its named exceptions: a missing job is JobNotFound (the 404 everywhere),
    a state the verb will not touch is OperatingRefused naming the state --
    the same answers the admin API, the CLI and the live feed give."""

    MISSING_ID = 2**62

    async def test_cancel_of_a_missing_job_is_not_found(self, client):
        with pytest.raises(JobNotFound, match=f"Job {self.MISSING_ID} not found"):
            await client.cancel_job(self.MISSING_ID)

    async def test_retry_of_a_missing_job_is_not_found(self, client):
        with pytest.raises(JobNotFound):
            await client.retry_job(self.MISSING_ID)

    async def test_rerun_of_a_missing_job_is_not_found(self, client):
        with pytest.raises(JobNotFound):
            await client.rerun_job(self.MISSING_ID, fresh=False)

    async def test_queued_job_is_refused_by_retry_and_rerun_alike(
        self, client, unique_queue
    ):
        """A live job is neither retriable (it has not failed) nor rerunnable
        (it has not finished), and neither refusal touches it."""
        job_id = await client.enqueue(
            "pyjobby_tests.dxe_jobs.OkJob", queue=unique_queue, x=1
        )

        with pytest.raises(OperatingRefused, match=f"Job {job_id} is queued"):
            await client.retry_job(job_id)
        with pytest.raises(OperatingRefused, match=f"Job {job_id} is queued"):
            await client.rerun_job(job_id)
        assert (await client.get_job(job_id)).state == "queued"

    async def test_an_actor_is_recorded_in_the_history(self, client, unique_queue):
        """An application acting for an account names it, as the admin API
        does; without one the cancel is recorded as no one's."""
        job_id = await client.enqueue(
            "pyjobby_tests.dxe_jobs.OkJob", queue=unique_queue, x=1
        )

        await client.cancel_job(
            job_id, actor=Actor(id=42, via=ActorVia.SESSION), reason="asked"
        )

        row = await client.db.query_one(
            "SELECT actor_id, actor_via, detail FROM jorb_history "
            "WHERE job_id = $1 AND event = 'cancelled'",
            job_id,
        )
        assert (row["actor_id"], row["actor_via"]) == (42, "session")
        assert row["detail"]["reason"] == "asked"

    async def test_cancel_and_wait_still_answers_with_a_state(
        self, client, unique_queue
    ):
        """cancel_and_wait is the exception: it reports the job's STATE, not
        the outcome, and None when there was nothing to cancel."""
        job_id = await client.enqueue(
            "pyjobby_tests.dxe_jobs.OkJob", queue=unique_queue, x=1
        )

        assert await client.cancel_and_wait(job_id) == "cancelled"
        assert await client.cancel_and_wait(self.MISSING_ID) is None


# ---------------------------------------------------------------------------
# Connection lifecycle
# ---------------------------------------------------------------------------


class TestClientLifecycle:
    async def test_closed_client_opens_no_listener(self, db_pool):
        """A wait attempted after close() used to open a fresh LISTEN
        subscription that nothing would ever close — one leak per call.

        The client's waits ride its subscriptions on the process listener
        (``hyperdjango.listen``), so "opens no listener" is "holds no
        subscription": none after close(), and none opened by a later
        wait."""
        # the constructor-passed Database is the caller's, so client.close()
        # deliberately leaves it open
        client = JobClient(db_pool)

        assert client._ensure_listener() is True
        # done, event, stream, dag_done
        assert len(client._subscriptions) == 4
        await client.close()
        assert client._subscriptions == ()

        assert client._ensure_listener() is False
        assert client._subscriptions == ()
        assert client.listening is False

        # the wait still degrades safely: no subscription is opened, and the
        # caller's still-open Database answers the existence probe, which
        # fails fast on a job that is not there
        with pytest.raises(Exception, match="does not exist"):
            await client.wait_for_result(1, timeout=5)

        assert client._subscriptions == ()
        assert client._listen_loop is None

    async def test_close_leaves_a_caller_provided_pool_open(self, db_pool):
        """A Database handed to the constructor is the CALLER's — an
        application routinely shares one between its ORM and this client,
        and close() disconnecting it would take the whole process's database
        access down with one client."""
        client = JobClient(db_pool)
        await client.close()
        # the caller's Database still works after the client is gone
        assert await db_pool.query_val("SELECT 41 + 1") == 42

    async def test_close_closes_the_pool_it_created_itself(self, database_url):
        """A Database opened by create() is the client's own and IS
        disconnected — the caller never saw it, so nobody else can."""
        client = await JobClient.create(database_url, min_size=1, max_size=2)
        database = client.db
        assert await database.query_val("SELECT 1") == 1
        await client.close()
        with pytest.raises(RuntimeError, match="not connected"):
            await database.query_val("SELECT 1")


class TestEventReads:
    """get_event()/wait_for_event() answer 'never' as an error, not a hang.

    Both default to timeout=None (wait forever), so a condition under which
    the event can never be published must raise — otherwise a stale job id
    blocks a caller forever with no exception and no log line.
    """

    async def test_get_event_on_a_nonexistent_job_fails_fast(self, db_pool, client):
        ghost = await db_pool.query_val(
            """INSERT INTO jorb (job_name, kwargs, queue, state)
               VALUES ('x.Gone', '{}', 'q', 'finished') RETURNING id"""
        )
        await db_pool.execute("DELETE FROM jorb WHERE id = $1", ghost)

        with pytest.raises(Exception, match="does not exist"):
            await client.get_event(ghost, "anything")

    async def test_get_event_on_a_job_that_ended_without_the_key_fails_fast(
        self, db_pool, client, unique_queue
    ):
        job_id = await db_pool.query_val(
            """INSERT INTO jorb (job_name, kwargs, queue, state, finished_at)
               VALUES ('x.Done', '{}', $1, 'finished', now()) RETURNING id""",
            unique_queue,
        )

        with pytest.raises(Exception, match="without publishing"):
            await client.get_event(job_id, "never_published")

    async def test_get_event_still_reads_an_event_of_a_finished_job(
        self, db_pool, client, unique_queue
    ):
        """Terminal-with-the-key is the normal late read and must keep
        working: events outlive their publisher on purpose."""
        job_id = await db_pool.query_val(
            """INSERT INTO jorb (job_name, kwargs, queue, state, finished_at)
               VALUES ('x.Done', '{}', $1, 'finished', now()) RETURNING id""",
            unique_queue,
        )
        await db_pool.execute(
            "INSERT INTO jorb_event (job_id, key, value) VALUES ($1, $2, $3)",
            job_id,
            "phase",
            {"at": "end"},
        )

        assert await client.get_event(job_id, "phase") == {"at": "end"}

    async def test_wait_for_event_accepts_a_published_null(
        self, db_pool, client, unique_queue
    ):
        """Row PRESENCE is what 'published' means: set_event(key, None) is a
        legitimate publish, and a waiter keyed on non-null value starved on
        an event that had been there all along."""
        job_id = await db_pool.query_val(
            """INSERT INTO jorb (job_name, kwargs, queue, state)
               VALUES ('x.Running', '{}', $1, 'running') RETURNING id""",
            unique_queue,
        )
        # what set_event(key, None) really writes: jsonb 'null' (the column
        # is NOT NULL), which decodes back to Python None
        await db_pool.execute(
            "INSERT INTO jorb_event (job_id, key, value)"
            " VALUES ($1, $2, 'null'::jsonb)",
            job_id,
            "empty",
        )

        assert await client.wait_for_event(job_id, "empty", timeout=5) is None


class TestEnqueueBatchFidelity:
    """A batched enqueue means exactly what the same single enqueue means.

    The batch used to write six columns and silently drop everything else —
    retry policy, pending_key, tags — so converting a loop of enqueue()
    calls into a batch (the documented performance advice) changed what the
    jobs meant. Every row now goes through build_enqueue_row.
    """

    async def test_batch_rows_carry_the_full_option_set(
        self, db_pool, client, unique_queue
    ):
        ids = await client.enqueue_batch(
            [
                ("x.A", {"n": 1}, {"pending_key": f"{unique_queue}:1"}),
                ("x.B", {"n": 2}, {"priority": 5, "tags": {"tenant": "t2"}}),
            ],
            queue=unique_queue,
            max_attempts=3,
            timeout_seconds=120,
            tags={"tenant": "t1"},
        )
        rows = await db_pool.query(
            "SELECT * FROM jorb WHERE id = ANY($1) ORDER BY id", ids
        )

        assert [r["job_name"] for r in rows] == ["x.A", "x.B"]
        assert [r["kwargs"] for r in rows] == [{"n": 1}, {"n": 2}]
        assert rows[0]["pending_key"] == f"{unique_queue}:1"
        assert [r["priority"] for r in rows] == [100, 5]
        assert [(await client.get_job(job_id)).tags for job_id in ids] == [
            {"tenant": "t1"},
            {"tenant": "t2"},
        ]
        for r in rows:
            assert r["max_attempts"] == 3
            assert r["timeout_seconds"] == 120
            # not named: NULL, resolved by the worker (class, else default)
            assert r["retry_strategy"] is None
            assert r["admin_data"] == {}

    async def test_batch_dependency_rows_are_inserted_waiting(
        self, db_pool, client, unique_queue
    ):
        upstream = await client.enqueue("x.Up", queue=unique_queue)
        (waiter,) = await client.enqueue_batch(
            [("x.Down", {}, {"waitfor_job": upstream})],
            queue=unique_queue,
        )

        assert (
            await db_pool.query_val("SELECT state FROM jorb WHERE id = $1", waiter)
        ) == "waiting"

    async def test_batch_payload_keys_never_collide_with_options(
        self, db_pool, client, unique_queue
    ):
        """The batch keeps payload and options in separate namespaces: a job
        whose task() takes an argument named `queue` receives it."""
        (job_id,) = await client.enqueue_batch(
            [("x.A", {"queue": "payload-value", "priority": "mine"})],
            queue=unique_queue,
        )
        row = await db_pool.query_one("SELECT * FROM jorb WHERE id = $1", job_id)

        assert row["queue"] == unique_queue
        assert row["kwargs"] == {"queue": "payload-value", "priority": "mine"}

    async def test_batch_refuses_a_misspelled_option_by_name(
        self, client, unique_queue
    ):
        """With the payload in its own dict, a leftover keyword can only be
        a misspelled option — refused before any row is written."""
        with pytest.raises(ValueError, match="max_retrys"):
            await client.enqueue_batch(
                [("x.A", {})],
                queue=unique_queue,
                max_retrys=3,
            )


class TestOneCallWorkflows:
    """The request/response shapes users otherwise hand-roll."""

    async def test_run_enqueues_and_returns_the_result(
        self, live_worker, unique_queue, client
    ):
        await live_worker()
        result = await client.run(
            f"{__name__}.CountJob", queue=unique_queue, timeout=20, n=7
        )
        assert result == 7

    async def test_handle_result_waits_like_the_machine_one(
        self, live_worker, unique_queue, client
    ):
        """`await handle.result()` means the same thing on both handle
        kinds now; the non-blocking peek is get_job_result()."""
        await live_worker()
        handle = await client.enqueue_handle(
            f"{__name__}.CountJob", queue=unique_queue, n=3
        )
        assert await handle.result(timeout=20) == 3

    async def test_wait_for_group_returns_when_every_member_finishes(
        self, live_worker, unique_queue, client, db_pool
    ):
        await live_worker()
        leader = await client.enqueue(f"{__name__}.CountJob", queue=unique_queue, n=1)
        await db_pool.execute("UPDATE jorb SET run_group = $1 WHERE id = $1", leader)
        await client.enqueue(
            f"{__name__}.CountJob", queue=unique_queue, run_group=leader, n=2
        )

        assert await client.wait_for_group(leader, timeout=20) == 2

    async def test_wait_for_group_raises_when_a_member_fails(
        self, unique_queue, client, db_pool
    ):
        leader = await db_pool.query_val(
            """INSERT INTO jorb (job_name, kwargs, queue, state)
               VALUES ('x.Gone', '{}', $1, 'dead_lettered') RETURNING id""",
            unique_queue,
        )
        await db_pool.execute("UPDATE jorb SET run_group = $1 WHERE id = $1", leader)

        with pytest.raises(Exception, match="cannot finish"):
            await client.wait_for_group(leader, timeout=5)

    async def test_wait_for_group_with_no_members_fails_fast(self, client):
        with pytest.raises(LookupError):
            await client.wait_for_group(2**40, timeout=5)


class TestErrorSurface:
    async def test_job_errors_carry_the_job_id(self, client, db_pool):
        ghost = await db_pool.query_val(
            """INSERT INTO jorb (job_name, kwargs, queue, state)
               VALUES ('x.Gone', '{}', 'q', 'finished') RETURNING id"""
        )
        await db_pool.execute("DELETE FROM jorb WHERE id = $1", ghost)

        from hyperdjango.jobs import JobError

        with pytest.raises(JobError) as raised:
            await client.wait_for_result(ghost, timeout=5)
        assert raised.value.job_id == ghost

    async def test_get_jobs_refuses_an_unknown_order_by(self, client):
        """It used to fall back to created-order silently — rows in the
        wrong order with nothing to say so."""
        with pytest.raises(ValueError, match="order_by"):
            await client.get_jobs(order_by="cleverness")

    async def test_get_jobs_accepts_priority_as_the_api_name_for_prio(
        self, client, unique_queue, db_pool
    ):
        low = await client.enqueue("x.A", queue=unique_queue, priority=900)
        high = await client.enqueue("x.B", queue=unique_queue, priority=5)

        rows = await client.get_jobs(
            queue=unique_queue, order_by="priority", ascending=True
        )
        assert [r.id for r in rows] == [high, low]


def _is_async_surface(member: object) -> bool:
    """Is this class-dict entry part of the async client's public surface?

    Coroutine functions AND async GENERATORS: `read_stream` is the second
    kind, and a check written only around `iscoroutinefunction` waves every
    streaming method through unexamined -- which is exactly what the presence
    test found and the two signature tests below did not.
    """
    import inspect

    return inspect.iscoroutinefunction(member) or inspect.isasyncgenfunction(member)


class TestSyncFacadeParity:
    async def test_every_public_async_method_has_a_sync_counterpart(self):
        """SyncJobClient is written out by hand, so it can fall behind.

        Deliberate metaprogramming over the class dictionaries, like the
        SyncMachine mirror test: a method added to JobClient without a sync
        wrapper is invisible until a script author calls it, and scripts
        are exactly the callers least likely to be covered by tests.

        Async GENERATORS count as public async surface too (read_stream is
        one): they are not coroutine functions, so a presence check written
        only around `iscoroutinefunction` would wave every future streaming
        method through unmirrored.
        """

        excluded = {
            # JobHandle's methods are coroutines bound to the async client;
            # run()/wait_for_result() are the sync shapes of that workflow
            "enqueue_handle",
        }
        async_public = {
            name
            for name, member in vars(JobClient).items()
            if not name.startswith("_") and _is_async_surface(member)
        }
        sync_names = set(vars(SyncJobClient))
        missing = sorted(async_public - excluded - sync_names)
        assert not missing, (
            f"JobClient methods with no SyncJobClient wrapper: {missing}"
        )

    async def test_every_sync_counterpart_keeps_the_async_parameters(self):
        """A name match is not a signature match: a wrapper that silently
        drops a keyword (window, timeout, ...) type-checks and passes the
        presence test above while quietly denying sync callers a capability
        the async client has. Compare the parameter NAMES, method by method.

        Async GENERATORS are in scope here too (`_is_async_surface`). The
        presence test already counted them; these two did not, so a streaming
        method was required to EXIST on the sync facade and then allowed to
        take whatever arguments it liked."""
        import inspect

        from hyperdjango.jobs.client import SyncJobClient

        offenders: dict[str, list[str]] = {}
        for name, member in vars(JobClient).items():
            if name.startswith("_") or not _is_async_surface(member):
                continue
            sync = vars(SyncJobClient).get(name)
            if sync is None:
                continue  # covered by the presence test
            sync_sig = inspect.signature(sync)
            kinds = {p.kind for p in sync_sig.parameters.values()}
            # A wrapper that forwards through **kwargs (and/or *args) accepts
            # every keyword the async method takes, so nothing is truly
            # dropped. Only an explicitly-enumerated wrapper that OMITS a
            # parameter denies it -- which is the drift this test exists for.
            forwards_kw = inspect.Parameter.VAR_KEYWORD in kinds
            forwards_pos = inspect.Parameter.VAR_POSITIONAL in kinds
            dropped = []
            for pname, p in inspect.signature(member).parameters.items():
                if pname == "self" or pname in sync_sig.parameters:
                    continue
                keywordable = p.kind in (
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                    inspect.Parameter.KEYWORD_ONLY,
                    # the async method's own **kwargs is forwarded by the
                    # sync **kwargs whatever either one names it
                    inspect.Parameter.VAR_KEYWORD,
                )
                positionable = p.kind in (
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                    inspect.Parameter.VAR_POSITIONAL,
                )
                if (forwards_kw and keywordable) or (forwards_pos and positionable):
                    continue
                dropped.append(pname)
            if dropped:
                offenders[name] = sorted(dropped)
        assert not offenders, (
            f"SyncJobClient wrappers dropping async parameters: {offenders}"
        )

    async def test_every_sync_counterpart_keeps_the_names_and_defaults(self):
        """The test above cannot see a wrapper that RENAMED a parameter.

        A `**kwargs` wrapper waves every keyword through, so nothing is
        "dropped" — but the name a caller has to write is the wrapper's, not
        the async method's. SyncJobClient.create_pipeline took ``jobs`` where
        JobClient.create_pipeline takes ``steps``, so
        ``client.create_pipeline(steps=[...])`` — the call the documentation
        promises is identical on both clients — was a TypeError, and no
        signature test noticed.

        Two rules, one per wrapper shape:

        * a wrapper that ENUMERATES parameters must use the async method's
          names, in the async method's order, with the async method's
          defaults — otherwise it is a differently-shaped method wearing the
          same name;
        * a wrapper that forwards through ``*args``/``**kwargs`` must still
          NAME the async method's required parameters, so that forwarding is
          checked against something rather than being unconditionally
          exempt.
        """
        import inspect

        from hyperdjango.jobs.client import SyncJobClient

        empty = inspect.Parameter.empty
        variadic = (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)

        offenders: dict[str, str] = {}
        for name, member in vars(JobClient).items():
            if name.startswith("_") or not _is_async_surface(member):
                continue
            sync = vars(SyncJobClient).get(name)
            if sync is None:
                continue  # covered by the presence test

            async_params = [
                p
                for pname, p in inspect.signature(member).parameters.items()
                if pname != "self"
            ]
            async_by_name = {p.name: p for p in async_params}
            async_order = [p.name for p in async_params]
            sync_params = [
                p
                for pname, p in inspect.signature(sync).parameters.items()
                if pname != "self"
            ]
            enumerated = [p for p in sync_params if p.kind not in variadic]

            complaint = None
            for p in enumerated:
                target = async_by_name.get(p.name)
                if target is None:
                    complaint = (
                        f"names {p.name!r}, which JobClient.{name} does not "
                        f"take (it takes {async_order})"
                    )
                    break
                if p.default != target.default or (
                    (p.default is empty) is not (target.default is empty)
                ):
                    complaint = (
                        f"{p.name} defaults to {p.default!r}, "
                        f"JobClient.{name}'s to {target.default!r}"
                    )
                    break

            if complaint is None:
                positions = [
                    async_order.index(p.name)
                    for p in enumerated
                    if p.name in async_order
                ]
                if positions != sorted(positions):
                    complaint = (
                        f"orders {[p.name for p in enumerated]} differently "
                        f"from JobClient.{name}'s {async_order}"
                    )

            if complaint is None:
                required = [
                    p.name
                    for p in async_params
                    if p.default is empty and p.kind not in variadic
                ]
                unnamed = [r for r in required if r not in {p.name for p in enumerated}]
                if unnamed:
                    complaint = (
                        f"forwards required parameter(s) {unnamed} without "
                        f"naming them, so nothing checks the name a caller "
                        f"has to write"
                    )

            if complaint is not None:
                offenders[name] = complaint

        assert not offenders, f"SyncJobClient signature mismatches: {offenders}"

    async def test_every_sync_method_mirrors_something_on_the_async_client(self):
        """The other direction, which nothing checked.

        Every test above walks JobClient and asks what SyncJobClient is
        missing. None of them walks SyncJobClient -- so a wrapper for a method
        that was RENAMED or REMOVED on the async client stays behind as a
        method that mirrors nothing, and the failure a caller gets is an
        AttributeError from inside the facade rather than at the call.

        The exclusions are the sync facade's OWN surface, and each is a thing
        the async client legitimately does differently: lifecycle it manages
        itself (its background loop, its context manager), and the
        constructors that build it.
        """

        from hyperdjango.jobs.client import SyncJobClient

        excluded = {
            # the facade's own lifecycle. The async client is closed with an
            # `await` and entered with `async with`, so these three have no
            # async counterpart by construction.
            "close",
            "__enter__",
            "__exit__",
            "__init__",
            # the wrapper machinery itself -- what every method below calls to
            # get from a synchronous frame onto that loop
            "_run",
        }
        async_names = set(vars(JobClient))
        # NOT filtered by leading underscore: an internal that is genuinely
        # the facade's own belongs in the list above by name, where a reader
        # can see the whole of what this test forgives. A blanket `_`-prefix
        # skip would forgive the next one silently.
        orphans = sorted(
            name
            for name, member in vars(SyncJobClient).items()
            if name not in excluded
            and (callable(member) or isinstance(member, property))
            and name not in async_names
        )
        assert not orphans, (
            f"SyncJobClient methods that mirror nothing on JobClient: "
            f"{orphans}. Either the async method was renamed and the wrapper "
            f"was not, or the wrapper outlived it."
        )

    async def test_a_database_url_builds_a_working_sync_client(self, database_url):
        """Scripts and cron jobs are what the sync facade is built for: given
        the database's URL, it opens its own Database and works."""

        def _drive() -> bool:
            with SyncJobClient(database_url, min_size=1, max_size=2) as client:
                return client.health_check()

        assert await asyncio.to_thread(_drive) is True

    async def test_construction_failure_does_not_leak_the_event_loop(self):
        """An unreachable database raises out of __init__, which leaves no
        object to close() — so the loop must be closed before the exception
        propagates, or a retry loop leaks one loop (kqueue/epoll fd +
        self-pipe) per attempt."""

        def _count_loops() -> int:
            # type(), not isinstance(): isinstance reads __class__, and a
            # lazy proxy in the heap (the platform's settings) answers that by
            # loading itself -- which counting loops must not do.
            return sum(
                1
                for o in gc.get_objects()
                if issubclass(type(o), asyncio.AbstractEventLoop)
            )

        def _attempt(port: int) -> None:
            before = _count_loops()
            for _ in range(5):
                with pytest.raises(Exception):
                    SyncJobClient(f"postgresql://nobody@127.0.0.1:{port}/none")
            gc.collect()
            after = _count_loops()
            assert after <= before + 1, f"leaked loops: {before} -> {after}"

        with reserved_unused_port() as port:
            await asyncio.to_thread(_attempt, port)


class TestEnqueueValidation:
    async def test_unserializable_kwargs_fail_at_enqueue(self, client, unique_queue):
        """A value the database cannot store must be the caller's error, not
        a crash inside a worker minutes later. The platform refuses a value
        with no JSON form by name (a ValueError naming the argument and the
        value), before any row is written."""
        with pytest.raises(ValueError, match=r"\['n'\].*is not a JSON value"):
            await client.enqueue(
                "pyjobby_tests.test_client_semantics.CountJob",
                queue=unique_queue,
                n={"a", "set"},
            )
        assert await client.queue_depth(unique_queue) == 0


class TestPriorityCeiling:
    """A priority above the workers' ceiling is refused at every door.

    Workers claim `priority <= their ceiling` (`hyper jobs worker --priority-ceiling`, default 1000),
    and LOWER is MORE urgent — so "low priority, whenever" gets written as a
    big number and means NEVER: queued forever, no error, no retry, no dead letters,
    nothing in `doctor`. The client cannot see the fleet's ceiling, so it
    takes the deployment's word for it and refuses everything above.
    """

    async def test_enqueue_refuses_and_writes_nothing(self, client, unique_queue):
        with pytest.raises(ValueError) as refused:
            await client.enqueue(
                "pyjobby_tests.test_client_semantics.CountJob",
                queue=unique_queue,
                priority=1001,
                n=1,
            )
        assert "priority 1001 is above the worker priority ceiling (1000)" in str(
            refused.value
        )
        assert await client.queue_depth(unique_queue) == 0

        # the ceiling itself is claimable, and therefore allowed
        job_id = await client.enqueue(
            "pyjobby_tests.test_client_semantics.CountJob",
            queue=unique_queue,
            priority=1000,
            n=1,
        )
        assert (
            await client.db.query_val("SELECT priority FROM jorb WHERE id = $1", job_id)
        ) == 1000

    async def test_a_batch_is_refused_before_any_row_is_written(
        self, client, unique_queue
    ):
        with pytest.raises(ValueError) as refused:
            await client.enqueue_batch(
                [
                    ("pyjobby_tests.test_client_semantics.CountJob", {"n": i})
                    for i in range(50)
                ],
                queue=unique_queue,
                priority=5000,
            )
        assert "above the worker priority ceiling (1000)" in str(refused.value)
        assert await client.queue_depth(unique_queue) == 0

    async def test_changing_a_priority_cannot_hide_a_job_either(
        self, client, unique_queue
    ):
        """The same black hole through a different door: a queued job moved
        above the ceiling is exactly as unclaimable as one enqueued there."""
        job_id = await client.enqueue(
            "pyjobby_tests.test_client_semantics.CountJob",
            queue=unique_queue,
            priority=100,
            n=1,
        )

        with pytest.raises(ValueError):
            await client.set_priority(job_id, 2000)
        with pytest.raises(ValueError):
            await client.bulk_update_priority([job_id], 2000)
        assert (
            await client.db.query_val("SELECT priority FROM jorb WHERE id = $1", job_id)
        ) == 100

        # a legal move still works
        assert (await client.set_priority(job_id, 900)).priority == 900
        assert (
            await client.db.query_val("SELECT priority FROM jorb WHERE id = $1", job_id)
        ) == 900

    async def test_a_declared_ceiling_permits_exactly_what_it_declares(
        self, client, unique_queue
    ):
        """`priority_ceiling` is the deployment saying what its workers run with:
        it moves the line, it does not remove it."""
        loud = JobClient(client.db, priority_ceiling=5000)
        job_id = await loud.enqueue(
            "pyjobby_tests.test_client_semantics.CountJob",
            queue=unique_queue,
            priority=5000,
            n=1,
        )
        assert (
            await client.db.query_val("SELECT priority FROM jorb WHERE id = $1", job_id)
        ) == 5000

        with pytest.raises(ValueError) as refused:
            await loud.enqueue(
                "pyjobby_tests.test_client_semantics.CountJob",
                queue=unique_queue,
                priority=5001,
                n=1,
            )
        assert "above the worker priority ceiling (5000)" in str(refused.value)

        # ...and one call can declare it without changing the client
        one_off = await client.enqueue(
            "pyjobby_tests.test_client_semantics.CountJob",
            queue=unique_queue,
            priority=5000,
            priority_ceiling=5000,
            n=1,
        )
        assert (
            await client.db.query_val(
                "SELECT priority FROM jorb WHERE id = $1", one_off
            )
        ) == 5000

    async def test_the_outbox_path_is_held_to_the_clients_ceiling(
        self, client, unique_queue
    ):
        """An enqueue inside the caller's open transaction (the outbox: it
        joins that transaction) is refused above the client's ceiling like
        any other, and the refusal writes nothing into the transaction --
        while an enqueue at the ceiling inside the same transaction commits
        with it."""
        async with client.db.transaction():
            with pytest.raises(ValueError) as refused:
                await client.enqueue(
                    "pyjobby_tests.test_client_semantics.CountJob",
                    queue=unique_queue,
                    priority=5000,
                    n=1,
                )
            assert "above the worker priority ceiling (1000)" in str(refused.value)
            # the caller's transaction never saw an INSERT
            assert (
                await client.db.query_val(
                    "SELECT count(*) FROM jorb WHERE queue = $1", unique_queue
                )
                == 0
            )
            accepted = await client.enqueue(
                "pyjobby_tests.test_client_semantics.CountJob",
                queue=unique_queue,
                priority=1000,
                n=1,
            )
        assert await client.db.query_val(
            "SELECT array_agg(id) FROM jorb WHERE queue = $1", unique_queue
        ) == [accepted]


class TestDeclaredCeiling:
    """The ceiling a client is constructed with is the ceiling it enforces.

    It is the deployment's declaration of what its workers run with
    (`hyper jobs worker --priority-ceiling`): a client created with it must refuse what those
    workers would never claim, through every constructor -- the async
    client's own ``create()`` and the sync facade.
    """

    async def test_the_declared_ceiling_is_the_clients_ceiling(
        self, database_url, unique_queue
    ):
        client = await JobClient.create(
            database_url, min_size=1, max_size=2, priority_ceiling=500
        )
        try:
            assert client.priority_ceiling == 500

            with pytest.raises(ValueError) as refused:
                await client.enqueue(
                    "pyjobby_tests.test_client_semantics.CountJob",
                    queue=unique_queue,
                    priority=501,
                    n=1,
                )
            assert "above the worker priority ceiling (500)" in str(refused.value)

            # the declared ceiling itself is still claimable
            job_id = await client.enqueue(
                "pyjobby_tests.test_client_semantics.CountJob",
                queue=unique_queue,
                priority=500,
                n=1,
            )
            assert (
                await client.db.query_val(
                    "SELECT priority FROM jorb WHERE id = $1", job_id
                )
            ) == 500
        finally:
            await client.close()

    async def test_an_undeclared_ceiling_is_the_platform_default(self, database_url):
        client = await JobClient.create(database_url, min_size=1, max_size=2)
        try:
            assert client.priority_ceiling == DEFAULT_PRIORITY_CEILING
        finally:
            await client.close()

    async def test_the_sync_facade_takes_the_ceiling_too(self, database_url):
        """Scripts and cron jobs declare it the same way."""

        def _drive() -> int:
            with SyncJobClient(
                database_url, min_size=1, max_size=2, priority_ceiling=500
            ) as client:
                return client._client.priority_ceiling

        assert await asyncio.to_thread(_drive) == 500

    async def test_a_ceiling_of_zero_is_a_ceiling_not_an_absent_value(
        self, database_url, unique_queue
    ):
        """`priority_ceiling=0` is a fleet that claims ONLY priority-0 work.

        It is also the one value `or` cannot tell from "nothing declared",
        and getting that wrong hands the client the 1000 default -- so it
        would accept, silently, exactly the work its workers refuse to claim.
        Both doors are checked: the ceiling itself is still enqueueable, one
        above it is not.
        """
        client = await JobClient.create(
            database_url, min_size=1, max_size=2, priority_ceiling=0
        )
        try:
            assert client.priority_ceiling == 0

            with pytest.raises(ValueError) as refused:
                await client.enqueue(
                    "pyjobby_tests.test_client_semantics.CountJob",
                    queue=unique_queue,
                    priority=1,
                    n=1,
                )
            assert "above the worker priority ceiling (0)" in str(refused.value)

            job_id = await client.enqueue(
                "pyjobby_tests.test_client_semantics.CountJob",
                queue=unique_queue,
                priority=0,
                n=1,
            )
            assert (
                await client.db.query_val(
                    "SELECT priority FROM jorb WHERE id = $1", job_id
                )
            ) == 0
        finally:
            await client.close()

    async def test_the_sync_facade_takes_a_zero_ceiling_too(
        self, database_url, unique_queue
    ):
        """SyncJobClient passes the ceiling through its own constructor, so
        the zero case is pinned separately too."""

        def _drive() -> tuple[int, str, int]:
            with SyncJobClient(
                database_url, min_size=1, max_size=2, priority_ceiling=0
            ) as client:
                ceiling = client._client.priority_ceiling
                try:
                    client.enqueue(
                        "pyjobby_tests.test_client_semantics.CountJob",
                        queue=unique_queue,
                        priority=1,
                        n=1,
                    )
                except ValueError as refused:
                    message = str(refused)
                else:
                    message = "ACCEPTED"
                accepted = client.enqueue(
                    "pyjobby_tests.test_client_semantics.CountJob",
                    queue=unique_queue,
                    priority=0,
                    n=1,
                )
                return ceiling, message, accepted

        ceiling, message, accepted = await asyncio.to_thread(_drive)

        assert ceiling == 0
        assert "above the worker priority ceiling (0)" in message
        assert accepted > 0


class TestUnmigratedDatabase:
    async def test_enqueue_against_an_unmigrated_database_says_so(
        self, database_url, unique_queue
    ):
        """Enqueue is the first thing an application does against a database
        nobody migrated, and the server answers `relation "jorb" does not
        exist` from inside the driver: true, and useless -- it names neither
        the database nor the fix."""
        async with ScratchSchemas(database_url) as scratch:
            empty = await scratch.create(install=False)  # no schema objects
            client = await JobClient.create(empty.url, min_size=1, max_size=2)
            try:
                with pytest.raises(RuntimeError) as boom:
                    await client.enqueue(
                        "pyjobby_tests.test_client_semantics.CountJob",
                        queue=unique_queue,
                        n=1,
                    )
            finally:
                await client.close()

        message = str(boom.value)
        # the database, by its locator, without the password that got us there
        assert redact_url_password(empty.url) in message
        assert schema.SETUP_REMEDY in message
        # and the driver's own detail is still one traceback frame away
        cause = boom.value.__cause__
        assert isinstance(cause, ProgrammingError)
        assert cause.sqlstate == "42P01"
