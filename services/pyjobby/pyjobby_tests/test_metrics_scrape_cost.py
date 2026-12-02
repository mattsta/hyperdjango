"""What one Prometheus scrape costs, and what its numbers are allowed to mean.

/metrics is the only endpoint in the system that runs on a timer nobody
tunes. At a 15-second scrape interval it executes ~5,700 times a day against
the same tables the workers are trying to use, so a query here that is merely
*correct* is a latent outage: it stays correct as the table grows and simply
gets slower, until the monitoring is the thing that takes the platform down.

Three separate properties are asserted here and they fail in different ways:

1. COST (``TestScrapeQueryPlans``) -- every statement the scrape issues must
   be answered from an index or the catalog. These assert the PLAN, not a
   duration: a timing flakes on a loaded CI box and passes on a fast one with
   the index dropped. A plan is a fact.

2. COUNTER SEMANTICS (``TestCountersSurviveRetention``) -- a Prometheus
   counter is a promise that the number only ever goes up, and every
   ``rate()`` in every dashboard is built on that promise. A counter computed
   by RECOUNTING rows drops to zero the moment retention deletes them, and
   ``rate()`` reads the drop as a counter reset: the traffic in the window
   vanishes from the graph. So the counters here must come from a source
   retention cannot touch.

3. EXPOSITION CONTRACT (``TestExpositionContract``) -- ``# TYPE`` must match
   how the series is actually computed, and a name that survives must still
   mean what it meant, because alerts are written against names.

4. ISOLATION (``TestCollectorIsolation``) -- the series are the platform's
   scrape-time collectors (``hyperdjango.jobs.metrics``), so a failing query costs
   its own collector's series and the rest of the scrape is still served.
"""

from __future__ import annotations

import re
from datetime import timedelta

import pytest
from hyperdjango import telemetry
from hyperdjango.database import Database
from hyperdjango.immortal import immortal
from hyperdjango.jobs import metrics
from hyperdjango.jobs.admin_api import (
    UNCLAIMABLE_JOBS_SQL,
    UNCLAIMABLE_REASONS,
    UNCLAIMABLE_SAMPLE_LIMIT,
    UNCLAIMABLE_SCAN_LIMIT,
)
from hyperdjango.jobs.db import DEFAULT_LIVENESS_GRACE_SECONDS
from hyperdjango.jobs.metrics import (
    PROM_RATE_WINDOW_SECONDS,
    PROM_SQL_DURATION_QUANTILES,
    PROM_SQL_ENQUEUED_TOTAL,
    PROM_SQL_LIVE_STATES,
    PROM_SQL_STARTED_RECENT,
    PROM_SQL_TERMINAL_RECENT,
)

from pyjobby_tests.utils.metrics import jobs_samples, parse_samples
from pyjobby_tests.utils.plans import (
    plan_for,
    require_visibility_map,
    rows_removed_by_filter,
    seed_for_plans,
    seed_live_fleet,
    seed_once,
)

pytestmark = pytest.mark.asyncio


class _RollBack(Exception):
    """Raised out of a transaction block to roll it back on purpose."""


# =============================================================================
# Helpers
# =============================================================================

# Enough rows that the planner has a real choice: a sequential scan of a tiny
# table genuinely IS cheaper than an index, so below this the test proves
# nothing.
PLAN_ROWS = 20_000


_BUFFERS_RE = immortal(re.compile(r"shared hit=(\d+)(?: read=(\d+))?"))


def buffers_in(plan: str) -> int:
    """Buffers the whole statement touched, from the root node's line.

    EXPLAIN reports buffers cumulatively up the tree, so the first `Buffers:`
    line in the output is the total for execution. (The planner's own buffers
    are reported separately, under `Planning:`, further down.)
    """
    match = _BUFFERS_RE.search(plan)
    assert match, f"no buffer accounting in plan:\n{plan}"
    return int(match.group(1)) + int(match.group(2) or 0)


# =============================================================================
# 1. Cost: what one scrape reads
# =============================================================================


# The window every scrape query is asked for, as the collectors pass it.
WINDOW = timedelta(seconds=PROM_RATE_WINDOW_SECONDS)

# The args /metrics binds into the unclaimable sweep: its collector calls
# `unclaimable_jobs()` with no arguments on an AdminAPI built with the
# registered grace (default 60s), so these are the defaults.
UNCLAIMABLE_ARGS = (
    float(DEFAULT_LIVENESS_GRACE_SECONDS),
    UNCLAIMABLE_SCAN_LIMIT,
    UNCLAIMABLE_SAMPLE_LIMIT,
    list(UNCLAIMABLE_REASONS),
)

