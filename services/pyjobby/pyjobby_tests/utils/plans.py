"""Shared machinery for tests that assert a query PLAN rather than a result.

These tests ask "how was the answer reached?", because the paths they cover
stay correct as the table grows and simply get slower — the failure you find
in production, months in, when the table is finally big enough to matter.

Everything here exists because plan measurement has two traps that produce
confidently wrong answers, and both were hit for real before this module
existed:

**Seeding.** A sequential scan of a small table genuinely IS the cheaper plan,
so a plan assertion against a lightly-populated table proves nothing — and the
mix matters as much as the row count. Seeding a quarter of the table as
`queued` makes a scan the *correct* plan for the live-state queries and every
assertion meaningless.

**State.** A deleted row is not a gone row: it leaves a dead tuple and an unset
visibility-map bit, and the planner costs the same query differently as a
result. Tests that each seeded their own way drifted apart on whether they
vacuumed, which showed up as order-dependent failures — a file passing alone
and failing after its neighbours. Seeding therefore ALWAYS leaves a vacuumed,
analyzed table, so a plan test measures the same database no matter what ran
before it.

Assertions are about plan SHAPE — access method, rows discarded, buffers
relative to the table — never about duration. Timings flake on a loaded CI box
and pass on a fast one with the index dropped. A plan is a fact.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import pytest
from hyperdjango.database import Database
from hyperdjango.immortal import immortal
from hyperdjango.where import BindValue

# Enough rows that the planner has a real choice.
PLAN_ROWS = 20_000

#: Every table the job engine owns that a plan seed writes or a sweep reads.
#: Emptied together, in ONE statement, before each seed: a TRUNCATE pays one
#: pass over shared buffers however many tables it names, and a seed then
#: starts from nothing whatever ran before (CASCADE takes the tables that
#: reference these, e.g. stored results and asset events).
JOB_TABLES = (
    "jorb",
    "jorb_tag",
    "jorb_history",
    "jorb_step",
    "jorb_event",
    "jorb_mailbox",
    "jorb_stream",
    "jorb_dependency",
    "jorb_dag",
    "jorb_schedule",
    "jorb_schedule_log",
    "jorb_worker",
    "jorb_queue",
    "jorb_circuit",
    "jorb_circuit_failure",
)

#: (table, rows, newest xmin) for every job table. Any committed write changes
#: one of them -- an insert or update brings a newer xmin, a delete a smaller
#: count -- while a rolled-back one changes none, which is exactly the line
#: between "this seed is still what it built" and "build it again".
_VISIBLE_STATE_SQL = (
    " UNION ALL ".join(
        f"SELECT '{table}' AS t, count(*) AS n, "
        f"coalesce(max(xmin::text::bigint), 0) AS x FROM {table}"
        for table in JOB_TABLES
    )
    + " ORDER BY t"
)

type Seed = Callable[[Database], Awaitable[tuple[int, ...]]]
type VisibleState = tuple[tuple[str, int, int], ...]

_REMOVED_RE = immortal(re.compile(r"Rows Removed by (?:Filter|Index Recheck): (\d+)"))
_BUFFERS_RE = immortal(re.compile(r"shared hit=(\d+)(?: read=(\d+))?"))


async def seed_for_plans(
    database: Database, rows: int = PLAN_ROWS, queue_prefix: str = "plan_q"
) -> None:
    """A steady state at scale: a large terminal history, a small live set.

    The live states are bounded by work in flight however big the table gets;
    the terminal states are not. That asymmetry is what the plans under test
    have to cope with, so the seed reproduces it.

    Timestamps spread over 60 days so a reporting window covers a real slice
    rather than the whole table. `jorb_history` fills via its trigger on the
    way in — about one row per job here against ~4 in production, which only
    makes these tests kinder to the plans they are trying to catch.

    Starts from a truncated table and leaves it vacuumed and analyzed, so
    the measurement does not depend on what ran before it.
    """
    await reset_job_tables(database)
    await database.execute(
        """
        INSERT INTO jorb (job_name, kwargs, queue, state, attempts,
                          created_at, updated_at, run_at, claimed_at,
                          started_at, finished_at)
        -- (i / 40) rather than (i % 5) so the live rows (every 40th) land
        -- across all five queues instead of piling into one.
        SELECT 'plan.Job', '{}', $2 || ((i / 40) % 5),
               CASE WHEN i % 40 = 0  THEN 'queued'
                    WHEN i % 400 = 1 THEN 'claimed'
                    WHEN i % 400 = 2 THEN 'running'
                    WHEN i % 400 = 3 THEN 'waiting'
                    WHEN i % 40 = 3  THEN 'dead_lettered'
                    WHEN i % 40 = 7  THEN 'cancelled'
                    ELSE 'finished' END::text,
               1 + (i % 3),
               now() - (i % 60) * interval '1 day',
               now() - (i % 60) * interval '1 day',
               now() - (i % 60) * interval '1 day',
               now() - (i % 60) * interval '1 day',
               now() - (i % 60) * interval '1 day',
               now() - (i % 60) * interval '1 day'
        FROM generate_series(1, $1) i
        """,
        rows,
        queue_prefix,
    )
    await settle(database)


async def seed_live_fleet(
    database: Database, queue_prefix: str = "plan_q", queues: int = 5
) -> None:
    """One live worker per queue `seed_for_plans` filled.

    Separate from the seed because only one plan under test needs it, and it
    is not free to add everywhere: several suites count ``jorb_worker`` rows.
    ``AdminAPI.unclaimable_jobs`` starts from the fleet -- a queue with no live
    worker produces no group and never reaches the job table at all -- so
    planning it against a workerless database measures nothing.

    The worker advertises no capability and no app_version, which is the
    ordinary fleet and the case the sweep must be cheap in: every arm has to
    report zero, and the question is how many rows it reads to do it.
    """
    await database.execute(
        """
        INSERT INTO jorb_worker (host, pid, queue, priority_ceiling, last_seen_at)
        SELECT 'plan-fleet', 6000 + i, $1 || i, 1000, now()
        FROM generate_series(0, $2 - 1) i
        """,
        queue_prefix,
        queues,
    )


async def reset_job_tables(database: Database) -> None:
    """Start from an empty, UNBLOATED job table.

    The per-test cleanup in conftest uses DELETE, which is correct for
    correctness tests and quietly fatal for plan tests: a deleted row leaves
    a dead tuple, so each 20k-row seed lays its rows across pages the last
    one left behind. After a handful of plan tests the heap holds several
    times the live rows, the same query touches proportionally more buffers,
    and assertions start failing purely because of what ran earlier -- a file
    that passes alone and fails in a suite.

    Plain VACUUM does not rescue it. It marks pages reusable rather than
    returning them, so the table stays large and the rows stay spread.
    TRUNCATE reclaims immediately, which is what makes a plan measurement
    reproducible.
    """
    await database.execute(f"TRUNCATE {', '.join(JOB_TABLES)} RESTART IDENTITY CASCADE")


async def visible_state(database: Database) -> VisibleState:
    """Every job table's row count and newest xmin (see _VISIBLE_STATE_SQL)."""
    return tuple(
        (r["t"], int(r["n"]), int(r["x"]))
        for r in await database.query(_VISIBLE_STATE_SQL)
    )


