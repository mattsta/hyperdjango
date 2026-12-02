# Connection Pool Optimization

Pool sizing, slow query logging, connection health heartbeat and auto-tuning
for production database pools.

## Quick Start

Both background operations are settings on the database, off by default:

```bash
HYPER_DB_SLOW_QUERY_LOG_ENABLED=1     # persist statements over the threshold
HYPER_DB_HEALTHCHECK_ENABLED=1        # beat the pool, publish its health
HYPER_DB_HEALTHCHECK_INTERVAL_SECONDS=15
```

```python
db = Database("postgres://localhost/mydb")
await db.connect()  # starts whichever of those is on
...
await db.disconnect()  # stops them, flushing what the log still holds
```

Nothing to install and nothing to wrap: every query method times itself when
something is observing. Read what the log collected, or drive a beat yourself:

```python
from hyperdjango.pool import PoolHeartbeat
from hyperdjango.slow_queries import SlowQueryLog

slowest = await SlowQueryLog(db).get_slowest(limit=10)
healthy = await PoolHeartbeat(db).beat()
```

## How the pool is sized

`Database` asks one resolver, and so does `hyper doctor`, so the size the
doctor reports is the size the process holds:

1. an explicit `Database(url, max_size=N)`,
2. else the `POOL_SIZE` setting (`HYPER_POOL_SIZE`),
3. else derived: one connection per worker thread the native server will
   start, plus 8 of headroom, plus the off-loop executor's slots — never below 32.

The derivation exists because pg.zig pins one connection per worker thread for
the life of the process. A pool smaller than the worker count leaves the excess
workers blocked in `pool.acquire` with nothing that will ever wake them, which
is what `hyper doctor`'s `pool_size_vs_thread_count` check is for.

`db.capacity` carries the number and the rule that produced it:

```python
db.capacity.resolved  # 80
db.capacity.source  # PoolSizeSource.DERIVED
db.capacity.reason  # "derived from 64 worker thread(s) + 8 headroom + 8 off-loop slot(s)"
```

## SlowQueryLog

Persistent slow query log backed by a PostgreSQL UNLOGGED table. Records queries exceeding a threshold for offline analysis.

### Constructor

```python
slow_log = SlowQueryLog(db, threshold_ms=100.0)
```

| Parameter      | Type       | Default  | Description                         |
| -------------- | ---------- | -------- | ----------------------------------- |
| `db`           | `Database` | required | Database connection                 |
| `threshold_ms` | `float`    | `100.0`  | Queries slower than this are logged |

### The table

