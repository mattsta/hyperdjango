"""``debounce()``: a burst of equivalent enqueues collapsed onto one job.

The platform now has three enqueue-side keys, and each one answers the same
question -- "what happens to a DUPLICATE?" -- differently. That is what most
of this file is written to pin:

* ``pending_key`` IGNORES the duplicate. The second enqueue raises and the
  job that is already queued is not touched.
* ``idempotency_key`` RETURNS the duplicate's target. The existing job comes
  back, in whatever state it is in, unchanged.
* ``debounce_key`` MOVES the job. ``run_at`` is pushed out to now + this
  caller's quiet period and the row's kwargs are REPLACED, so what finally
  runs is one job carrying the freshest arguments.

The other half is the lifetime of the key: the row holds it while it is
queued and has never been claimed, so the first claim releases it for good.
A burst arriving while the collapsed job runs opens a NEW window and the two
rows coexist -- and so do a RETRY of the first and a parked second, which is
what stops a requeued row from taking its key back and breaking the worker's
own retry. All of it is asserted against a real ``jorb`` row and, at the
end, against a real worker that executes the collapsed job and is checked
for having run the LAST arguments.

Races are proved by racing, not by reading the SQL: concurrent debounces on
one pool converge on one row, and the bounce-vs-claim race is made
deterministic by holding the claim in an uncommitted transaction until the
bouncing statement is provably blocked on it.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from hyperdjango.database import Database
from hyperdjango.jobs import db as db_module
from hyperdjango.jobs.client import JobClient, enqueue_statement
from hyperdjango.jobs.procs import wait_until
from hyperdjango.testkit import event_wait_ceiling

from pyjobby_tests.utils.cli import run_cli

from .conftest import wait_for_job_state
from .utils.faults import wait_until_blocked_on_a_transaction

pytestmark = pytest.mark.asyncio

OK = "pyjobby_tests.dxe_jobs.OkJob"
OTHER = "pyjobby_tests.dxe_jobs.StepPipelineJob"


@pytest.fixture
def dsn(database_url: str) -> str:
    return database_url


async def rows_for(pool: Database, queue: str) -> list[dict[str, Any]]:
    return [
        dict(r)
        for r in await pool.query(
            "SELECT id, state::text AS state, kwargs, run_at, "
            "       debounce_key, debounce_deadline_at, updated_at "
            "  FROM jorb WHERE queue = $1 ORDER BY id",
            queue,
        )
    ]


async def row(pool: Database, job_id: int) -> dict[str, Any]:
    return dict(await pool.query_one("SELECT * FROM jorb WHERE id = $1", job_id))


@contextlib.asynccontextmanager
async def held_by_another_session(
    database: Database, statement: str, *args: Any
) -> AsyncIterator[Any]:
    """Run ``statement`` in a transaction of a SECOND session and hold it
    uncommitted for the body of the block; yields the statement's value.

    The second session is a concurrent flow (its own task) with its own
    ``database.transaction()``, which pins a pooled connection of its own:
    the test's flow keeps querying on other connections and sees the held
    work exactly as another backend would. Leaving the block commits it."""
    ran: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
    release = asyncio.Event()

    async def hold() -> None:
        async with database.transaction():
            ran.set_result(await database.query_val(statement, *args))
            await release.wait()

    holder = asyncio.create_task(hold())
    await asyncio.wait({holder, ran}, return_when=asyncio.FIRST_COMPLETED)
    if not ran.done():
        holder.result()  # the statement failed: raise it here
    try:
        yield ran.result()
    finally:
        release.set()
        await holder


# The lock-wait observer both halves of debounce need -- the bounce UPDATE
# waiting out a concurrent updater of the same row, and the speculative insert
# waiting out the transaction holding the conflicting key -- lives in
# tests/utils/faults.py, because the stream-append fence needs exactly the same
# observation for exactly the same reason. Re-exported under this module's name
# so the race tests below read as they always did.


class TestTheFirstCallParks:
    """A quiet key produces an ORDINARY job, parked. The claim path is
    untouched: a queued row with a future run_at is durable sleep, which
    the platform already implements."""

    async def test_it_is_a_queued_row_parked_one_period_out(
        self, db_pool, unique_queue
    ):
        client = JobClient(db_pool)
        before = datetime.now(UTC)

        job_id, created = await client.debounce(
            OK, key=f"{unique_queue}:doc", period_seconds=30.0, queue=unique_queue, x=1
        )

        assert created is True
        parked = await row(db_pool, job_id)
        assert parked["state"] == "queued"
        assert parked["debounce_key"] == f"{unique_queue}:doc"
        assert parked["kwargs"] == {"x": 1}
        # ~now + period, generous either side: the clock is the database's
        # (this test's host shares it) and the assertion is about the period,
        # not about scheduling precision.
        assert before + timedelta(seconds=25) < parked["run_at"]
        assert parked["run_at"] < before + timedelta(seconds=35)

    async def test_without_a_cap_nothing_bounds_the_deferral(
        self, db_pool, unique_queue
    ):
        client = JobClient(db_pool)
        job_id, _ = await client.debounce(
            OK, key=f"{unique_queue}:uncapped", period_seconds=30.0, queue=unique_queue
        )
        assert (await row(db_pool, job_id))["debounce_deadline_at"] is None

    async def test_a_cap_is_written_by_the_first_call(self, db_pool, unique_queue):
        client = JobClient(db_pool)
        before = datetime.now(UTC)
        job_id, _ = await client.debounce(
            OK,
            key=f"{unique_queue}:capped",
            period_seconds=5.0,
            cap_seconds=60.0,
            queue=unique_queue,
        )
        deadline = (await row(db_pool, job_id))["debounce_deadline_at"]
        assert deadline is not None
        assert before + timedelta(seconds=55) < deadline < before + timedelta(65)

    async def test_the_job_carries_every_other_enqueue_option(
        self, db_pool, unique_queue
    ):
        """debounce() is enqueue() with a collapse window in front of it, so
        an option that changes what the job IS still applies."""
        client = JobClient(db_pool)
        job_id, _ = await client.debounce(
            OK,
            key=f"{unique_queue}:opts",
            period_seconds=30.0,
            queue=unique_queue,
            priority=7,
            capability="test",
            tags={"customer": "acme"},
            max_attempts=3,
            doc=1,
        )
        parked = await row(db_pool, job_id)
        assert parked["priority"] == 7
        assert parked["capability"] == "test"
        assert (await client.get_job(job_id)).tags == {"customer": "acme"}
        assert parked["max_attempts"] == 3
        assert parked["kwargs"] == {"doc": 1}


class TestABounceMovesTheJob:
    """The contrast that names the feature: a duplicate does not raise
    (pending_key) and is not answered with the row as it stands
    (idempotency_key) -- it MOVES the row."""

    async def test_the_same_row_comes_back_and_no_second_row_is_written(
        self, db_pool, unique_queue
    ):
        client = JobClient(db_pool)
        key = f"{unique_queue}:doc"
        first, created_first = await client.debounce(
            OK, key=key, period_seconds=30.0, queue=unique_queue, x=1
        )
        second, created_second = await client.debounce(
            OK, key=key, period_seconds=30.0, queue=unique_queue, x=2
        )

        assert (second, created_second) == (first, False)
        assert created_first is True
        assert len(await rows_for(db_pool, unique_queue)) == 1

    async def test_the_bounce_pushes_run_at_further_out(self, db_pool, unique_queue):
        client = JobClient(db_pool)
        key = f"{unique_queue}:doc"
        job_id, _ = await client.debounce(
            OK, key=key, period_seconds=10.0, queue=unique_queue
        )
        first_fire = (await row(db_pool, job_id))["run_at"]

        await client.debounce(OK, key=key, period_seconds=60.0, queue=unique_queue)

        moved = await row(db_pool, job_id)
        assert moved["run_at"] > first_fire

    async def test_the_last_call_REPLACES_the_arguments_rather_than_merging(
        self, db_pool, unique_queue
    ):
        """The collapsed job runs with the FRESHEST arguments, and only those.

        Two halves of one rule, so one test: the latest call's values win
        (which is why debounce is only for work whose latest arguments are the
        right ones), AND a key the latest call omits is GONE -- the row's
        arguments are this call's arguments, not an accumulation of the burst.
        Asserted with a single equality over the whole dict, which is what
        makes the second half provable at all.
        """
        client = JobClient(db_pool)
        key = f"{unique_queue}:doc"
        job_id, _ = await client.debounce(
            OK, key=key, period_seconds=30.0, queue=unique_queue, x=1, revision="a"
        )
        await client.debounce(
            OK, key=key, period_seconds=30.0, queue=unique_queue, x=2, revision="b"
        )
        # the third call drops `revision` entirely
        await client.debounce(OK, key=key, period_seconds=30.0, queue=unique_queue, x=3)

        assert (await row(db_pool, job_id))["kwargs"] == {"x": 3}

    async def test_a_bounce_can_also_shorten_the_wait(self, db_pool, unique_queue):
        """`period` RESTATES the wait rather than extending it: it is the
        caller's current quiet window, so a shorter one pulls the job in."""
        client = JobClient(db_pool)
        key = f"{unique_queue}:doc"
        job_id, _ = await client.debounce(
            OK, key=key, period_seconds=600.0, queue=unique_queue
        )
        far = (await row(db_pool, job_id))["run_at"]

        await client.debounce(OK, key=key, period_seconds=5.0, queue=unique_queue)

        assert (await row(db_pool, job_id))["run_at"] < far

    async def test_the_bounce_touches_updated(self, db_pool, unique_queue):
        client = JobClient(db_pool)
        key = f"{unique_queue}:doc"
        job_id, _ = await client.debounce(
            OK, key=key, period_seconds=30.0, queue=unique_queue
        )
        before = (await row(db_pool, job_id))["updated_at"]

        # updated_at is the writing transaction's now(): let the database's
        # clock move past the first write's, so a touch is visible as a
        # later instant rather than as a coincidence of resolution.
        async def clock_moved() -> bool:
            return await db_pool.query_val("SELECT now() > $1", before)

        await wait_until(
            clock_moved,
            timeout=event_wait_ceiling(),
            interval=0.001,
            what="the database clock moved past the first write",
        )

        await client.debounce(OK, key=key, period_seconds=30.0, queue=unique_queue)

        assert (await row(db_pool, job_id))["updated_at"] > before

    async def test_a_different_key_is_a_different_window(self, db_pool, unique_queue):
        client = JobClient(db_pool)
        one, _ = await client.debounce(
            OK, key=f"{unique_queue}:a", period_seconds=30.0, queue=unique_queue
        )
        two, created = await client.debounce(
            OK, key=f"{unique_queue}:b", period_seconds=30.0, queue=unique_queue
        )
        assert two != one
        assert created is True

    async def test_the_key_is_not_scoped_to_a_queue(self, db_pool, unique_queue):
        """Unlike pending_key: a debounce_key names a burst of events in the
        application, and the same burst routed elsewhere is still one burst."""
        client = JobClient(db_pool)
        key = f"{unique_queue}:cross"
        first, _ = await client.debounce(
            OK, key=key, period_seconds=30.0, queue=unique_queue
        )
        second, created = await client.debounce(
            OK, key=key, period_seconds=30.0, queue=f"{unique_queue}_other"
        )
        assert (second, created) == (first, False)