@dataclass
class _Held:
    """The seed the job tables hold now, and the state it left them in."""

    seed: Seed
    state: VisibleState
    value: tuple[int, ...]


@dataclass
class _Holder:
    current: _Held | None = None


_HOLDER = _Holder()


async def seed_once(database: Database, seed: Seed) -> tuple[int, ...]:
    """``seed``'s tables, built at most once while they still hold it.

    A 20k-row seed costs a second or more; rebuilt per test it was most of a
    plan file's run (two files passed their 180 s budget under a loaded
    suite). The reuse is checked, not assumed: the job tables' visible state
    (row count and newest xmin, which any committed write changes) must be
    what the seed left. Before reuse the tables are VACUUMed, so a rolled-back
    EXPLAIN's cleared visibility-map bits and dead tuples never reach the next
    test. The file must be marked ``owns_job_tables`` (the conftest's per-test
    DELETE would otherwise empty the seed). Returns what the seed returned.
    """
    held = _HOLDER.current
    if (
        held is not None
        and held.seed is seed
        and await visible_state(database) == held.state
    ):
        await database.execute(f"VACUUM {', '.join(JOB_TABLES)}")
        return held.value
    _HOLDER.current = None
    await reset_job_tables(database)
    value = await seed(database)
    _HOLDER.current = _Held(seed, await visible_state(database), value)
    return value


async def settle(database: Database) -> None:
    """Leave the job tables in the state a running system actually has.

    ANALYZE for statistics, VACUUM for the visibility map that index-only
    scans need. Autovacuum does both continuously in production, so a test
    that skips them measures a table no running system ever has — and, worse,
    a different one depending on what ran before it.

    Never VACUUM FULL: it takes an exclusive lock and is not what production
    looks like either.
    """
    await database.execute("VACUUM (ANALYZE) jorb")
    await database.execute("VACUUM (ANALYZE) jorb_history")
    await database.execute("VACUUM (ANALYZE) jorb_tag")


async def plan_for(database: Database, sql: str, *args: BindValue) -> str:
    """The EXPLAIN output for `sql`, actually executed."""
    rows = await database.query(f"EXPLAIN (ANALYZE, BUFFERS, TIMING OFF) {sql}", *args)
    return "\n".join(r["QUERY PLAN"] for r in rows)


