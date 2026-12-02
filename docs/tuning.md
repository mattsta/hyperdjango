# Tuning Settings Reference

All tuning parameters are configurable via `get_setting()` — set through Django
settings (`HYPERDJANGO_*`), environment variables (`HYPER_*`), `.env` files, or
the `DEFAULTS` dict. Django overrides and `HYPER_*` environment values are
cached (the Django cache is invalidated by Django's own `setting_changed`
signal); the `DEFAULTS` tier is read fresh on every call, so a test that
patches `DEFAULTS` takes effect immediately.

## Task Queue

| Setting                      | Type | Default | Description                                     |
| ---------------------------- | ---- | ------- | ----------------------------------------------- |
| `TASK_WORKERS`               | int  | `4`     | Number of worker threads                        |
| `TASK_MAX_QUEUE_SIZE`        | int  | `10000` | Max pending tasks before rejection              |
| `TASK_DEAD_LETTERS_MAX_SIZE`          | int  | `10000` | Dead letters max size                      |
| `TASK_MAX_COMPLETED_RESULTS` | int  | `10000` | Completed task results retained before eviction |
| `TASK_CLEANUP_INTERVAL`      | int  | `100`   | Check result eviction every N task completions  |
| `TASK_SHUTDOWN_TIMEOUT_SECONDS`      | int  | `5`     | Seconds to wait for workers on shutdown         |
| `TASK_MAX_PENDING_PER_OWNER`  | int  | `none`  | Max pending tasks per owner (`none` = no limit; 0 refused) |

The circuit breaker decides when a repeatedly failing task stops being
accepted at all. It counts failures per task over a rolling window, opens
after the threshold, and probes once the recovery timeout has passed.

| Setting                          | Type  | Default | Description                                                   |
| -------------------------------- | ----- | ------- | ------------------------------------------------------------- |
| `TASK_CIRCUIT_FAILURE_THRESHOLD` | int   | `5`     | Consecutive failures before a task's circuit breaker opens    |
| `TASK_CIRCUIT_RECOVERY_SECONDS`  | float | `30.0`  | Seconds an open circuit waits before probing recovery         |
| `TASK_CIRCUIT_FAILURE_WINDOW_SECONDS`            | float | `300.0` | Rolling window (seconds) for circuit-breaker failure counting |
| `TASK_CIRCUIT_PROBE_LEASE_SECONDS`       | float | `300.0` | Seconds a half-open probe holds the circuit before it lapses  |

A timed synchronous task that runs past its `timeout_seconds` is asked to stop
(`task_stop_requested()`) and given a grace; one still running after it is
abandoned, and retried only when its task is idempotent (the default; a task
declares `idempotent=False` to be dead-lettered instead).

A task's own options are not settings: they are the job engine's, with its
defaults (priority 100 = `TaskPriority.NORMAL`, `max_attempts` 10, the
exponential retry delay from 1 s capped at 3600 s, idempotent) and its
refusals -- see [Tasks](tasks.md#retry-with-exponential-backoff).

| Setting                   | Type  | Default | Description                                            |
| ------------------------- | ----- | ------- | ------------------------------------------------------ |
| `TASK_TIMEOUT_STOP_GRACE_SECONDS` | float | `1.0`   | Seconds a timed-out sync task gets to stop when asked |

Durable work is the job engine's (`hyperdjango.jobs.queue.JobQueue`); its
workers, polling, monitor and scheduler are tuned per queue (`workers=`,
`poll_interval_seconds=`, `scheduler_interval_seconds=`, `monitor=`) and by
the engine's platform settings (`JOB_ENGINE_DATABASE_URL`, `JOB_ENGINE_LOG_LEVEL`, …,
environment `HYPER_JOB_ENGINE_…`, like every setting's `HYPER_<NAME>`), which
every process reads alike. `JOBS_*` is `jobs.toml`'s namespace alone: a
`JOBS_<KEY>` variable is a key's override (`JOBS_PRIORITY_CEILING`,
`JOBS_WORKER_<FIELD>`), and one that names no key is refused naming the keys. Every
setting, key, flag and `JobQueue` field, with its unit and default, is in the
generated [Jobs configuration reference](jobs-configuration.md).

## Deployment

| Setting         | Type | Default | Description                                                                                          |
| --------------- | ---- | ------- | ---------------------------------------------------------------------------------------------------- |
| `PROCESS_COUNT` | int  | `1`     | Server processes sharing the database; above 1, `hyper doctor` FAILs every process-local authority |

## Performance Middleware

| Setting                            | Type | Default | Description                                   |
| ---------------------------------- | ---- | ------- | --------------------------------------------- |
| `PERFORMANCE_HISTORY_SIZE`         | int  | `1000`  | Request history ring buffer size              |
| `PERFORMANCE_N_PLUS_ONE_THRESHOLD` | int  | `5`     | Repeated query count to trigger N+1 detection |

## Slow Query Log

| Setting                     | Type | Default | Description                                                   |
| --------------------------- | ---- | ------- | ------------------------------------------------------------- |
| `DB_SLOW_QUERY_LOG_ENABLED` | bool | `False` | Persist statements over the threshold to `hyper_slow_queries` |
| `SLOW_QUERY_SQL_LENGTH`     | int  | `2000`  | SQL text truncation length in slow query log                  |
| `SLOW_QUERY_PARAMS_LENGTH`  | int  | `500`   | Parameter text truncation length                              |
| `SLOW_QUERY_RETENTION_DAYS` | int  | `7`     | Days to retain entries before `cleanup()`                     |

With the log on, `Database.connect()` creates the table and starts a writer
thread, and every query method feeds it. Writes happen off the query path, so
recording a slow statement never adds a round-trip to the request that was
already slow, and the INSERT that records it is not recorded in turn. The
`hyperdjango_db_slow_queries_total{kind}` counter counts the same statements
whether or not the log is on: the counter is the rate to alert on, the table is
what to read afterwards.

## Rate Limiting

