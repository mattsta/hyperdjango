"""The bounded wait on the per-queue claim lock: is it bounded, and is it worth it?

A queue with ``max_active_jobs`` or ``rate_limit`` set has to serialise its
claims, because under READ COMMITTED two simultaneous claims cannot see each
other's uncommitted rows and would both pass a cap of 1. The lock that does
that serialising has one hard requirement -- a claim held open by a slow or
stuck transaction must never freeze the whole queue -- and the schema used to
meet it with ``pg_try_advisory_xact_lock``: give up instantly, report nothing
claimable, poll again.

Giving up instantly turned out to be the expensive way to be safe. Eight
claimers on one queue lost that try-lock on ~87% of attempts, so draining
2,000 jobs cost ~40,000 wasted round trips. ``jorb_claim_queue_lock`` replaces it
with a bounded wait -- blocking acquisition under ``lock_timeout``, the
timeout caught as 55P03 and reported as "nothing claimable" -- so claimers
queue in arrival order instead of stampeding, and the stall stays capped.

The thing that turned out to matter is WHO pays for a lost lock. ``hyper jobs bench
claim`` retries in a tight loop, so it prices the loss at one round trip --
and duly reports that removing 98% of them moves claim rate by 0.96x on an
idle box (2.1x on a saturated one, where the retries were at least competing
for CPU). It could not have reported more: a claimer that lost the try-lock
held no lock, so its retries never delayed the winner, and capped throughput
is 1/(critical section) under either lock.

A real worker pays enormously more than a round trip. An empty claim means
"this queue is empty", so it publishes idle demand -- switching this queue's
enqueue notifications back on for every producer -- and then PARKS for
``poll_interval_seconds``, five seconds by default, waiting for a wakeup that is not
coming because the work it wanted was enqueued before it went to sleep. Four
workers on a queue full of claimable work, cap nowhere near binding: the
try-lock let exactly one of them ever claim anything.

The tests here pin what has to be true:

* the wait really is bounded (a held-open claim does not hang a competitor,
  it returns empty-handed within the timeout) -- this is the property the
  try-lock existed for and the one a blocking lock could quietly remove;
* the lock is really held afterwards, despite being acquired inside the
  ``EXCEPTION`` block's implicit subtransaction, and despite the claiming
  ``UPDATE ... FOR UPDATE SKIP LOCKED`` running outside it;
* every job is claimed EXACTLY ONCE under concurrent claimers, capped and
  uncapped -- the invariant the lock exists to keep. It is an invariant, so
  it holds at any scale and is asserted at a scale the default suite can
  afford: a correctness proof that only runs behind ``-m performance`` is a
  correctness proof that never runs;
* lock contention and a full cap are DIFFERENT empty returns, counted
  separately -- a cap that is doing its job also returns nothing, and
  conflating the two would credit this change for work the cap was correctly
  refusing;
* claimers proven to be waiting on the lock are all served when it is let
  go, in the order they began waiting, where the try-lock turns the same
  claimers away -- asserted by condition (``pg_blocking_pids``), never by
  how many of a burst a loaded host happened to line up;
* every worker on a capped queue gets to work, which is the win;
* and the round trips and claim rate, measured against the try-lock itself
  rather than against a remembered number (``-m performance -s``).
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import AsyncGenerator

import pytest
import pytest_asyncio
from hyperdjango.database import Database, jsonb_param, mark_loop_multiplexing
from hyperdjango.jobs import db as pjdb
from hyperdjango.jobs.models import CLAIM_LOCK_KEY_SQL
from hyperdjango.testkit import await_until, event_wait_ceiling
from hyperdjango.threadstart import ContextIsolatingExecutor

from pyjobby_tests.schema_fixtures import ScratchSchemas
from pyjobby_tests.utils.claims import CLAIM_LOCK_KEY, claim_once
from pyjobby_tests.utils.sessions import held_transaction, on_own_thread

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture(autouse=True)
async def multiplexed_loop() -> None:
    """Every test here races sessions against each other, so the loop
    multiplexes: each statement runs off the loop on a connection of its own
    (a transaction pins one to its flow), and a claim waiting on another
    session's lock waits there instead of stalling every other flow -- the
    holder included."""
    mark_loop_multiplexing(asyncio.get_running_loop())


#: Round trips are not free, so the deterministic tests below wait out the
#: real timeout several times. Read it from the installed function rather than
#: hardcoding it, so tuning schema.sql retunes the tests with it.
LOCK_TIMEOUT_SQL = """
    SELECT unnest(proconfig) AS setting FROM pg_proc
     WHERE proname = 'jorb_claim_queue_lock'
       AND pronamespace = current_schema()::regnamespace