class TestTheCapBoundsCollapse:
    """Collapse without a bound is starvation, and `cap` is the answer."""

    async def test_bounces_past_the_cap_clamp_to_the_deadline(
        self, db_pool, unique_queue
    ):
        client = JobClient(db_pool)
        key = f"{unique_queue}:capped"
        job_id, _ = await client.debounce(
            OK, key=key, period_seconds=0.5, cap_seconds=1.0, queue=unique_queue, n=0
        )
        deadline = (await row(db_pool, job_id))["debounce_deadline_at"]

        for n in range(1, 6):
            await client.debounce(
                OK,
                key=key,
                period_seconds=60.0,
                cap_seconds=1.0,
                queue=unique_queue,
                n=n,
            )

        clamped = await row(db_pool, job_id)
        assert clamped["run_at"] == deadline, (
            "a bounce pushed run_at past the cap the first call set"
        )
        # and the kwargs still followed the last writer
        assert clamped["kwargs"] == {"n": 5}

    async def test_the_deadline_is_never_rewritten_by_a_later_call(
        self, db_pool, unique_queue
    ):
        """The cap belongs to the WINDOW, not to the call: a later caller
        passing a bigger one does not extend the window it joined, and a
        caller passing none does not remove the ceiling."""
        client = JobClient(db_pool)
        key = f"{unique_queue}:capped"
        job_id, _ = await client.debounce(
            OK, key=key, period_seconds=1.0, cap_seconds=2.0, queue=unique_queue
        )
        deadline = (await row(db_pool, job_id))["debounce_deadline_at"]

        await client.debounce(
            OK, key=key, period_seconds=1.0, cap_seconds=3600.0, queue=unique_queue
        )
        await client.debounce(OK, key=key, period_seconds=1.0, queue=unique_queue)

        assert (await row(db_pool, job_id))["debounce_deadline_at"] == deadline

    async def test_a_cap_below_the_period_clamps_the_first_parking_too(
        self, db_pool, unique_queue
    ):
        """Not an error: the ceiling is what the caller asked to be bounded
        by, so the very first parking honours it."""
        client = JobClient(db_pool)
        job_id, _ = await client.debounce(
            OK,
            key=f"{unique_queue}:tiny",
            period_seconds=600.0,
            cap_seconds=1.0,
            queue=unique_queue,
        )
        parked = await row(db_pool, job_id)
        assert parked["run_at"] == parked["debounce_deadline_at"]

    @pytest.mark.e2e
    async def test_a_capped_key_bounced_forever_still_fires(
        self, live_worker, db_pool, unique_queue
    ):
        """The whole point of the cap, end to end: a worker really runs the
        job even though the producers never stop."""
        await live_worker()
        client = JobClient(db_pool)
        key = f"{unique_queue}:relentless"

        job_id, _ = await client.debounce(
            OK, key=key, period_seconds=5.0, cap_seconds=1.0, queue=unique_queue, x=1
        )

        async def claimed_while_bouncing() -> bool:
            """True once the job has left 'queued'; until then, bounce it
            again with a period far beyond the cap."""
            state = await db_pool.query_val(
                "SELECT state::text FROM jorb WHERE id = $1", job_id
            )
            if state != "queued":
                return True
            await client.debounce(
                OK,
                key=key,
                period_seconds=5.0,
                cap_seconds=1.0,
                queue=unique_queue,
                x=1,
            )
            return False

        # The producers never stop: only the cap can let the job run. (Bouncing
        # for a fixed while and then stopping would let the period lapse and
        # run the job even with no cap at all.)
        await wait_until(
            claimed_while_bouncing,
            timeout=event_wait_ceiling(),
            interval=0.1,
            what="the capped job was claimed while its key kept bouncing",
        )

        finished = await wait_for_job_state(db_pool, job_id, ("finished",), timeout=30)
        assert finished["result"] == {"doubled": 2}