| Setting                            | Type  | Default  | Description                                                                                                                                      |
| ---------------------------------- | ----- | -------- | ------------------------------------------------------------------------------------------------------------------------------------------------ |
| `RATELIMIT_CLEANUP_RETENTION_SECONDS`      | int   | `3600`   | Seconds to retain rate limit entries                                                                                                             |
| `RATELIMIT_IETF_HEADERS`           | bool  | `True`   | Emit IETF `RateLimit` + `RateLimit-Policy` headers (draft-ietf-httpapi-ratelimit-headers-10)                                                     |
| `RATELIMIT_LEGACY_HEADERS`         | bool  | `True`   | Emit legacy `x-ratelimit-*` headers alongside IETF headers                                                                                       |
| `RATELIMIT_PROBLEM_DETAILS`        | bool  | `True`   | Use RFC 9457 Problem Details JSON format for 429 responses                                                                                       |
| `RATELIMIT_TIER_CACHE_TTL_SECONDS`         | float | `300.0`  | Seconds a tiered limiter reuses a user's resolved tier before asking the database again                                                          |
| `RATELIMIT_TIER_CACHE_MAX_ENTRIES` | int   | `4096`   | Hard cap on cached per-user tiers, per limiter                                                                                                   |
| `RATELIMIT_MAX_BUCKETS`            | int   | `100000` | Hard cap on in-memory rate-limit buckets; a full shard evicts its least-recently-refilled bucket, bounding memory under a flood of distinct keys |

A tier-changing write made by this process drops the cached tier at COMMIT (the
RBAC session-invalidation hook and the group/membership signal receivers), so
`RATELIMIT_TIER_CACHE_TTL_SECONDS` is the backstop for changes made somewhere this
process cannot see — a raw SQL update, an admin acting on another server — and
bounds how long one of those can stand.

## Striped Map Shards

| Setting       | Type | Default | Description                                                                               |
| ------------- | ---- | ------- | ----------------------------------------------------------------------------------------- |
| `SHARD_COUNT` | int  | `0`     | Shards for per-key striped in-memory maps. `0` = auto-tune from the resolved worker count |

`InMemoryRateLimitBackend` and `WebSocketRateLimiter` partition their state
into `(dict, lock)` shards selected by `hash(key)`, so unrelated users never
serialize against each other. `conf.resolve_shard_count()` sizes that array as
`next_pow2(workers × 16)`, clamped to `[16, 1024]`.

**Why the multiplier is 16 and not 1.** Shards do more than exclude locks —
they lower the probability that two threads touch the same shard _object_ at
all, and under free-threaded 3.15t every shared object touched per operation
costs a contended atomic refcount. The target is therefore collision
probability (`threads / shards`), which wants shards well above the thread
count. Measured on 10 cores, 5000 distinct keys, admit path:

| shards | 4 threads | 24 threads | 48 threads |
| ------ | --------- | ---------- | ---------- |
| 16     | 1.18 M/s  | 0.82 M/s   | 0.87 M/s   |
| 64     | 1.38 M/s  | 1.37 M/s   | 1.32 M/s   |
| 256    | 1.40 M/s  | 1.84 M/s   | 1.89 M/s   |
| 512    | 1.43 M/s  | 1.95 M/s   | 1.96 M/s   |

At the default 24 threads this is **+138%** over the old hardcoded 16 (0.82 →
1.95 M/s in the table above), and it turns 0.69× degradation into 1.36×
positive scaling from 4 to 24 threads. Gains past 512 fall inside
jitter, hence the 1024 cap. Low thread counts are flat across the whole range,
so a large default never penalises small deployments. Cost is roughly 60 KB per
limiter instance.

It is derived from the worker count rather than `os.cpu_count()` because the
contention is between concurrent _request threads_ — the sweep varied threads at
a fixed core count and the knee tracked threads. It is the RESOLVED count
(`conf.resolve_thread_count()`), not the `THREAD_POOL_SIZE` setting: on a
machine the server auto-scales past the default, sizing from the setting would
leave a 128-worker server striped for 24. This mirrors the `POOL_SIZE`
auto-tune, which derives from the same source.

Bounded maps also get their entry budget split across shards
(`RATELIMIT_MAX_BUCKETS // shards`), so `resolve_shard_count()` accepts that cap
and reduces the shard count rather than slicing the budget below 64 entries per
shard — over-sharding a small cap turns an LRU into a thrash.

Set `SHARD_COUNT` explicitly only if a profile shows shard contention; it is
rounded up to a power of two and clamped to the same range.

Reproduce with:

```bash
uv run python scripts/bench_shared_cache.py --filter InMemoryRateLimitBackend
```

## Hot Reload (Development)

| Setting                    | Type  | Default | Description                                                                         |
| -------------------------- | ----- | ------- | ----------------------------------------------------------------------------------- |
| `HOT_RELOAD_POLL_INTERVAL_SECONDS` | float | `0.3`   | RESERVED — the native kqueue/inotify watcher has no poll fallback; nothing reads it |
| `HOT_RELOAD_SSE_HEARTBEAT_SECONDS` | int   | `30`    | Seconds between SSE keepalive pings                                                 |

## Server-Sent Events

| Setting                 | Type  | Default | Description |
| ----------------------- | ----- | ------- | ----------- |
| `SSE_HEARTBEAT_SECONDS` | float | `15.0`  | An idle `Response.sse` stream writes an SSE comment (`: heartbeat`) this often. The write is how a client that left is found: without it a stream with nothing to send holds its worker thread until its next event — never, for a quiet dashboard. Lower it when a proxy cuts idle connections sooner. |

## Asset Versioning

See [versioning.md](versioning.md) for full documentation.

| Setting                        | Type | Default    | Description                                                       |
| ------------------------------ | ---- | ---------- | ----------------------------------------------------------------- |
| `APP_VERSION`                  | str  | `""`       | Explicit version (git SHA, semver). Empty = auto-compute          |
| `APP_VERSION_HEADER`           | bool | `True`     | Emit `X-App-Version` + `X-App-Version-Action` on all responses    |
| `APP_VERSION_MISMATCH`         | str  | `"prompt"` | Stale-client policy: `"prompt"`, `"reload"`, `"warn"`, `"ignore"` |
| `APP_VERSION_CLIENT_BROADCAST` | bool | `True`     | Client sends `X-Client-Version` + `hyper_client_version` cookie   |
| `VERSION_ENDPOINT`             | bool | `True`     | Mount `/version` when `mount_version()` called                    |
| `STATIC_DEV_VERSION_QUERY`     | bool | `True`     | Append `?v=hash` in dev mode                                      |