"""


async def lock_timeout_seconds(conn: Database) -> float:
    """The lock_timeout jorb_claim_queue_lock() is declared with, in seconds."""
    settings = [row["setting"] for row in await conn.query(LOCK_TIMEOUT_SQL)]
    values = [s.split("=", 1)[1] for s in settings if s.startswith("lock_timeout=")]
    assert values, f"jorb_claim_queue_lock has no lock_timeout: {settings}"
    raw = values[0].strip().strip("'\"")
    assert raw.endswith("ms"), f"expected a millisecond timeout, got {raw!r}"
    return float(raw.removesuffix("ms")) / 1000.0


async def enqueue_many(conn: Database, queue: str, count: int) -> None:
    await conn.execute(
        """INSERT INTO jorb (job_name, kwargs, queue, priority, capability, state)
           SELECT 'pyjobby_tests.dxe_jobs.OkJob', '{}'::jsonb, $1, 100, 'test', 'queued'
             FROM generate_series(1, $2)""",
        queue,
        count,
    )


#: The lock this change replaced, reinstated as a MEASUREMENT CONDITION so the
#: improvement is compared rather than remembered. A number from an earlier run
#: is not a baseline: this box moved 15x between two runs of ``hyper jobs bench claim``
#: without the schema changing at all, so old and new have to be measured
#: against each other, in one run, interleaved.
TRYLOCK_CONDITION = f"""
CREATE OR REPLACE FUNCTION jorb_claim_queue_lock(p_queue TEXT) RETURNS BOOLEAN
LANGUAGE plpgsql AS $$
BEGIN
    RETURN pg_try_advisory_xact_lock({CLAIM_LOCK_KEY_SQL});