class TestTheKeyIsReleasedAtTheClaim:
    """The lifetime of the key is the row's QUEUED lifetime, which is what
    jorb_debounce_idx says -- so the release is at the claim, not at the
    enqueue and not at the completion."""

    @pytest.mark.parametrize(
        "state", ["claimed", "running", "finished", "dead_lettered"]
    )
    async def test_no_non_queued_state_holds_the_key(
        self, db_pool, unique_queue, state
    ):
        """A burst arriving after the row left 'queued' opens a NEW window,
        and the two rows coexist.

        Parametrised over every non-queued state rather than tested once for
        'running': the release is jorb_debounce_idx's predicate, so it is a
        property of LEAVING 'queued' and not of the particular state reached.
        The coexistence assertions are what make it more than "the second call
        got a different id" -- the first row keeps its own arguments and its
        own state, so the new window collapsed onto nothing that belonged to
        the old one.
        """
        client = JobClient(db_pool)
        key = f"{unique_queue}:{state}"
        first, _ = await client.debounce(
            OK, key=key, period_seconds=30.0, queue=unique_queue, x=1
        )
        await db_pool.execute(
            "UPDATE jorb SET state = $2::text, updated_at = now() WHERE id = $1",
            first,
            state,
        )

        second, created = await client.debounce(
            OK, key=key, period_seconds=30.0, queue=unique_queue, x=2
        )

        assert second != first
        assert created is True
        rows = await rows_for(db_pool, unique_queue)
        assert [r["state"] for r in rows] == [state, "queued"]
        assert [r["kwargs"] for r in rows] == [{"x": 1}, {"x": 2}]

    async def test_a_retried_job_does_not_take_the_key_back(
        self, db_pool, unique_queue
    ):
        """The release is PERMANENT, and this is why jorb_debounce_idx says
        `attempts = 0` and not just `state = 'queued'`. A debounced job that
        was claimed, failed and is retried comes back to 'queued' still
        carrying its key -- and if a burst opened a new window meanwhile, a
        key held by both rows would make the worker's own retry UPDATE
        violate the index, inside its failure handler, leaving a job that can
        never be retried."""
        client = JobClient(db_pool)
        key = f"{unique_queue}:retry"
        first, _ = await client.debounce(
            OK, key=key, period_seconds=30.0, queue=unique_queue, x=1
        )
        # a worker claims it (attempts is bumped by jorb_claim) and it fails
        await db_pool.execute(
            "UPDATE jorb SET state = 'running', attempts = 1, "
            "run_epoch = 1, updated_at = now() WHERE id = $1",
            first,
        )
        second, created = await client.debounce(
            OK, key=key, period_seconds=30.0, queue=unique_queue, x=2
        )
        assert created is True

        # the retry: the SAME statement pj.py runs on a failed attempt
        requeued = await db_pool.query_val(
            "UPDATE jorb SET state = 'queued', run_epoch = run_epoch + 1, "
            "run_at = now() + interval '10 seconds', "
            "error_count = error_count + 1, updated_at = now() "
            "WHERE id = $1 AND state IN ('claimed', 'running') AND run_epoch = 1 "
            "RETURNING id",
            first,
        )
        assert requeued == first, "the retry of a debounced job was refused"

        # ... and the retried row is not bounceable: a duplicate collapses
        # onto the OPEN window, not onto the job that is retrying.
        third, created_again = await client.debounce(
            OK, key=key, period_seconds=30.0, queue=unique_queue, x=3
        )
        assert (third, created_again) == (second, False)
        assert (await row(db_pool, first))["kwargs"] == {"x": 1}

    async def test_a_retried_job_keeps_the_key_as_provenance(
        self, db_pool, dsn, unique_queue
    ):
        """Released is not erased: the row still names the window it came out
        of, and `jobs inspect` says the window is closed rather than quoting a
        fire time that means nothing."""
        client = JobClient(db_pool)
        key = f"{unique_queue}:provenance"
        job_id, _ = await client.debounce(
            OK, key=key, period_seconds=30.0, queue=unique_queue
        )
        await db_pool.execute(
            "UPDATE jorb SET state = 'finished', attempts = 1, "
            "finished_at = now(), updated_at = now() WHERE id = $1",
            job_id,
        )

        assert (await row(db_pool, job_id))["debounce_key"] == key
        result = await run_cli("--database", dsn, "jobs", "inspect", str(job_id))
        assert f"Debounce:        {key}" in result.output
        assert "window:        closed" in result.output

    async def test_why_does_not_blame_a_debounce_for_retry_backoff(
        self, db_pool, dsn, unique_queue
    ):
        """A retried debounced job is deferred by BACKOFF. Saying producers
        are pushing it out would send the operator to the wrong place."""
        client = JobClient(db_pool)
        job_id, _ = await client.debounce(
            OK, key=f"{unique_queue}:backoff", period_seconds=30.0, queue=unique_queue
        )
        await db_pool.execute(
            "UPDATE jorb SET attempts = 1, error_count = 1, updated_at = now() "
            "WHERE id = $1",
            job_id,
        )

        result = await run_cli("--database", dsn, "jobs", "why", str(job_id), "--json")

        answer = json.loads(result.output)
        assert answer["reason"] == "deferred"
        assert "DEBOUNCED" not in answer["summary"]
        assert "debounce_key" not in answer["details"]

    async def test_a_duplicate_after_run_at_passed_still_collapses(
        self, db_pool, unique_queue
    ):
        """The window closes at the CLAIM, not when run_at elapses. Nothing
        has started yet, so there is nothing to collapse the duplicate out
        of -- and the wait is restated, exactly as any other bounce does."""
        client = JobClient(db_pool)
        key = f"{unique_queue}:due"
        job_id, _ = await client.debounce(
            OK, key=key, period_seconds=30.0, queue=unique_queue, x=1
        )
        # the window has elapsed but no worker exists to claim it
        await db_pool.execute(
            "UPDATE jorb SET run_at = now() - interval '1 minute' WHERE id = $1",
            job_id,
        )

        second, created = await client.debounce(
            OK, key=key, period_seconds=30.0, queue=unique_queue, x=2
        )

        assert (second, created) == (job_id, False)
        moved = await row(db_pool, job_id)
        assert moved["run_at"] > datetime.now(UTC)
        assert moved["kwargs"] == {"x": 2}


