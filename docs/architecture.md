# Architecture Overview

HyperDjango is a Django-inspired web framework with native Zig acceleration. This
document maps the module structure, data flow, and extension points.

## System Architecture

```
                          ┌──────────────────────────────────┐
                          │       Python Application         │
                          │  HyperApp, Models, Views, Auth   │
                          └──────────┬───────────────────────┘
                                     │
                          ┌──────────▼───────────────────────┐
                          │     HyperDjango Framework        │
                          │  ORM, REST, Forms, Admin, Auth   │
                          │  Middleware, Templates, Jobs     │
                          └──────────┬───────────────────────┘
                                     │ C FFI (PyMethodDef)
                          ┌──────────▼───────────────────────┐
                          │  _hyperdjango_native.so (Zig)    │
                          │  HTTP Server  │  pg.zig Driver   │
                          │  JSON (SIMD)  │  Multipart       │
                          │  Router       │  Validator       │
                          │  Templates    │  String Ops      │
                          └──────────┬───────────────────────┘
                                     │
                          ┌──────────▼───────────────────────┐
                          │    OS / Network / PostgreSQL     │
                          └──────────────────────────────────┘
```

## Request Lifecycle

```
TCP socket (Zig epoll/kqueue)
  │
  ▼
Parse HTTP request (Zig — headers, method, path)
  │
  ├─ Route resolve (Zig radix trie, ~500ns)
  │
  ├─ Pre-GIL validation (Zig — JSON schema, field types)
  │
  ├─ Multipart detection + pre-parse (Zig — boundary extraction)
  │
  ├─ Body handling decision:
  │   ├─ Small body (< MAX_BODY_SIZE): buffer in memory, pass as PyBytes
  │   └─ Large body (>= MAX_BODY_SIZE): streaming mode (ThreadLocal socket state)
  │
  ▼
Attach Python thread state (free-threaded 3.15t — no GIL)
  │
  ▼
Python middleware chain (CORS → Security → RateLimit → Timing → Auth → ...)
  │
  ▼
Route handler (async def)
  │
  ├─ request.json() / request.form() / request.files() / request.stream()
  ├─ ORM queries via pg.zig (prepared stmts, connection pool)
  ├─ Template rendering (Zig compiled engine)
  │
  ▼
Response (JSON / HTML / redirect / SSE / file / stream)
  │
  ▼
Zig HTTP response writer → TCP socket
```

## Module Dependency Map

### Core Layer (zero dependencies within framework)

| Module        | Purpose                                                          |
| ------------- | ---------------------------------------------------------------- |
| `conf.py`     | Settings with 4-tier resolution (Django → env → .env → DEFAULTS) |
| `response.py` | Response.json/html/text/redirect/stream/sse/file                 |
| `request.py`  | Request with lazy JSON/form/cookie/files parsing                 |

### ORM Layer (depends on: core, pg.zig)

| Module           | Purpose                                              |
| ---------------- | ---------------------------------------------------- |
| `models.py`      | Model base class, Field, Meta, QuerySet, save/delete |
| `where.py`       | WhereNode — composable WHERE clause tree             |
| `query.py`       | QuerySet — compiled SQL cache, 520K qps              |
| `lookups.py`     | Built-in lookups and transforms + custom registration |
| `expressions.py` | F, Q, Value, Count, Sum, Avg, Case/When, Subquery    |
| `database.py`    | Connection pool, transactions, atomic(), on_commit() |

### Web Layer (depends on: core, ORM)

| Module                     | Purpose                                                       |
| -------------------------- | ------------------------------------------------------------- |
| `app.py`                   | HyperApp — routes, middleware, tasks, listen, native server   |
| `router.py`                | Radix trie router with `{param:type}` syntax                  |
| `standalone_middleware.py` | CORS, Security, RateLimit, Timing, CSRF, Compression, Version |
| `templating.py`            | Jinja2 integration with Zig-compiled engine                   |
| `staticfiles.py`           | Static files finder, manifest, collectstatic, dev `?v=hash`   |
| `versioning.py`            | AppVersion, cache busting, HTMX mismatch detection            |

