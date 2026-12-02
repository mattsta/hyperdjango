"""Throughput measurements split out of ``test_notify_gating.py``: configuration
comparisons, not correctness, so they run only when named (the
``performance`` marker the suite's addopts deselect), alone on the host.

    uv run hyper-test pytest:pyjobby:test_notify_gating_throughput

WHAT IS ASSERTED, AND WHAT IS ONLY PRINTED. A commit that issued a NOTIFY
takes PostgreSQL's notification lock at pre-commit and holds it until the
commit is done, so concurrent NOTIFY-bearing commits run one at a time. What
that costs is the length of a commit: on a server whose commits wait for the
WAL flush (``synchronous_commit = on``, durable storage) it is the flush, and
concurrent enqueues serialise on it -- the 2.6-2.9x and 1.5x recoveries
docs/SCALE.md recorded. On a server whose commits do not wait
(``synchronous_commit = off``) a commit is microseconds and the lock has
little to serialise: two runs here on 2026-11-07 (fsync and
synchronous_commit off, load 7-10 on 10 cores) measured the shut gate at
1.05x and 1.18x and the firehose's deletion at 1.03x and 1.51x -- either
side of the 1.5x and 1.4x this file used to assert, on unchanged code. The
size of the recovery is a property of the server's commit and the host's
load, not of the design, so a ratio of rates is not asserted.

What the design does guarantee -- and what makes the comparison mean
anything -- is which commits take the lock at all: a shut gate's enqueue and
an unwatched completion issue NO notification, an open gate's enqueue and a
watched completion issue one per commit, and the rebuilt firehose one per
transition. Each test checks that by condition before it measures (a
listener on the channels, read up to a sentinel NOTIFY sent after the
writes -- notifications are delivered in commit order, so once the sentinel
arrives everything committed before it has too), then prints the rates and
the server's ``synchronous_commit`` and ``fsync`` beside them.
"""

# hyper-test-opt-in: performance
# hyper-test-concurrency: exclusive

from __future__ import annotations

import asyncio
import contextlib
import json
import secrets
import statistics
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass, field

import pytest
from hyperdjango.database import Database
from hyperdjango.jobs import db as pjdb
from hyperdjango.jobs.bench import flow_executor, timed_flows
from hyperdjango.jobs.pj import STMTS
from hyperdjango.listen import Subscription, on_loop, subscribe
from hyperdjango.testkit import await_until
from hyperdjango.threadstart import ContextIsolatingExecutor

from pyjobby_tests.test_notify_gating import (
    register_worker,
    until_listening,
)

# =========================================================================
# The permanent benchmark
# =========================================================================
#: Connections writing at once. The concurrency IS the measurement: a
#: NOTIFY-bearing commit takes a global exclusive lock, so concurrent
#: commits serialise against each other. At concurrency 1 the cost is
#: invisible, which is how it stayed unnoticed.
BENCH_CONCURRENCY = 16
BENCH_PER_CONNECTION = 100
#: Is a per-transition NOTIFY trigger installed on ``jorb``?
FIREHOSE_EXISTS_SQL = """
    SELECT EXISTS (SELECT 1 FROM pg_trigger
                    WHERE NOT tgisinternal
                      AND tgrelid = 'jorb'::regclass
                      AND tgname = 'job_state_change_notify')
"""

#: The deleted ``job_state_change`` trigger, rebuilt verbatim so the cost it
#: used to impose stays measurable after the deletion. It is created and
#: dropped inside the benchmark and exists nowhere else.
FIREHOSE_REPLICA = (
    """CREATE OR REPLACE FUNCTION job_state_change_replica() RETURNS trigger AS $$
    BEGIN
        PERFORM pg_notify('job_state_change', json_build_object(
            'id', NEW.id, 'queue', NEW.queue, 'job_name', NEW.job_name,
            'old_state', OLD.state, 'new_state', NEW.state,
            'error_count', NEW.error_count)::TEXT);
        RETURN NULL;
    END;
    $$ LANGUAGE plpgsql""",
    """CREATE TRIGGER job_state_change_replica
        AFTER UPDATE OF state ON jorb
        FOR EACH ROW WHEN (OLD.state IS DISTINCT FROM NEW.state)
        EXECUTE FUNCTION job_state_change_replica()""",
)