# Every statement /metrics runs against the job tables, paired with the args
# the collectors bind. These are the SAME string objects the collectors execute --
# imported, not copied -- so a plan certified here is a plan the scrape gets.
#: The statements whose page count holds only over a complete visibility map
#: (the live-states census is an index-only count).
NEEDS_A_VISIBILITY_MAP = frozenset({"live states"})

SCRAPE_STATEMENTS = (
    ("live states", PROM_SQL_LIVE_STATES, ()),
    ("terminal recent", PROM_SQL_TERMINAL_RECENT, (WINDOW,)),
    ("started recent", PROM_SQL_STARTED_RECENT, (WINDOW,)),
    ("duration quantiles", PROM_SQL_DURATION_QUANTILES, (WINDOW,)),
    ("enqueued total", PROM_SQL_ENQUEUED_TOTAL, ()),
    # hyperdjango_jobs_unclaimable. It reaches the endpoint through
    # AdminAPI.unclaimable_jobs rather than a PROM_SQL_* constant, which is
    # exactly why it sat outside this charter while its capability arm read
    # 300k rows per scrape to return zero.
    ("unclaimable jobs", UNCLAIMABLE_JOBS_SQL, UNCLAIMABLE_ARGS),
)


async def _build_scrape_fixture(pool: Database) -> tuple[int, ...]:
    """The database every scrape plan below is measured against.

    ``seed_for_plans`` alone is not enough for the whole scrape: the
    unclaimable sweep starts from ``jorb_worker`` and a queue with no live
    worker produces no group at all, so against a workerless database its
    plan touches the job table zero times and certifies nothing.
    """
    await seed_for_plans(pool)
    await seed_live_fleet(pool)
    return ()


async def seed_scrape_fixture(pool: Database) -> None:
    """The scrape fixture, built once and reused while the job tables still
    hold it (``seed_once``): rebuilt for each of this class's tests it was
    most of the file's run, and the file passed its 180 s budget under a
    loaded suite."""
    await seed_once(pool, _build_scrape_fixture)