### Auth Layer (depends on: core, ORM)

| Module                | Purpose                                        |
| --------------------- | ---------------------------------------------- |
| `auth/sessions.py`    | SessionAuth — signed cookies via TokenEngine   |
| `auth/user.py`        | User model, SessionUser wrapper, AnonymousUser |
| `auth/oauth2.py`      | OAuth2 providers (Google, GitHub, Auth0)       |
| `auth/permissions.py` | Hierarchical RBAC with CTE role inheritance    |

### API Layer (depends on: core, ORM, web, auth)

| Module           | Purpose                                                       |
| ---------------- | ------------------------------------------------------------- |
| `rest.py`        | ModelViewSet, serializers, pagination, permissions, throttles |
| `serializers.py` | Read/write shapes, nested, computed fields, validation        |
| `openapi.py`     | OpenAPI 3.1 + Swagger UI + `@api_input`/`@api_output`         |

### Admin (depends on: core, ORM, web, auth)

| Module               | Purpose                                      |
| -------------------- | -------------------------------------------- |
| `admin/__init__.py`  | HyperAdmin — auto-CRUD, RBAC management UI   |
| `admin/fields.py`    | AdminField, Fieldset, Action, InlineConfig   |
| `admin/templates.py` | All HTML templates including RBAC management |

### Infrastructure (depends on: core)

| Module         | Purpose                                                       |
| -------------- | ------------------------------------------------------------- |
| `tasks.py`     | In-process task queue (@task, .delay(), priority, retry) — not persistent; durable work is the job engine below |
| `cache.py`     | LocMemCache (CLOCK) + DatabaseCache (PostgreSQL UNLOGGED)     |
| `ratelimit.py` | InMemory + PostgreSQL UNLOGGED rate limiting                  |
| `signing.py`   | TokenEngine — HMAC-signed tokens with key rotation            |
| `channels.py`  | WebSocket pub/sub with InMemory + PgChannelLayer              |
| `realtime.py`  | Room, LiveQuery, ConnectionManager                            |
| `notifications.py` | Inbox, preferences, `notify()` fan-out (in-app/realtime/email) |

### Telemetry (depends on: core)

| Module                    | Purpose                                     |
| ------------------------- | ------------------------------------------- |
| `telemetry/metrics.py`    | Counter, Gauge, Histogram with Vec variants |
| `telemetry/tracing.py`    | Tracer, Span, SpanContext                   |
| `telemetry/middleware.py` | TelemetryMiddleware + drain worker          |
| `telemetry/sinks/`        | Prometheus, Stdout, InMemory sinks          |

### Zig Native Extension

| Module                 | Purpose                                                           |
| ---------------------- | ----------------------------------------------------------------- |
| `server.zig`           | HTTP server, request parsing, streaming body, graceful shutdown   |
| `router.zig`           | Radix trie router                                                 |
| `router_bridge.zig`    | C API exposing radix trie router to Python                        |
| `db.zig`               | pg.zig PostgreSQL driver + COPY + LISTEN/NOTIFY                   |
| `json_parser.zig`      | SIMD JSON parser (model_dump(), **dict**, bigint)                 |
| `multipart.zig`        | Zero-copy multipart form parser                                   |
| `model_validator.zig`  | Native model validation (compile specs, init, validate)           |
| `batch_validator.zig`  | SIMD batch validation (51M ints/sec)                              |
| `dhi_validator.zig`    | Pre-GIL JSON schema validation for request bodies                 |
| `string_ops.zig`       | SIMD html_escape, url_encode/decode, xor_bytes                    |
| `websocket_server.zig` | RFC 6455 WebSocket with SIMD XOR unmask                           |
| `template_engine.zig`  | Jinja2-compatible compiled template engine with native filters    |
| `where_compiler.zig`   | WhereNode FNV-1a cache key + SQL compile acceleration             |
| `guard_eval.zig`       | HyperGuard bytecode evaluator — sub-50ns permission checks        |
| `hashring.zig`         | Consistent hash ring (ketama-compatible, SIMD scan, 3x uhashring) |
| `metrics_py.zig`       | Runtime-dynamic metric registry for Python FFI                    |
| `response.zig`         | Native HTTP response builder                                      |
| `static_helpers.zig`   | Native static file hashing (MD5) and gzip compression             |
| `file_watcher.zig`     | kqueue (macOS) / inotify (Linux) native file watcher              |
| `log_helpers.zig`      | Native logging helpers (ISO timestamp, basename, module name)     |
| `profiler.zig`         | Nanosecond precision timing primitives                            |
| `py.zig`               | Python C-API wrappers and type re-exports                         |
| `main.zig`             | C extension entry — 55+ PyMethodDef functions                     |