FIREHOSE_REPLICA_DROP = (
    "DROP TRIGGER IF EXISTS job_state_change_replica ON jorb",
    "DROP FUNCTION IF EXISTS job_state_change_replica()",
)

#: Conditions are measured round-robin and reduced by median. Anything that
#: drifts over a run — accumulating dead tuples, an autovacuum waking up, a
#: checkpoint — otherwise lands entirely on whichever condition happened to
#: run at the time, and a single ordered pass reports it as a result.
BENCH_ROUNDS = 5

#: Jobs each condition writes, before it is measured, to show what its
#: commits notify. Small: it is a count, not a rate.
VERIFY_JOBS = 16

#: The replica firehose's channel (the deleted trigger's own).
FIREHOSE_CHANNEL = "job_state_change"

#: How long the sentinel NOTIFY may take to come back through the listener.
SENTINEL_TIMEOUT_SECONDS = 30.0


@dataclass
class _Heard:
    """Every payload the listener delivered, per channel, in arrival order."""

    payloads: dict[str, list[str]] = field(default_factory=dict)

    def receiver(self, channel: str) -> Callable[[str], None]:
        self.payloads[channel] = []
        received = self.payloads[channel]

        def receive(payload: str) -> None:
            received.append(payload)

        return receive


@contextlib.asynccontextmanager
async def _listening(database_url: str, *channels: str) -> AsyncGenerator[_Heard]:
    """``channels`` through the platform's LISTEN hub (its own connection),
    collected on this loop, LISTENed on the server before the body runs."""
    loop = asyncio.get_running_loop()
    heard = _Heard()
    subscriptions: list[Subscription] = []
    try:
        for channel in channels:
            subscriptions.append(
                subscribe(database_url, channel, on_loop(loop, heard.receiver(channel)))
            )
        await until_listening(database_url)
        yield heard
    finally:
        for subscription in subscriptions:
            subscription.close()


async def _delivered(pool: Database, heard: _Heard, channel: str) -> list[str]:
    """Everything delivered on ``channel`` so far, sentinels set aside.

    A sentinel NOTIFY is committed after the writes being checked, and a
    listener receives notifications in commit order, so once it arrives every
    notification those writes issued has arrived too -- "none arrived" is
    then a fact, not a guess about how long to wait."""
    sentinel = f"bench-sentinel-{secrets.token_hex(8)}"
    await pool.execute("SELECT pg_notify($1, $2)", channel, sentinel)
    received = heard.payloads[channel]
    await await_until(
        lambda: sentinel in received,
        timeout_s=SENTINEL_TIMEOUT_SECONDS,
        desc=f"the sentinel NOTIFY on {channel}",
    )
    return _without_sentinels(received)


def _without_sentinels(payloads: list[str]) -> list[str]:
    """``payloads`` less the sentinels :func:`_delivered` sent."""
    return [p for p in payloads if not p.startswith("bench-sentinel-")]


async def _commit_durability(pool: Database) -> str:
    """The server's commit settings, printed beside every rate: they decide
    how long a commit holds the notification lock (see the module docstring)."""
    rows = await pool.query(
        "SELECT name, setting FROM pg_settings "
        "WHERE name IN ('synchronous_commit', 'fsync') ORDER BY name"
    )
    return ", ".join(f"{r['name']}={r['setting']}" for r in rows)


async def _one_txn_per_job(
    pool: Database,
    executor: ContextIsolatingExecutor,
    sql: str,
    batches: list[list[tuple[object, ...]]],
) -> float:
    """Run `sql` once per argument tuple, one transaction each, `batches` at
    once (one flow holding one connection per batch). Returns jobs/second.

    One flow per thread, each on a connection of its own and timed from one
    start line (``hyper jobs bench``'s ``timed_flows``): the driver's calls
    block the thread making them, so batches gathered on one loop would
    commit in turn and no NOTIFY-bearing commit would ever wait on another --
    which is the contention measured here."""

    async def one(index: int) -> None:
        for arg in batches[index]:
            await pool.execute(sql, *arg)

    jobs = sum(len(b) for b in batches)
    run = await timed_flows(pool, executor, len(batches), one)
    return jobs / run.seconds