@pytest.mark.concurrency
class TestRacingProducers:
    async def test_concurrent_debounces_converge_on_one_row(
        self, db_pool, unique_queue
    ):
        """Eight callers, one row: whoever loses the insert race blocks on the
        winner's transaction, comes back with nothing, re-asks with a fresh
        snapshot and bounces the row it could not see."""
        client = JobClient(db_pool)
        key = f"{unique_queue}:race"

        results = await asyncio.gather(
            *(
                client.debounce(
                    OK, key=key, period_seconds=30.0, queue=unique_queue, n=n
                )
                for n in range(8)
            )
        )

        ids = {job_id for job_id, _ in results}
        assert len(ids) == 1, f"the burst wrote {len(ids)} rows: {ids}"
        assert sum(1 for _, created in results if created) == 1
        assert len(await rows_for(db_pool, unique_queue)) == 1

    async def test_a_bounce_losing_to_a_claim_falls_through_to_a_fresh_insert(
        self, db_pool, unique_queue
    ):
        """The race the bounce UPDATE restates its predicate for: the row is
        claimed out from under the statement while it waits on the claiming
        transaction, so nothing is bounced -- and the freed key lets the same
        call open the next window instead of raising."""
        client = JobClient(db_pool)
        key = f"{unique_queue}:claimrace"
        first, _ = await client.debounce(
            OK, key=key, period_seconds=30.0, queue=unique_queue, x=1
        )

        async with held_by_another_session(
            db_pool,
            "UPDATE jorb SET state = 'claimed', updated_at = now() WHERE id = $1",
            first,
        ):
            bouncing = asyncio.create_task(
                client.debounce(
                    OK, key=key, period_seconds=30.0, queue=unique_queue, x=2
                )
            )
            await wait_until_blocked_on_a_transaction(db_pool)
        # the claim committed as the block closed
        second, created = await bouncing

        assert second != first, "a claimed row was bounced"
        assert created is True
        assert (await row(db_pool, first))["kwargs"] == {"x": 1}, (
            "the claimed row's arguments were rewritten by the losing bounce"
        )

    async def test_a_debounce_losing_the_insert_bounces_on_the_next_pass(
        self, db_pool, unique_queue
    ):
        """The other half: the speculative insert blocks on an uncommitted
        producer, answers with no row, and the retry -- a fresh snapshot --
        finds the window and collapses into it."""
        key = f"{unique_queue}:insertrace"
        client = JobClient(db_pool)

        # The winning row is planted with the shared row builder and the plain
        # enqueue statement rather than through a debounce of its own: what
        # this test needs is only an uncommitted INSERT holding the key, which
        # is what debounce()'s own speculative insert is.
        sql, params = enqueue_statement(
            JobClient.build_enqueue_row(
                OK,
                queue=unique_queue,
                debounce_key=key,
                run_at=datetime.now(UTC) + timedelta(seconds=30),
                x=1,
            )
        )
        async with held_by_another_session(db_pool, sql, *params) as winner:
            joining = asyncio.create_task(
                client.debounce(
                    OK, key=key, period_seconds=30.0, queue=unique_queue, x=2
                )
            )
            await wait_until_blocked_on_a_transaction(db_pool)
        # the winner committed as the block closed
        joined, created = await joining

        assert (joined, created) == (winner, False)
        assert (await row(db_pool, winner))["kwargs"] == {"x": 2}
        assert len(await rows_for(db_pool, unique_queue)) == 1