`APP_VERSION_MISMATCH` is the operator policy advertised on every response as
`X-App-Version-Action`, so the serving backend decides what stale clients do —
flippable per deploy without redeploying any client code. `prompt` shows a
dismissible "new version available" banner with a Reload button; `reload` acts
at the next navigation boundary (never mid-interaction) and degrades to the
banner rather than looping; `warn` logs once per version; `ignore` injects no
mismatch script and, as a header, stands down already-instrumented clients. An
invalid value is a startup error.

`APP_VERSION_CLIENT_BROADCAST` gates the whole cohort-routing feature: the
injected `X-Client-Version` header on htmx requests, the `hyper_client_version`
cookie for full-page navigations, the inbound parse onto
`request.client_version`, and the
`hyperdjango_version_skew_requests_total{relation}` metric.

`CompressionMiddleware` must be registered **before** `VersionMiddleware` —
version injection has to see uncompressed bytes. The wrong order is a hard
startup error.

## Static Files

See [static-files.md](static-files.md) for full documentation.

| Setting                               | Type | Default    | Description                     |
| ------------------------------------- | ---- | ---------- | ------------------------------- |
| `STATIC_URL`                          | str  | `/static/` | URL prefix                      |
| `STATIC_ROOT`                         | str  | `""`       | Collected output directory      |
| `STATIC_MAX_AGE_SECONDS`                      | int  | `3600`     | Cache-Control max-age (seconds) |
| `STATICFILES_DIRS`                    | list | `[]`       | Additional source directories   |
| `STATICFILES_GZIP_MIN_SIZE`           | int  | `1024`     | Min bytes before gzip           |
| `STATICFILES_HASH_LENGTH`             | int  | `12`       | Hex chars in hash filenames     |
| `STATICFILES_MAX_POST_PROCESS_PASSES` | int  | `5`        | CSS rewrite iterations          |
| `STATICFILES_DEV_HASH_CACHE_MAX`      | int  | `4096`     | Dev hash cache entries          |

## Cache

| Setting                         | Type  | Default              | Description                                                                                                                    |
| ------------------------------- | ----- | -------------------- | ------------------------------------------------------------------------------------------------------------------------------ |
| `CACHE_BACKEND`                 | str   | `"memory"`           | Cache backend type                                                                                                             |
| `CACHE_TTL_SECONDS`                     | int   | `300`                | Default cache TTL in seconds                                                                                                   |
| `CACHE_MAX_BYTES`               | int   | `268435456` (256 MB) | Maximum cache size in bytes                                                                                                    |
| `QUERY_CACHE_VERSION_TTL_SECONDS`       | float | `0.0`                | Seconds a process may reuse a query-cache table-version counter read from a shared backend; `0` reads it on every cached query |

## Trusted Proxies

These decide which hop becomes `request.client_ip` — and therefore the key every
IP rate limit buckets on, so a wrong value here is a spoofable rate limit, not a
cosmetic one.

| Setting               | Type | Default | Description                                                                                                                      |
| --------------------- | ---- | ------- | -------------------------------------------------------------------------------------------------------------------------------- |
| `TRUSTED_PROXY_COUNT` | int  | `0`     | Trusted reverse-proxy hops in front of the app. `0` does NOT trust `X-Forwarded-For`/`X-Real-IP`: `client_ip` is the socket peer |
| `TRUSTED_PROXIES`     | list | `[]`    | Proxy IP addresses. When the socket peer is one of these, `X-Forwarded-For`/`X-Real-IP` are honored regardless of the count      |

Set `TRUSTED_PROXY_COUNT` to the number of proxies you actually run. Leaving it
at `0` behind nginx buckets every caller under the proxy's address; setting it
higher than the real hop count lets a client choose its own key by sending its
own `X-Forwarded-For`.

## Authentication

### request.user Types

`request.user` is always one of four types:

| Type            | When                                            | Properties                                                                                                                                               |
| --------------- | ----------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `None`          | No auth middleware                              | N/A                                                                                                                                                      |
| `AnonymousUser` | SessionAuth, no valid session                   | `.is_authenticated = False`, `.id = None`                                                                                                                |
| `SessionUser`   | SessionAuth, valid login session                | Full model: `.id`, `.username`, `.email`, `.is_staff`, `.is_superuser`, `.has_perm()`                                                                    |
| `SessionUser`   | SessionAuth, valid session (from session store) | Same API as User: `.id`, `.username`, `.is_authenticated = True`, `.is_staff`, `.has_perm()`. Also supports dict access: `user["id"]`, `user.get("key")` |

`SessionUser` wraps the session dict with User-like properties. It is NOT a dict
and should never be serialized directly into API responses. Endpoints should
construct explicit response dicts:

```python
# WRONG: dumps internal auth object
return {"user": request.user}

# RIGHT: explicit response shape
return {"user": {"id": request.user.id, "username": request.user.username}}
```

### Auth Settings

| Setting                      | Type  | Default | Description                                                                                                                                                                                                  |
| ---------------------------- | ----- | ------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `SECRET_KEY`                 | str   | `""`    | **Required in production**. Signing key for sessions, CSRF, tokens                                                                                                                                           |
| `SESSION_SAVE_EVERY_REQUEST` | bool  | `False` | Re-set cookie on every request to extend lifetime                                                                                                                                                            |
| `AUTH_EPOCH_LOCAL_TTL_SECONDS`       | float | `1.0`   | Seconds a process may reuse a user's auth epoch from a process-shared session store — the longest an authorization change made in another process can go unseen. `0` reads it on every authenticated request |
| `PUBLIC_ID_SECRETS`          | list  | `[]`    | Secrets signed opaque ids (`IDMixin`, `IDMode.SIGNED`) derive their per-model HMAC keys from, newest first — the first signs, every one verifies, so rotation is prepending. Empty = `SECRET_KEY`. Held to the `SECRET_KEY` length rule outside DEBUG |
| `API_KEY_SECRETS`            | list  | `[]`    | Secrets signed API keys (`SignedAPIKeyMixin` models with `TokenConfig.keys = api_key_signing_keys(table)`) derive their per-model signing keys from, newest first — the first signs, every one verifies, so rotation is prepending. Empty = `SECRET_KEY`. Held to the `SECRET_KEY` length rule outside DEBUG |
| `SESSION_SIGNING_KEYS`       | list  | `[]`    | Secrets session cookies and session auth hashes (`SessionAuth.from_settings()`) derive their keys from, newest first — the first signs, every one verifies, so rotation is prepending and signs nobody out. Empty = `SECRET_KEY`. Held to the `SECRET_KEY` length rule outside DEBUG |
| `USER_API_KEY_CACHE_TTL_SECONDS`     | int   | `5`     | Seconds `UserAPIKeyAuth` reuses a verified user-owned API key's immutable facts. Same security consequence as `ORG_API_KEY_CACHE_TTL_SECONDS` (below): it bounds only a revocation made by another process; `0` disables the cache; range `0`–`300` |
| `USER_API_KEY_MAX_LIFETIME_SECONDS`  | int   | `31536000` | Furthest ahead, in seconds, a user-owned API key minted by `mint_user_api_key` / `mount_user_api_key_routes` may expire. Every such key expires: a mint naming no lifetime gets this one, one asking for more is refused by name; range `60`–`315360000` |
| `USER_API_KEY_MAX_ACTIVE`    | int   | `20`    | Most live (active, unexpired) user-owned API keys one account may hold; a mint past it is refused with 409 until one is revoked or expires; range `1`–`1000` |

