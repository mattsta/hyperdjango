# Doctor checks

`hyper doctor` is the platform's one diagnostic framework: every check it runs
is a function registered under a category, and every result is PASS, WARN,
FAIL or SKIP with a message and a hint naming the remedy. This page lists every
check the platform registers — what it reads and what its WARN or FAIL means —
generated from the same registry `hyper doctor --list` reads, so it cannot
drift from what a run does.

## Running it

```bash
uv run hyper doctor                          # every category
uv run hyper doctor --category security      # one category
uv run hyper doctor --no-db                  # skip the database checks
uv run hyper doctor --json                   # machine-readable, for CI
uv run hyper doctor --app services.hyperpager.app:app   # with an application's own checks and settings
uv run hyper doctor --category jobs --opt jobs.max_depth=50000   # a declared check option
uv run hyper doctor --list                   # what each check answers, without running any
uv run hyper doctor --list --json            # the same, with each check's full description
```

The exit status is non-zero when any check FAILs, so a deploy pipeline can gate
on `hyper doctor --ci`. `--app` matters for the checks that read what an
application configures: with it the run sees the settings and secrets the
application's import loads, and runs the checks it registered with
`@app.doctor_check`. Without it those checks answer for the bare platform.

Writing your own checks — `@doctor_check(category, name)`, declared options
(`doctor_option`), plugin packages through the `hyperdjango.doctor` entry-point
group, and application checks — is covered in
[CLI Commands → hyper doctor](cli.md#hyper-doctor). Checks a plugin package or
an application registers are not listed below; `hyper doctor --list --app …`
lists them beside the platform's.

## Reading a result

- **PASS** — the check found what it asks for.
- **WARN** — the process works, but not as a deployment should run (a debug
  build, a setting left at a development default, a backlog growing).
- **FAIL** — something is broken or unsafe now; the hint names what to change.
- **SKIP** — the check does not apply (no database with `--no-db`, a subsystem
  the application does not use).

Several checks answer the question "what must change before a second process
runs": `config/process_local_authorities` names every authority that is still
per-process. [Running several processes](production-scaling.md#running-several-processes)
walks through that list.

## Every check

<!-- BEGIN generated doctor checks -->
<!-- regenerate: uv run python scripts/gen_doctor_reference.py --write -->

Categories, in run order: [`build`](#category-build), [`python`](#category-python), [`database`](#category-database), [`perf`](#category-perf), [`config`](#category-config), [`filesystem`](#category-filesystem), [`security`](#category-security), [`observability`](#category-observability), [`orgs`](#category-orgs), [`billing`](#category-billing), [`messaging`](#category-messaging), [`deadlines`](#category-deadlines), [`changefeed`](#category-changefeed), [`jobs`](#category-jobs), [`outcalls`](#category-outcalls), [`webhooks`](#category-webhooks).

### `build` { #category-build }

#### `build/native_extension`

The native extension this process loaded: its file, the TLS library the database driver is linked against, the target it was compiled for (CPU level and, on macOS, the release it states as its minimum, from the record the binary carries), and whether this host's CPU runs that level.

FAIL when the extension is compiled for x86-64-v3 and this host lacks a
v3 feature (AVX2, FMA, BMI1/2, F16C, MOVBE, LZCNT): its first such
instruction is an illegal-instruction crash. `--json` carries the target
in `detail` and the CPU model as `metric_value`.

<small>Defined in `hyperdjango.doctor._checks_build`.</small>

#### `build/build_mode`

Which optimisation mode the loaded extension was built in. WARN for a Debug or other non-release build: correct, but far slower than the ReleaseFast/ReleaseSafe a deployment serves with.

<small>Defined in `hyperdjango.doctor._checks_build`.</small>

#### `build/last_suite_build`

Which native build the suite was last run in full against.

ReleaseFast compiles Zig's bounds, overflow and illegal-behaviour checks
out, so a green full suite under it is silent about every one of them — an
index past the end of a fixed buffer writes what it lands on and the run
still passes. That is not a reason to stop running the production build; it
is a reason for the mode to be part of the record rather than an assumption,
so "the suite passes" can be read as the narrower claim it is.

<small>Defined in `hyperdjango.doctor._checks_build`.</small>

#### `build/bounds`

How much of the platform a request can still reach unbounded.

All input is user controlled and can be anything at any time anywhere. In
the native layer that means a fixed buffer sized for the input a function
expected, one request away from being written past. In Python it means a
number a client chose — a limit, an offset, a count, a term — that the
process then obeys. Both scanners inventory their half ranked by whether a
request can reach the site, and this reports both, so the count surfaces
without anyone having to remember either command — which is the difference
between an audit and a habit.

<small>Defined in `hyperdjango.doctor._checks_build`.</small>

#### `build/lifetime`

Do the two lifetime primitives still work on THIS build, right now.

Both are single native calls whose whole value is a property of the running
interpreter — that pinning an object stops it being reference counted, and
that a thread slot is the calling thread's own. A build that loaded, that
passes every other check in this category, and that silently fails either of
those is the worst shape this platform can be in: every per-request path
built on them stays correct and none of them scales, so nothing fails and
only a throughput graph eventually says so.

This therefore RUNS the primitives rather than inspecting them. It pins a
fresh object and asks whether it is pinned, and it round-trips an object
through a thread slot — the two facts everything above them rests on,
checked at the moment somebody is asking what is wrong.

<small>Defined in `hyperdjango.doctor._checks_build`.</small>

#### `build/abi_match`

Whether the extension's file is built for this interpreter's ABI (its extension suffix). FAIL on a mismatch: rebuild with `uv run hyper-build`.

<small>Defined in `hyperdjango.doctor._checks_build`.</small>

#### `build/zig_version`

Which Zig `hyper-build` would build with, measured against the floor `zig/build.zig.zon` states — or why there is none.

The compiler is resolved exactly as the build resolves it
(`_zig_toolchain.resolve_zig`: HYPER_ZIG, PATH, the repo-local toolchains,
~/.zig). A binary that does not run, or reports a version below the floor,
is no compiler: reporting it as healthy is a broken toolchain called
healthy in the category whose whole subject is build health. Without the
`zig/` source tree (an installed wheel) there is nothing to build, so the
check skips.

<small>Defined in `hyperdjango.doctor._checks_build`.</small>

#### `build/native_config`

Report the configuration the native layer holds, not the one Python sent.

Every knob the Zig side reads is published by the settings->native bridge,
so a value set in Django settings reaches the server. This is the read-back
half: without it a doctor run could only repeat the settings it had just
read, which is exactly how nine knobs stayed unexported for as long as they
did while being reported as the running configuration.

<small>Defined in `hyperdjango.doctor._checks_build`.</small>

### `python` { #category-python }

#### `python/python_version`

The interpreter's version. FAIL below 3.15: the platform requires CPython 3.15 (free-threaded).

<small>Defined in `hyperdjango.doctor._checks_python`.</small>

#### `python/free_threaded`

Whether the GIL is disabled in this process (with --app, after loading the application). FAIL when it is enabled: every thread serializes -- a C extension that does not declare free-threading support re-enables it.

<small>Defined in `hyperdjango.doctor._checks_python`.</small>

#### `python/jit`

Whether CPython's experimental JIT is built in and on in this process.

The JIT has not been measured on this platform's free-threaded build (the
pinned interpreter does not include it), so a process running with it on
is running a configuration nobody has measured — said, not refused.

<small>Defined in `hyperdjango.doctor._checks_python`.</small>

#### `python/required_packages`

Whether the packages the platform cannot run without are importable (argon2 for password hashing). FAIL naming what is missing.

<small>Defined in `hyperdjango.doctor._checks_python`.</small>

#### `python/optional_packages`

Which optional integrations are importable (Django ORM bridge, Jinja2). Informational: always PASS.

<small>Defined in `hyperdjango.doctor._checks_python`.</small>

### `database` { #category-database }

#### `database/db_connect`

Whether the run's database answers: a pool opened with the deployment's CONNECT_TIMEOUT_MS (a failover list shares it among its hosts) and `SELECT 1`, the latency reported. FAIL with the driver's reason, redacted; the other database checks SKIP without it.

<small>Defined in `hyperdjango.doctor._checks_database`.</small>

#### `database/connection_security`

How the doctor's own session reached the server, from the server's side: TLS (version, cipher) per `pg_stat_ssl`, GSSAPI encryption and authentication per `pg_stat_gssapi`, the address it reached, and whether that server is in recovery (`pg_is_in_recovery()`: a standby, where every write fails).

WARN for a session to a non-local server that is neither TLS- nor
GSS-encrypted (the password exchange and every row cross the network in
clear text: set `sslmode` or `gssencmode`), and for a server in
recovery (`target_session_attrs=read-write` makes the driver skip
one).

<small>Defined in `hyperdjango.doctor._checks_database`.</small>

#### `database/pg_version`

The server's PostgreSQL version, graded against the versions the platform supports.

<small>Defined in `hyperdjango.doctor._checks_database`.</small>

#### `database/pool_stats`

The doctor's own pool's counters (total, available, in use). WARN when no connection is available.

<small>Defined in `hyperdjango.doctor._checks_database`.</small>

#### `database/stmt_cache`

The prepared-statement cache's hit rate in this process. WARN below 50 % after 100 lookups: statements are being re-parsed.

<small>Defined in `hyperdjango.doctor._checks_database`.</small>

#### `database/extensions`

Check every extension declared in db_extensions.REGISTRY.

Replaces the old pgvector-only check — driven by the same registry
that `hyper db extensions ensure` and CI use, so adding a new
feature-required extension automatically gets a doctor check.

<small>Defined in `hyperdjango.doctor._checks_database`.</small>

#### `database/query_latency`

The median round trip of five `SELECT 1`s. WARN at 10 ms or more: the network or the server is slow.

<small>Defined in `hyperdjango.doctor._checks_database`.</small>

#### `database/rbac_schema`

Report RBAC tables that predate the current model definitions.

`ensure_rbac_tables` repairs this drift when it runs, but the first thing
an upgraded deployment usually does is a seed or a permission grant, and a
table missing a column fails that write with `column "..." does not
exist` and no indication of why. Naming the table and the columns here —
from the same additive diff the repair uses — turns that into something an
operator reads before the failure rather than after it.

<small>Defined in `hyperdjango.doctor._checks_database`.</small>

#### `database/unlogged_sequences`

Every sequence an UNLOGGED table owns is LOGGED. One that is not was created before that rule (or by hand): if it reached a standby through WAL, the standby comes back from a promotion with the sequence zero-filled and every insert into its table refused -- sessions, caches, rate limits, the security log (hyperdjango.unlogged_sequences).

<small>Defined in `hyperdjango.doctor._checks_database`.</small>

#### `database/app_tables`

Every table the loaded application's own models declare exists.

An application served before `hyper setup` created its tables boots and
then fails every request that reads one ("relation does not exist"). Bundled
services each guarded against it with a startup hook of their own that
counted rows, caught the error and logged "run hyper setup" — a probe per
service, kept by copy, which let the service boot regardless. The question
is the doctor's: with `--app`, the models registered from the
application's package (`ctx.app_package`) are the application's, and a
table one declares that the database does not hold is a FAIL naming it.
The platform's own models are left to the checks of the subsystems that own
them (`rbac_schema`, the organization checks) — an application that does
not use metering has no metering tables, and is not missing them.

<small>Defined in `hyperdjango.doctor._checks_database`.</small>

#### `database/schema_drift`

Every table whose live shape is not its model's, and what repair would do.

`hyper setup` and the subsystems' `ensure_*_tables` repair a table to
its model at startup — converting column types, tightening nullability,
adding and rebuilding unique constraints and foreign keys, indexes and
checks — and refuse by name what only an operator can decide (rows that do
not convert, rows a new constraint would refuse). This lists, per table,
every change that repair would make and every refusal it would raise,
before the startup meets them: FAIL when anything would be refused (the
startup would stop), WARN when there are changes still to make or columns
and unique constraints the model does not declare (kept, never dropped).

Planned for every model registered in this process whose table exists in
the database — the framework's own and whichever application models are
imported.

<small>Defined in `hyperdjango.doctor._checks_database`.</small>

#### `database/schema_objects`

Every declared `Meta.functions` / `Meta.triggers` / `Meta.views` object is as declared.

`hyper setup` brings them to their declarations; this reports, before
a deploy runs it, each one that is missing or differs, and each
application trigger a table's model no longer declares. It runs each
object's own guarded statement in a transaction that is rolled back
(`hyperdjango.schema_object_drift`), so it is the comparison setup makes:
WARN for anything setup would change, PASS when nothing.

<small>Defined in `hyperdjango.doctor._checks_database`.</small>

#### `database/pgvector_trusted`

pgvector installations that omit upstream's `trusted = true` control flag require SUPERUSER for CREATE EXTENSION — every VectorField setup and per-database extension bootstrap then fails with "permission denied to create extension" for normal roles. `scripts/dev_bootstrap.sh` marks the control file trusted when it can.

<small>Defined in `hyperdjango.doctor._checks_database`.</small>

### `perf` { #category-perf }

#### `perf/json_speed`

How much faster the native JSON writer is than the standard library's on a small object, measured in this process. Informational: always PASS.

<small>Defined in `hyperdjango.doctor._checks_perf`.</small>

#### `perf/simd_validation`

The native email validator's cost per call, measured in this process. Informational: always PASS.

<small>Defined in `hyperdjango.doctor._checks_perf`.</small>

#### `perf/template_speed`

The native template engine's render cost for a small cached template, measured in this process. Informational: always PASS.

<small>Defined in `hyperdjango.doctor._checks_perf`.</small>

#### `perf/thread_pool_config`

The server's resolved worker-thread count (THREAD_POOL_SIZE, else derived) against the CPU count. WARN when it is below the number of cores.

<small>Defined in `hyperdjango.doctor._checks_perf`.</small>

#### `perf/cpufreq_governor`

Non-`performance` cpufreq governors (schedutil/powersave) let partially-loaded cores idle near minimum frequency, which shows up as inconsistent latency under bursty load and non-monotonic scaling in benchmarks (observed: throughput swinging by several times at a fixed configuration). Deliberate for power-managed hosts — hence WARN with context, not FAIL.

<small>Defined in `hyperdjango.doctor._checks_perf`.</small>

#### `perf/fseventsd`

Warn when macOS's filesystem-event daemon has hoarded memory.

Costs about a second on macOS — `top` walks every process to build its
header — and nothing anywhere else.

<small>Defined in `hyperdjango.doctor._checks_perf`.</small>

#### `perf/buildonce`

Whether a running server's build-once caches have refused a store.

Read from the server's scrape: the caches live in the serving process,
never in the doctor's.

<small>Defined in `hyperdjango.doctor._checks_perf`.</small>

#### `perf/sampling_profiler`

Whether Tachyon (CPython 3.15's sampling profiler) can attach to a process on this host — what `hyper profile attach` and scripts/profile_live_server.py need. See hyperdjango.tachyon.

<small>Defined in `hyperdjango.doctor._checks_perf`.</small>

#### `perf/admin_search_indexes`

Admin changelist search columns with no trigram index declared.

The changelist searches every searchable column (by default every `str`
field) with `col::text ILIKE '%q%'`, which only a `gin_trgm_ops` index
can serve. A WARN, not a FAIL: on a small table the scan is nothing. It is
the doctor's question rather than a boot warning because the default search
set is every text field, so a boot warning would fire on nearly every app.

<small>Defined in `hyperdjango.doctor._checks_perf`.</small>

### `config` { #category-config }

#### `config/database_url_format`

The connection URL as the native driver reads it: a postgres scheme, then every parameter the driver honours -- a multi-host failover list (`host1:5432,host2:5432`), `sslmode`, `gssencmode`, `target_session_attrs` -- and nothing it refuses (`connect_timeout`, an unknown `sslmode`), each named. PASS reports what a pool would try.

<small>Defined in `hyperdjango.doctor._checks_config`.</small>

#### `config/pool_size_vs_cpu`

The database pool size this process will create (the resolver Database itself reads) against the CPU count. WARN when it is above four per core or below two.

<small>Defined in `hyperdjango.doctor._checks_config`.</small>

#### `config/pool_size_vs_thread_count`

Warn if pool_size is undersized for the configured thread count.

pg.zig's thread-owned slot fast path (see zig/src/db.zig
`acquireConnByHandle` → `tryThreadOwned`) pins one connection per
Zig HTTP worker thread for the lifetime of the process. If
pool_size < thread_pool_size, the excess worker threads block
forever in pool.acquire with no wakeup path (slot-holders never
release). A derived pool size always clears the worker count with
headroom to spare, but an operator who sets HYPER_POOL_SIZE=N below their
thread count gets exactly the number they named, and can still hit this.

The comparison is against the RESOLVED worker count, not the
`THREAD_POOL_SIZE` setting. Against the setting this check passed on
exactly the machines that have the problem: a 64-core host starts 64
workers, and `HYPER_POOL_SIZE=40` was reported adequate "for
thread_pool_size 24" while 24 of those workers would block forever.

<small>Defined in `hyperdjango.doctor._checks_config`.</small>

#### `config/native_setting_bounds`

Assert the declared setting bounds match the layer that enforces them.

A validated range is only useful if it is the range the server actually
applies. THREAD_POOL_SIZE was declared with a maximum of 128 while the
native server accepted up to its hard ceiling, so a perfectly legal value
was rejected on the one path that goes through validation (a Django setting)
and sailed past on every other (the env var the server reads itself). This
fails loudly if the two drift apart again, and separately reports a
configured pool size the automatic sizer would never choose on its own.

<small>Defined in `hyperdjango.doctor._checks_config`.</small>

#### `config/cache_ttl`

The default cache TTL the cache layer applies. Informational: always PASS.

<small>Defined in `hyperdjango.doctor._checks_config`.</small>

#### `config/email_backend`

Flag a mail backend that cannot deliver outside development.

Deliberately in the "config" category, not "security": the CI gate
escalates any non-PASS security check to a hard failure, and a pipeline
that intentionally runs on the console backend should be told about it,
not broken by it.

<small>Defined in `hyperdjango.doctor._checks_config`.</small>

#### `config/connect_timeout`

The CONNECT_TIMEOUT_MS setting: the budget one database connect (TCP, TLS and authentication, every host of a failover list) runs under. WARN outside 100 ms .. 300 s.

<small>Defined in `hyperdjango.doctor._checks_config`.</small>

#### `config/http_server_model`

Sanity-check the native HTTP connection model + its shedding cap.

<small>Defined in `hyperdjango.doctor._checks_config`.</small>

#### `config/listen_backlog`

Warn when the listen backlog exceeds the kernel somaxconn (silent clamp).

<small>Defined in `hyperdjango.doctor._checks_config`.</small>

#### `config/fd_limit`

In reactor mode live connections are bounded by open-fd limit, not the pool — warn if RLIMIT_NOFILE is too low to cover the accept backlog plus pool + worker headroom.

<small>Defined in `hyperdjango.doctor._checks_config`.</small>

#### `config/send_timeout`

Sanity-check the slow-client socket send timeout (SEND_TIMEOUT_MS).

<small>Defined in `hyperdjango.doctor._checks_config`.</small>

#### `config/ephemeral_port_overlap`

The server's fixed port must not sit inside the kernel's EPHEMERAL port range without a reservation — the kernel then hands it out as an outbound SOURCE port and bind() randomly fails with EADDRINUSE. Stock ranges (32768-60999) never overlap common server ports; the failure mode appears on boxes tuned for load generation (range widened to 1024-65535) and presents as nondeterministic startup failures under load.

<small>Defined in `hyperdjango.doctor._checks_config`.</small>

#### `config/process_local_authorities`

Cross-process state is durable or refused.

With `PROCESS_COUNT` above one, every authority that decides from state
in one process's memory — a limiter's counters, a lockout's failures, a
queue's circuit breakers, a scheduler's ticks — decides differently in
each process, and nothing inside any single process can see it happening.
That is a FAIL naming each role, what goes wrong with it and what to use
instead. With one process the same authorities are correct, and the check
lists which of them would have to change before a second is added.

<small>Defined in `hyperdjango.doctor._checks_config`.</small>

### `filesystem` { #category-filesystem }

#### `filesystem/template_dir`

Whether the template directory exists here and holds templates. SKIP when there is none.

<small>Defined in `hyperdjango.doctor._checks_filesystem`.</small>

#### `filesystem/static_dir`

Whether each static directory exists. WARN for one a setting names that is not there; SKIP when the conventional one is simply absent.

<small>Defined in `hyperdjango.doctor._checks_filesystem`.</small>

#### `filesystem/bytecode_cache`

Whether the template bytecode cache directory is writable. WARN when it exists and is not: every process recompiles its templates.

<small>Defined in `hyperdjango.doctor._checks_filesystem`.</small>

#### `filesystem/migrations_dir`

Whether the migrations directory exists here and holds migrations. SKIP when there is none.

<small>Defined in `hyperdjango.doctor._checks_filesystem`.</small>

### `security` { #category-security }

#### `security/argon2_available`

Whether argon2 password hashing works in this process (a hash and a verify). FAIL when it does not: nobody can sign in.

<small>Defined in `hyperdjango.doctor._checks_security`.</small>

#### `security/debug_mode`

DEBUG must be OFF in production — the debug error page renders exception tracebacks and request details (information disclosure).

Through `parse_bool`, not `bool`: the setting can still arrive as the
string an operator wrote, and `bool("0")` and `bool("false")` are both
True — so the plain cast reported DEBUG ON for a deployment that had
switched it off in the two spellings people actually use.

<small>Defined in `hyperdjango.doctor._checks_security`.</small>

#### `security/secret_key`

Grade the signing key the way the boot grades it.

With DEBUG off an unusable SECRET_KEY is not a posture note to act on
later: the application refuses to start, because sessions, CSRF and every
signed token would otherwise run on nothing an attacker cannot reproduce.
This check said WARN, so the one tool whose job is to find the problem
before a deploy does called the configuration survivable, and the operator
found out from a process that exited instead.

What counts as unusable is not decided here. It comes from
:func:`hyperdjango.conf.secret_key_refusal`, which is also what the boot
validator, the `--prod` guard and the systemd unit generator ask — so
this check cannot call a key fine that the server will then refuse, which
is exactly what happened while "too short" lived here as a separate WARN
and "empty" lived in the validator as a refusal.

<small>Defined in `hyperdjango.doctor._checks_security`.</small>

#### `security/encrypted_columns`

Does the configured key ring still decrypt what `EncryptedField` columns hold?

The newest stored value of each encrypted column of every registered
model is decrypted under `SECRET_KEY` and `SECRET_KEY_FALLBACKS`.
FAIL when no key decrypts one — `SECRET_KEY` was changed without moving
the old key into the fallbacks, and every read of that column raises;
WARN when only a fallback does — run `reencrypt_stored` before dropping
it.

<small>Defined in `hyperdjango.doctor._checks_security`.</small>

#### `security/jws_keys`

Every purpose's current signing key is valid and has a successor in time (module docstring).

<small>Defined in `hyperdjango.doctor._checks_jws`.</small>

#### `security/csrf_secret`

Whether CSRF_SECRET is set. WARN while it is the per-process random default: tokens issued by one process are refused by another, and every restart invalidates them.

<small>Defined in `hyperdjango.doctor._checks_security`.</small>

#### `security/session_secret`

Whether SESSION_SECRET is set rather than its per-process random default. WARN while it is the default.

<small>Defined in `hyperdjango.doctor._checks_security`.</small>

#### `security/admin_secret`

Whether ADMIN_SECRET is set rather than its per-process random default. WARN while it is the default.

<small>Defined in `hyperdjango.doctor._checks_security`.</small>

#### `security/site_secrets`

Grade every `SecretField` of the site configs loaded in this process.

A site config's secret — a hub publish token, an upstream credential — is
graded when the config loads (:func:`hyperdjango.site_config.secret_refusal`):
with DEBUG off a placeholder, the default committed in the source, or a
value under the field's minimum refuses the load by the variable's name.
This check reads what the latest load of each field recorded, so the same
rule is visible before a deploy: FAIL with DEBUG off (the application
refuses to load), WARN with DEBUG on (it loads here and will not in
production). `hyper doctor --app module:app` imports the application
first, which is what loads its site config.

<small>Defined in `hyperdjango.doctor._checks_security`.</small>

#### `security/session_cookies`

Whether session cookies carry Secure and HttpOnly (SESSION_COOKIE_SECURE, SESSION_COOKIE_HTTPONLY). WARN naming the flag that is off.

<small>Defined in `hyperdjango.doctor._checks_security`.</small>

#### `security/allowed_hosts`

An empty or wildcard ALLOWED_HOSTS lets a forged Host header drive host-derived redirects/absolute URLs (Host-header attacks).

<small>Defined in `hyperdjango.doctor._checks_security`.</small>

#### `security/middleware`

Which security middlewares the RUNNING process installed.

Not a settings question: an application composes its stack in code, so the
only place the answer exists is the process serving traffic. It publishes
one gauge per middleware at startup and this reads it back from that
process's own scrape — the same arrangement the audit-log and request-log
checks use, and the reason they are read from a scrape at all.

Absence is a WARN rather than a FAIL because each of the three is a
deliberate choice for some applications: an API behind a gateway that sets
its headers, a token-authenticated service with no cookies to forge, a
service with no browser clients. The check names what is absent and what
that costs, and leaves the decision where it belongs.

<small>Defined in `hyperdjango.doctor._checks_security`.</small>

#### `security/metrics_ungated`

Is `/metrics` behind the scrape rule, or open to anyone?

The exposition names every route, queue, tenant count and failure series
the process has; `mount_metrics` serves it only to the scrape token
(`Authorization: Scrape <TELEMETRY_SCRAPE_TOKEN>`), a permitted signed-in
person or a service identity. FAIL when a route serves it outside that
gate: with `--app`, a GET `/metrics` route (or one serving a
Prometheus sink's handler) that `mount_metrics` did not register; else a
running server that answers an anonymous `GET /metrics` with an
exposition while a token is configured or DEBUG is off. Fix: replace
`app.get("/metrics")(sink.handler)` with `app.mount_metrics(sink.handler)`.

<small>Defined in `hyperdjango.doctor._checks_security`.</small>

#### `security/rbac_group_coverage`

Warn if users have is_staff/is_superuser=True without a GLOBAL RBAC role.

`is_staff`/`is_superuser` are site-wide flags, so only a global
membership of the `staff`/`superuser` roles backs them. A role granted
inside a single tenant applies only in that tenant's context and therefore
does not satisfy this check.

<small>Defined in `hyperdjango.doctor._checks_security`.</small>

### `observability` { #category-observability }

#### `observability/telemetry_enabled`

Is telemetry on, and is it on for BOTH halves of the platform?

The native server keeps counters of its own, and the switch used to reach
only the Python facade — so "is telemetry on" had two answers and the
doctor reported the one that governed the fewer signals. It reads both now:
the setting says what was asked for, the native snapshot says what the
running server resolved. They disagree when a server started before the
setting changed, which is exactly the case where a scrape carries series
from two epochs.

<small>Defined in `hyperdjango.doctor._checks_observability`.</small>

#### `observability/telemetry_sink`

With telemetry on, whether any sink receives it (TELEMETRY_SINKS). FAIL when none does: spans and metrics are built and thrown away.

<small>Defined in `hyperdjango.doctor._checks_observability`.</small>

#### `observability/metrics_endpoint`

Ask a running server for its scrape, and keep the body for later checks.

<small>Defined in `hyperdjango.doctor._checks_observability`.</small>

#### `observability/security_log`

Whether the running process can persist a security event.

Read from the running server's own scrape, because whether
`set_security_log` was called is a fact about that process — the doctor's
own process never runs the application's startup hooks and would always
answer None.

<small>Defined in `hyperdjango.doctor._checks_observability`.</small>

#### `observability/request_log`

Whether the running process keeps a per-request record.

Read from the running server's own scrape for the same reason the audit-log
check is: whether an app installed `AccessLogMiddleware` is a fact about
that process's middleware stack, which the doctor's own process never
builds.

<small>Defined in `hyperdjango.doctor._checks_observability`.</small>

#### `observability/span_ring_size`

Whether TELEMETRY_SPAN_RING_CAPACITY will be accepted at startup (a power of two in range), and whether it holds a drain interval's sampled spans at the derived request rate. FAIL for a capacity the server refuses.

<small>Defined in `hyperdjango.doctor._checks_observability`.</small>

#### `observability/log_autoinit`

Whether the framework's logging is installed at import (HYPERDJANGO_LOG_AUTOINIT not switched off). WARN when it is off: the stdlib bridge is missing and platform logs bypass the sinks.

<small>Defined in `hyperdjango.doctor._checks_observability`.</small>

#### `observability/websocket_admission`

How much of the WebSocket admission cap this process is holding.

The cap is enforced natively, before the 101, and the occupancy is a
native atomic — so the only honest reading of "how close is this process to
refusing upgrades" comes from the native layer. The doctor used to report
the cap from the settings side alone, which says what was asked for and
nothing about what is in use; a process at 98% of its slots and a process
with none open looked identical.

<small>Defined in `hyperdjango.doctor._checks_observability`.</small>

### `orgs` { #category-orgs }

#### `orgs/schema`

Every check one database read answers.

Registered as one function because they share one introspection pass: the
alternative is a connection per question about the same rows, at as many
different instants.

<small>Defined in `hyperdjango.doctor._checks_orgs`.</small>

#### `orgs/quota_enforcement`

A REJECT cap that nothing enforces is the worst of both answers.

The quota row is written, the usage is recorded exactly, the cap is visible
in the database — and every request over it is served. The installer
refuses this combination when it can see both halves; this check catches
the deployment that turned enforcement off afterwards, by setting.

<small>Defined in `hyperdjango.doctor._checks_orgs`.</small>

#### `orgs/app_quotas`

Quotas an application set on an organization, which no plan rewrites.

A plan binding projects its caps onto the organization's meter account and
rewrites them on every later binding — except a cap the application set
itself for the same meter, dimension and period, which outranks the plan
and stays as it is (`QuotaSource.APP`). That is the intended ownership,
and it is also how an upgrade or downgrade can appear to "not take" for
one meter; listing the rows makes it the operator's to see.

<small>Defined in `hyperdjango.doctor._checks_orgs`.</small>

#### `orgs/api_key_ttl`

How long a key revoked by another process keeps working here.

<small>Defined in `hyperdjango.doctor._checks_orgs`.</small>

#### `orgs/policy`

Whether the `ORG_*` settings build a policy at all, and a usable one.

`OrgPolicy.from_settings()` is what `install_organizations` calls when
no policy is passed, so a settings combination it refuses is a process that
will not start. Saying so here costs one construction and turns a
deployment-time crash into a pre-deployment line of output.

<small>Defined in `hyperdjango.doctor._checks_orgs`.</small>

### `billing` { #category-billing }

#### `billing/plan_prices`

Every registered plan has a recurring price in force now.

<small>Defined in `hyperdjango.doctor._checks_billing`.</small>

### `messaging` { #category-messaging }

#### `messaging/channels`

Every channel plugin imported; the installed channels and what each can do.

<small>Defined in `hyperdjango.doctor._checks_messaging`.</small>

#### `messaging/channel_settings`

Every required setting an installed channel declares is set.

<small>Defined in `hyperdjango.doctor._checks_messaging`.</small>

### `deadlines` { #category-deadlines }

#### `deadlines/dead_letters`

Deadlines whose handler failed on every attempt its kind allows (DEAD_LETTERED), of every kind: the action each stood for never happened. WARN with the count and the newest few; retry them with `hyper deadlines dead-letters retry` once the cause is fixed (retention deletes them 7 days after they were dead-lettered).

<small>Defined in `hyperdjango.doctor._checks_deadlines`.</small>

#### `deadlines/lag`

How far behind the deadline sweep is: the age of the oldest queued deadline that is due. WARN past `DEADLINE_LAG_WARN_SECONDS`: no `DeadlineSweeper` runs against this database, or it cannot keep up -- every due action (an escalation step, a timeout) is late by that much.

<small>Defined in `hyperdjango.doctor._checks_deadlines`.</small>

### `changefeed` { #category-changefeed }

#### `changefeed/records`

Dead-lettered records and a stalled backlog, from one connection.

<small>Defined in `hyperdjango.doctor._checks_changefeed`.</small>

### `jobs` { #category-jobs }

#### `jobs/database`

Can the run's database be reached? FAIL when it cannot: nothing in a job platform works without it, and every other check here SKIPs.

<small>Defined in `hyperdjango.jobs.doctor`.</small>

#### `jobs/config`

Is this deployment's configuration usable?

A config the operator named, or one at the default path, is the
deployment's declaration of its fleet's numbers (`priority_ceiling`,
`liveness_grace_seconds`). One that cannot be used is refused by name,
as `hyper jobs worker`, `hyper jobs monitor` and `hyper jobs scheduler` refuse it -- a doctor that
ran on the defaults instead would judge liveness by a number the monitor
is not using. Reported as a config problem, never as the database's.

<small>Defined in `hyperdjango.jobs.doctor`.</small>

#### `jobs/schema`

Can the code that is running address this database?

That is the SHAPE -- every table, column, constraint, index, function and
view the models declare -- read out of the catalog by the platform's own
comparison (`schema.status`: the repair plans and declared-object drift
`hyper setup` acts on), never a recorded version, which is exactly what
a database installed from a different revision lies about.

<small>Defined in `hyperdjango.jobs.doctor`.</small>

#### `jobs/triggers`

Is every trigger the models declare (`schema.TRIGGERS`) present and as declared?

A check of its own because nothing raises when one is missing: the
platform just stops doing something. A dropped `jorb_history_record`
loses the audit trail silently; a dropped NOTIFY trigger degrades every
waiter to its polling fallback.

<small>Defined in `hyperdjango.jobs.doctor`.</small>

#### `jobs/notify_queue`

How full is the server's NOTIFY queue? Next to the triggers that fill it, and before anything about jobs: when this one goes, nothing else in the report can still be true -- enqueue and completion fail outright.

<small>Defined in `hyperdjango.jobs.doctor`.</small>

#### `jobs/workers`

Is any worker alive, judged by THE liveness threshold `hyper jobs monitor` sweeps with -- this deployment's `liveness_grace_seconds`, not a constant? A literal here once drifted from `--liveness-grace-seconds` and called live workers dead.

WARN, not FAIL: losing capacity is not the platform failing to function.
Counted by `AdminAPI.worker_stats`, exactly, because a second spelling
of "workers with a fresh heartbeat" is a second answer to reconcile.

<small>Defined in `hyperdjango.jobs.doctor`.</small>

#### `jobs/job_threads`

Live workers that are claiming nothing.

Next to `workers` because it is that count that is misleading: these
workers are IN it. Every other health signal -- the heartbeat, /metrics,
the dashboard, the workers check -- reads them as capacity. Not
`AdminAPI.job_thread_stats`, which is the fleet-wide aggregate: this
finding has to NAME the stuck workers so the operator knows which hosts to
restart. The grace is the same object either way.

<small>Defined in `hyperdjango.jobs.doctor`.</small>

#### `jobs/queues`

Is any queue's backlog too deep or too old?

RUNNABLE work only: a row whose run_at is in the future is deliberately
deferred (retry backoff, a batch scheduled for next week), and counting it
as backlog would trip the WARN operators alert on while nothing is wrong.
Deferred work is reported as information, never alarm. Both thresholds are
exclusive: a queue AT `max_depth` passes. One finding for every queue:
the message names the queues over a threshold, the detail lists them all.

<small>Defined in `hyperdjango.jobs.doctor`.</small>

#### `jobs/lane_limits`

A queue that asked for per-lane limits and set no limits.

The one queue-control setting that does NOTHING on its own:
lane_limits does not cap anything, it RE-SCOPES the caps --
max_active_jobs and rate_limit count per distinct lane instead
of per queue. With neither set there is nothing to re-scope, so the flag
is on, the operator believes tenants are isolated, and every lane is
unlimited. Invisible otherwise: `queues show` prints `Lane Limits:
yes` and is telling the truth about the column.

<small>Defined in `hyperdjango.jobs.doctor`.</small>

#### `jobs/backfill`

A schedule whose own concurrency cap swallows its backfill allowance.

A backfilled tick fires through the SAME path an on-time one does, so
max_active_runs refuses it identically, and the currently-due tick has
already taken a slot -- landing N backfilled ticks needs
max_active_runs of N + 1. At the default cap of 1, ANY backfill_limit
catches up on nothing. `hyper jobs schedules add` warns at creation, but a
schedule created through the web admin or `AdminAPI.create_schedule` is
never told. Disabled schedules are excluded: one that is not firing is not
misconfigured yet.

<small>Defined in `hyperdjango.jobs.doctor`.</small>

#### `jobs/unclaimable`

Work no live worker on its queue could ever claim.

After the backlog because the backlog is what it hides inside: those jobs
are counted in its depth, and depth alone reads as "the fleet is behind"
when the fleet cannot see them at all. The proactive counterpart to
`hyper jobs jobs why ID`. The query, and which cause a job gets (including
why a queue with no live workers at all is the workers check's business,
not this one's), are `AdminAPI.unclaimable_jobs`'s.

<small>Defined in `hyperdjango.jobs.doctor`.</small>

#### `jobs/blocked_waiters`

Waiters parked on failed upstreams.

The monitor deliberately leaves these alone -- a dead-lettered upstream is
retryable (dead_lettered IS the dead-letter state), so only the operator knows whether it will
be revived -- which makes this check the ONLY place the condition is
visible.

<small>Defined in `hyperdjango.jobs.doctor`.</small>

#### `jobs/dag_runs`

DAG runs held by a gate that should be open.

A queued run is admitted when a run of its DAG stops running, and a
waiting job is released when its last upstream finishes, each by a
trigger in the transaction that made the room; the monitor's sweep is the
level trigger behind them. A gate that stays shut past a monitor cycle
means that sweep is not running.

<small>Defined in `hyperdjango.jobs.doctor`.</small>

#### `jobs/parked_waits`

Jobs parked on a DXE wait (wait_message, wait_event, wait_jobs, wait_dag_run) that should have been woken: past their wait's timeout, or with what they wait on already there. The writer of that thing wakes a parked job in its own transaction and the monitor's sweep is the level trigger behind it; a parked wait left standing means the sweep is not running.

<small>Defined in `hyperdjango.jobs.doctor`.</small>

#### `jobs/sla_misses`

DAG runs and nodes that missed their SLA in the last day (`jorb_sla_miss`), by DAG, and how many of those runs are still going -- an OPEN miss is a run late right now.

<small>Defined in `hyperdjango.jobs.doctor`.</small>

#### `jobs/run_deadlines`

The engine's deadlines on the platform's ledger -- DAG run and node SLAs, run timeouts, assets' freshness policies: one past its moment unfired means nothing runs them (the monitor does), and one whose handler failed for good means an SLA or a freshness policy went unjudged or a run was never timed out.

<small>Defined in `hyperdjango.jobs.doctor`.</small>

#### `jobs/asset_freshness`

Assets past their freshness policy's max lag right now (their newest materialization, of any partition, older than it), and the freshness misses recorded in the last day (`jorb_asset_freshness_miss`).

<small>Defined in `hyperdjango.jobs.doctor`.</small>

#### `jobs/asset_checks`

Asset partitions whose newest materialization a BLOCKING check failed: its downstream is held and automation does not read it until a re-run check passes.

<small>Defined in `hyperdjango.jobs.doctor`.</small>

#### `jobs/asset_automation`

Automation consumers (assets with `automation=`, DAGs with `on_update=`) whose cursor has stood for five minutes behind an event of an asset they read: nothing is evaluating them.

<small>Defined in `hyperdjango.jobs.doctor`.</small>

#### `jobs/mailbox`

Unread durable mail older than a day.

The mailbox is durable delivery, so the platform must NEVER delete an
unconsumed message of a live job -- a parked machine may legitimately read
it months later -- which makes this check the only bound there is.

<small>Defined in `hyperdjango.jobs.doctor`.</small>

#### `jobs/dead_letters`

Dead-lettered jobs ('dead_lettered' is the terminal dead-letter state).

<small>Defined in `hyperdjango.jobs.doctor`.</small>

#### `jobs/schedules`

Enabled schedules more than five minutes past their next run (the scheduler is not running, or not keeping up), and schedules the ENGINE disabled -- disable_after_failures reached (firings that failed, or the schedule's jobs dead-lettering in a row), a firing it refused, a timing it cannot evaluate. Either stops a schedule's work with nothing else saying so; an operator's own pause is not reported.

<small>Defined in `hyperdjango.jobs.doctor`.</small>

#### `jobs/circuits`

Circuit breakers holding a job class right now (open, or half-open with its probe out): the class's jobs are not claimed. WARN, naming each held (queue, job class) and how many of its jobs wait -- held work is not lost, but nothing else says it is not running.

<small>Defined in `hyperdjango.jobs.doctor`.</small>

#### `jobs/housekeeping`

Is anything there to fire this schema's schedules? WARN when enabled schedules are more than five minutes overdue AND neither the standalone scheduler (`hyper jobs scheduler`) nor an application's embedded housekeeping is running on the schema: nothing will ever fire them. A running firer holds the schema-scoped firer lock (`pg_locks`, `jobs.db.FIRER_LOCK_KEY`), so another schema's scheduler in the same database does not count.

<small>Defined in `hyperdjango.jobs.doctor`.</small>

### `outcalls` { #category-outcalls }

#### `outcalls/calls`

Dead-lettered outbound calls.

<small>Defined in `hyperdjango.doctor._checks_outcalls`.</small>

#### `outcalls/target_policy`

Every registered call kind sends to https and public targets outside DEBUG.

<small>Defined in `hyperdjango.doctor._checks_outcalls`.</small>

### `webhooks` { #category-webhooks }

#### `webhooks/deliveries`

Dead letters and continuously failing endpoints, from one connection.

<small>Defined in `hyperdjango.doctor._checks_webhooks`.</small>

#### `webhooks/target_policy`

The development-only target settings are off outside DEBUG.

<small>Defined in `hyperdjango.doctor._checks_webhooks`.</small>

<!-- END generated doctor checks -->