@pytest.mark.owns_job_tables
class TestScrapeQueryPlans:
    """Every statement in the scrape, planned at 20k rows.

    The two that used to be here and are gone are the reason this file
    exists: a ``COUNT(*) ... GROUP BY queue, state`` over all of jorb with no
    window at all, and a ``jorb_history JOIN jorb`` with no window either --
    the largest table in the system, joined to the second largest, on a timer.

    Measured on the 20k-row seed below (jorb heap = 871 pages, one history
    row per job), buffers touched per statement::

        state census (removed)      871   whole table, grows with the table
        history join (removed)      770   whole history, grows with history
        live states                 154   bounded by live work
        terminal recent             170   bounded by completions in 300s
        started recent               21   bounded by starts in 300s
        duration quantiles          178   bounded by completions in 300s
        enqueued total               12   constant

    Only the first two lines grow when the installation gets older. That is
    the whole point, and it is what the assertions below pin down -- as
    access methods and page counts relative to the table, never as durations.

    The unclaimable sweep joined this table later, and it is the reason the
    charter has to be enforced by a list rather than by intent: it reaches
    /metrics through ``AdminAPI.unclaimable_jobs`` instead of a ``PROM_SQL_*``
    constant, so it was simply not in the list, and one of its three arms had
    been walking the whole claimable backlog to report zero.
    """

    @pytest.mark.parametrize(
        "label,sql,args",
        SCRAPE_STATEMENTS,
        ids=[s[0] for s in SCRAPE_STATEMENTS],
    )
    async def test_no_statement_in_the_scrape_scans_a_job_table(
        self, db_pool, label, sql, args
    ):
        """The blanket rule, applied to the real SQL one statement at a time.

        A sequential scan of jorb is the failure this whole file is about, and
        ANY node reading jorb_history is worse: history holds ~4 rows per job
        and has no index on time, so there is no cheap way to read it at all.

        The rule names ``jorb`` EXACTLY -- with the trailing space EXPLAIN
        always prints before the cost -- rather than by prefix. Scanning
        ``jorb_worker`` is not this failure and never becomes it: that table
        holds one row per live process, so it is bounded by the FLEET, and the
        planner is right to read five rows without an index. ``jorb`` is
        bounded by nothing.
        """
        await seed_scrape_fixture(db_pool)

        plan = await plan_for(db_pool, sql, *args)

        assert "Seq Scan on jorb " not in plan, f"{label}:\n{plan}"
        assert "jorb_history" not in plan, f"{label}:\n{plan}"

    @pytest.mark.parametrize(
        "label,sql,args",
        SCRAPE_STATEMENTS,
        ids=[s[0] for s in SCRAPE_STATEMENTS],
    )
    async def test_no_statement_reads_as_much_as_the_table_itself(
        self, db_pool, label, sql, args
    ):
        """The same claim in the unit that actually costs money: pages.

        The ceiling is the size of the jorb heap *measured on this machine*
        rather than a constant, so the test calibrates itself to whatever the
        seed produced and cannot flake on page-size or fillfactor differences.
        Reading as many pages as the table has IS reading the table.
        """
        await seed_scrape_fixture(db_pool)
        if label in NEEDS_A_VISIBILITY_MAP:
            await require_visibility_map(db_pool, "jorb")
        heap_pages = await db_pool.query_val(
            "SELECT pg_relation_size('jorb') / current_setting('block_size')::int"
        )
        assert heap_pages > 100, "seed too small for this to prove anything"

        plan = await plan_for(db_pool, sql, *args)

        assert buffers_in(plan) < heap_pages, (
            f"{label} touched {buffers_in(plan)} buffers against a "
            f"{heap_pages}-page table:\n{plan}"
        )

    async def test_live_state_gauge_uses_one_partial_index_per_state(self, db_pool):
        """hyperdjango_jobs_by_state is bounded by LIVE work, not by history.

        Each arm of the union is a different partial index, which is why the
        query is written as a union rather than ``state IN (...)``: one
        predicate spanning four states matches no partial index and collapses
        straight back into the sequential scan this replaced.
        """
        await seed_scrape_fixture(db_pool)

        plan = await plan_for(db_pool, PROM_SQL_LIVE_STATES)

        # queue is jorb_claim_idx's leading column, so the backlog arm never
        # touches the heap at all.
        assert "Index Only Scan using jorb_claim_idx" in plan, plan
        assert "jorb_inflight_idx" in plan, plan
        # The parked arm rides an index that is ABOUT parked work. It used to
        # ride one of the two waitfor indexes -- an accident of their partial
        # predicate being `state = 'waiting'` and nothing else, which stopped
        # being true the moment those indexes said what they are for
        # (dependencies, in every live state). jorb_waiting_idx leads with
        # `queue`, so this arm is index-only too.
        assert "Index Only Scan using jorb_waiting_idx" in plan, plan

    async def test_terminal_gauge_rides_the_retention_index(self, db_pool):
        """The terminal states are the unbounded ones, so they are only ever
        reported over a window -- and that window is written as exactly the
        expression `jorb_retention_idx` is built on."""
        await seed_scrape_fixture(db_pool)

        plan = await plan_for(db_pool, PROM_SQL_TERMINAL_RECENT, WINDOW)

        assert "jorb_retention_idx" in plan, plan

    async def test_started_gauge_rides_the_started_index(self, db_pool):
        await seed_scrape_fixture(db_pool)

        plan = await plan_for(db_pool, PROM_SQL_STARTED_RECENT, WINDOW)

        assert "jorb_started_idx" in plan, plan

    async def test_duration_quantiles_ride_the_finished_retention_index(self, db_pool):
        """Quantiles filter on `state = 'finished'` over the window, which
        the FINISHED-only partial index covers exactly (and more tightly than
        the all-terminal jorb_retention_idx the planner used before that index
        existed) -- COALESCE(finished_at, updated_at) is the finished instant."""
        await seed_scrape_fixture(db_pool)

        plan = await plan_for(db_pool, PROM_SQL_DURATION_QUANTILES, WINDOW)

        assert "jorb_finished_retention_idx" in plan, plan

    async def test_the_enqueued_counter_reads_no_table_at_all(self, db_pool):
        """The cumulative counter comes from the sequence, so it costs the
        same at twenty thousand rows and at a billion -- and, crucially, it
        cannot be moved by a retention delete."""
        await seed_scrape_fixture(db_pool)

        plan = await plan_for(db_pool, PROM_SQL_ENQUEUED_TOTAL)

        assert "Scan on jorb" not in plan, plan
        assert plan.startswith("Result"), plan

    async def test_every_arm_of_the_unclaimable_sweep_rides_its_own_index(
        self, db_pool
    ):
        """hyperdjango_jobs_unclaimable reads only rows that carry the column.

        Three arms, three predicates, three indexes -- and until this test
        existed only two of them were real. The ceiling arm rides
        ``jorb_claim_idx`` (priority is its second column, so ``priority > ceiling``
        is a range) and the app_version arm rides ``jorb_app_version_idx``,
        but the capability arm had nothing: it walked the queue's whole
        claimable slice, heap-fetching every row, and reported zero. Measured
        at 300k rows read to return an empty list, every fifteen seconds,
        growing with the backlog forever.

        THE SEED IS THE HEALTHY INSTALL, deliberately: no job here carries a
        capability or an app_version, so all three arms must report nothing.
        "How much does the answer 'everything is fine' cost?" is the question,
        because that is the answer 5,700 scrapes a day get.
        """
        await seed_scrape_fixture(db_pool)

        plan = await plan_for(db_pool, UNCLAIMABLE_JOBS_SQL, *UNCLAIMABLE_ARGS)

        assert "jorb_claim_idx" in plan, plan
        assert "jorb_capability_idx" in plan, plan
        assert "jorb_app_version_idx" in plan, plan
        # The whole point, in the unit that catches an index scan doing a
        # table's worth of work: a discarded row costs the same as a scanned
        # one, and the arm this test was written for discarded every row it
        # read.
        assert rows_removed_by_filter(plan) == 0, plan

    async def test_the_capability_arm_without_its_index_walks_the_backlog(
        self, db_pool
    ):
        """What ``jorb_capability_idx`` buys, measured against its absence.

        The REAL statement, planned with the index dropped inside a
        transaction that is then rolled back -- so the regression is
        documented as a plan rather than remembered as a story, and it is the
        same plan that returns the day someone decides the index is not
        earning its keep. Without it the planner falls back to
        ``jorb_claim_idx``, which knows nothing about ``capability``: it hands
        over every claimable row on every queue with a live worker, and the
        filter discards all of them.

        Counted PER QUEUE because that is the unit EXPLAIN reports in: the arm
        is a LATERAL, one loop per queue with a live fleet, and the row counts
        on a looped node are per-loop averages. The fleet-wide cost is this
        number times the number of queues.
        """
        await seed_scrape_fixture(db_pool)
        claimable = await db_pool.query_val(
            """
            SELECT min(n) FROM (
                SELECT count(*) AS n FROM jorb j
                 WHERE j.state = 'queued' AND j.run_at <= now()
                   AND EXISTS (SELECT 1 FROM jorb_worker w
                                WHERE w.queue = j.queue)
                 GROUP BY j.queue
            ) per_queue
            """
        )
        assert claimable > 0, "seed produced no claimable rows to walk"

        conn = db_pool
        with pytest.raises(_RollBack):
            async with conn.transaction():
                await conn.execute("DROP INDEX jorb_capability_idx")
                rows = await conn.query(
                    "EXPLAIN (ANALYZE, BUFFERS, TIMING OFF) " + UNCLAIMABLE_JOBS_SQL,
                    *UNCLAIMABLE_ARGS,
                )
                plan = "\n".join(r["QUERY PLAN"] for r in rows)
                # Raised out of the block so the DROP INDEX rolls back.
                raise _RollBack
        assert await conn.query_val("SELECT to_regclass('jorb_capability_idx')")

        assert "jorb_capability_idx" not in plan, plan
        assert rows_removed_by_filter(plan) >= claimable, plan

    async def test_the_old_state_census_read_the_whole_job_table(self, db_pool):
        """The removed hyperdjango_jobs_by_state query, planned.

        No window, no predicate, nothing to index: grouping every row by
        (queue, state) can only be answered by reading every row. It cost
        more buffers than the table has pages, on every scrape, forever.
        """
        await seed_scrape_fixture(db_pool)
        heap_pages = await db_pool.query_val(
            "SELECT pg_relation_size('jorb') / current_setting('block_size')::int"
        )

        plan = await plan_for(
            db_pool,
            """
            SELECT queue, state::text AS state, COUNT(*) AS n
            FROM jorb GROUP BY queue, state
            """,
        )

        assert "Seq Scan on jorb" in plan, plan
        assert buffers_in(plan) >= heap_pages, plan

    async def test_the_old_history_join_really_did_read_every_history_row(
        self, db_pool
    ):
        """The removed query, planned, so the regression it represents is
        documented rather than remembered.

        This is what ran on every scrape. It has no window on either side,
        so the index on jorb_history.created_at has nothing to range over and
        the only way to answer it is to read jorb_history whole -- every row
        examined, none skipped. At the
        reference workload (a million jobs an hour, 30-day retention) that is
        ~2.9 billion history rows, every 15 seconds.
        """
        await seed_scrape_fixture(db_pool)

        plan = await plan_for(
            db_pool,
            """
            SELECT j.queue, h.event, COUNT(*) AS n
            FROM jorb_history h
            JOIN jorb j ON j.id = h.job_id
            WHERE h.event IN ('running', 'finished', 'dead_lettered')
            GROUP BY j.queue, h.event
            """,
        )

        assert "Seq Scan on jorb_history" in plan, plan
        # The seed drives PLAN_ROWS jobs through the history trigger, and the
        # scan had to look at every one of their rows to answer.
        assert f"Rows Removed by Filter: {PLAN_ROWS}" in plan, plan


