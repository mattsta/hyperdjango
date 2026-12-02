"""Persistent slow-query log: statements slower than the threshold, kept in a table.

``SlowQueryEntry`` is the only description of ``hyper_slow_queries``. ``hyper
setup`` creates it (UNLOGGED, with its two indexes) like every other platform
table, and the retention sweeper deletes rows ``SLOW_QUERY_RETENTION_DAYS``
past their ``timestamp``. Nothing here issues DDL.

``SlowQueryLog`` is the writer and reader over that table. ``Database``
builds one when ``DB_SLOW_QUERY_LOG_ENABLED`` is on and registers it as the
sink for the slow-query path, so the counter an operator alerts on and the
statements they then go read describe the same queries.

This module sits above ``hyperdjango.models`` — the table is a model — and
``hyperdjango.database`` sits below it, so ``Database`` cannot name the class.
It reaches it through the factory this module installs at import
(``install_slow_query_log``); ``HyperApp`` imports this module, and a
``Database`` asked for the log with nothing installed refuses by name.

Usage:
    from hyperdjango.slow_queries import SlowQueryLog

    slow_log = SlowQueryLog(db, threshold_ms=100)
    recent = await slow_log.get_recent(limit=20)
    slowest = await slow_log.get_slowest(limit=10)
"""

import contextlib
import threading
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta

from hyperdjango.conf import DEFAULT_SLOW_QUERY_THRESHOLD_MS, get_setting
from hyperdjango.database import Database, install_slow_query_log
from hyperdjango.logging import logger
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import DatabaseDefault, Field, Index, Model
from hyperdjango.periodic import PeriodicPass
from hyperdjango.retention import Retention
from hyperdjango.sqlident import qi

__all__ = [
    "SLOW_LOG_BATCH_MAX",
    "SLOW_LOG_BUFFER_MAX",
    "SLOW_LOG_POLL_SECONDS",
    "SlowQuery",
    "SlowQueryEntry",
    "SlowQueryLog",
]


def _slow_query_window() -> timedelta:
    """How long a recorded statement is kept, read at every retention pass."""
    return timedelta(days=int(get_setting("SLOW_QUERY_RETENTION_DAYS")))


class SlowQueryEntry(TimestampMixin, Model):
    """One statement that ran longer than the slow-query threshold.

    UNLOGGED: a diagnostic trail that may lose its last moments in a crash
    rather than pay WAL on every slow statement. The indexes are the two
    orders :class:`SlowQueryLog` reads it in — newest first, slowest first.
    """

    class Meta:
        table = "hyper_slow_queries"
        unlogged = True
        retention = Retention(keep=_slow_query_window, field="timestamp")
        indexes = [
            Index(fields=("-timestamp",), name="idx_slow_ts"),
            Index(fields=("-duration_ms",), name="idx_slow_dur"),
        ]

    id: int = Field(primary_key=True, auto=True)
    sql_text: str = Field()
    duration_ms: float = Field()
    params_summary: str | None = Field(default=None)
    timestamp: datetime = Field(db_default=DatabaseDefault("now()"))


_TABLE = qi(SlowQueryEntry._meta.table)
_INSERT_SQL = (
    f"INSERT INTO {_TABLE} (sql_text, duration_ms, params_summary) VALUES ($1, $2, $3)"
)
_SELECT_COLUMNS = "id, sql_text, duration_ms, params_summary, timestamp"


#: How many recorded statements wait to be written before the oldest is
#: dropped. A bound rather than unbounded growth because the buffer fills from
#: the query path: a database that has become slow enough to log every query is
#: exactly the database that cannot drain the buffer, and a diagnostic must
#: never be the thing that exhausts memory. Drops are counted.
SLOW_LOG_BUFFER_MAX = 1024
#: Statements written per INSERT by the background writer.
SLOW_LOG_BATCH_MAX = 64
#: How long the writer waits for work before looping (also its stop latency).
SLOW_LOG_POLL_SECONDS = 0.25