def _split(items: list[object], parts: int) -> list[list[tuple[object, ...]]]:
    """Deal `items` to `parts` connections as single-argument tuples."""
    return [[(item,) for item in items[i::parts]] for i in range(parts)]


async def _measure(
    conditions: dict[str, object], rounds: int = BENCH_ROUNDS
) -> dict[str, float]:
    """Median jobs/second per condition, measured round-robin.

    Interleaving is not decoration: these conditions differ by a lock held
    for the length of a commit, and a benchmark that runs each of them once
    in order cannot tell that apart from the machine getting slower."""
    samples: dict[str, list[float]] = {name: [] for name in conditions}
    for round_no in range(rounds + 1):
        for name, run in conditions.items():
            rate = await run()  # type: ignore[operator]
            if round_no:  # round 0 is warmup: connections, plans, page cache
                samples[name].append(rate)
    return {name: statistics.median(values) for name, values in samples.items()}


@contextlib.asynccontextmanager
async def bench_pool(
    database_url: str,
) -> AsyncGenerator[tuple[Database, ContextIsolatingExecutor]]:
    """A Database of a connection per flow plus the one this (the test's)
    thread keeps (its own pool: the sizes differ from the test fixture's),
    and one flow thread per connection, both released after."""
    pool = await pjdb.open_database(
        database_url, min_size=BENCH_CONCURRENCY + 1, max_size=BENCH_CONCURRENCY + 1
    )
    executor = flow_executor(BENCH_CONCURRENCY)
    try:
        yield pool, executor
    finally:
        executor.shutdown()
        await pool.disconnect()