The `hyper_slow_queries` table is the model `SlowQueryEntry` in
`hyperdjango.slow_queries`, created by `hyper setup` like every other platform
table (`HyperApp` imports the module, so every app's setup creates it). The log
issues no DDL: with `DB_SLOW_QUERY_LOG_ENABLED` on and the table not set up,
the writer's inserts fail and are logged as warnings.

### record()

Record a slow query. Only stores if `duration_ms >= threshold_ms`:

```python
await slow_log.record(
    "SELECT * FROM users WHERE email = $1",
    duration_ms=250.5,
    params=["alice@example.com"],
)
```

| Parameter     | Type           | Description                               |
| ------------- | -------------- | ----------------------------------------- |
| `sql`         | `str`          | SQL query text (truncated to 2000 chars)  |
| `duration_ms` | `float`        | Query execution time in milliseconds      |
| `params`      | `list \| None` | Query parameters (truncated to 500 chars) |

Recording failures are silently suppressed to avoid breaking the application.

### record_sync()

What the query path calls. Buffers the statement and returns — the write
happens on the log's own thread — so recording a slow query never adds a
round-trip to the request that was already slow:

```python
slow_log.record_sync("SELECT pg_sleep(1)", duration_ms=1000.0)
```

A call from the writer's own thread is ignored: the INSERT that persists a row
is a query like any other, and recording it would let the log feed itself.
`buffered`, `written` and `dropped` report what the buffer holds, has written,
and had to discard (the buffer is bounded at 1024 — a database slow enough to
log every query is exactly the one that cannot drain the buffer).

### start_writer() / stop_writer()

Start and stop the background writer. `Database.connect()` does this when
`DB_SLOW_QUERY_LOG_ENABLED` is on, and `disconnect()` stops it with a final
flush. `await slow_log.flush()` writes everything buffered right now.

### get_recent()

Get the most recent slow queries:

```python
recent = await slow_log.get_recent(limit=50)
# Returns list of row dicts with: id, sql_text, duration_ms, params_summary, timestamp
```

### get_slowest()

Get the slowest queries ever recorded:

```python
slowest = await slow_log.get_slowest(limit=20)
```

### get_stats()

Get aggregate statistics across all recorded slow queries:

```python
stats = await slow_log.get_stats()
# Returns: {"total": 42, "avg_ms": 150.3, "max_ms": 2500.0, "min_ms": 100.1}
```

| Field    | Type    | Description                                 |
| -------- | ------- | ------------------------------------------- |
| `total`  | `int`   | Total number of slow queries recorded       |
| `avg_ms` | `float` | Average duration in milliseconds            |
| `max_ms` | `float` | Slowest query duration                      |
| `min_ms` | `float` | Fastest query that still exceeded threshold |

### cleanup()

Delete entries older than N days:

```python
await slow_log.cleanup(days=7)
```

The model declares `Meta.retention` (`SLOW_QUERY_RETENTION_DAYS` past
`timestamp`), so the platform [retention sweeper](retention.md) (`add_retention_sweep`) keeps
the table bounded without a job of your own; `cleanup()` is the same deletion
on demand.

### count Property

Number of slow queries recorded in the current process session:

```python
print(slow_log.count)  # 42
```

This is an in-memory counter, not a database query.

### Table Schema

```python
class SlowQueryEntry(TimestampMixin, Model):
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
```

UNLOGGED tables skip WAL writes for fast inserts. Data survives process restarts but not crashes (acceptable for diagnostic logs).

## Pool Stats Dashboard Pattern

Expose pool stats via an API endpoint for monitoring:

```python
from dataclasses import asdict


@app.get("/admin/pool-stats")
async def pool_stats(request):
    health = db.heartbeat_stats()  # None unless DB_HEALTHCHECK_ENABLED is on
    return {
        "pool": db.pool_stats(),
        "capacity": db.capacity.reason,
        "health": None if health is None else asdict(health),
        "slow_queries": await slow_log.get_stats(),
        "recent_slow": await slow_log.get_recent(limit=10),
    }
```

`db.heartbeat_stats()` is the heartbeat's `HeartbeatStats` snapshot
(`running`, `healthy`, `consecutive_failures`, `total_beats`,
`total_failures`, `uptime_ratio`, the latency average, min, max and p99 in
ms) — the snapshot its `hyperdjango_db_pool_heartbeat_*` series are sampled from.
Guard the route (`@guard(Require.role("admin"))` or behind the admin site):
it names the database, its host and its schema.

## Connection Lifecycle

1. **Startup**: `await db.connect()` opens `min_size` connections (the
   `POOL_MIN_SIZE` setting, else 2); the rest of the pool's slots stay empty.
2. **Acquire**: a native request worker takes a connection the first time it
   queries and keeps it for life; any other thread takes one per statement
   (or per `hold_connection()` block). When none is free the pool opens one in
   an empty slot, and when every slot is in use the caller waits up to
   `DB_POOL_ACQUIRE_TIMEOUT_MS` (`PoolAcquireTimeout`, SQLSTATE 53300).
3. **Check**: before a connection is used — a pooled one or a worker's own —
   one non-blocking peek of its socket asks whether the server has spoken on
   it while it was idle. A healthy idle connection has nothing to say; one
   whose server process was terminated, restarted or failed over has, and is
   replaced before the statement is sent. This is why, after a restart or a
   failover, no thread's next statement fails on a connection that died idle.
4. **Execute**: the statement runs, bounded by `QUERY_TIMEOUT_MS` when set.
5. **Release**: a connection going back to the pool has its session reset
   (`RESET ALL; CLOSE ALL; UNLISTEN *`).
6. **Rotation**: a connection past `POOL_MAX_LIFETIME_SECONDS` or
   `POOL_MAX_QUERIES` is closed and replaced — a pooled one when it comes
   back, a worker's own before that worker's next statement, and only while
   it is idle (never inside a transaction block).
7. **Drain**: `await db.disconnect()` closes the pool; threads waiting in it
   are woken with `PoolClosed`.

Replacements are counted in
`hyperdjango_db_connections_replaced_total{reason}`; the whole picture is in
[Connecting → The pool's connections](connecting.md#the-pools-connections).

## Pool Sizing Guide

The derived size is right for the serving pool: under the native server every
worker thread can pin a connection, so the pool must clear the worker count.
Override it only for a pool that is NOT serving requests.

### A second pool for analytics

Long-running reports do not want to compete for the serving pool's connections:

```python
report_db = Database("postgres://localhost/analytics", max_size=5)
register_pool_for_sampling("reports", report_db)  # its own metric labels
```

### Lowering the serving pool

`HYPER_POOL_SIZE=N` is honoured verbatim, including below the worker count —
which is the pathological case pg.zig cannot recover from. `hyper doctor` fails
on it. If PostgreSQL's `max_connections` is the constraint, lower
`THREAD_POOL_SIZE` instead and let the pool follow it down.

## Statement Timeout Configuration

The statement timeout is a setting, not a `Database` argument:
`QUERY_TIMEOUT_MS` reaches every connection of the pool as PostgreSQL's
`statement_timeout` startup parameter, so it applies to the connections opened
later and to the ones reopened after a drop:

```bash
HYPER_QUERY_TIMEOUT_MS=30000   # statements past 30 s raise QueryCanceled (57014)
```

To bound one transaction instead, `db.transaction(statement_timeout_seconds=...)`
([Transactions → Statement Timeouts](transactions.md#statement-timeouts)).

## Integration with PerformanceMiddleware

Every query method feeds `PerformanceMiddleware` directly when one is
configured — per-request query counts and timings need no extra setup:

```python
from hyperdjango.performance import PerformanceMiddleware

app.use(PerformanceMiddleware())
```

## Monitoring Integration

### Prometheus

Pool metrics are native series, exported by the telemetry `/metrics` endpoint —
there is no hand-rolled exposition to write. Per pool alias:

```
hyperdjango_pool_total_connections{pool="default"}
hyperdjango_pool_in_use_connections{pool="default"}
hyperdjango_pool_available_connections{pool="default"}
hyperdjango_pool_waiters{pool="default"}
hyperdjango_pool_max_waiters{pool="default"}
hyperdjango_pool_acquires{pool="default"}
hyperdjango_pool_timeouts{pool="default"}
```

With `DB_HEALTHCHECK_ENABLED` on, the heartbeat adds:

```
hyperdjango_db_pool_healthy{pool="default"}
hyperdjango_db_pool_heartbeat_consecutive_failures{pool="default"}
hyperdjango_db_pool_heartbeat_latency_avg_microseconds{pool="default"}
hyperdjango_db_pool_heartbeat_latency_p99_microseconds{pool="default"}
```

Those four exist only while a heartbeat runs. A health gauge reading 0 because
nobody measured is indistinguishable from an outage, so a process running no
heartbeat publishes nothing at all rather than a flat zero.

And the query path itself contributes `hyperdjango_db_queries_total`,
`hyperdjango_db_query_duration_seconds{kind}` and
`hyperdjango_db_slow_queries_total{kind}`.

### Alerting Thresholds

Suggested alert thresholds for production monitoring:

| Metric                                                   | Warning       | Critical           |
| -------------------------------------------------------- | ------------- | ------------------ |
| `hyperdjango_db_pool_healthy`                            | —             | `== 0`             |
| `hyperdjango_pool_in_use_connections` / `_total_`        | > 0.8         | `== 1`             |
| `hyperdjango_pool_waiters`                               | > 0 sustained | > worker count / 4 |
| `hyperdjango_pool_timeouts` (rate)                       | > 0           | rising             |
| `rate(hyperdjango_db_slow_queries_total[1h])`            | > 50          | > 200              |
| `hyperdjango_db_pool_heartbeat_latency_p99_microseconds` | > 5000        | > 50000            |