@dataclass(slots=True, frozen=True)
class SlowQuery:
    """One statement the writer has yet to persist."""

    sql: str
    duration_ms: float
    params_summary: str | None


class SlowQueryLog:
    """Writer and reader of :class:`SlowQueryEntry` rows.

    Writes happen on a background thread, never on the query path that
    reported the statement. The query path calls :meth:`record_sync`, which
    appends to a bounded buffer and returns; the writer drains it in batches.
    That ordering is what lets ``Database`` feed this from its per-query stats
    hook at all: doing the INSERT inline would put a second round-trip inside
    the request that was already slow, and — because that INSERT is itself a
    query — would feed its own duration back into the same hook.
    """

    def __init__(self, db, threshold_ms: float = DEFAULT_SLOW_QUERY_THRESHOLD_MS):
        self.db = db
        self.threshold_ms = threshold_ms
        self._count = 0
        # record() runs on the concurrent query path; under the free-threaded
        # runtime a bare `self._count += 1` loses increments. Guard the counter
        # (and its reader) with a lock so the session count is exact.
        self._count_lock = threading.Lock()
        # Buffer + writer. `deque(maxlen=)` drops the oldest on overflow
        # without a size check, and its append/popleft are atomic, so the
        # query path takes no lock at all.
        self._buffer: deque[SlowQuery] = deque(maxlen=SLOW_LOG_BUFFER_MAX)
        self._dropped = 0
        self._written = 0
        # The writer: a periodic pass on a thread of its own, its loop its
        # own. A thread rather than an asyncio task because the loop that
        # connected the database stops running the moment startup finishes --
        # under the native server the request loops belong to worker threads
        # and nothing drives the startup loop again -- so a task scheduled
        # there would never run. Started in an EMPTY context: its INSERTs
        # belong to no request. Its final pass flushes what it holds, so a
        # clean shutdown does not discard it.
        self._writer = PeriodicPass(
            name="hyperdjango-slow-query-writer",
            run=self._drain,
            interval_seconds=SLOW_LOG_POLL_SECONDS,
            final=self.flush,
        )

    # ── Background writer ────────────────────────────────────────────────

    def start_writer(self) -> None:
        """Begin draining recorded statements to the table on a daemon thread."""
        self._writer.start()

    def stop_writer(self, timeout: float = 2.0) -> None:
        """Stop the writer, giving it a chance to flush what it holds."""
        self._writer.stop(timeout)

    @property
    def _writer_ident(self) -> int | None:
        """The writer thread's ident while it runs (its own INSERTs are not
        recorded), or None."""
        return self._writer.thread_ident

    async def _drain(self) -> None:
        if self._buffer:
            await self.flush()

    def record_sync(self, sql: str, duration_ms: float, params: list | None = None):
        """Buffer one slow statement. Safe to call from any thread, and from
        the query path itself — it never touches the database.

        A call from the writer's own thread is ignored: the INSERT the writer
        issues is a query like any other, and recording it would let a slow
        table feed itself.
        """
        if duration_ms < self.threshold_ms:
            return
        if self._writer_ident is not None and (
            threading.get_ident() == self._writer_ident
        ):
            return
        with self._count_lock:
            self._count += 1
        if len(self._buffer) == SLOW_LOG_BUFFER_MAX:
            self._dropped += 1
        self._buffer.append(
            SlowQuery(
                sql=sql[: int(get_setting("SLOW_QUERY_SQL_LENGTH"))],
                duration_ms=duration_ms,
                params_summary=(
                    str(params)[: int(get_setting("SLOW_QUERY_PARAMS_LENGTH"))]
                    if params
                    else None
                ),
            )
        )

    @property
    def buffered(self) -> int:
        """Statements recorded but not yet written."""
        return len(self._buffer)

    @property
    def dropped(self) -> int:
        """Statements discarded because the buffer was full."""
        return self._dropped

    @property
    def written(self) -> int:
        """Statements persisted by the writer."""
        return self._written

    def _take_batch(self) -> list[SlowQuery]:
        batch: list[SlowQuery] = []
        while len(batch) < SLOW_LOG_BATCH_MAX:
            try:
                batch.append(self._buffer.popleft())
            except IndexError:
                break
        return batch

    async def flush(self) -> int:
        """Write everything buffered right now. Returns the row count.

        Public because a test, a shutdown hook, or an operator endpoint needs
        the buffer on disk at a moment of its choosing rather than at the
        writer's next tick.
        """
        total = 0
        while True:
            batch = self._take_batch()
            if not batch:
                return total
            for entry in batch:
                try:
                    await self.db.execute(
                        _INSERT_SQL,
                        entry.sql,
                        entry.duration_ms,
                        entry.params_summary,
                    )
                # blind-except: the slow-query log is a diagnostic; a failed write (table not set up, pool down, permissions) must lose the row and keep the writer alive, never propagate into whatever asked for the flush.
                except Exception as exc:
                    logger.warning(
                        "Slow-query log write failed: {error}", error=str(exc)
                    )
                    continue
                total += 1
                self._written += 1

    async def record(self, sql: str, duration_ms: float, params: list | None = None):
        """Record a slow query if it exceeds the threshold."""
        if duration_ms < self.threshold_ms:
            return
        with self._count_lock:
            self._count += 1
        sql_len = int(get_setting("SLOW_QUERY_SQL_LENGTH"))
        params_len = int(get_setting("SLOW_QUERY_PARAMS_LENGTH"))
        params_summary = str(params)[:params_len] if params else None
        with contextlib.suppress(Exception):
            await self.db.execute(
                _INSERT_SQL, sql[:sql_len], duration_ms, params_summary
            )

    async def get_recent(self, limit: int = 50) -> list[dict[str, str | float | None]]:
        """Get recent slow queries."""
        return await self.db.query(
            f"SELECT {_SELECT_COLUMNS} FROM {_TABLE} ORDER BY timestamp DESC LIMIT $1",
            limit,
        )

    async def get_slowest(self, limit: int = 20) -> list[dict[str, str | float | None]]:
        """Get the slowest queries ever recorded."""
        return await self.db.query(
            f"SELECT {_SELECT_COLUMNS} FROM {_TABLE} ORDER BY duration_ms DESC LIMIT $1",
            limit,
        )

    async def get_stats(self) -> dict[str, int | float]:
        """Get aggregate slow query statistics."""
        row = await self.db.query_one(
            "SELECT COUNT(*) as total, "
            "AVG(duration_ms) as avg_ms, "
            "MAX(duration_ms) as max_ms, "
            "MIN(duration_ms) as min_ms "
            f"FROM {_TABLE}"
        )
        if row is None:
            return {"total": 0, "avg_ms": 0, "max_ms": 0, "min_ms": 0}
        return row

    async def cleanup(self, days: int | None = None):
        """Delete slow query log entries older than N days.

        The retention sweeper does this on its own schedule from
        ``Meta.retention``; this is the same deletion on demand.
        """
        if days is None:
            days = int(get_setting("SLOW_QUERY_RETENTION_DAYS"))
        await self.db.execute(
            f"DELETE FROM {_TABLE} WHERE timestamp < NOW() - $1 * INTERVAL '1 day'",
            int(days),
        )

    @property
    def count(self) -> int:
        """Number of slow queries recorded in this session.

        Read without the lock: a single attribute load is coherent (the race
        the lock guards against is the read-modify-write ``+=`` in record(),
        not a lone read). Returns a possibly-just-stale but never-torn value.
        """
        return self._count


def _build_slow_query_log(db: Database) -> SlowQueryLog:
    return SlowQueryLog(db)


install_slow_query_log(_build_slow_query_log)