class TestRefusals:
    """Every one of these is a caller error the platform can see, so it says
    so rather than writing a row whose behaviour would not match the name."""

    @pytest.mark.parametrize("other", [{"idempotency_key": "i"}, {"pending_key": "d"}])
    async def test_the_three_keys_cannot_be_combined(
        self, db_pool, unique_queue, other
    ):
        client = JobClient(db_pool)
        with pytest.raises(ValueError, match="promise different things"):
            await client.debounce(
                OK, key="k", period_seconds=30.0, queue=unique_queue, **other
            )

    async def test_both_other_keys_are_named_at_once(self, db_pool, unique_queue):
        client = JobClient(db_pool)
        with pytest.raises(ValueError, match="idempotency_key and pending_key"):
            await client.debounce(
                OK,
                key="k",
                period_seconds=30.0,
                queue=unique_queue,
                idempotency_key="i",
                pending_key="d",
            )

    @pytest.mark.parametrize("waiter", [{"waitfor_job": 1}, {"waitfor_group": 1}])
    async def test_a_debounced_job_cannot_also_wait(
        self, db_pool, unique_queue, waiter
    ):
        client = JobClient(db_pool)
        with pytest.raises(ValueError, match="nothing would ever collapse"):
            await client.debounce(
                OK, key="k", period_seconds=30.0, queue=unique_queue, **waiter
            )

    async def test_the_priority_ceiling_applies_as_it_does_to_enqueue(
        self, db_pool, unique_queue
    ):
        client = JobClient(db_pool)
        with pytest.raises(ValueError, match="above the worker priority ceiling"):
            await client.debounce(
                OK, key="k", period_seconds=30.0, queue=unique_queue, priority=5000
            )

    @pytest.mark.parametrize("period", [0, -1.0])
    async def test_a_period_that_collapses_nothing_is_refused(
        self, db_pool, unique_queue, period
    ):
        client = JobClient(db_pool)
        with pytest.raises(ValueError, match="positive number of seconds"):
            await client.debounce(
                OK, key="k", period_seconds=period, queue=unique_queue
            )

    @pytest.mark.parametrize("cap", [0, -1.0])
    async def test_a_non_positive_cap_is_refused(self, db_pool, unique_queue, cap):
        client = JobClient(db_pool)
        with pytest.raises(ValueError, match="pass None"):
            await client.debounce(
                OK, key="k", period_seconds=1.0, cap_seconds=cap, queue=unique_queue
            )

    async def test_a_cap_without_a_key_bounds_nothing(self, db_pool, unique_queue):
        client = JobClient(db_pool)
        with pytest.raises(ValueError, match="no window without a key"):
            await client.enqueue(OK, queue=unique_queue, debounce_cap_seconds=60.0)

    async def test_a_key_naming_two_job_names_is_refused(self, db_pool, unique_queue):
        """The one caller error the bounce itself can detect, and it is
        detected BEFORE the row is touched: bouncing would leave the parked
        job running the other class's arguments."""
        client = JobClient(db_pool)
        key = f"{unique_queue}:twoclasses"
        job_id, _ = await client.debounce(
            OK, key=key, period_seconds=30.0, queue=unique_queue, x=1
        )

        with pytest.raises(ValueError, match="not the requested"):
            await client.debounce(
                OTHER, key=key, period_seconds=30.0, queue=unique_queue
            )

        assert (await row(db_pool, job_id))["kwargs"] == {"x": 1}

    async def test_a_batch_refuses_the_option_shared_and_per_job(
        self, db_pool, unique_queue
    ):
        client = JobClient(db_pool)
        with pytest.raises(ValueError, match="not a batch option"):
            await client.enqueue_batch(
                [(OK, {"x": 1})], queue=unique_queue, debounce_key="k"
            )
        with pytest.raises(ValueError, match="job 0: debounce_key is not a batch"):
            await client.enqueue_batch(
                [(OK, {"x": 1}, {"debounce_key": "k"})], queue=unique_queue
            )