A user-owned API key (`UserAPIKeyMixin` + `UserAPIKeyAuth`) makes `request.user`
a `UserKeyPrincipal`: the owning account's groups and permissions, narrowed by
the key's scopes. It answers the same surface as `SessionUser`, so
`Require.staff()`, `Require.role()` and `Require.permission()` decide a key
caller exactly as they decide the owner.

## Organizations

Nothing here applies unless the application calls `install_organizations`. The
first ten settings are the product shape — every one is also a constructor
argument on `OrgPolicy`, and `OrgPolicy.from_settings()` is what reads them —
and the rest are limits the API-key middleware, the service, the session and
the installer read where they apply. Full behaviour in
[Organizations](organizations.md).

| Setting                       | Type | Default      | Description                                                                                                                                                                                                                                                                                                               |
| ----------------------------- | ---- | ------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `ORG_MEMBERSHIP`              | str  | `"multi"`    | `"multi"` = a global account switching between organizations; `"single"` = exactly one, a second membership refused at the write                                                                                                                                                                                          |
| `ORG_SIGNUP`                  | str  | `"open"`     | `"open"` = any authenticated user may create an organization; `"invite"` = joining is by invitation and creation needs a privileged actor                                                                                                                                                                                 |
| `ORG_PERSONAL`                | bool | `False`      | Auto-create a personal organization per new user. Requires `"multi"` — a personal organization is an additional membership                                                                                                                                                                                                |
| `ORG_REQUIRE`                 | bool | `True`       | Fail closed: an authenticated request resolving to no organization is denied rather than served unscoped                                                                                                                                                                                                                  |
| `ORG_ALLOW_SWITCH`            | bool | `True`       | Honor an explicit organization selection from the request. `False` ignores client selection entirely                                                                                                                                                                                                                      |
| `ORG_HEADER`                  | str  | `"x-org-id"` | The header carrying that selection, as a slug or an id. Must be lowercase                                                                                                                                                                                                                                                 |
| `ORG_PATH_PREFIX`             | str  | `""`         | Prefix for organization-scoped URLs, e.g. `"/o/"`. Must start and end with `/`; empty disables path selection                                                                                                                                                                                                             |
| `ORG_EXEMPT_PATHS`            | str  | `""`         | Comma-separated path prefixes `ORG_REQUIRE` does not apply to, e.g. `"/onboarding/,/api/invites/"`. The onboarding door; each starts with `/`                                                                                                                                                                             |
| `ORG_DIRECT_ADD`              | bool | `False`      | Adding an existing non-member makes them a member at once. `False` = `add_member` issues an invitation bound to their account; a superuser or `organization.operate` account adds directly either way |
| `ORG_INVITES_RESERVE_SEATS`   | bool | `False`      | A live invitation for a seat role holds a seat until accepted, withdrawn or expired, so an invitation the plan could not honour is refused when issued |
| `ORG_API_KEY_CACHE_TTL_SECONDS`       | int  | `5`          | Seconds a verified organization API key's immutable facts are reused. **Security knob** — see below                                                                                                                                                                                                                       |
| `ORG_ENFORCE_QUOTAS`          | bool | `True`       | Whether the installer's metering middleware reads the quotas plans project. Turning it off under a declared `REJECT` limit is refused at install time                                                                                                                                                                     |
| `ORG_SESSION_MAX_MEMBERSHIPS` | int  | `50`         | Most membership entries materialized into one session. Every entry travels with the session, so this bounds session size against a number the deployment does not control; the active organization is always kept and a membership outside the cap is still usable — switching into it rebuilds the session. `none` = no cap (0 refused) |
| `ORG_API_KEY_MAX_LIFETIME_SECONDS`    | int  | `None`       | Furthest ahead, in seconds, an organization API key's `expires_at` may be set. `31536000` means "no key lives past a year". `None` (the default; `none` in the environment) imposes no maximum; an expiry is still required to be a readable future timestamp                                                                                                         |
| `ORG_API_KEY_PREFIX`          | str  | `sk_org_`    | Display prefix of every key of the platform's organization key model, `hyperdjango.orgs.keys.OrgAPIKey`, read when that module is imported. Names the credential in logs and leaked-secret scans; not part of verification. Lowercase letters, digits and `_`, ending in `_`, at most 32 |
| `ORG_INVITES_PER_HOUR`        | int  | `100`        | Most invitations (issued or resent) one organization sends in any hour, counted from its audit trail under its row lock. Past it, `InviteRateLimitError` (429). `none` = no limit; range `1`–`1000000` |

**`ORG_API_KEY_CACHE_TTL_SECONDS` is the one with a security consequence.** A machine
client repeats one key, so the middleware memoizes what a verified key
authorizes and a repeat call inside the window costs no query. Nothing is
weakened for the refusals it can see: a forged key is rejected by the signature
pre-check ahead of the cache, an unknown hash is never cached, expiry is
re-checked against the clock every request, and a revocation made _in this
process_ drops the entry at once. What the TTL bounds is a revocation made by
**another process** — so it is a few seconds, not minutes. The cache holds at
most 4,096 keys and evicts recency-aware.