def rows_removed_by_filter(plan: str) -> int:
    """Every row the plan read and then threw away.

    The number that catches an index scan doing a table's worth of work: it
    is not a Seq Scan, so a seq-scan assertion passes it, and it costs the
    same. Summed across nodes because the discard can happen at any of them.
    """
    return sum(int(m.group(1)) for m in _REMOVED_RE.finditer(plan))


def buffers_in(plan: str) -> int:
    """Buffers the whole statement touched, from the root node's line.

    EXPLAIN reports buffers cumulatively up the tree, so summing every node
    would count each child once per ancestor.
    """
    match = _BUFFERS_RE.search(plan)
    if not match:
        return 0
    return int(match.group(1)) + int(match.group(2) or 0)


async def heap_pages(database: Database, table: str = "jorb") -> int:
    """How many pages a sequential scan of `table` would have to read."""
    pages: int = await database.query_val(
        "SELECT (pg_relation_size($1::regclass) / "
        "current_setting('block_size')::bigint)::bigint",
        table,
    )
    return max(pages, 1)


async def assert_reads_far_less_than_a_scan(
    database: Database, plan: str, table: str = "jorb"
) -> None:
    """The probe touched a small fraction of what reading the table costs.

    Calibrated against the table's CURRENT size rather than a fixed number.
    An absolute threshold looks precise and is not: dead tuples inflate both
    heap and index, so the same correct plan touches more buffers on a
    well-used database. A gate that passes only after VACUUM FULL is a gate
    nobody trusts, and the first flake teaches everyone to ignore it.
    """
    pages = await heap_pages(database, table)
    touched = buffers_in(plan)
    assert touched * 10 < pages, (
        f"touched {touched} buffers against a {pages}-page {table}: "
        f"that is not a probe, that is a scan wearing an index\n{plan}"
    )


def assert_no_seq_scan(plan: str, table: str = "jorb") -> None:
    """No sequential scan of `table` anywhere in the plan.

    Necessary but NOT sufficient — always pair it with
    `rows_removed_by_filter`, because an index scan that discards every row
    it reads costs the same as a scan and passes this check.
    """
    assert f"Seq Scan on {table} " not in plan and not plan.endswith(
        f"Seq Scan on {table}"
    ), plan


#: What can keep VACUUM from marking a page all-visible: a transaction or
#: snapshot older than the page's rows, anywhere that counts for this
#: database, and the replication slots and prepared transactions that hold a
#: horizon of their own.
_HORIZON_HOLDERS_SQL = """
    SELECT (CASE WHEN pid = pg_backend_pid() THEN 'THIS ' ELSE '' END)
           || 'backend ' || pid || ' ' || coalesce(datname, '-') || ' '
           || coalesce(application_name, '') || ' ' || coalesce(state, '')
           || ' xmin=' || coalesce(backend_xmin::text, '-')
           || ' xid=' || coalesce(backend_xid::text, '-')
           || ' for ' || coalesce((now() - xact_start)::text, '-')
           || ': ' || left(query, 60) AS holder
      FROM pg_stat_activity
     WHERE (backend_xmin IS NOT NULL OR backend_xid IS NOT NULL)
       AND pid IS NOT NULL
    UNION ALL
    SELECT 'slot ' || slot_name || ' xmin=' || coalesce(xmin::text, '-')
      FROM pg_replication_slots WHERE xmin IS NOT NULL
    UNION ALL
    SELECT 'prepared ' || gid || ' ' || database FROM pg_prepared_xacts
"""


async def require_visibility_map(database: Database, table: str) -> None:
    """Skip, naming why, when VACUUM left ``table`` with pages that are not
    all-visible. For the plan tests whose claim needs a complete visibility
    map (an index-only scan, a read smaller than the heap): without one they
    measure heap fetches, not the query. The message names the table's vacuum
    stats and what was holding the horizon at the time."""
    row = await database.query_one(
        "SELECT relpages, relallvisible FROM pg_class WHERE oid = $1::regclass",
        table,
    )
    if row["relallvisible"] >= row["relpages"]:
        return
    holders = [r["holder"] for r in await database.query(_HORIZON_HOLDERS_SQL)]
    stats = await database.query_one(
        """SELECT n_live_tup, n_dead_tup, vacuum_count, last_vacuum::text AS last
             FROM pg_stat_user_tables WHERE relid = $1::regclass""",
        table,
    )
    # Not a correctness failure: the answer is right either way, only the
    # plan's shape cannot be measured on a server that sets no visibility-map
    # bits (PostgreSQL 18.3 Homebrew, even on a fresh default cluster).
    pytest.skip(
        f"this server left {table} with {row['relallvisible']} of "
        f"{row['relpages']} pages all-visible after VACUUM "
        f"({dict(stats) if stats else 'no stats'}; holding the horizon: "
        f"{holders or 'nothing'}), so an index-only plan cannot be measured here"
    )