# =============================================================================
# 2. Counter semantics across retention
# =============================================================================


class TestCountersSurviveRetention:
    """A counter that is recomputed by counting rows is not a counter."""

    async def test_enqueued_counter_does_not_go_down_when_history_is_deleted(
        self, web_admin_client, db_pool, unique_queue
    ):
        """Record it, delete every terminal job, scrape again.

        The assertions are exact on both sides: five enqueues must move the
        counter by exactly five, and a retention sweep must move it by
        exactly zero.
        """
        conn = db_pool
        before = parse_samples(web_admin_client.scrape().text())[
            "hyperdjango_jobs_enqueued_total"
        ]

        await conn.execute(
            """
            INSERT INTO jorb (job_name, kwargs, queue, state,
                              started_at, finished_at)
            SELECT 'retention.Job', '{}', $1, 'finished',
                   now() - interval '10 seconds', now()
            FROM generate_series(1, 5)
            """,
            unique_queue,
        )

        after_enqueue = parse_samples(web_admin_client.scrape().text())[
            "hyperdjango_jobs_enqueued_total"
        ]
        assert after_enqueue == before + 5

        # What retention does: delete aged-out terminal jobs. The history
        # rows go with them through ON DELETE CASCADE, which is exactly
        # what made the old recount-based counters collapse.
        history_before = await conn.query_val("SELECT COUNT(*) FROM jorb_history")
        deleted = await conn.query_val(
            """
            WITH gone AS (
                DELETE FROM jorb
                 WHERE state IN ('finished', 'dead_lettered', 'cancelled')
                 RETURNING 1
            )
            SELECT COUNT(*) FROM gone
            """
        )
        assert deleted >= 5
        history_after = await conn.query_val("SELECT COUNT(*) FROM jorb_history")
        # The premise of the test: rows really did disappear underneath.
        assert history_after < history_before

        after_delete = parse_samples(web_admin_client.scrape().text())[
            "hyperdjango_jobs_enqueued_total"
        ]

        assert after_delete == after_enqueue, (
            "hyperdjango_jobs_enqueued_total is declared a counter; retention "
            "must not be able to move it"
        )

    async def test_a_recount_of_history_would_have_gone_down(
        self, db_pool, unique_queue
    ):
        """Why the old ``*_total`` series could not stay counters.

        This is the deleted implementation, run directly: count the 'running'
        events in jorb_history, delete the jobs, count again. It drops. Every
        ``rate()`` over that series reads the drop as a counter reset and
        silently loses the traffic in the window.
        """
        recount = """
            SELECT COUNT(*) FROM jorb_history h
            JOIN jorb j ON j.id = h.job_id
            WHERE h.event = 'running' AND j.queue = $1
        """
        conn = db_pool
        await conn.execute(
            """
            INSERT INTO jorb (job_name, kwargs, queue, state)
            SELECT 'recount.Job', '{}', $1, 'queued'
            FROM generate_series(1, 4)
            """,
            unique_queue,
        )
        await conn.execute(
            "UPDATE jorb SET state = 'running' WHERE queue = $1", unique_queue
        )
        await conn.execute(
            """UPDATE jorb SET state = 'finished', finished_at = now()
                WHERE queue = $1""",
            unique_queue,
        )

        assert await conn.query_val(recount, unique_queue) == 4

        await conn.execute(
            "DELETE FROM jorb WHERE queue = $1 AND state = 'finished'",
            unique_queue,
        )

        assert await conn.query_val(recount, unique_queue) == 0