class TestAForkDoesNotInheritTheWindow:
    async def test_the_fork_holds_no_debounce_key(self, db_pool, unique_queue):
        """FORK_JOB_SQL lists the columns it copies and neither of these is
        one: a fork is a second live row, and two live rows sharing a collapse
        window would make the window mean nothing."""
        client = JobClient(db_pool)
        source, _ = await client.debounce(
            OK,
            key=f"{unique_queue}:fork",
            period_seconds=30.0,
            cap_seconds=60.0,
            queue=unique_queue,
        )

        forked = await db_module.fork_job(db_pool, source)

        fork_row = await row(db_pool, forked["job_id"])
        assert fork_row["debounce_key"] is None
        assert fork_row["debounce_deadline_at"] is None
        # ... and the source still holds its own
        assert (await row(db_pool, source))["debounce_key"] == f"{unique_queue}:fork"


class TestTheOperatorSurfaces:
    async def test_inspect_shows_the_key_the_fire_time_and_the_cap(
        self, db_pool, dsn, unique_queue
    ):
        client = JobClient(db_pool)
        key = f"{unique_queue}:inspect"
        job_id, _ = await client.debounce(
            OK, key=key, period_seconds=30.0, cap_seconds=90.0, queue=unique_queue
        )

        result = await run_cli("--database", dsn, "jobs", "inspect", str(job_id))

        assert result.exit_code == 0, result.output
        assert f"Debounce:        {key}" in result.output
        assert "fires:" in result.output
        assert "cap:" in result.output

    async def test_inspect_says_so_when_nothing_caps_the_window(
        self, db_pool, dsn, unique_queue
    ):
        client = JobClient(db_pool)
        job_id, _ = await client.debounce(
            OK, key=f"{unique_queue}:uncapped", period_seconds=30.0, queue=unique_queue
        )
        result = await run_cli("--database", dsn, "jobs", "inspect", str(job_id))
        assert "none (may defer indefinitely)" in result.output

    async def test_why_explains_the_deferral_as_the_debounce_it_is(
        self, db_pool, dsn, unique_queue
    ):
        """The TROUBLESHOOTING claim: a debounced job sitting queued with a
        future run_at is working as designed, and `jobs why` says when it
        fires and what bounds it."""
        client = JobClient(db_pool)
        key = f"{unique_queue}:why"
        job_id, _ = await client.debounce(
            OK, key=key, period_seconds=30.0, cap_seconds=90.0, queue=unique_queue
        )

        result = await run_cli("--database", dsn, "jobs", "why", str(job_id), "--json")

        answer = json.loads(result.output)
        assert answer["reason"] == "deferred"
        assert "DEBOUNCED" in answer["summary"]
        assert key in answer["summary"]
        assert answer["details"]["debounce_key"] == key
        assert answer["details"]["debounce_deadline_at"] != "none"

    async def test_why_names_the_unbounded_window_as_unbounded(
        self, db_pool, dsn, unique_queue
    ):
        client = JobClient(db_pool)
        job_id, _ = await client.debounce(
            OK, key=f"{unique_queue}:why2", period_seconds=30.0, queue=unique_queue
        )
        result = await run_cli("--database", dsn, "jobs", "why", str(job_id), "--json")
        answer = json.loads(result.output)
        assert "nothing caps that" in answer["summary"]
        assert answer["details"]["debounce_deadline_at"] == "none"

    async def test_an_ordinary_deferred_job_says_nothing_about_debounce(
        self, db_pool, dsn, unique_queue
    ):
        """The extension is additive: retry backoff and enqueue-at still get
        the answer they always got."""
        client = JobClient(db_pool)
        job_id = await client.enqueue(
            OK, queue=unique_queue, run_at=datetime.now(UTC) + timedelta(hours=1)
        )
        result = await run_cli("--database", dsn, "jobs", "why", str(job_id), "--json")
        answer = json.loads(result.output)
        assert answer["reason"] == "deferred"
        assert "DEBOUNCED" not in answer["summary"]
        assert "debounce_key" not in answer["details"]