## Metering write-behind buffer

`MeteringMiddleware` buffers usage and a background flusher writes it, so the
aggregate row every request from one account contends for is updated once per
flush instead of once per request. Both knobs trade the same thing.

| Setting                      | Type  | Default | Description                                                                                                             |
| ---------------------------- | ----- | ------- | ----------------------------------------------------------------------------------------------------------------------- |
| `METERING_FLUSH_INTERVAL_SECONDS`    | float | `1.0`   | Seconds between flushes (0.05–60.0). The window a crash loses buffered usage over; longer coalesces more writes per row |
| `METERING_BUFFER_MAX_EVENTS` | int   | `10000` | Buffered events past which a caller helps drain (1–1,000,000); ten times it is the hard bound, past which drops are counted |
| `METERING_SETTLE_GRACE_SECONDS`      | float | `60.0`  | Seconds beyond one flush interval before a window may be closed for billing (0–86400); covers other processes' buffers  |
| `METERING_STATE_TTL_SECONDS`         | float | `1.0`   | Seconds a process records from its cached meter/account active states before re-reading the metering generation (0–3600); the longest another process's deactivation goes unseen |

Register `engine.shutdown` on `app.on_shutdown` (`install_organizations` does)
so the exposure is a crash rather than every deployment.

## Telemetry

See CLAUDE.md for full telemetry settings documentation.

| Setting                           | Type  | Default          | Description                                                                                                        |
| --------------------------------- | ----- | ---------------- | ------------------------------------------------------------------------------------------------------------------ |
| `TELEMETRY_ENABLED`               | bool  | `False`          | Master switch (zero cost when off)                                                                                 |
| `TELEMETRY_SERVICE_NAME`          | str   | `"hyperdjango"`  | Attached to every root span                                                                                        |
| `TELEMETRY_SAMPLE_RATIO`          | float | `0.01`           | Head sampling rate 0.0-1.0                                                                                         |
| `TELEMETRY_DRAIN_INTERVAL_SECONDS`        | float | `1.0`            | Seconds between background drains                                                                                  |
| `TELEMETRY_SINKS`                 | list  | `["prometheus"]` | Export targets                                                                                                     |
| `TELEMETRY_SPAN_RING_CAPACITY`    | int   | `16384`          | MPSC ring buffer slots (power of 2)                                                                                |
| `TELEMETRY_AUTO_LOG_CORRELATION`  | bool  | `True`           | Auto-inject trace_id into log records                                                                              |
| `TELEMETRY_EXTRACT_TRACEPARENT`   | bool  | `True`           | Parse an incoming W3C `traceparent` header as the parent context                                                   |
| `TELEMETRY_DRAIN_STALE_INTERVALS` | int   | `5`              | Drain intervals that may pass with no completed drain before `/metrics` reports the exporter stale and answers 503 |

`TELEMETRY_DRAIN_STALE_INTERVALS` is what makes a dead drain thread visible:
without it the last good exposition is served forever at HTTP 200, which reads
as "no traffic" rather than "no exporter". Raise it only if the drain
legitimately takes longer than the interval under load.

## WebSockets

| Setting                         | Type | Default    | Description                                                                                           |
| ------------------------------- | ---- | ---------- | ----------------------------------------------------------------------------------------------------- |
| `WEBSOCKET_CONCURRENCY`         | str  | `"shared"` | `"shared"` multiplexes connections over an event-loop pool; `"thread"` pins one worker per connection |
| `WEBSOCKET_LOOP_COUNT`          | int  | `0`        | Event loops in the shared pool (0 = auto, `min(cpu, 8)`)                                              |
| `WEBSOCKET_MAX_CONNECTIONS`     | int  | `10000`    | Cap on live connections, enforced before the 101 — an upgrade past it gets 503 (`none` = no limit; 0 refused) |
| `WEBSOCKET_HTTP_WORKER_RESERVE` | int  | `4`        | Workers held back for HTTP in `"thread"` mode; ignored in `"shared"` mode                             |

`WEBSOCKET_MAX_CONNECTIONS` is the operator's ceiling. In `"thread"` mode each
live connection pins an accept worker for its lifetime, so the effective cap is
additionally reduced to the RESOLVED worker count
(`conf.resolve_thread_count()`) minus `WEBSOCKET_HTTP_WORKER_RESERVE`
(never below 1) — without that reserve, enough WebSockets occupy the entire pool
and the HTTP server stops answering with nothing to report it. In `"shared"`
mode connections pin nothing and the configured value stands.

A refused upgrade is a `503 Service Unavailable` with no handshake, and it
increments `hyperdjango_ws_admission_rejected_total`. Slots are returned on
every way a connection ends — graceful close, abandoned handler, TCP reset.

Per-route upgrade policy (`@app.websocket(..., guard=...)`) is documented in
[guard.md](guard.md).

## Request Bounds

Ceilings on attacker-chosen numbers and sizes. A request-derived value above
one of these is refused with a 400 naming the parameter, its value and the
ceiling — never clamped. The rule and its helpers are in `hyperdjango/limits.py`
(see "Request Bounds" in `docs/architecture.md`); these are the knobs.

Raise one for a trusted internal deployment; lower one for a public edge. They
are platform ceilings, not per-endpoint policy — a view's own `max_page_size`
still clamps below them.

| Setting                     | Type | Default   | Description                                                                                   |
| --------------------------- | ---- | --------- | --------------------------------------------------------------------------------------------- |
| `REQUEST_MAX_LIMIT`         | int  | `1000`    | Rows one request may ask a single query to return (`?limit=`, `?page_size=`)                  |
| `REQUEST_MAX_OFFSET`        | int  | `1000000` | Rows one request may ask the database to skip (`?offset=`, and `?page=` via the page)         |
| `REQUEST_MAX_IN_LIST`       | int  | `1000`    | Values one request may put on the right-hand side of an `IN` (`?field__in=a,b,…`)             |
| `REQUEST_MAX_BULK_ROWS`     | int  | `1000`    | Rows one request may create, update or delete in a bulk operation                             |
| `REQUEST_MAX_HEADERS`       | int  | `100`     | Headers one request may carry; a request over it is answered 431 by the native header scanner |
| `REQUEST_MAX_COOKIES`       | int  | `100`     | Cookies one request may carry                                                                 |
| `REQUEST_MAX_SEARCH_LEN`    | int  | `200`     | Characters in a free-text search parameter (`?search=`)                                       |
| `REQUEST_MAX_SEARCH_TERMS`  | int  | `16`      | Terms that parameter may split into — each term is one `ILIKE` group per column               |
| `REQUEST_MAX_NESTING`       | int  | `8`       | Structural keys one query may be asked to traverse (`?ordering=` keys, join segments)         |
| `REQUEST_MAX_RENDER_DIGITS` | int  | `100`     | Decimal digits a humanizing template filter will render a number as                           |