# =============================================================================
# 3. Exposition contract
# =============================================================================

# Every series the endpoint is allowed to emit, with the type it must be
# declared as. Adding a line here is a deliberate act: a name in this table is
# a name someone can write an alert against.
EXPECTED_TYPES = frozendict(
    {
        # cumulative, monotonic, O(1) source
        "hyperdjango_jobs_enqueued_total": "counter",
        # counted IN PROCESS by the workers (hyperdjango.jobs.metrics), not
        # queried: an unlabelled counter, so every scrape carries it. Its
        # labelled siblings (hyperdjango_jobs_claimed_total{how},
        # hyperdjango_jobs_attempts_total{outcome}) carry a sample only once
        # bumped, which nothing in this file does.
        "hyperdjango_jobs_attempts_superseded_total": "counter",
        # ...and the scheduler's and the process fleet's unlabelled counters
        "hyperdjango_jobs_schedules_disabled_total": "counter",
        "hyperdjango_jobs_fleet_worker_restarts_total": "counter",
        # ...and the monitor's run-timeout deadline (DAG runs it failed)
        "hyperdjango_jobs_dag_runs_timed_out_total": "counter",
        # ...and the workers' attempt-log writers (lines past the cap, writes
        # that failed)
        "hyperdjango_jobs_attempt_log_lines_dropped_total": "counter",
        "hyperdjango_jobs_attempt_log_write_failures_total": "counter",
        # ...and the monitor's freshness deadline (assets late past their
        # freshness policy)
        "hyperdjango_jobs_asset_freshness_missed_total": "counter",
        # levels, bounded by live work
        "hyperdjango_jobs_by_state": "gauge",
        "hyperdjango_jobs_backlog_depth": "gauge",
        "hyperdjango_jobs_backlog_oldest_age_seconds": "gauge",
        "hyperdjango_jobs_queue_paused": "gauge",
        "hyperdjango_jobs_workers_live": "gauge",
        # the live workers that are nonetheless claiming nothing, and the
        # approach to that state -- bounded by the fleet, not the job table
        "hyperdjango_jobs_workers_not_claiming": "gauge",
        # the other half of that story, from the job side: work a live fleet
        # cannot see (above every ceiling, an unadvertised capability, a build
        # nobody runs). The only alertable signal for stranded work -- it never
        # fails, never retries and never reaches the dead letters.
        "hyperdjango_jobs_unclaimable": "gauge",
        "hyperdjango_jobs_worker_job_threads_abandoned_max": "gauge",
        "hyperdjango_jobs_inflight": "gauge",
        "hyperdjango_jobs_stuck": "gauge",
        "hyperdjango_jobs_inflight_oldest_age_seconds": "gauge",
        "hyperdjango_jobs_notify_queue_usage_ratio": "gauge",
        # window aggregates -- gauges, and named so they cannot be mistaken for
        # cumulative totals
        "hyperdjango_jobs_started_recent": "gauge",
        "hyperdjango_jobs_terminal_recent": "gauge",
        "hyperdjango_jobs_duration_seconds": "gauge",
        # footprint, from the catalog
        "hyperdjango_jobs_table_total_bytes": "gauge",
        "hyperdjango_jobs_table_bytes": "gauge",
        "hyperdjango_jobs_table_index_bytes": "gauge",
        "hyperdjango_jobs_table_live_tuples": "gauge",
        "hyperdjango_jobs_table_dead_tuples": "gauge",
        "hyperdjango_jobs_table_dead_tuple_ratio": "gauge",
    }
)