@pytest.mark.slow
@pytest.mark.performance
class TestNotifyGateThroughput:
    """What the gate is worth, measured the way production actually writes."""

    async def test_enqueue_throughput_with_the_gate_open_and_shut(
        self, database_url, unique_queue
    ):
        """Concurrent one-transaction-per-job enqueue, parked worker or not.

        "gate open" is exactly what this schema used to do unconditionally:
        every enqueue notifies, so every enqueue commit takes the global
        lock. "gate shut" is the regime that matters — workers busy, nobody
        parked, nothing to tell anyone."""
        insert = "INSERT INTO jorb (job_name, kwargs, queue, priority) VALUES ('bench.Job', '{}'::jsonb, $1, 100)"
        batches = _split(
            [unique_queue] * (BENCH_CONCURRENCY * BENCH_PER_CONNECTION),
            BENCH_CONCURRENCY,
        )
        conditions = {
            "gate_open": (True, True),
            "gate_shut": (False, True),
            "no_trigger": (False, False),
        }
        async with bench_pool(database_url) as (pool, executor):
            worker_id = await register_worker(pool, unique_queue, idle=False)
            install = await pjdb.install_of(pool)
            durability = await _commit_durability(pool)

            @contextlib.asynccontextmanager
            async def condition(idle: bool, trigger: bool) -> AsyncGenerator[None]:
                await pool.execute(STMTS["worker-idle"], worker_id, idle)
                if not trigger:
                    await pool.execute(
                        "ALTER TABLE jorb DISABLE TRIGGER jorb_enqueued_notify"
                    )
                try:
                    yield
                finally:
                    if not trigger:
                        await pool.execute(
                            "ALTER TABLE jorb ENABLE TRIGGER jorb_enqueued_notify"
                        )
                    await pool.execute(
                        "DELETE FROM jorb WHERE queue = $1", unique_queue
                    )
                    await pool.execute("VACUUM jorb, jorb_history")

            # What each condition's commits notify: the precondition that the
            # rates below compare commits that take the lock with commits
            # that do not.
            notified: dict[str, int] = {}
            async with _listening(database_url, pjdb.CHANNEL_ENQUEUED) as heard:
                for name, (idle, trigger) in conditions.items():
                    before = len(
                        _without_sentinels(heard.payloads[pjdb.CHANNEL_ENQUEUED])
                    )
                    async with condition(idle, trigger):
                        for _ in range(VERIFY_JOBS):
                            await pool.execute(insert, unique_queue)
                    delivered = await _delivered(pool, heard, pjdb.CHANNEL_ENQUEUED)
                    notified[name] = sum(
                        1
                        for p in delivered[before:]
                        if (notice := pjdb.notice_for(install, p)) is not None
                        and notice["queue"] == unique_queue
                    )
            assert notified == {
                "gate_open": VERIFY_JOBS,
                "gate_shut": 0,
                "no_trigger": 0,
            }, (
                f"enqueue notifications per {VERIFY_JOBS} commits: {notified}; "
                f"an open gate notifies once per commit and a shut gate (or no "
                f"trigger) never, or these conditions do not differ in the "
                f"lock their commits take"
            )

            async def run(idle: bool, trigger: bool) -> float:
                async with condition(idle, trigger):
                    return await _one_txn_per_job(pool, executor, insert, batches)

            rates = await _measure(
                {
                    "gate_open": lambda: run(idle=True, trigger=True),
                    "gate_shut": lambda: run(idle=False, trigger=True),
                    "no_trigger": lambda: run(idle=False, trigger=False),
                }
            )

        gate_open, gate_shut, ceiling = (
            rates["gate_open"],
            rates["gate_shut"],
            rates["no_trigger"],
        )
        print(
            f"\nENQUEUE, {BENCH_CONCURRENCY} connections x "
            f"{BENCH_PER_CONNECTION} jobs, one transaction per job, "
            f"median of {BENCH_ROUNDS}:\n"
            f"  gate open  (a worker is parked -- as shipped): "
            f"{gate_open:>10,.0f} jobs/s\n"
            f"  gate shut  (workers busy -- the load regime):  "
            f"{gate_shut:>10,.0f} jobs/s\n"
            f"  no trigger (the ceiling):                      "
            f"{ceiling:>10,.0f} jobs/s\n"
            f"  the shut gate recovers {gate_shut / gate_open:.2f}x, "
            f"reaching {gate_shut / ceiling:.0%} of the ceiling\n"
            f"  server: {durability} (the recovery is the commit's length; "
            f"see the module docstring)"
        )

    async def test_completion_throughput_and_what_the_firehose_cost(
        self, database_url, unique_queue
    ):
        """The completion path, and what deleting job_state_change bought.

        The firehose is GONE from the schema, so this benchmark rebuilds it
        (FIREHOSE_REPLICA below) to measure against. That is the point: the
        "before" number has to stay measurable, or the reason the channel was
        deleted decays into a claim in a comment. It doubles as the guard on
        re-adding one — any ungated per-transition NOTIFY costs this much.

        Three conditions, interleaved and reduced by median:

          awaited        the old regime, a client waiting: jorb_done fires
                         AND the firehose fires
          not_awaited    the old regime, fire and forget: jorb_done is gated
                         shut, and it buys nothing, because the ungated
                         firehose takes the same per-COMMIT lock in the same
                         transaction
          as_shipped     today: no firehose at all, so a completion nobody
                         is waiting for takes no lock
        """
        # by primary key: a scan for "some running job" would measure the
        # scan (which degrades as rows are finished), not the commit
        finish = "UPDATE jorb SET state = 'finished', finished_at = now() WHERE id = $1"
        total = BENCH_CONCURRENCY * BENCH_PER_CONNECTION
        conditions = {
            "awaited": (True, True),
            "not_awaited": (False, True),
            "as_shipped": (False, False),
        }
        async with bench_pool(database_url) as (pool, executor):
            assert not await pool.query_val(FIREHOSE_EXISTS_SQL), (
                "the schema ships a per-transition NOTIFY trigger again; this "
                "benchmark measures what that costs, and it must not be on"
            )
            install = await pjdb.install_of(pool)
            durability = await _commit_durability(pool)

            async def running(awaited: bool, count: int) -> list[int]:
                await pool.execute("DELETE FROM jorb WHERE queue = $1", unique_queue)
                ids = [
                    r["id"]
                    for r in await pool.query(
                        """INSERT INTO jorb (job_name, queue, state, awaited)
                           SELECT 'bench.Job', $1, 'running', $2
                             FROM generate_series(1, $3::int)
                           RETURNING id""",
                        unique_queue,
                        awaited,
                        count,
                    )
                ]
                await pool.execute("VACUUM jorb, jorb_history")
                return ids

            # What each condition's completions notify (see the enqueue test):
            # jorb_done for a watched job, the replica firehose for every one.
            done: dict[str, int] = {}
            firehose_heard: dict[str, int] = {}
            try:
                async with _listening(
                    database_url, pjdb.CHANNEL_DONE, FIREHOSE_CHANNEL
                ) as heard:
                    for name, (awaited, firehose) in conditions.items():
                        ids = set(await running(awaited, VERIFY_JOBS))
                        done_before = len(
                            _without_sentinels(heard.payloads[pjdb.CHANNEL_DONE])
                        )
                        hose_before = len(
                            _without_sentinels(heard.payloads[FIREHOSE_CHANNEL])
                        )
                        if firehose:
                            await pool.execute_script(FIREHOSE_REPLICA)
                        try:
                            for job_id in ids:
                                await pool.execute(finish, job_id)
                        finally:
                            if firehose:
                                await pool.execute_script(FIREHOSE_REPLICA_DROP)
                        delivered = await _delivered(pool, heard, pjdb.CHANNEL_DONE)
                        done[name] = sum(
                            1
                            for p in delivered[done_before:]
                            if (notice := pjdb.notice_for(install, p)) is not None
                            and notice["id"] in ids
                        )
                        delivered = await _delivered(pool, heard, FIREHOSE_CHANNEL)
                        firehose_heard[name] = sum(
                            1
                            for p in delivered[hose_before:]
                            if json.loads(p)["queue"] == unique_queue
                        )
            finally:
                await pool.execute_script(FIREHOSE_REPLICA_DROP)
            assert done == {
                "awaited": VERIFY_JOBS,
                "not_awaited": 0,
                "as_shipped": 0,
            } and firehose_heard == {
                "awaited": VERIFY_JOBS,
                "not_awaited": VERIFY_JOBS,
                "as_shipped": 0,
            }, (
                f"per {VERIFY_JOBS} completions: jorb_done {done}, firehose "
                f"{firehose_heard}; the conditions do not differ in which "
                f"commits notify, so their rates would compare nothing"
            )

            async def run(awaited: bool, firehose: bool) -> float:
                ids = await running(awaited, total)
                if firehose:
                    await pool.execute_script(FIREHOSE_REPLICA)
                try:
                    return await _one_txn_per_job(
                        pool, executor, finish, _split(ids, BENCH_CONCURRENCY)
                    )
                finally:
                    if firehose:
                        await pool.execute_script(FIREHOSE_REPLICA_DROP)

            try:
                rates = await _measure(
                    {
                        "awaited": lambda: run(awaited=True, firehose=True),
                        "not_awaited": lambda: run(awaited=False, firehose=True),
                        "as_shipped": lambda: run(awaited=False, firehose=False),
                    }
                )
                await pool.execute("DELETE FROM jorb WHERE queue = $1", unique_queue)
            finally:
                await pool.execute_script(FIREHOSE_REPLICA_DROP)

        waited_on, fire_and_forget, firehose_gone = (
            rates["awaited"],
            rates["not_awaited"],
            rates["as_shipped"],
        )
        print(
            f"\nCOMPLETION, {BENCH_CONCURRENCY} connections x "
            f"{BENCH_PER_CONNECTION} jobs, one transaction per job, "
            f"median of {BENCH_ROUNDS}:\n"
            f"  BEFORE, jorb_done open (a client waits):       "
            f"{waited_on:>10,.0f} jobs/s\n"
            f"  BEFORE, jorb_done gated shut:                  "
            f"{fire_and_forget:>10,.0f} jobs/s\n"
            f"  AFTER, job_state_change deleted:               "
            f"{firehose_gone:>10,.0f} jobs/s\n"
            f"  gating jorb_done alone: "
            f"{fire_and_forget / waited_on:.2f}x -- the ungated firehose "
            f"took the same lock in the same commit\n"
            f"  deleting the firehose as well: "
            f"{firehose_gone / waited_on:.2f}x\n"
            f"  server: {durability} (the recovery is the commit's length; "
            f"see the module docstring)"
        )
