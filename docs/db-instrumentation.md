# Database Instrumentation

HyperDjango provides built-in tools for monitoring database performance: per-request query tracking, slow query detection, N+1 pattern alerts, connection pool health checks, and request profiling with nanosecond precision.

## PerformanceMiddleware

The central component for query monitoring. It tracks every SQL query per request, detects slow queries and N+1 patterns, and exposes a dashboard.

```python
from hyperdjango.performance import PerformanceMiddleware

perf = PerformanceMiddleware(
    slow_query_threshold_ms=100,  # Queries over 100ms are flagged (default: 100)
    n_plus_one_threshold=5,  # Same SQL repeated 5+ times = N+1 alert (default: 5)
    max_history=1000,  # Ring buffer size for request stats (default: 1000)
    dashboard_path="/debug/performance",  # Dashboard URL (default)
)
app.use(perf)
```

### Response Headers

Every response includes instrumentation headers:

```
X-Query-Count: 12
X-Query-Time: 45.2ms
```

These headers tell you at a glance how many queries a request executed and how long they took in total.

### Recording Queries

The middleware hooks into the database layer. Each query execution is recorded with:

- The normalized SQL text
- Duration in milliseconds
- Timestamp

```python
# The middleware records queries automatically. For manual recording:
perf.record_query("SELECT * FROM users WHERE id = $1", duration_ms=2.3)
```

### Aggregate Statistics

Access aggregate stats programmatically:

```python
stats = perf.get_stats()
# Returns:
# {
#     "total_requests": 15432,
#     "total_queries": 89201,
#     "avg_queries_per_request": 5.8,
#     "slow_query_count": 23,
#     "n_plus_one_count": 7,
#     "recent_slow_queries": [
#         {"sql": "SELECT ... FROM orders WHERE ...", "duration_ms": 234.5},
#         ...
#     ],
#     "recent_n_plus_one": [
#         "SELECT * FROM order_items WHERE order_id = $1",
#         ...
#     ],
# }
```

## Slow Query Detection

### PerformanceMiddleware Threshold

Queries exceeding `slow_query_threshold_ms` are flagged and tracked in the recent history. The default threshold is 100ms.

```python
perf = PerformanceMiddleware(slow_query_threshold_ms=50)  # Flag queries over 50ms
```

### SlowQueryLog (Persistent)

For production, use `SlowQueryLog` to persist slow queries in a PostgreSQL UNLOGGED table. This survives process restarts and provides a queryable history.

```python
from hyperdjango.slow_queries import SlowQueryLog

slow_log = SlowQueryLog(db, threshold_ms=100)
```

The table is the model `SlowQueryEntry` (UNLOGGED, `Meta.retention` over
`timestamp`) and is created by `hyper setup`; the log itself issues no DDL.

The UNLOGGED table avoids WAL overhead -- slow query logging does not add write-amplification to your production database.

Indexes are created on `timestamp DESC` and `duration_ms DESC` for efficient querying:

```sql
-- Find the 10 slowest queries in the last hour
SELECT sql_text, duration_ms, timestamp
FROM hyper_slow_queries
WHERE timestamp > NOW() - INTERVAL '1 hour'
ORDER BY duration_ms DESC
LIMIT 10;
```

## N+1 Query Detection

The `PerformanceMiddleware` detects N+1 patterns by normalizing SQL and counting repeated patterns within a single request. When the same query pattern appears more than `n_plus_one_threshold` times (default: 5), it is flagged.

```python
# This triggers an N+1 alert:
users = await User.objects.all()
for user in users:
    # Each iteration runs: SELECT * FROM orders WHERE user_id = $1
    orders = await Order.objects.filter(user_id=user.id).all()

# Fix with prefetch_related or select_related:
users = await User.objects.prefetch_related("orders").all()
```

N+1 patterns appear in:

- The performance dashboard
- `perf.get_stats()["recent_n_plus_one"]`
- The JSON stats endpoint at `{dashboard_path}/json`

## Persistent slow query log

Every query method times itself whenever something is observing — the
performance middleware, a request profile, telemetry, or this log. Set
`DB_SLOW_QUERY_LOG_ENABLED` and `Database` registers the log as the sink for statements over the threshold:

```bash
HYPER_DB_SLOW_QUERY_LOG_ENABLED=1
```

Writes happen on the log's own thread, so recording a slow query never adds a
round-trip to the request that was already slow, and the INSERT that records it
is not recorded in turn. Read what it holds through the same object:

```python
from hyperdjango.slow_queries import SlowQueryLog

slow_log = SlowQueryLog(db)
recent = await slow_log.get_recent(limit=20)
slowest = await slow_log.get_slowest(limit=10)
await slow_log.cleanup(days=7)
```

The `hyperdjango_db_slow_queries_total{kind}` counter counts the same
statements: the counter is the rate to alert on, the table is what to read
afterwards.

## Performance Dashboard

The `PerformanceMiddleware` serves an HTML dashboard at the configured path (default: `/debug/performance`).

```
GET /debug/performance       -> HTML dashboard with charts and tables
GET /debug/performance/json  -> JSON stats for programmatic access
```

The dashboard shows:

- Total requests and queries
- Average queries per request
- Slow query count and list (sorted by duration)
- N+1 pattern detections
- Recent request timeline

### JSON Endpoint

```bash
curl http://localhost:8000/debug/performance/json
```

```json
{
  "total_requests": 15432,
  "total_queries": 89201,
  "avg_queries_per_request": 5.8,
  "slow_query_count": 23,
  "n_plus_one_count": 7,
  "recent_slow_queries": [...],
  "recent_n_plus_one": [...]
}
```