# The three that were removed. They joined all of jorb_history to all of jorb
# on every scrape, and no window could be added without turning a counter
# into a gauge under a name ending in _total. Re-adding any of them under the
# old name is a regression, not a feature.
RETIRED_NAMES = (
    "hyperdjango_jobs_started_total",
    "hyperdjango_jobs_finished_total",
    "hyperdjango_jobs_crashed_total",
)


async def scrape_body(client, db_pool, queue: str) -> str:
    """A scrape of a database with at least one job in every family."""
    conn = db_pool
    job_id = await conn.query_val(
        """
        INSERT INTO jorb (job_name, kwargs, queue, state)
        VALUES ('contract.Job', '{}', $1, 'queued') RETURNING id
        """,
        queue,
    )
    await conn.execute(
        """UPDATE jorb SET state = 'running', started_at = now() - interval '5 s'
            WHERE id = $1""",
        job_id,
    )
    await conn.execute(
        "UPDATE jorb SET state = 'finished', finished_at = now() WHERE id = $1",
        job_id,
    )
    await conn.execute(
        """
        INSERT INTO jorb (job_name, kwargs, queue, state, updated_at)
        VALUES ('contract.Job', '{}', $1, 'dead_lettered', now()),
               ('contract.Job', '{}', $1, 'queued', now()),
               ('contract.Job', '{}', $1, 'waiting', now())
        """,
        queue,
    )
    await conn.execute("INSERT INTO jorb_queue (name, paused) VALUES ($1, TRUE)", queue)
    # A LIVE WORKER, and a job it cannot claim. `hyperdjango_jobs_unclaimable`
    # is labelled per (queue, reason), so with nothing stranded it emits
    # HELP and TYPE and no samples at all -- and the contract assertion
    # below compares SAMPLE names, so the series would silently sit outside
    # the table that is meant to enumerate every series this endpoint may
    # emit. The condition also needs the fleet to be UP: a queue with no
    # live workers is deliberately not reported (see
    # AdminAPI.unclaimable_jobs), because "nothing is running" is a
    # different remedy from "workers are running and blind to this work".
    await conn.execute(
        """INSERT INTO jorb_worker (host, pid, queue, priority_ceiling, last_seen_at)
           VALUES ('metrics-contract', 1, $1, 100, now())""",
        queue,
    )
    await conn.execute(
        """INSERT INTO jorb (job_name, kwargs, queue, state, priority)
           VALUES ('contract.Job', '{}', $1, 'queued', 9000)""",
        queue,
    )
    resp = client.scrape()
    assert resp.status == 200
    return resp.text()