END;
$$;
"""


@contextlib.asynccontextmanager
async def claim_lock_timeout(conn: Database, timeout: str) -> AsyncGenerator[None]:
    """Run the body with ``jorb_claim_queue_lock`` waiting `timeout` for the lock.

    ``ALTER FUNCTION ... SET lock_timeout`` is a CATALOG change, not a session
    one: it is permanent, it applies to every backend on this database, and no
    later connection can tell it was made by a test. Left behind, it silently
    retunes the claim path for the rest of the suite and for every suite after
    it -- and the schema fingerprint cannot see it, because schema.sql has not
    changed.

    So the restore is a context manager rather than a step at the end of a
    loop: it is entered and left once per swept value, and its ``finally``
    runs for ``BaseException`` too -- ``KeyboardInterrupt`` at any await inside
    the body, and the ``CancelledError`` pytest-timeout and xdist teardown
    deliver. What no ``finally`` can survive is a SIGKILL or an OOM kill, and
    that residue is caught on the other side, by ``_reset_claim_lock`` in
    tests/conftest.py, which reasserts the shipped definition before every
    test in the suite.

    The value to restore is read from the catalog on entry rather than passed
    in, so the sweep cannot restore a timeout the schema does not ship.
    """
    restore = f"{await lock_timeout_seconds(conn) * 1000:.0f}ms"
    await conn.execute(
        f"ALTER FUNCTION jorb_claim_queue_lock(TEXT) SET lock_timeout = '{timeout}'"
    )
    try:
        yield
    finally:
        await conn.execute(
            f"ALTER FUNCTION jorb_claim_queue_lock(TEXT) SET lock_timeout = '{restore}'"
        )


async def reseed(conn: Database, queue: str, count: int) -> None:
    """A fresh `count` claimable jobs on a queue with no history behind them.

    The VACUUM is load-bearing for the measurements below, not hygiene: each
    round writes and then deletes thousands of jorb rows and their cascaded
    history, and left to accumulate the dead tuples slow the claim path's
    ``count(*)`` down by several times over a run. Un-vacuumed, the benchmark
    mostly reports how long it has been running.
    """
    await conn.execute("DELETE FROM jorb WHERE queue = $1", queue)
    await conn.execute("VACUUM jorb, jorb_history")
    await enqueue_many(conn, queue, count)


async def cap_queue(conn: Database, queue: str, max_active_jobs: int) -> None:
    await conn.execute(
        """INSERT INTO jorb_queue (name, max_active_jobs) VALUES ($1, $2)
           ON CONFLICT (name) DO UPDATE SET max_active_jobs = EXCLUDED.max_active_jobs""",
        queue,
        max_active_jobs,
    )


# ============================================================================
# 1. the wait is bounded -- the property the try-lock existed for
# ============================================================================


async def test_a_held_open_claim_does_not_freeze_the_queue(db_pool, unique_queue):
    """A competing claimer returns empty-handed within the timeout, not never.

    This is the non-freezing guarantee, stated as a measurement rather than a
    hope: session A claims inside a transaction it never commits, so it
    holds the queue's advisory lock indefinitely. B must come back -- and the
    upper bound is what makes a blocking lock admissible at all.
    """
    await cap_queue(db_pool, unique_queue, 10)
    await enqueue_many(db_pool, unique_queue, 4)
    timeout = await lock_timeout_seconds(db_pool)
    key = await db_pool.query_val(CLAIM_LOCK_KEY, unique_queue)

    async with held_transaction(
        db_pool, lambda: claim_once(db_pool, unique_queue), commit=False
    ) as holder:
        assert holder.value is not None

        started = time.perf_counter()
        try:
            # The only ceiling is the last-resort one the file's budget sets:
            # an unbounded wait never comes back at all, however fast the host.
            blocked = await asyncio.wait_for(
                claim_once(db_pool, unique_queue), event_wait_ceiling()
            )
        except TimeoutError:
            raise AssertionError(
                f"the claimer never gave up on a lock its holder keeps open, "
                f"against a {timeout * 1000:.0f} ms timeout -- the wait is "
                f"not bounded"
            ) from None
        elapsed = time.perf_counter() - started

        assert blocked is None, "a claim slipped past the lock the holder owns"
        assert elapsed >= timeout * 0.8, (
            f"the claimer came back in {elapsed * 1000:.1f} ms against a "
            f"{timeout * 1000:.0f} ms timeout -- it did not wait for the lock, "
            f"so this is still an instant give-up"
        )
        # ...and it came back while the holder STILL holds the lock: the
        # bound ended the wait, not a release.
        assert not await db_pool.query_val(
            "SELECT pg_try_advisory_xact_lock($1)", key
        ), "the claimer came back because the lock was let go, not by its bound"


async def test_the_queue_recovers_the_instant_the_holder_commits(db_pool, unique_queue):
    """The bounded wait costs nothing once the lock is free again.

    A timeout that left the queue poisoned -- claimers stuck behind a lock
    queue that never drains -- would be worse than the stampede it replaced.
    """
    await cap_queue(db_pool, unique_queue, 10)
    await enqueue_many(db_pool, unique_queue, 4)

    async with held_transaction(db_pool, lambda: claim_once(db_pool, unique_queue)):
        assert await claim_once(db_pool, unique_queue) is None
    # (the holder has committed)
    assert await claim_once(db_pool, unique_queue) is not None


#: How many backends are waiting behind the given backend's locks: the
#: claims queued on the claim lock it holds (it holds nothing else they want).
BLOCKED_BY_SQL = (
    "SELECT count(*) FROM pg_stat_activity WHERE $1 = ANY(pg_blocking_pids(pid))"
)


async def enqueue_ranked(conn: Database, queue: str, count: int) -> None:
    """``count`` claimable jobs at priorities 100, 101, ...: the claim takes
    the lowest priority first, so the priority a claimer came back with says
    where in the serving order it was."""
    await conn.execute(
        """INSERT INTO jorb (job_name, kwargs, queue, priority, capability, state)
           SELECT 'pyjobby_tests.dxe_jobs.OkJob', '{}'::jsonb, $1, 99 + n,
                  'test', 'queued'
             FROM generate_series(1, $2) AS n""",
        queue,
        count,
    )


async def test_waiting_claimers_are_served_in_order_not_at_random(
    database_url, unique_queue
):
    """Claimers that wait for the lock are served, in the order they began
    waiting; the try-lock turns the same claimers away.

    THE GUARANTEE, stated exactly: a claim that is WAITING on the queue's
    claim lock when its holder lets go is served -- the lock manager grants
    waiters first-come first-served -- provided it is still within the
    lock's bounded wait. That is all the lock promises, and it is what is
    asserted, by condition rather than by timing:

    * each claimer is started only once every earlier one is PROVEN to be
      waiting behind the holder (``pg_blocking_pids``) or back already, so
      arrival order is known, not assumed;
    * the holder lets go only then, so every waiter is waiting at release;
    * the bound is widened for the race (``claim_lock_timeout``): starting
      eight sessions one at a time on a loaded host takes longer than the
      shipped 50 ms, and a waiter timing out there would be the bound doing
      its job, not the ordering failing. The bound itself is held by
      ``test_a_held_open_claim_does_not_freeze_the_queue``.

    The test this replaces fired eight claims "all at once" and compared how
    many each lock served on the first attempt. Under host load "all at once"
    is not: claims started together reach the lock spread out, so the
    try-lock finds it free more often (it served 5 of 8 in the failing run),
    while the waiting lock's 50 ms bound expires behind a critical section
    the load had slowed (it served 3). Both counts measured the host, and
    their comparison flipped.
    """
    claimers = 8
    # A Database of the race's own, sized for every claimer blocked at once
    # plus the holder and the observer, so no claim waits for a connection.
    race_db = await pjdb.open_database(database_url, min_size=1, max_size=claimers + 4)
    shipped = await race_db.query_val(
        "SELECT pg_get_functiondef('jorb_claim_queue_lock(text)'::regprocedure)"
    )
    await cap_queue(race_db, unique_queue, claimers * 2)
    key = await race_db.query_val(CLAIM_LOCK_KEY, unique_queue)

    async def hold_claim_lock() -> int:
        return int(
            await race_db.query_val(
                "SELECT pg_backend_pid() FROM (SELECT pg_advisory_xact_lock($1)) l",
                key,
            )
        )

    # Every claim, and every look at the lock queue, on a thread and loop of
    # its own: a claim blocked on the lock blocks only its thread.
    flows = ContextIsolatingExecutor(
        max_workers=claimers + 1, thread_name_prefix="claim-order"
    )

    async def arrive_while_held() -> tuple[list[int | None], int]:
        """Each claim started in turn while another session holds the
        queue's claim lock, then the lock released: the priority each claim
        came back with (None: turned away), in arrival order, and how many
        were waiting when the holder let go."""
        await race_db.execute("DELETE FROM jorb WHERE queue = $1", unique_queue)
        await enqueue_ranked(race_db, unique_queue, claimers)
        claims: list[asyncio.Future[dict[str, object] | None]] = []
        async with held_transaction(race_db, hold_claim_lock) as holder:

            async def waiting() -> int:
                return int(
                    await on_own_thread(
                        flows, lambda: race_db.query_val(BLOCKED_BY_SQL, holder.value)
                    )
                )

            for i in range(claimers):
                claims.append(
                    on_own_thread(
                        flows,
                        lambda i=i: claim_once(race_db, unique_queue, pid=i),
                    )
                )

                async def arrived() -> bool:
                    # this claim is back (turned away), or waiting behind the
                    # holder with every earlier claim still waiting
                    pending = sum(1 for c in claims if not c.done())
                    return await waiting() == pending

                await await_until(arrived, timeout_s=60, desc=f"claim {i} arrived")
            at_release = await waiting()
        rows = await asyncio.gather(*claims)
        return [None if r is None else int(r["priority"]) for r in rows], at_release

    try:
        await race_db.execute(TRYLOCK_CONDITION)
        tried, tried_waiting = await arrive_while_held()
        await race_db.execute(shipped)
        async with claim_lock_timeout(race_db, "120s"):
            waited, waiting_at_release = await arrive_while_held()
    finally:
        await race_db.execute(shipped)
        flows.shutdown()
        await race_db.disconnect()

    assert (tried, tried_waiting) == ([None] * claimers, 0), (
        f"the try-lock should turn away every claim that arrives while the "
        f"lock is held; it served {tried}"
    )
    assert waiting_at_release == claimers, (
        f"{waiting_at_release} of {claimers} claims were waiting on the lock "
        f"when it was released"
    )
    assert waited == [100 + i for i in range(claimers)], (
        f"waiting claimers came back with priorities {waited}: each should be "
        f"served, the first to wait taking the most urgent job"
    )


# ============================================================================
# 2. the subtransaction does not break the lock
# ============================================================================
# (that it does not break the claiming ``SKIP LOCKED`` either is section 3,
# where the exactly-once invariant lives.)


async def test_the_lock_survives_the_exception_block_subtransaction(
    db_pool, unique_queue
):
    """Acquired inside a PL/pgSQL EXCEPTION block, still held by the caller.

    ``BEGIN ... EXCEPTION`` runs its body in an implicit subtransaction. If
    the advisory lock did not survive that subtransaction's commit, jorb_claim
    would run its cap counts and its claiming UPDATE completely unserialised
    and the caps would go back to being fooled by an invisible claim -- and
    nothing else in the suite would fail. So probe the lock directly.
    """
    await cap_queue(db_pool, unique_queue, 10)
    await enqueue_many(db_pool, unique_queue, 2)
    key = await db_pool.query_val(CLAIM_LOCK_KEY, unique_queue)

    # the prober is this flow, outside every transaction: each probe is its
    # own autocommit statement, so a lock it gets is released at once
    assert await db_pool.query_val("SELECT pg_try_advisory_xact_lock($1)", key), (
        "the queue's claim lock was already held before the test started"
    )

    async with held_transaction(
        db_pool, lambda: claim_once(db_pool, unique_queue), commit=False
    ) as holder:
        assert holder.value is not None
        held_by_someone_else = not await db_pool.query_val(
            "SELECT pg_try_advisory_xact_lock($1)", key
        )

    assert held_by_someone_else, (
        "jorb_claim returned without holding the queue's advisory lock: the "
        "EXCEPTION block's subtransaction dropped it on commit"
    )


async def test_the_claim_lock_belongs_to_the_install_schema(
    db_pool, unique_queue, database_url
):
    """A claim held open in this schema does not hold the same queue name's
    lock in another install of the same database: the key is scoped to the
    schema, so two tenants' (or two test files') claims never queue on each
    other. Keyed on the queue name alone, the probe below was refused."""
    await cap_queue(db_pool, unique_queue, 10)
    await enqueue_many(db_pool, unique_queue, 1)
    ours = await db_pool.query_val(CLAIM_LOCK_KEY, unique_queue)
    async with ScratchSchemas(database_url) as scratch:
        other = await scratch.create(install=True)
        theirs_db = await pjdb.open_database(other.url, min_size=1, max_size=2)
        try:
            theirs = await theirs_db.query_val(CLAIM_LOCK_KEY, unique_queue)
            assert theirs != ours, "one key for one queue name in two schemas"
            async with held_transaction(
                db_pool, lambda: claim_once(db_pool, unique_queue), commit=False
            ) as holder:
                assert holder.value is not None
                assert await theirs_db.query_val(
                    "SELECT pg_try_advisory_xact_lock($1)", theirs
                ), "a claim in one schema held the other schema's claim lock"
        finally:
            await theirs_db.disconnect()


async def test_the_lock_is_released_when_the_claiming_transaction_ends(
    db_pool, unique_queue
):
    """xact-scoped means xact-scoped: rollback must free the lock too.

    A subtransaction-committed lock that leaked past its transaction would
    wedge the queue permanently for every later claimer.
    """
    await cap_queue(db_pool, unique_queue, 10)
    await enqueue_many(db_pool, unique_queue, 2)
    key = await db_pool.query_val(CLAIM_LOCK_KEY, unique_queue)

    async with held_transaction(
        db_pool, lambda: claim_once(db_pool, unique_queue), commit=False
    ):
        pass
    # (the claiming transaction has rolled back)
    assert await db_pool.query_val("SELECT pg_try_advisory_xact_lock($1)", key), (
        "the claim lock outlived the transaction that took it"
    )


# ============================================================================
# 3. every job is claimed exactly once under contention -- IN THE DEFAULT SUITE
# ============================================================================

#: Contention, not volume, is what exposes a broken claim. These run in the
#: default suite (and therefore in CI), so the scale is the smallest one that
#: still makes a lost or duplicated claim REACHABLE: more claimers than the
#: box has spare cores, all on one queue, each looping with no think time, so
#: every claim overlaps several others' snapshots and the serialised critical
#: section is contended continuously for the whole drain. Exactly-once is an
#: invariant -- it does not become true at 2,000 jobs and false at 600 -- so
#: the only thing scale buys here is the chance to break it, and 600 jobs
#: across 12 claimers is tens of thousands of overlapping claim attempts in
#: well under a second.
EXCLUSIVITY_CLAIMERS = 12
EXCLUSIVITY_JOBS = 600


async def _drain_collecting_ids(
    pool: Database, queue: str, claimers: int, hang_guard: float = 60.0
) -> list[int]:
    """Drain `queue` with `claimers` racing claimers; return the ids claimed.

    Ids, not a count: a lost claim and a doubly-claimed job are different
    defects with the same total, and only the ids separate them.

    `hang_guard` bounds a wedged run so the failure is a test failure rather
    than a session that never ends. Nothing here asserts on elapsed time.
    """
    claimed: list[int] = []

    async def one(worker_id: int) -> None:
        conn = pool
        while True:
            row = await claim_once(conn, queue, pid=worker_id)
            if row is None:
                # An empty return means "nothing claimable right now",
                # which under contention is not the same as "empty": only
                # an empty queue ends this claimer.
                left = await conn.query_val(
                    "SELECT count(*) FROM jorb WHERE queue = $1 AND state = 'queued'",
                    queue,
                )
                if not left:
                    return
                continue
            claimed.append(row["id"])

    await asyncio.wait_for(
        asyncio.gather(*(one(i) for i in range(claimers))), timeout=hang_guard
    )
    return claimed


class TestClaimExclusivityUnderContention:
    """Exactly once, under contention, at a scale the default suite can afford.

    This is the invariant the whole claim path exists to keep, and it is
    asserted HERE rather than only inside the benchmarks in section 5 because
    the benchmarks are excluded by ``addopts`` and never run in CI: the same
    assertion behind ``-m performance`` proves nothing about any commit.

    Both tests run against the schema exactly as shipped -- no sweep, no
    reinstated try-lock, nothing altered in the catalog. The timeout sweep
    lives in ``TestClaimLockTimeout``, which is a comparison between
    configurations and not a statement about correctness.
    """

    async def test_a_capped_queue_drains_completely_under_concurrent_claimers(
        self, db_pool, unique_queue
    ):
        """No job lost, no job claimed twice, nothing left behind -- WITH the lock.

        The cap is set far above the job count so it can never bind: every
        claim therefore takes the queue's advisory lock and none is ever
        refused by the cap, which makes a short drain unambiguous evidence
        about the lock rather than about the cap.

        Three ways to fail, and the assertions separate them: fewer ids than
        jobs is a lost claim, a repeated id is two claimers admitted to the
        same job (what serialising exists to prevent), and a row left in any
        state but ``claimed`` is work stranded in the queue. It is also where
        the claiming ``UPDATE ... FOR UPDATE SKIP LOCKED`` meets a lock taken
        inside ``jorb_claim_queue_lock``'s ``EXCEPTION`` subtransaction: if that
        combination misbehaved, it would surface here.
        """
        await cap_queue(db_pool, unique_queue, EXCLUSIVITY_JOBS + 1000)
        await enqueue_many(db_pool, unique_queue, EXCLUSIVITY_JOBS)

        claimed = await _drain_collecting_ids(
            db_pool, unique_queue, EXCLUSIVITY_CLAIMERS
        )

        assert len(claimed) == EXCLUSIVITY_JOBS, (
            f"{EXCLUSIVITY_CLAIMERS} claimers drained {len(claimed)} of "
            f"{EXCLUSIVITY_JOBS}: a claim was lost"
        )
        assert len(set(claimed)) == EXCLUSIVITY_JOBS, (
            f"{len(claimed) - len(set(claimed))} job(s) were claimed by two "
            f"claimers at once: the queue's claim lock did not serialise"
        )
        assert (
            await db_pool.query_val(
                "SELECT count(*) FROM jorb WHERE queue = $1 AND state <> 'claimed'",
                unique_queue,
            )
            == 0
        ), "the drain returned with claimable work still in the queue"

    async def test_an_uncapped_queue_drains_completely_under_concurrent_claimers(
        self, db_pool, unique_queue
    ):
        """The same invariant on the path that takes NO lock at all.

        An uncontrolled queue -- no ``jorb_queue`` row, which is the common
        case -- never calls ``jorb_claim_queue_lock``, so exclusivity rests
        entirely on the claiming UPDATE's ``FOR UPDATE SKIP LOCKED``. That
        path carries almost all of the traffic and is the one a change to the
        locked path can quietly break (the lock would then be covering for it
        everywhere the previous test looks).
        """
        assert not await db_pool.query_val(
            "SELECT count(*) FROM jorb_queue WHERE name = $1", unique_queue
        ), "the queue is controlled, so this is not the lock-free path"
        await enqueue_many(db_pool, unique_queue, EXCLUSIVITY_JOBS)

        claimed = await _drain_collecting_ids(
            db_pool, unique_queue, EXCLUSIVITY_CLAIMERS
        )

        assert len(claimed) == EXCLUSIVITY_JOBS, (
            f"{EXCLUSIVITY_CLAIMERS} claimers drained {len(claimed)} of "
            f"{EXCLUSIVITY_JOBS} from an uncapped queue: a claim was lost"
        )
        assert len(set(claimed)) == EXCLUSIVITY_JOBS, (
            "the same job was claimed twice with no lock held: SKIP LOCKED is "
            "no longer keeping claimers off each other's rows"
        )
        assert (
            await db_pool.query_val(
                "SELECT count(*) FROM jorb WHERE queue = $1 AND state <> 'claimed'",
                unique_queue,
            )
            == 0
        ), "the drain returned with claimable work still in the queue"


# ============================================================================
# 4. lock contention is not the same thing as a full cap
# ============================================================================


async def _drain_counting_empties(
    pool: Database, queue: str, claimers: int, budget: int
) -> dict[str, int]:
    """Hammer `queue` with `claimers` until `budget` claims or nothing is left.

    Returns the claims and the empty-handed returns taken while claimable work
    was still sitting in the queue -- the only empties that mean anything.
    """
    counts = {"claims": 0, "empty_with_work": 0}
    remaining = {"left": budget}
    deadline = time.monotonic() + 60.0

    async def one(worker_id: int) -> None:
        conn = pool
        while remaining["left"] > 0 and time.monotonic() < deadline:
            row = await claim_once(conn, queue, pid=worker_id)
            if row is not None:
                counts["claims"] += 1
                remaining["left"] -= 1
                continue
            if await conn.query_val(
                "SELECT count(*) FROM jorb WHERE queue = $1 AND state = 'queued'",
                queue,
            ):
                counts["empty_with_work"] += 1
            else:
                remaining["left"] = 0

    await asyncio.gather(*(one(i) for i in range(claimers)))
    return counts


async def test_cap_refusals_and_lock_contention_are_different_empty_returns(
    db_pool, unique_queue
):
    """Split the two reasons a capped queue hands back nothing.

    ``hyper jobs bench claim`` sets ``max_active_jobs`` to ``jobs + 1000`` so the cap
    can never bind, which is what makes its empty-return count a pure
    contention signal -- but "can never bind" is an argument about the
    benchmark's arithmetic, and this asserts it. Same claimers, same jobs,
    two caps:

    * cap far above the job count -- the cap provably never binds, so any
      empty return is lock contention, measured under both locks so the two
      are comparable rather than guessed at.
    * cap of 2, jobs never completed -- the cap fills and STAYS full, so
      every empty return after the second claim is the cap correctly
      refusing, and no amount of lock tuning may reduce it.
    """
    claimers, jobs = 8, 400
    shipped = await db_pool.query_val(
        "SELECT pg_get_functiondef('jorb_claim_queue_lock(text)'::regprocedure)"
    )
    pool = db_pool  # every claimer a flow of its own on the test Database
    try:
        await cap_queue(db_pool, unique_queue, jobs + 1000)

        async def loose_leg(lock_sql: str) -> dict[str, int]:
            await db_pool.execute(lock_sql)
            await reseed(db_pool, unique_queue, jobs)
            return await _drain_counting_empties(pool, unique_queue, claimers, jobs)

        trylock = await loose_leg(TRYLOCK_CONDITION)
        loose = await loose_leg(shipped)
        peak = await db_pool.query_val(
            "SELECT count(*) FROM jorb WHERE queue = $1 AND state = 'claimed'",
            unique_queue,
        )

        await cap_queue(db_pool, unique_queue, 2)
        await reseed(db_pool, unique_queue, jobs)
        # The cap can never admit more than 2, so ask for 2 and then let the
        # claimers spend a fixed number of attempts being refused.
        tight = await _drain_counting_empties(pool, unique_queue, claimers, 2)
        refused = await _drain_counting_empties(pool, unique_queue, claimers, 1)
    finally:
        await db_pool.execute(shipped)

    def miss_rate(counts: dict[str, int]) -> float:
        return counts["empty_with_work"] / max(sum(counts.values()), 1)

    print(
        f"\ncapped-queue empty returns, {claimers} claimers, {jobs} jobs:\n"
        f"  cap {jobs + 1000} (never binds), try-lock:  "
        f"{trylock['empty_with_work']:>6,} empty ({miss_rate(trylock):.1%}) "
        f"-- ALL lock contention\n"
        f"  cap {jobs + 1000} (never binds), 50ms wait: "
        f"{loose['empty_with_work']:>6,} empty ({miss_rate(loose):.1%}) "
        f"-- ALL lock contention\n"
        f"  cap 2 (full, nothing completes):            "
        f"{refused['empty_with_work']:>6,} empty "
        f"-- ALL legitimate cap refusals, on {tight['claims']} admissions"
    )

    assert peak < jobs + 1000, (
        "the loose cap was actually reached, so its empty returns are not a "
        "pure contention signal"
    )
    assert loose["claims"] == jobs
    assert loose["empty_with_work"] < trylock["empty_with_work"] * 0.25, (
        f"{loose['empty_with_work']:,} empty returns for {jobs:,} claims "
        f"against a cap that never binds, versus the try-lock's "
        f"{trylock['empty_with_work']:,}: this is still lock thrash, not the cap"
    )
    assert tight["claims"] == 2, "the cap of 2 admitted the wrong number"
    assert refused["empty_with_work"] > 0, (
        "a full cap refused nothing -- this leg proves nothing"
    )


# ============================================================================
# 5. what a lost lock costs a REAL worker (which is not a round trip)
# ============================================================================


async def test_every_worker_on_a_capped_queue_gets_to_work(
    live_worker, db_pool, unique_queue, tmp_path
):
    """A capped queue must be able to use all of its workers.

    An empty claim makes a real worker publish demand, claim once more, and
    PARK for ``poll_interval_seconds`` — a capped queue whose claim lock left workers
    asleep on claimable work would never use them. With one job HELD in
    flight per worker (each runs until the test releases it), every worker
    must end up holding one: a condition, waited for, so a busy host only
    makes it take longer. (How much longer the old try-lock took is a
    measurement, below, marked ``performance``.)
    """
    workers = 4
    await cap_queue(db_pool, unique_queue, workers + 1000)  # can never bind
    for _ in range(workers):
        await live_worker(poll_interval_seconds=2.0)
    release = tmp_path / "release"
    await db_pool.execute(
        """INSERT INTO jorb (job_name, kwargs, queue, priority, capability, state)
           SELECT 'pyjobby_tests.dxe_jobs.HeldUntilReleasedJob', $3, $1, 100,
                  'test', 'queued'
             FROM generate_series(1, $2)""",
        unique_queue,
        workers,
        jsonb_param({"release": str(release)}),
    )

    async def every_worker_holds_one() -> bool:
        busy = await db_pool.query_val(
            "SELECT count(DISTINCT worker_id) FROM jorb "
            "WHERE queue = $1 AND state IN ('claimed', 'running')",
            unique_queue,
        )
        return busy == workers

    try:
        await await_until(every_worker_holds_one, 60, desc="every worker holds a job")
    finally:
        release.touch()

    async def drained() -> bool:
        return (
            await db_pool.query_val(
                "SELECT count(*) FROM jorb WHERE queue = $1 AND state = 'finished'",
                unique_queue,
            )
            == workers
        )

    await await_until(drained, 60, desc="the held jobs finished")
