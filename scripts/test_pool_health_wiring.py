"""The pool's health is measured by something that runs, and published.

`hyperdjango/pool.py` held four classes with no production caller. Its
`PoolHeartbeat` docstring promised a `hyperdjango_db_pool_healthy` gauge and
told the reader to write the sampler themselves; no such series existed, and
nothing anywhere started a heartbeat, so a HyperDjango process could not say
whether its connection pool worked. `SlowQueryLog` could persist the
statements behind the slow-query counter, and nothing registered it.
`PoolHealthChecker` measured a strict subset of what `PoolHeartbeat` measures
— its own `get_stats` is documented as "PoolHealthChecker compat" — and
`QueryTimer` timed `query` and `execute` by monkey-patching them, which
defeats the per-query fast path and covers four of the six query methods that
now time themselves.

So `Database` starts a heartbeat and a slow-query writer from settings, both
off by default; a sampler publishes the heartbeat's verdict and latency once
per telemetry drain; the two classes nothing could ever call are gone.

This asserts the outcome an operator sees. With the setting on: a thread
beats, the gauge exists and reads 1, and it flips to 0 once the pool's
connection is broken. With it off: no thread, and no health series at all in
the scrape — which matters, because a health gauge sitting at 0 because
nobody measured is indistinguishable from an outage.

# hyper-test: db_isolated
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import Iterator
from unittest.mock import patch

import hyperdjango.database as _database
from hyperdjango.conf import DEFAULTS, clear_settings_cache
from hyperdjango.database import Database, _sample_pool_health, set_slow_query_sink
from hyperdjango.models import create_table_for_model
from hyperdjango.slow_queries import SlowQueryEntry, SlowQueryLog
from hyperdjango.telemetry import disable, enable
from hyperdjango.telemetry.metrics import collect_prometheus_text
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

HEARTBEAT_THREAD = "hyperdjango-pool-heartbeat"
WRITER_THREAD = "hyperdjango-slow-query-writer"
HEALTHY_SERIES = "hyperdjango_db_pool_healthy"


@contextlib.contextmanager
def _settings(**values: object) -> Iterator[None]:
    clear_settings_cache()
    try:
        with patch.dict(DEFAULTS, values):
            clear_settings_cache()
            yield
    finally:
        clear_settings_cache()


def _threads_named(name: str) -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == name]


def _scrape() -> str:
    return collect_prometheus_text().decode("utf-8")


def _series_value(text: str, name: str) -> float | None:
    """The value of the first sample of ``name``, or None when absent."""
    for line in text.splitlines():
        if line.startswith("#") or not line.startswith(name):
            continue
        head, _, value = line.rpartition(" ")
        if head == name or head.startswith(f"{name}{{"):
            return float(value)
    return None


class _BrokenPool:
    """A database whose every query fails, for making a heartbeat unhealthy."""

    async def query_val(self, _sql: str) -> int:
        raise ConnectionError("pool connection is gone")


# ── Off by default: nothing runs and nothing is published ────────────────────


async def test_the_healthcheck_is_off_unless_asked_for() -> None:
    with _settings(DB_HEALTHCHECK_ENABLED=False, DB_SLOW_QUERY_LOG_ENABLED=False):
        db = Database(isolated_database_url())
        await db.connect()
        try:
            beating = _threads_named(HEARTBEAT_THREAD)
            writing = _threads_named(WRITER_THREAD)
            sink = _database._slow_query_sink
        finally:
            await db.disconnect()
    check("no heartbeat object is built", db._heartbeat is None)
    check("no heartbeat thread starts", beating == [], str(beating))
    check("no slow-query writer starts", writing == [], str(writing))
    check("nothing is registered as the slow-query sink", sink is None, str(sink))


def test_no_health_series_exists_without_a_heartbeat() -> None:
    enable()
    try:
        _sample_pool_health()
        text = _scrape()
    finally:
        disable()
    check(
        "a process with no heartbeat publishes no health gauge at all",
        _series_value(text, HEALTHY_SERIES) is None,
        text[:400],
    )


# ── On: a thread beats, and the verdict is published ─────────────────────────


async def test_the_healthcheck_runs_and_publishes_its_verdict() -> None:
    enable()
    try:
        with _settings(
            DB_HEALTHCHECK_ENABLED=True,
            DB_HEALTHCHECK_INTERVAL_SECONDS=0.05,
            DB_HEALTHCHECK_FAILURE_THRESHOLD=1,
        ):
            db = Database(isolated_database_url())
            await db.connect()
            try:
                beating = _threads_named(HEARTBEAT_THREAD)
                # Drive a beat directly rather than waiting on the interval:
                # the claim is about what a beat produces, not about clock
                # accuracy under a loaded test runner.
                healthy = await db._heartbeat.beat()
                _sample_pool_health()
                text_healthy = _scrape()

                # Break the pool underneath the heartbeat and beat again.
                db._heartbeat._db = _BrokenPool()
                await db._heartbeat.beat()
                _sample_pool_health()
                text_broken = _scrape()
            finally:
                await db.disconnect()
                stopped = _threads_named(HEARTBEAT_THREAD)
    finally:
        disable()

    check("a heartbeat thread is running", beating != [], str(beating))
    check("a beat against a live pool is healthy", healthy is True)
    check(
        "the gauge exists and reads 1",
        _series_value(text_healthy, HEALTHY_SERIES) == 1.0,
        str(_series_value(text_healthy, HEALTHY_SERIES)),
    )
    check(
        "and flips to 0 once the pool's connection is broken",
        _series_value(text_broken, HEALTHY_SERIES) == 0.0,
        str(_series_value(text_broken, HEALTHY_SERIES)),
    )
    check(
        "the latency the beats measured is published too",
        _series_value(
            text_healthy,
            "hyperdjango_db_pool_heartbeat_latency_p99_microseconds",
        )
        is not None,
    )
    check("disconnect stops the thread", stopped == [], str(stopped))


# ── The slow-query log is the sink the slow-query path writes to ─────────────


async def _logged_statements(db: Database) -> list[str]:
    """The statements on record, or none when there is no table to read.

    A missing table reads as "no statement was persisted" rather than as a
    query error from a helper.
    """
    try:
        rows = await db.query("SELECT sql_text FROM hyper_slow_queries")
    # blind-except: the absence of the table IS one of the results this reads for; every failure to read it means the same thing here — nothing was logged.
    except Exception:
        return []
    return [str(row["sql_text"]) for row in rows]


async def _set_up_the_log_table() -> None:
    """Create the table as `hyper setup` does, from its model, before the
    log is switched on — so the DDL is not itself a statement it records."""
    setup = Database(isolated_database_url())
    await setup.connect()
    try:
        await create_table_for_model(SlowQueryEntry, db=setup, drop=True)
    finally:
        await setup.disconnect()


async def test_a_slow_query_reaches_the_log_through_the_query_path() -> None:
    await _set_up_the_log_table()
    with _settings(DB_SLOW_QUERY_LOG_ENABLED=True, DB_HEALTHCHECK_ENABLED=False):
        db = Database(isolated_database_url())
        await db.connect()
        try:
            sink = _database._slow_query_sink
            writing = _threads_named(WRITER_THREAD)
            # A query the platform's own threshold calls slow. pg_sleep is the
            # honest way to produce one: it goes through every layer the real
            # path does, including the stats hook being tested.
            await db.query("SELECT pg_sleep(0.15)")
            logged: list[str] = []
            for _ in range(200):
                logged = await _logged_statements(db)
                if logged:
                    break
                await asyncio.sleep(0.05)
            written = len(logged)
        finally:
            await db.execute("DROP TABLE IF EXISTS hyper_slow_queries CASCADE")
            await db.disconnect()
            after = _database._slow_query_sink

    check("a writer thread is running", writing != [], str(writing))
    check("the log is registered as the slow-query sink", sink is not None)
    check("the slow statement was persisted", written >= 1, f"rows={logged}")
    check(
        "and it is the statement that was slow",
        any("pg_sleep" in sql for sql in logged),
        str(logged),
    )
    check("disconnect clears the sink", after is None, str(after))


async def test_the_writer_does_not_record_its_own_writes() -> None:
    """The log's INSERT is a query like any other. Recording it would let a
    slow log table feed itself one row per row until the buffer fills."""
    with _settings(DB_SLOW_QUERY_LOG_ENABLED=True, DB_HEALTHCHECK_ENABLED=False):
        db = Database(isolated_database_url())
        await db.connect()
        sink = _database._slow_query_sink
        ident: int | None = None
        counted = -1
        try:
            if sink is not None:
                for _ in range(200):
                    ident = sink._writer_ident
                    if ident is not None:
                        break
                    await asyncio.sleep(0.01)
                # Pretend to be the writer thread: a record from it is dropped.
                with patch("threading.get_ident", return_value=ident):
                    before = sink.buffered
                    sink.record_sync("INSERT INTO hyper_slow_queries ...", 5000.0)
                    counted = sink.buffered - before
        finally:
            await db.execute("DROP TABLE IF EXISTS hyper_slow_queries CASCADE")
            await db.disconnect()
    check("the writer thread identifies itself", ident is not None)
    check("a record from the writer's own thread is dropped", counted == 0)


def test_a_fast_query_is_not_recorded() -> None:

    log = SlowQueryLog(object(), threshold_ms=100.0)
    set_slow_query_sink(log)
    try:
        log.record_sync("SELECT 1", 0.5)
        check("a query under the threshold is not buffered", log.buffered == 0)
        log.record_sync("SELECT pg_sleep(1)", 1000.0)
        check("a query over it is", log.buffered == 1)
    finally:
        set_slow_query_sink(None)


def main() -> bool:
    for name, fn in sorted(globals().items()):
        if not name.startswith("test_") or not callable(fn):
            continue
        if asyncio.iscoroutinefunction(fn):
            asyncio.run(fn())
        else:
            fn()
    return finish()


if __name__ == "__main__":
    run_main(main)