class TestExpositionContract:
    async def test_every_metric_declares_help_and_type_exactly_once(
        self, web_admin_client, db_pool, unique_queue
    ):
        body = await scrape_body(web_admin_client, db_pool, unique_queue)

        emitted = {name.split("{", 1)[0] for name in jobs_samples(body)}
        assert emitted == set(EXPECTED_TYPES), (
            f"metric names drifted: unexpected="
            f"{sorted(emitted - set(EXPECTED_TYPES))} "
            f"missing={sorted(set(EXPECTED_TYPES) - emitted)}"
        )
        for name, kind in EXPECTED_TYPES.items():
            assert body.count(f"# HELP {name} ") == 1, name
            assert body.count(f"# TYPE {name} ") == 1, name
            assert f"# TYPE {name} {kind}\n" in body, name

    async def test_only_total_suffixed_series_are_counters(
        self, web_admin_client, db_pool, unique_queue
    ):
        """The naming convention IS the contract: `_total` means cumulative
        and monotonic, and nothing else may claim it."""
        body = await scrape_body(web_admin_client, db_pool, unique_queue)

        declared = dict(
            line.removeprefix("# TYPE ").split(" ", 1)
            for line in body.splitlines()
            if line.startswith("# TYPE hyperdjango_jobs_")
        )
        for name, kind in declared.items():
            assert (kind == "counter") == name.endswith("_total"), (
                f"{name} is declared {kind}: only _total series may be counters"
            )

    async def test_the_unbounded_counters_are_gone(
        self, web_admin_client, db_pool, unique_queue
    ):
        body = await scrape_body(web_admin_client, db_pool, unique_queue)

        for name in RETIRED_NAMES:
            assert name not in body, (
                f"{name} is back; it cannot be computed without scanning jorb_history"
            )

    async def test_jobs_by_state_reports_live_states_only(
        self, web_admin_client, db_pool, unique_queue
    ):
        """The meaning change, pinned.

        Terminal states left this gauge because they are unbounded: their
        count is 'every job that ever ran and has not aged out yet', which is
        a number no scrape can produce cheaply and no operator can act on.
        The live states stayed because they are bounded by work in progress.
        """
        body = await scrape_body(web_admin_client, db_pool, unique_queue)
        samples = parse_samples(body)
        q = unique_queue

        # two queued: the ordinary one, and the above-the-ceiling one the
        # unclaimable gauge needs (see scrape_body). Both are genuinely queued,
        # which is the point of that gauge -- stranded work is invisible in
        # every count but its own.
        assert samples[f'hyperdjango_jobs_by_state{{queue="{q}",state="queued"}}'] == 2
        assert samples[f'hyperdjango_jobs_by_state{{queue="{q}",state="waiting"}}'] == 1
        for terminal in ("finished", "dead_lettered", "cancelled"):
            assert (
                f'hyperdjango_jobs_by_state{{queue="{q}",state="{terminal}"}}'
                not in samples
            ), terminal

    async def test_terminal_states_are_reported_over_the_scrape_window(
        self, web_admin_client, db_pool, unique_queue
    ):
        body = await scrape_body(web_admin_client, db_pool, unique_queue)
        samples = parse_samples(body)
        q = unique_queue

        assert (
            samples[f'hyperdjango_jobs_terminal_recent{{queue="{q}",state="finished"}}']
            == 1
        )
        assert (
            samples[
                f'hyperdjango_jobs_terminal_recent{{queue="{q}",state="dead_lettered"}}'
            ]
            == 1
        )
        assert samples[f'hyperdjango_jobs_started_recent{{queue="{q}"}}'] == 1

    async def test_the_window_is_the_documented_one(
        self, web_admin_client, db_pool, unique_queue
    ):
        """A job that finished before the window opened is outside it, and the
        window in the HELP text is the window the query uses."""
        conn = db_pool
        await conn.execute(
            """
            INSERT INTO jorb (job_name, kwargs, queue, state,
                              started_at, finished_at, updated_at)
            VALUES ('stale.Job', '{}', $1, 'finished',
                    now() - make_interval(secs => $2 + 20),
                    now() - make_interval(secs => $2 + 10),
                    now() - make_interval(secs => $2 + 10))
            """,
            unique_queue,
            float(PROM_RATE_WINDOW_SECONDS),
        )

        resp = web_admin_client.scrape()
        body = resp.text()
        samples = parse_samples(body)

        assert (
            f'hyperdjango_jobs_terminal_recent{{queue="{unique_queue}",'
            f'state="finished"}}' not in samples
        )
        assert f"last {PROM_RATE_WINDOW_SECONDS}s" in body


# =============================================================================
# 4. Registration, and isolation: one collector's failure costs only its own
#    series
# =============================================================================