### Durable work (depends on: core, ORM)

| Module | Purpose |
| ------ | ------- |
| `jobs/queue.py` | `JobQueue` — enqueue (rides the caller's transaction), `schedule`, `on_idle`, `install(app)` |
| `jobs/embed.py`, `jobs/fleet.py` | the worker fleet inside an application process (`EmbeddedWorkers`), or as `hyper jobs worker` |
| `jobs/housekeeping.py`, `jobs/scheduler.py`, `jobs/monitor.py` | the scheduler and monitor: one housekeeping thread per database per process, or their own processes |
| `jobs/sql/` | the claim (`jorb_claim`), the history trail and the circuit outcome, as SQL functions in the database |
| `deadlines.py` | the deadline ledger — (kind, subject, seq) rows fired once at `due_at` by `DeadlineSweeper` |
| `outcalls.py`, `messaging.py`, `webhooks.py`, `changefeed.py` | outbound HTTP calls, message delivery, webhook delivery and the change feed, each as job classes on a `JobQueue` |
| `listen.py` | the process's one multiplexed LISTEN connection per database (channel layers, wake-ups) |

## Durable Work

Everything that must happen after a request — and survive a restart, a crash
or a deploy — is a row in PostgreSQL written in the request's own transaction,
and a worker that claims it later:

```
request handler
  │  BEGIN
  ├─ business writes (orders, incidents, …)
  ├─ JobQueue.enqueue(ChargeOrder, …)        → jorb row (state queued)
  ├─ deadlines.schedule("sla.breach", …)     → deadline row (due_at)
  │  COMMIT  ── both rows exist, or neither does
  ▼
worker thread (in the web process, or `hyper jobs worker`)
  ├─ claim: one SQL function, FOR UPDATE SKIP LOCKED   → state running
  ├─ run the job class's task (outcalls, messaging, webhooks are job classes too)
  └─ finish / retry with backoff / dead-letter          → jorb_history row per transition

housekeeping thread (one per database per process, or `hyper jobs scheduler` / `monitor`)
  ├─ scheduler: fire each due schedule — the tick is claimed, so N processes fire it once
  └─ monitor: take back jobs of lost workers (heartbeat lapsed), time out, retention

DeadlineSweeper thread
  └─ run_due: claim due rows FOR UPDATE SKIP LOCKED, run the kind's handler in that transaction
```

- **The claim is in SQL.** The claim is one function in the database
  (`jorb_claim`, `hyperdjango/jobs/sql/`) and each transition is recorded in
  `jorb_history`; a lost worker's claim is recovered by the monitor (counted
  `hyperdjango_jobs_claimed_total{how="reclaimed"}`), and a live worker that
  lost only its connection puts its claim back itself (`how="released"`).
- **One database or two.** The job tables live on the application's database
  unless `JOB_ENGINE_DATABASE_URL` names another; an enqueue riding a transaction on
  a different database than the queue's is refused (`CrossDatabaseEnqueue`).