@pytest.mark.e2e
class TestAgainstARealWorker:
    async def test_the_burst_runs_once_with_the_last_arguments(
        self, live_worker, db_pool, unique_queue
    ):
        """The whole feature in one story: five enqueues, one job, and it
        executes the arguments of the fifth.

        The bounces are back to back rather than spaced out. The spacing was
        decorative -- what makes a bounce a bounce is the key, not the gap --
        and it was working AGAINST the test: every 0.15s slept was 0.15s of
        the 2s window spent, so a slow box could let the worker claim the job
        mid-burst and turn a real collapse into a flake.
        """
        await live_worker()
        client = JobClient(db_pool)
        key = f"{unique_queue}:live"

        job_id, created = await client.debounce(
            OK, key=key, period_seconds=2.0, queue=unique_queue, x=1
        )
        assert created is True
        for x in (2, 3, 4, 21):
            bounced, was_created = await client.debounce(
                OK, key=key, period_seconds=2.0, queue=unique_queue, x=x
            )
            assert (bounced, was_created) == (job_id, False)

        finished = await wait_for_job_state(db_pool, job_id, ("finished",), timeout=30)
        assert finished["result"] == {"doubled": 42}, (
            "the burst ran the wrong arguments"
        )
        assert (
            await db_pool.query_val(
                "SELECT count(*) FROM jorb WHERE queue = $1", unique_queue
            )
            == 1
        ), "the burst was not collapsed onto one job"

    async def test_a_burst_after_the_fire_is_a_second_job(
        self, live_worker, db_pool, unique_queue
    ):
        """The key re-arms at the claim, so the next burst is genuinely new
        work and not a duplicate the platform should have suppressed."""
        await live_worker()
        client = JobClient(db_pool)
        key = f"{unique_queue}:rearm"

        first, _ = await client.debounce(
            OK, key=key, period_seconds=0.5, queue=unique_queue, x=1
        )
        await wait_for_job_state(db_pool, first, ("finished",), timeout=30)

        second, created = await client.debounce(
            OK, key=key, period_seconds=0.5, queue=unique_queue, x=3
        )
        assert second != first
        assert created is True
        finished = await wait_for_job_state(db_pool, second, ("finished",), timeout=30)
        assert finished["result"] == {"doubled": 6}