class TestCollectorRegistration:
    """What ``serve`` registers, and what protects the database from it."""

    async def test_the_collectors_carry_their_budgets(self, db_pool):
        collectors = metrics.jobs_collectors(db_pool)

        assert tuple(c.name for c in collectors) == metrics.COLLECTOR_NAMES
        budgets = {
            "hyperdjango_jobs_live_work": metrics.LIVE_WORK_BUDGET,
            "hyperdjango_jobs_window": metrics.WINDOW_BUDGET,
            "hyperdjango_jobs_fleet": metrics.FLEET_BUDGET,
            "hyperdjango_jobs_unclaimable": metrics.UNCLAIMABLE_BUDGET,
            "hyperdjango_jobs_footprint": metrics.FOOTPRINT_BUDGET,
        }
        for c in collectors:
            assert (c.timeout_seconds, c.ttl_seconds) == (
                budgets[c.name].timeout_seconds,
                budgets[c.name].ttl_seconds,
            )
            # Cached no longer than a 15 s scrape interval, except the
            # catalog footprint, which changes slowly and stats every file.
            if c.name != "hyperdjango_jobs_footprint":
                assert c.ttl_seconds <= 15.0, c
        assert (
            metrics.FOOTPRINT_BUDGET.ttl_seconds > metrics.LIVE_WORK_BUDGET.ttl_seconds
        )

    async def test_a_second_registration_is_refused_unless_it_replaces(self, db_pool):
        metrics.register_jobs_collectors(db_pool)
        try:
            with pytest.raises(ValueError):
                metrics.register_jobs_collectors(db_pool)
            metrics.register_jobs_collectors(db_pool, replace=True)
        finally:
            metrics.unregister_jobs_collectors()


class TestCollectorIsolation:
    """Each group of series is its own platform collector, so a statement
    that fails -- a table the scrape cannot read, a statement cancelled at
    its bound -- costs that collector's series and nothing else. The old
    hand-written handler ran every statement in one transaction: one failure
    was a 500 and an empty scrape."""

    async def test_a_failing_collector_query_leaves_the_other_series_served(
        self, web_admin_client, db_pool, unique_queue, monkeypatch
    ):
        await db_pool.execute(
            """INSERT INTO jorb (job_name, kwargs, queue, state)
               VALUES ('isolation.Job', '{}', $1, 'queued')""",
            unique_queue,
        )
        await db_pool.execute(
            "INSERT INTO jorb_queue (name, paused) VALUES ($1, TRUE)", unique_queue
        )
        # One of the fleet collector's statements now fails in PostgreSQL
        # (undefined table), inside that collector's own transaction.
        monkeypatch.setattr(
            metrics,
            "PROM_SQL_QUEUE_PAUSED",
            "SELECT name, paused FROM jorb_queue_that_does_not_exist",
        )
        was_enabled = telemetry.is_enabled()
        telemetry.enable()
        try:
            resp = web_admin_client.scrape()
            assert resp.status == 200
            body = resp.text()
            monkeypatch.undo()
            # The registry's series lead the exposition, so a failure counted
            # during one scrape shows in the next.
            again_body = web_admin_client.scrape().text()
        finally:
            if not was_enabled:
                telemetry.disable()
        samples = jobs_samples(body)
        names = {name.split("{", 1)[0] for name in samples}

        fleet = {
            "hyperdjango_jobs_enqueued_total",
            "hyperdjango_jobs_queue_paused",
            "hyperdjango_jobs_workers_live",
            "hyperdjango_jobs_workers_not_claiming",
            "hyperdjango_jobs_worker_job_threads_abandoned_max",
            "hyperdjango_jobs_notify_queue_usage_ratio",
        }
        # The failed collector contributes nothing -- not a stale value, not
        # a HELP line with no samples under it.
        assert not names & fleet, sorted(names & fleet)
        for name in fleet:
            assert f"# HELP {name} " not in body, name
        # Every other collector still answered, from the database.
        queued = f'hyperdjango_jobs_by_state{{queue="{unique_queue}",state="queued"}}'
        assert samples[queued] == 1
        assert samples[f'hyperdjango_jobs_backlog_depth{{queue="{unique_queue}"}}'] == 1
        assert "hyperdjango_jobs_inflight" in names
        assert "hyperdjango_jobs_table_total_bytes" in names
        # The platform counted the failure against that collector.
        errors = parse_samples(again_body)[
            'hyperdjango_telemetry_collector_errors_total{collector="hyperdjango_jobs_fleet",'
            'reason="error"}'
        ]
        assert errors >= 1

        # A failure is not cached: the next scrape asks again and answers.
        again = jobs_samples(again_body)
        assert again[f'hyperdjango_jobs_queue_paused{{queue="{unique_queue}"}}'] == 1
        assert "hyperdjango_jobs_enqueued_total" in again