- **Readiness by name.** An installed queue reports `<queue>`,
  `<queue>.workers` and `<queue>.housekeeping` on `/ready`
  ([Deployment](deployment.md#what-ready-checks)).
- **What is not durable.** `@app.task` (`tasks.py`) is an in-process queue for
  fire-and-forget side effects; [Tasks](tasks.md#which-background-tool) has
  the table of which tool fits which work.

The guide is [Jobs](jobs.md); the engine's reference — architecture, DXE
durable execution, statecharts, scale, operations — is the
[Job Engine Reference](jobs/reference.md).

## Settings Resolution

```
1. Django settings (HYPERDJANGO_*)     ← highest priority
2. Environment variables (HYPER_*)
3. .env file
4. DEFAULTS dict in conf.py            ← lowest priority
```

All settings read via `get_setting()` with two-tier cache. No per-request env reads.
Every setting is declared with validation in `SETTING_DEFINITIONS`.

## Auth Architecture

Two auth paths, both producing the same user interface:

```
SessionAuth path (lightweight):
  Session cookie → TokenEngine verify → Session store lookup
  → SessionUser(_data=dict) → request.user
  Properties: .id, .username, .is_staff, .has_perm()

SessionAuth path (full RBAC, db=):
  Session cookie → Load real User from DB every request
  → User model instance → request.user
  Adds: real DB-backed permissions, role hierarchy, object perms
```

`request.user` is always `SessionUser | User | AnonymousUser | None`.

## Upload Architecture

```
Small body (< MAX_BODY_SIZE, default 10MB):
  Zig reads full body → PyBytes → request.body → parse multipart
  → UploadedFile(memory) if file < FILE_UPLOAD_MAX_MEMORY_SIZE
  → UploadedFile(disk) if file >= FILE_UPLOAD_MAX_MEMORY_SIZE

Large body (>= MAX_BODY_SIZE):
  Zig stores socket + Content-Length in thread-local StreamBodyState
  Python calls request.stream() → _read_body_chunk FFI → yields chunks
  Same Zig worker thread — no cross-thread coordination
```

## Native Build Modes

The Zig extension compiles in three optimize modes, and which one is loaded
decides what a bounds violation does.

| Mode          | `HYPER_NATIVE_BUILD` | Installed file                            | Build                          |
| ------------- | -------------------- | ----------------------------------------- | ------------------------------ |
| `ReleaseFast` | `release` (default)  | `_hyperdjango_native<suffix>`             | `uv run hyper-build` |
| `ReleaseSafe` | `releasesafe`        | `_hyperdjango_native.releasesafe<suffix>` | `uv run hyper-build --safe`    |
| `Debug`       | `debug`              | `_hyperdjango_native.debug<suffix>`       | `uv run hyper-build --debug`   |

ReleaseFast — production — compiles Zig's bounds, overflow and
illegal-behaviour checks out: an index past the end of a fixed buffer writes
whatever it lands on and the process carries on with corrupted memory, so the
failure surfaces later, somewhere else, as something else. ReleaseSafe keeps
those checks at roughly production speed; Debug keeps all of them.

The three coexist. Each non-production mode installs beside the production
extension under a mode-tagged filename rather than over it, and
`hyperdjango/_native_variant.py` installs a meta-path finder that binds
`hyperdjango._hyperdjango_native` to the variant `HYPER_NATIVE_BUILD` names. The
module name callers import never changes; only the file behind it does.
`hyperdjango.native.build_mode` reports the mode of the extension that was
actually loaded, and the artifact name (hence the macOS install name) differs
per mode so no loader can resolve one variant's self-reference to another's
image. A variant that is asked for and has not been built is a hard ImportError
naming the variant, the missing file and the command that produces it — never a
fall back to a mode that happens to be present, which would answer the bounds
question with the build that cannot answer it.

## Native Buffer Bounds

All input is user controlled and can be anything at any time anywhere. Every
byte that reaches the Zig extension came from outside the process — the request
line, a header, a cookie, the query string, a multipart part, a JSON document,
SQL text and its parameters, a row and a column name the database returned,
template source, a template context value, a WebSocket frame, a route pattern,
an env knob, a Python `str` and the length that came with it. None of those
have a length this process chooses.

The rule, stated in `zig/src/bounds.zig` and re-exported as `py.bounds`:

> A buffer written from outside the process is either sized from the input with
> an explicit ceiling — above which the call is **refused**, never truncated —
> or it grows; a fixed stack buffer is allowed only when its bound is provable
> from a constant already enforced upstream, and it says so.

Truncation is the dangerous answer, not the safe one. A response-cache key that
silently loses its tail is two different requests sharing one cached answer; a
header value cut short is a different header than the client sent, and every
decision made downstream is made on the wrong one. Whatever will not fit, the
honest answer is that it does not fit: `server.sendErrorResponse` on the wire
(the unified `{"detail","status"}` body), `py.setValueError` across the FFI.

Two helpers implement it. `bounds.Builder` writes into a caller-owned fixed
buffer and returns `NoSpace` the moment a write would not fit, so a sequence of
appends cannot produce a plausible-looking short string. `bounds.castSize`
fails where `@intCast` would wrap — a length of 2^32 becoming a length of 0
passes every bounds check written after it.

A fixed stack buffer whose bound really is provable (an IPv6 address is at most
45 characters, an HTTP date is exactly 29, a decimal `u64` is at most 20
digits) is correct and stays — but it carries `// bounded: <why the length
cannot exceed N>` in its own function. `scripts/check_native_bounds.py`
enumerates every site in `zig/src/` that does not: fixed arrays, writes into
them, `@intCast`/`@truncate` on parameter-derived values, discarded errors and
`unreachable`, and many-pointer walks. `tests/test_native_bounds_gate.py` holds
the line, and `scripts/native_bounds_allowlist.json` ratchets: a site that is
fixed leaves the list, and a site added without a justification fails the gate
rather than joining it.

Taint in the native scanner crosses call boundaries at every depth: EVERY
parameter of every function is treated as a value some caller chose, and the
exposure walk marks every callee of a reachable function reachable. The Python
scanner follows a request-derived argument ONE call hop into the callee's
parameter (`inherited_taint`), which is what a helper handed the ids a handler
parsed needs — its bound is judged on what it is given, not on what it is named.
That one hop finds sites the direct scan cannot see; the count is in
`--report`, in `--one-hop`, in the allowlist, and in the doctor, and the gate
re-derives it every run. It is reported, not yet refused.

## Bounds Proofs

Both gates accept a `// bounded: <why>` / `# bounded: <why>` comment on sight.
That is deliberate — a person can see a bound a matcher cannot — and it is the
weak joint: a proof that stopped being true reads exactly like one that holds.

`scripts/bounds_proofs.py` counts them and pulls out the constants each one
names. A proof whose prose is an argument about the code ("the branch condition
IS the bound", "@mod by 7 is 0..6") cannot be machine-checked and is counted as
such. A proof that names a CONSTANT makes a claim with a number in it, and
`scripts/test_bounds_proofs.py` drives the platform's real entry points with an
input ONE over that constant, asserting a refusal and never a crash — under
both native builds. A constant no driver reaches is `unverified`: a count in
both scanners' `--report` and `--proofs`, in both allowlists, and in the
doctor's `build/bounds` line beside the zero it qualifies, because an operator
reading "no unbounded sites" should see how much of that still rests on trust.

    uv run python scripts/check_native_bounds.py --proofs
    uv run python scripts/check_python_bounds.py --proofs
    uv run hyper-test bounds_proofs

## Request Bounds

The same principle, one layer up. Python has no fixed buffers to overrun; it
has NUMBERS and SIZES a client picks and that the process then obeys exactly.
`?limit=2147483648` is not a wrong answer — it is a result set this process has
no memory for. `?offset=999999999999` is a scan the planner cannot
short-circuit. `?ordering=id,id,…` ten thousand times is an `ORDER BY` with ten
thousand sort keys. A hundred thousand ids in one `__in` are one statement and
one plan. None of those need a bug; they need only the process doing what it
was asked, with someone else's arithmetic, on behalf of one request.

The rule, stated in `hyperdjango/limits.py`:

> A request-derived number that drives an allocation, a loop, a regex or a
> query plan is checked against a settings-declared ceiling, and a value above
> it is **refused** — naming the parameter, its value and the ceiling — never
> silently clamped.

Clamping is the dangerous answer, not the safe one: it tells the client it got
what it asked for. A page of 100 returned for `?limit=1000000` looks, from the
outside, exactly like a page of 100 returned for `?limit=100`, so a broken
integration and an attack both look like success and neither is ever fixed.

Two helpers implement it. `bounded_int(value, name=, lo=, hi=)` refuses a
non-integer, a boolean, a digit string longer than any declared ceiling could
need (`int()` is quadratic in the digit count, so the length is checked BEFORE
the conversion), and a value outside the range. `bounded_len(items, name=, hi=)`
does the same for a collection that already exists; where it does not exist
yet, bound the count before building it — counting what the ceiling exists to
prevent is the work the ceiling exists to prevent.

This is distinct from a view's own `max_page_size`, which is one endpoint's
policy and CLAMPS: a client asking a small endpoint for 500 rows gets that
endpoint's 100. The `REQUEST_MAX_*` ceilings are the PLATFORM's, are orders of
magnitude larger, and crossing one is not a preference — it is an attack or a
bug, so it is refused.

Three sizes a client picks are deliberately NOT declared here, because each
already has exactly one enforcement point and a second ceiling would be a
number that looks configurable and changes nothing: request-body nesting (the
native JSON parser refuses past its own depth limit before any Python object
exists), query-string and form field counts (`DATA_UPLOAD_MAX_NUMBER_FIELDS`,
passed INTO the parser rather than counted after it), and body bytes
(`MAX_BODY_SIZE`, applied by the server before the body is a Python value).

`scripts/check_python_bounds.py` enumerates every site in `hyperdjango/` where a
request-derived value becomes an `int()`, a query window, a collection as long
as its input, a repeat count, a slice bound or a regex subject, and asks each
for a ceiling it can match to the value — or a `# bounded: <why>` line.

Which of those matter first is COMPUTED, not asserted, exactly as in the native
half. The scanner declares the functions that receive something from outside
the process — dispatch, every handler registered against a router (including
the ones the admin builds inside a factory and registers by argument), every
middleware hook, the REST machinery, `Request`'s own accessors, form and
serializer input, and any function at all that takes a parameter named
`request` — and walks the call graph forward from them. A site inherits the
exposure of the function it sits in: `high` when a request reaches it, `medium`
when only configuration, the CLI or the database's catalogue does (a management
command's `request` is built from `argv`, so those files are capped there), and
`low` when nothing outside the process reaches it at all.

A `high` site may NOT be allowlisted: it is fixed, or it carries the
justification naming the constant that already bounds it.
`tests/test_python_bounds_gate.py` holds that line,
`scripts/python_bounds_allowlist.json` ratchets exactly as the native one does,
and one `hyper doctor` build check reports both halves' high counts, so the
inventory is visible without anyone remembering either command.
`uv run python scripts/check_python_bounds.py --report` renders it by file,
category and exposure.

## Bundled Services

The bundled services in `services/` are declared in one registry,
`hyperdjango/services_registry.py`; the table of every one — port, what it
needs, what it demonstrates — is generated from it in
[Clone and Run a Service](running-services.md#the-services), and
`uv run hyper service list` prints the same facts. Each service is a package
with `app.py`, its E2E tests in `scripts/test_e2e_<name>*.py`, and (when it owns
tables) a `seed.py`.