## Request Profiling

For detailed per-request breakdown, use the profiling system which provides nanosecond-precision timing via the native Zig extension.

```python
from hyperdjango.profiling import profile_handler


# Profile a single route
@app.route("GET", "/users")
@profile_handler
async def list_users(request):
    users = await User.objects.all()
    return Response.json([u.to_dict() for u in users])
```

Profiled requests include an `X-Profile` header with timing breakdown:

```
X-Profile: total=1.2ms handler=0.8ms sql=0.3ms(2q) middleware=0.1ms
```

### App-Wide Profiling

Enable profiling for all routes:

```python
app.profiling = True
```

This adds the `X-Profile` header to every response without code changes to individual handlers.

## Connection Pool Monitoring

### Pool heartbeat

A periodic `SELECT 1` against the pool, with latency percentiles and
consecutive-failure detection. `Database` starts one on its own thread when
the setting is on, and stops it on disconnect:

```bash
HYPER_DB_HEALTHCHECK_ENABLED=1
HYPER_DB_HEALTHCHECK_INTERVAL_SECONDS=15          # seconds between beats
HYPER_DB_HEALTHCHECK_FAILURE_THRESHOLD=3  # consecutive failures = unhealthy
```

With telemetry on it publishes, per pool alias:

```
hyperdjango_db_pool_healthy{pool="default"}                              1
hyperdjango_db_pool_heartbeat_consecutive_failures{pool="default"}       0
hyperdjango_db_pool_heartbeat_latency_avg_microseconds{pool="default"}  310
hyperdjango_db_pool_heartbeat_latency_p99_microseconds{pool="default"}  940
```

These series exist only while a heartbeat is running: a health gauge reading 0
because nobody measured is indistinguishable from an outage, so a process that
runs no heartbeat publishes nothing rather than a flat zero.

To drive one yourself — a readiness probe, a test:

```python
from hyperdjango.pool import PoolHeartbeat

heartbeat = PoolHeartbeat(db, interval_seconds=30)
healthy = await heartbeat.beat()  # one beat, on demand
heartbeat.start_in_thread()  # or run it in the background
heartbeat.stop()
```

### Pool Stats

The database connection pool exposes statistics for monitoring:

```python
stats = db.pool_stats()
stats["total"], stats["available"], stats["in_use"], stats["waiters"]
# How the pool's newest connection is carried:
stats["host"]  # "db2:5432" -- the host of a failover list it reached
stats["tls"], stats["tls_version"]  # 1, "TLSv1.3" (0, "" in clear text)
stats["gss"]  # 1 for a GSSAPI-encrypted session
```

Use these stats in health check endpoints or monitoring dashboards.

### The driver's own observability

The native driver counts what goes wrong under the pool, process-wide, and
the telemetry drain publishes it (`register_sampler`, once per tick):

| Series | Labels | What it counts |
| --- | --- | --- |
| `hyperdjango_db_connect_failures_total` | `reason`: `dns`, `refused`, `timeout`, `tls`, `gss`, `server_refused`, `not_target_session`, `other` | Connects the driver gave up on (after its retries) |
| `hyperdjango_db_connections_replaced_total` | `reason`: `broken`, `server_closed`, `lifetime`, `queries`, `reset_failed` | Pooled connections closed and replaced ([reasons](connecting.md#metrics)) |
| `hyperdjango_db_cancel_total` | `result`: `sent`, `pending`, `finished`, `failed` | Cancellations of offloaded operations (a cancelled task, a timeout) |

`hyperdjango.database.cancel_stats()` answers the cancellation counts as a
`CancelStats` without telemetry. What a handshake used to print to raw stderr
(each attempt that gave up, the SQLSTATE of a refused session) is kept by the
driver and written through the platform's logger as `database driver: …`
warnings -- by the sampler, and at once when a connect fails
(`log_driver_notes()`).

A failover list's connect failure names every host it tried, as libpq does:

```
Failed to connect to database (err=WrongSessionType, after 1 attempt(s), 812ms,
budget 10000ms; hosts: db1:5432 ConnectionRefused; db2:5432 not read-write) …
```

`hyper doctor`'s `database/connection_security` reports how the doctor's own
session reached the server, from the server's side (`pg_stat_ssl`,
`pg_stat_gssapi`, `pg_is_in_recovery()`): WARN for an unencrypted session to a
remote server and for a server in recovery.

## Putting It All Together

A production setup combining all instrumentation:

```bash
# The slow query log and the pool heartbeat are settings, not wiring
HYPER_DB_SLOW_QUERY_LOG_ENABLED=1
HYPER_DB_HEALTHCHECK_ENABLED=1
```

```python
from hyperdjango import HyperApp
from hyperdjango.database import Database
from hyperdjango.performance import PerformanceMiddleware

app = HyperApp("myapp")


@app.on_startup
async def setup():
    db = Database("postgres://localhost/mydb")
    # connect() starts the slow query log and the heartbeat if the settings
    # above are on, and disconnect() stops them.
    await db.connect()
    app.db = db


# Per-request query tracking + N+1 detection + dashboard
app.use(
    PerformanceMiddleware(
        slow_query_threshold_ms=100,
        n_plus_one_threshold=5,
        dashboard_path="/debug/performance",
    )
)

# Enable profiling in development
if app.debug:
    app.profiling = True
```

## See Also

- [Performance Guide](performance-guide.md) -- optimization strategies
- [Pool](pool.md) -- connection pool configuration and optimization
- [Profiling](profiling.md) -- detailed request profiling documentation
- [Database](database.md) -- connection pool, transactions, and query execution
- [Logging](logging.md) -- structured logging for query events