`REQUEST_MAX_SEARCH_TERMS` is separate from the length on purpose: a search
string at the length ceiling still splits into one term per two characters, and
each term becomes its own `AND` group of one `ILIKE` per searchable column — so
the term count, not the byte count, is what multiplies the query.

`REQUEST_MAX_RENDER_DIGITS` exists because `str()` of a large enough int is
quadratic and CPython refuses it outright above `sys.get_int_max_str_digits()`,
while `float()` of one raises `OverflowError`. A number arriving in a JSON body
and reaching `{{ value|intcomma }}` must not be the thing that ends the
response.

Three related sizes are enforced elsewhere and have no `REQUEST_MAX_*` of their
own: body nesting (the native JSON parser's own depth limit), query-string and
form field counts (`DATA_UPLOAD_MAX_NUMBER_FIELDS`), and body bytes
(`MAX_BODY_SIZE`).

## Database / Pool

| Setting                            | Type  | Default | Description                                                                                                        |
| ---------------------------------- | ----- | ------- | ------------------------------------------------------------------------------------------------------------------ |
| `POOL_SIZE`                        | int   | `0`     | Connection pool size (0 = derive from the worker count). A ceiling, not an allocation — see `POOL_MIN_SIZE`        |
| `POOL_MIN_SIZE`                    | int   | `0`     | Connections opened before startup completes (0 = 2); the rest of `POOL_SIZE` opens on demand                       |
| `DB_HEALTHCHECK_ENABLED`           | bool  | `False` | Run a pool heartbeat and publish `hyperdjango_db_pool_healthy`                                                     |
| `DB_HEALTHCHECK_INTERVAL_SECONDS`          | float | `15.0`  | Seconds between heartbeats                                                                                         |
| `DB_HEALTHCHECK_FAILURE_THRESHOLD` | int   | `3`     | Consecutive failed heartbeats before the pool reports unhealthy                                                    |
| `CONNECT_TIMEOUT_MS`                  | int   | `10000` | Whole budget of one connect in ms (DNS, TCP, TLS/GSS, auth, the `target_session_attrs` probe), shared by every host of a failover list — [sizing](connecting.md#sizing-connect_timeout_ms-for-a-host-list) |
| `QUERY_TIMEOUT_MS`                    | int   | `None`  | Statement timeout (None = unlimited)                                                                                |
| `POOL_MAX_QUERIES`                 | int   | `10000` | Rotate a connection after N queries (a worker's own included, while idle; `none` = off)                           |
| `POOL_MAX_LIFETIME_SECONDS`                | int   | `3600`  | Rotate a connection older than this (a worker's own included, while idle; `none` = off)                           |
| `DB_OFFLOAD_WORKERS`               | int   | `0`     | Max concurrent DB round-trips offloaded off a multiplexing loop (0 = auto min(cpu,8)); folded into the pool budget |

`POOL_SIZE` bounds how many connections a process may hold; `POOL_MIN_SIZE`
decides how many exist the moment startup finishes. The pool fills the rest one
slot at a time, from the acquire that finds the free-list empty, so a process
never holds more backends than its concurrency reached.

Left at 0, the size is DERIVED rather than auto-tuned by the native layer:
`resolve_thread_count().resolved` worker threads, plus 8 of headroom, plus the
off-loop executor's slots, never below 32. One equation
(`capacity.resolve_pool_size`, reached through `database.resolve_pool_capacity`)
answers it for the pool that is created, the Django integration bridge, and the
`hyper doctor` checks that grade it, so all three quote the same number.
`db.capacity.reason` says how it was reached.

Keeping the eager count small is what stops simultaneous process starts from
storming PostgreSQL: the postmaster accepts every socket immediately and then
forks backends serially, so N processes each opening a whole pool ask for
`N × POOL_SIZE` forks in one instant and the connections at the back of that
queue can miss `CONNECT_TIMEOUT_MS` entirely. Raise `POOL_MIN_SIZE` when the first
requests after a deploy must not pay a handshake — the cost is paid at start-up,
by every process, at the same time.

## Native HTTP Server

| Setting              | Type | Default            | Description                                                                                        |
| -------------------- | ---- | ------------------ | -------------------------------------------------------------------------------------------------- |
| `THREAD_POOL_SIZE`   | int  | `24`               | Worker threads. Left at the default the pool auto-sizes from usable cores (see below)              |
| `CPU_BUDGET`         | str  | `""`               | How much of the machine the auto-sizer may use: a count (`8`), a fraction (`0.5`) or `50%`         |
| `THREAD_STACK_SIZE`  | int  | `0`                | Per-worker stack in bytes. `0` = the native default (16 MB); floor 256 KiB                         |
| `HTTP_SERVER_MODEL`  | str  | `reactor`          | `reactor` (idle keep-alives and partial requests park on kqueue/epoll; the only model for public-facing deploys) or `threaded` (one worker pinned per connection — lowest latency, TRUSTED CLIENTS ONLY: a slow client holds its thread) |
| `HTTP_REACTOR_COUNT` | int  | `0`                | Reactor groups. `0` = auto (one per ~32 workers), max 64. Ignored in threaded mode                 |
| `HTTP_MAX_PENDING`   | int  | `0`                | Threaded-mode load-shed cap. `0` = auto (`THREAD_POOL_SIZE × 8`); `none` = no limit, never shed      |
| `LISTEN_BACKLOG`     | int  | `4096`             | `listen()` accept-queue depth. The kernel clamps it to somaxconn                                   |
| `SEND_TIMEOUT_MS`    | int  | `30000`            | `SO_SNDTIMEO` for slow readers. `0` = the kernel default (unbounded)                               |
| `IDLE_TIMEOUT_MS`    | int \| None | `30000`     | Idle-connection reaping + the slowloris receive timeout. `none` = neither; `0` is refused            |
| `TCP_NODELAY`        | bool | `True`             | Disable Nagle on accepted connections                                                              |
| `JSON_MAX_DEPTH`     | int  | `1000`             | Maximum nesting the native JSON parser accepts, max 10000                                          |
| `WS_SEND_HIGH_WATER` | int  | `8388608` (8 MB)   | Per-connection outbound WebSocket backlog before whole messages are shed                           |
| `MAX_BODY_SIZE`      | int  | `10485760` (10 MB) | Largest request body buffered in memory. Must be positive                                          |

### Worker pool sizing

`THREAD_POOL_SIZE` left at its default means **auto**: the server sizes the pool
from the machine's usable cores (affinity-aware, so a container pinned to 4 of
128 host cores gets 4), clamped to `[24, 512]`. Set it explicitly and that value
is used verbatim, clamped only by the hard ceiling of `4096`. The declared
setting bounds and the native bounds are the same numbers — `hyperdjango.capacity`
mirrors the native sizer and `conf.py` re-exports it, and `hyper doctor
--category config` fails if they ever drift apart.

`THREAD_POOL_SIZE` is therefore **what you asked for**, and it is not always
what runs. The number that runs is resolved once, by
`hyperdjango.conf.resolve_thread_count()`, which returns the resolved count
alongside the request and the rule that produced it; the settings→native bridge
starts the server with exactly that number and publishes it as
`HYPER_THREAD_POOL_SIZE`, and every consumer sized against the server — the
database pool default, the WebSocket admission cap, the shard arrays, the
fallback WebSocket executor, the span-ring sizing, the generated systemd units
and the doctor — reads the same function. The server logs it at startup:

```
24 worker thread(s) — auto from 10 usable core(s), budget 10, raised to the floor of 24
```

A generated systemd unit pins `HYPER_THREAD_POOL_SIZE` only when you pinned it.
An auto-sized deployment carries no pin, so the unit sizes itself on the host it
is installed on rather than on the machine that generated it.

The database pool must hold at least one connection per worker: the native
driver pins one connection per worker thread for the process lifetime, so a pool
smaller than the worker count deadlocks the excess workers. Left at 0,
`POOL_SIZE` is derived from that same resolved worker count with headroom on
top, and the same doctor category checks it.

A worker count is a ceiling, not a promise. If the host cannot give the process
every thread it asked for, the server starts on the ones it got and says so
(`only N of M requested worker threads could be started`) instead of aborting.
`_server_pool_stats()` reports `requested_threads` and `started_threads`.

### `MAX_BODY_SIZE` means one thing on both paths

`MAX_BODY_SIZE` is the largest request body held in memory. Above it, the ASGI
path rejects with `413` and the native server switches the request into streaming
mode (`request.stream()`); see `docs/uploads.md` for the three upload modes.

**Zero is rejected.** It used to mean two different things: the ASGI path read it
as "never reject a body", while the native server ignored it entirely and quietly
kept its own 10 MB threshold — the same configuration produced two different
servers. Nor can the native path express "unlimited": it uses this number to
decide when a body stops being buffered and starts streaming, and a buffering
threshold with no ceiling is an out-of-memory vector. To accept very large
uploads, set a large `MAX_BODY_SIZE` (ASGI) or leave it low and read the body
through `request.stream()` (native) — not `0`.

### Upload mode thresholds

`MAX_BODY_SIZE` decides when a body stops being buffered; these three decide what
happens to it afterwards. Full behaviour in [uploads.md](uploads.md).

| Setting                       | Type | Default            | Description                                                                     |
| ----------------------------- | ---- | ------------------ | ------------------------------------------------------------------------------- |
| `FILE_UPLOAD_MAX_MEMORY_SIZE` | int  | `2621440` (2.5 MB) | Per-file threshold: a smaller file stays in memory, a larger one spills to disk |
| `FILE_UPLOAD_MAX_SIZE`        | int  | `none`             | Maximum size of one uploaded file in bytes. `none` = no limit (0 refused)       |
| `STREAM_BODY_CHUNK_SIZE`      | int  | `262144` (256 KB)  | Chunk size for `request.stream()` and `UploadedFile.chunks()`                   |
| `REQUEST_BODY_MIN_RATE`       | int  | `1024` (B/s)       | Floor a body streamed past `MAX_BODY_SIZE` must keep after the grace; slower → 408. 0 = no floor. Bodies within `MAX_BODY_SIZE` wait on the reactor and hold no worker |
| `REQUEST_BODY_MIN_RATE_GRACE_MS` | int | `5000` (ms)      | Grace before the floor applies                                                  |

What an upload may be (its extensions, stored type and size) is not a setting:
it is the `UploadPolicy` the handler, form field or serializer field declares
(see [uploads.md](uploads.md)). There is no global upload size or extension
allowlist for a storage to apply behind it.

### Where uploads are stored

`storage.default_storage()` builds the storage these name. Resolve it where the
storage is held (a module constant, `Meta.file_storage`), not per request.

| Setting                | Type | Default        | Description                                                                          |
| ---------------------- | ---- | -------------- | ------------------------------------------------------------------------------------ |
| `DEFAULT_FILE_STORAGE` | str  | `"filesystem"` | Backend: `filesystem`, `memory`, or a name added with `register_storage_backend`     |
| `MEDIA_ROOT`           | str  | `""`           | Filesystem backend root; empty = `uploads` under the working directory               |
| `MEDIA_URL`            | str  | `"/media/"`    | Prefix `Storage.url()` puts on a stored name                                         |

### How a setting reaches the native server

Every knob above is a declared setting, so it resolves the same way everything
else does — Django setting, then `HYPER_*` environment variable or `.env`, then
`DEFAULTS` — and is bounds-checked at startup: a value outside its declared
range is named in the refusal instead of being silently clamped inside Zig.

The native server has no channel into a running Python settings system, so the
bridge (`app._export_native_config`) publishes twelve of them into the
environment at server start — eleven unconditionally and `HTTP_MAX_PENDING`
only when it is not auto (`0`), because the native reader reads auto as the
variable's absence; `none` (never shed) travels as the reader's `0` — and the Zig side resolves them on one
single-threaded pass before any worker exists. `MAX_BODY_SIZE` does not travel
that way: it is handed to the server as a constructor argument, so a
`HyperApp(max_body_size=...)` override reaches the native path too. The
WebSocket protocol limits and the multipart caps go through direct native
calls rather than the environment. That means a `HYPER_*` variable still works, but it
arrives through `get_setting` like every other source rather than in parallel
with it. The bridge covered five of the fourteen knobs for a while, which made
the tier ordering above untrue for the other nine: they could only be set by
environment variable, and the doctor — reading the settings — reported values
the server did not have.

`_native_config_snapshot()` reads the resolved record back, so `hyper doctor
--category build` reports what the server **holds** and fails when a knob does
not match the setting that configured it. Against a process with no server
running the check skips, because until a server starts the native layer is on
its compiled-in defaults and there is nothing to read back.

Numeric values are parsed strictly on the native side: a plain run of ASCII
decimal digits, no leading `+`, no `_` separators, no surrounding whitespace. A
value the parser cannot use is reported at startup and the default applies,
rather than being silently discarded (which is how `HYPER_THREAD_POOL_SIZE="1_0"`
used to quietly mean 10).

### Declared bounds are enforced on every tier

A setting's `min_value` / `max_value` are one rule (`conf.range_refusal`), asked
by every tier that can produce a value — including `HYPER_*` environment
variables and `.env`, which for a long time had only their TYPE coerced. An
out-of-range value is refused by name on the way into the override cache, once
per process, and the setting falls back to its default:

```
Ignoring out-of-range env setting HYPER_MAX_BODY_SIZE: value 0 is below minimum 1 (using the default)
```

That is the same shape as the existing refusal for a value that will not coerce
at all. The check happens when the overrides are loaded, never inside
`get_setting`, which is a per-request hot path.

## Garbage collection

The free-threaded collector is not generational: every automatic collection is
a stop-the-world scan of the whole tracked heap, and a booted application's
heap is mostly objects that live for the process. Once a serving process has
booted (the native server, or the ASGI lifespan), `hyperdjango.gcpolicy`
collects once and `gc.freeze()`s the heap, so later collections skip those
objects. It happens once per process, never under TestClient or an in-process
`startup()`.

| Setting | Default | |
| --- | --- | --- |
| `GC_FREEZE_AFTER_BOOT` | `True` | Freeze the booted heap out of later collections |
| `WORKER_WARMUP` | `True` | Each native worker builds its event loop and takes its pinned database connection before the server accepts (see docs/server.md, Startup sequence) |

Measured on 3.15.0rc3: `services/bookstore_api` booted holds 139,492 tracked
objects, and a full collection's median pause went from 11.65 ms to 3.03 ms
frozen. Under wrk (one pair on a shared host), the p99 of the database-backed
bookstore endpoints moved from 17–18 ms to 9–11 ms; throughput is unchanged.

Every collection is counted and timed — `hyperdjango_gc_collections_total`,
`hyperdjango_gc_pause_seconds` (histogram), `hyperdjango_gc_frozen_objects` —
so a serving process's pauses are read off its own scrape.

## Graceful shutdown

| Setting                  | Type | Default | Description                                                     |
| ------------------------ | ---- | ------- | --------------------------------------------------------------- |
| `SHUTDOWN_HOOK_BUDGET_SECONDS` | int  | `15`    | Seconds the Python teardown gets after the native drain returns |

Shutdown has two halves. The native server drains in-flight requests for its own
30-second window (compiled into the native server and mirrored as
`conf.NATIVE_DRAIN_TIMEOUT_S`). Only when that returns does the
Python half run: `@app.on_shutdown` hooks, the background-subsystem drain, then
every pool disconnect.

So a service manager's stop timeout has to cover both. `hyper systemd install`
and `hyper service install` derive `TimeoutStopSec` from
`conf.resolve_shutdown_budget()` — the drain window plus
`SHUTDOWN_HOOK_BUDGET_SECONDS`, 45 seconds by default. Both generators used to emit
the drain window itself, so systemd sent SIGKILL at the exact moment the drain
gave up: on a deployment whose requests actually used the whole window, no
`on_shutdown` hook ran and no pool disconnected. Raise
`SHUTDOWN_HOOK_BUDGET_SECONDS` if your hooks need longer and regenerate the unit —
never hand-edit the generated `TimeoutStopSec`, which the next install
overwrites. Container orchestrators want the same total in
`terminationGracePeriodSeconds`.

## Native WebSocket

These were compiled-in constants until the settings→native bridge started
pushing them in at startup; they now follow settings like everything else.

| Setting               | Type | Default            | Description                                                                            |
| --------------------- | ---- | ------------------ | -------------------------------------------------------------------------------------- |
| `WS_MAX_MESSAGE_SIZE` | int  | `16777216` (16 MB) | Largest message accepted, measured after fragment reassembly                           |
| `WS_PING_INTERVAL_SECONDS`    | int  | `30`               | Seconds between server-initiated pings. `None` disables keepalive pings                |
| `WS_PONG_TIMEOUT_SECONDS`     | int  | `120`              | Seconds without a pong before the peer is dropped. Keep it well above WS_PING_INTERVAL_SECONDS |

## LiveQuery

| Setting                                      | Type | Default | Description                                                                                                                             |
| -------------------------------------------- | ---- | ------- | --------------------------------------------------------------------------------------------------------------------------------------- |
| `LIVEQUERY_MAX_SUBSCRIPTIONS_PER_CONNECTION` | int  | `64`    | Subscriptions one `LiveQuery.connection()` (one client) may hold at once; one more raises `LiveSubscriptionLimitError` naming this setting |

## Channels

| Setting             | Type | Default | Description                                                                                                                                                                                                                                  |
| ------------------- | ---- | ------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `CHANNELS_MAX_LIVE` | int  | `65536` | Channels one channel layer holds live at once (a subscriber or a present user, or `retain=True`). The subscribe or join that would make one more live raises `ChannelLimitError` naming this setting; a channel is released when it empties. The same bound applies separately to live groups (a group with a member), and a `PgChannelLayer` LISTENs once per live channel, so it also bounds the listener's LISTEN list |
