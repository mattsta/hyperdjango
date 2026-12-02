# Test Harness (`hyperdjango.testkit`)

`hyperdjango.testkit` is the shared surface for the standalone test suite — the
hundreds of `scripts/test_*.py` programs that the `hyper-test` runner executes,
one per subprocess. It is framework surface, like `django.test`, and gives every
test one import path for four things:

- an **assertion harness** (`TestRun`, `check`, `finish`, `run_main`);
- **determinism helpers** (`wait_until`, `await_until`, `tamper`);
- the **end-to-end HTTP/WebSocket primitives** (`AppRunner`, `Session`,
  `E2EResponse`, `http_get`/`http_post`/`http_put`/`http_delete`, `sse_post`,
  `build_multipart`);
- **schema provisioning** (`hyper_setup`).

For the in-process client (`TestClient`, `TestCase`, `TestWebSocket`) used by
pytest-style tests, see [Testing](testing.md); this page covers the standalone
harness and the runner contract around it.

```python
from hyperdjango.testkit import TestRun, check, finish, run_main
from hyperdjango.testkit import wait_until, await_until, tamper
from hyperdjango.testkit import AppRunner, Session, http_get, build_multipart
from hyperdjango.testkit import hyper_setup
```

---

## Assertion harness

Each test file runs as its own subprocess, so a module-level default `TestRun`
is safe — there is no cross-test state within a process. The top-level `check`
and `finish` delegate to that default instance, so migrating a hand-rolled
`check()` is a pure import swap with no call-site changes.

```python
from hyperdjango.testkit import check, finish, run_main


def main() -> bool:
    check("addition works", 1 + 1 == 2)
    check("subtraction works", 2 - 1 == 1, detail="only shown on failure")
    return finish()


if __name__ == "__main__":
    run_main(main)
```

`check(name, cond, detail="")` prints `  PASS  <name>` or
`  FAIL  <name>  <detail>`, updates the tally, and returns the truthiness of
`cond` so a call site can branch on it. `finish()` prints exactly

```
Results: 2 passed, 0 failed
```

— the runner parses this line — and returns `True` when nothing failed.
`run_main(fn)` runs `fn` and exits `0` on truthy, `1` otherwise.

For files that need more than one independent tally, or that pass a run object
around explicitly, use `TestRun` directly:

```python
from hyperdjango.testkit import TestRun, run_main


def main() -> bool:
    run = TestRun()
    for i in range(3):
        run.check(f"iteration {i} ok", i < 3)
    return run.finish()


if __name__ == "__main__":
    run_main(main)
```

`TestRun` exposes `passed`, `failed`, and a `failures` list of the failed check
names.

---

## Determinism helpers

These replace ad-hoc timing code that caused real CI flakes: a fixed `sleep`
before asserting a converged metric (raced under CPU starvation), and an
"append `X`" token tamper that was a no-op whenever the token already ended in
`X`.

### `wait_until` / `await_until`

Poll a predicate until it is truthy instead of sleeping a fixed interval.

```python
from hyperdjango.testkit import wait_until, await_until

wait_until(lambda: counter.value == 10, timeout_s=2.0, desc="counter reaches 10")

await await_until(lambda: queue.empty(), timeout_s=2.0, desc="queue drains")
```

On expiry both raise `TimeoutError`, mentioning `desc` and the elapsed time.
`await_until` sleeps with `asyncio.sleep` and accepts a predicate that returns
either a value or an awaitable.

### `testkit.pgactivity` — who is waiting on what, read live

A race test proves an overlap by condition: "the other writer is blocked on
my lock", read from the server. `pg_stat_activity` (and every `pg_stat_*`
view) answers, inside a transaction, from a copy taken at the transaction's
first read, so a backend born after it is invisible to every later read in the
same transaction. `hyperdjango.testkit.pgactivity` drops that copy before each
read (`pg_stat_clear_snapshot()`), so a read is current in or out of a
transaction:

```python
from hyperdjango.testkit.pgactivity import (
    BackendMatch,
    count_backends,
    wait_for_backends,
)

waiting = BackendMatch(
    this_database=True, waiting_on_lock=True, query_like="%pg_advisory_xact_lock%"
)
await wait_for_backends(db, waiting, timeout_s=30.0, desc="the re-close queued")
blocked = await count_backends(db, waiting)
```

`BackendMatch` names backends by `pid`, `application_name`, a `query_like`
(ILIKE) pattern or `this_database` — at least one, so a match is never every
backend on the server — and optionally only those `waiting_on_lock`; the
reading connection never matches itself. `activity_rows(db, sql, *params)`
runs any other statistics-view read after dropping the copy
(`pg_stat_xact_user_tables` included). Test code reads `pg_stat_*` only
through this module — the gate `tests/test_pgstat_reads_are_live.py` refuses a
direct read.

### `tamper`

Return a string that is **always** different from the input by cycling the last
character to its neighbour within its own alphabet class (digit, lowercase,
uppercase, or symbol). The class is preserved, so a tampered signed token stays
structurally valid (still base62) while its decoded bytes change — the exact
property a rejection test needs.

```python
from hyperdjango.testkit import tamper

bad_key = tamper(api_key)  # never equal to api_key
assert await Model.verify(bad_key) is None
```

---

## End-to-end primitives

`AppRunner` boots a real app server subprocess, waits for TCP accept and then
for HTTP readiness (`/_ready` returns 200 after all routes register), streams
its output, and tears it down (`SIGTERM`, then `SIGKILL` after 5 seconds). The
suite-local port registry `TEST_PORTS` lives in `scripts/e2e_helper.py`, which
re-exports these primitives so the existing `from e2e_helper import ...` call
sites keep working.

Every reserved port is shifted by one offset for the whole run. The runner
chooses it before any file starts (`testkit.e2e.choose_port_band`) and exports
it as `HYPER_TEST_PORT_OFFSET`: this checkout's own band (0 for the main
checkout, a path-derived band for a linked worktree) when no process from
outside the checkout listens on any of its ports, otherwise the first band
that is clear. A run that had to move prints the port and the process that
held it, and the run record carries `run.port_band`. Setting
`HYPER_TEST_PORT_OFFSET` yourself overrides the choice.

Readiness has a third step, and it is the one that makes the other two mean
anything: `/_ready` names the pid of the process answering, and `AppRunner`
accepts only the pid of the child it started. A 200 from the port proves that
_some_ server is up there — an orphan of an earlier run on the same port
answers first, the launched child dies on the bind a moment later, and a
suite is then served by a process whose database was dropped when its run
ended. That launcher raises `ForeignServerError` naming both pids instead, and
signals nothing (`reclaim_port` is the one place a port is taken).

Every test that boots a server goes through `AppRunner` — a gate
(`tests/test_servers_launch_through_apprunner.py`) refuses a hand-rolled
`subprocess.Popen` around a program that calls `app.run(...)`. A fixture app
kept in a string passes it as `app_source=` instead of `module_app=`; the
program calls `app.run(host=..., port=...)` itself:

```python
runner = AppRunner(app_source=APP_CODE, port=TEST_PORTS["native_server"])
with runner:
    ...
```

A test that signals the server itself (a shutdown test) uses `runner.pid`,
`runner.wait_exit(timeout)` for the exit code, and `runner.captured_output`
for what the child wrote.

```python
from e2e_helper import TEST_PORTS
from hyperdjango.testkit import AppRunner, http_get

with AppRunner("services.rest_api.app:app", port=TEST_PORTS["rest_api"]) as app:
    resp = http_get(app.url("/health"))
    assert resp.status == 200
```

`E2EResponse.cookies` carries **every** cookie the response set, not just the
last one — a response that sets a session and a CSRF cookie in the same turn
yields both, and `Session` merges both into its jar. The raw values are on
`E2EResponse.set_cookies`; `headers` stays a flat name→value dict for ordinary
header assertions.

The `content_type` argument is a DEFAULT: a `Content-Type` you pass in
`headers` wins whatever its case, so posting a form body with
`{"content-type": "application/x-www-form-urlencoded"}` is parsed as a form,
not as JSON.

`Session` persists cookies across requests and adds the CSRF token as an
`X-CSRFToken` header on non-GET requests (double-submit). `build_multipart`
builds a `multipart/form-data` body (text, raw bytes, or
`(filename, content, content_type)` file fields); `sse_post` collects
`data:` lines from a Server-Sent-Events endpoint over a raw socket.

---

## Schema provisioning

An e2e file recreates its app's tables from the model definitions before it
starts a server. `hyper_setup` is the ONE way to do that — never a hand-rolled
`subprocess.run([... "hyper", "setup" ...], timeout=N)`.

```python
from hyperdjango.testkit import AppRunner, hyper_setup

hyper_setup("services.rest_api.app:app", seed="services.rest_api.seed:run")
with AppRunner("services.rest_api.app:app", port=TEST_PORTS["rest_api"]) as app:
    ...
```

`drop=True` (the default) recreates the tables, so provisioning is idempotent.
`seed=None` creates the schema without seeding; `env=` and `cwd=` are passed to
the subprocess; `extra_args=` appends further CLI flags verbatim.

A setup is stopped when it **stops making progress, never for being slow**.
With `HYPER_SETUP_PROGRESS` naming a file, `hyper setup` appends one line per
step — the app it loads, the connection, each statement as it is sent (through
the database's `execute_wrapper`), the seed — and `hyper_setup` stops an
attempt only when that file has not grown for the no-progress bound (60 s by
default). The command writes nothing when the variable is unset.

A total-time ceiling cannot tell a slow setup from a stuck one: inside a full
parallel run a hyperticket setup was killed at a 76 s ceiling in the middle of a
DDL batch that was running (no lock waits, the statement two seconds old), then
again at 50 s on the retry. The longest silence a healthy setup has is its
start-up or one statement, and a DDL statement waiting on a lock is refused by
the server at its 30 s `lock_timeout`, so a silent minute is a setup that has
stopped.

| Outcome                         | Behavior                                                                                                 |
| ------------------------------- | -------------------------------------------------------------------------------------------------------- |
| Attempt silent past the bound   | Database read, group aborted (SIGABRT → Python stack), **one retry** (`--drop` is safe).                 |
| Non-zero exit from the CLI      | Raised immediately — a bad app spec fails fast.                                                          |
| Both attempts stalled           | `HyperSetupError` naming the app, the last step reported, the frame it was in and what the server did.   |

Every call prints one `[hyper_setup] <app> ok in N.Ns, K step(s)` line to
stderr, so the per-file output logs of any full run carry the distribution.

Override the bound for the whole run with `HYPER_TEST_SETUP_STALL`, or for one
call site with `stall=`.

A test that builds a schema in-process (a scratch schema, a second install)
calls `hyperdjango.schema_setup.setup_schema(models, db=db)`, the function
`hyper setup` runs, rather than creating tables one by one. Then nothing about
the schema it tests against differs from the one setup builds.

### `testkit.catalog`: did two builds make the same schema?

`hyperdjango.testkit.catalog.snapshot(db)` reads every catalog object in the
connection's `current_schema()` as sorted text lines, one per object, with the
schema's own name taken out. Two installs in two schemas therefore compare
equal when their shapes do. It is the proof for "an upgraded install is a fresh
one" and for "`hyper setup` from models built the schema an SQL install built":

```python
from hyperdjango.testkit.catalog import snapshot

fresh = await snapshot(fresh_db)
built = await snapshot(models_db)
difference = fresh.difference(built)
assert difference.same, difference.report("sql install", "hyper setup")
```

| Line kind    | What a difference in it means                                                                 |
| ------------ | --------------------------------------------------------------------------------------------- |
| `table`      | kind (table, view), persistence (UNLOGGED) or storage parameters (`fillfactor`, autovacuum)   |
| `column`     | type, `NOT NULL`, default, identity or generation                                             |
| `constraint` | the whole `pg_get_constraintdef`, deferrability included (PostgreSQL 18 lists NOT NULL here)  |
| `index`      | the whole definition (method, opclasses, predicate) and its storage parameters                |
| `trigger`    | the whole definition: timing, events, `WHEN`, constraint-trigger deferral                     |
| `function`   | the whole definition: language, volatility, security, `SET` clauses, body                     |
| `view`       | the view's query                                                                              |
| `enum`       | the labels, in order                                                                          |
| `sequence`   | owner column, type, start, increment, bounds, cache, cycle                                    |
| `comment`    | the comment on a table, column, constraint, trigger, function or type                         |

`comments=False` leaves comments out. `exclude_tables=` drops a table's own
lines (a harness bookkeeping table in the schema you snapshot).
`snapshot.kinds()` counts lines by kind, so a test can assert that its fixture
reaches every kind. Column order is not compared. `scripts/test_catalog_snapshot.py`
makes one change of each kind and checks the snapshot sees it.

---

## Marker taxonomy

Every `scripts/test_*.py` declares exactly **one** resource kind, on its own
line:

```python
# hyper-test: <kind>
```

The kind is a **resource contract only** — what the file needs to run — not a
scheduling hint:

| Kind          | Needs                                                  |
| ------------- | ------------------------------------------------------ |
| `unit`        | No database, no native server.                         |
| `db_isolated` | A private, per-run database.                           |
| `db_django`   | The Django-integration database.                       |
| `db_shared`   | The shared `hyperdjango_test` database.                |
| `e2e`         | A live app server (`AppRunner`) plus its own database. |

Scheduling and reliability concerns ride on **orthogonal markers**, one per
line, independent of the kind:

| Marker                          | Effect                                                                                                          |
| ------------------------------- | --------------------------------------------------------------------------------------------------------------- |
| `# hyper-test-timeout: <secs>`  | Per-file override of the global budget, for a genuinely heavy file.                                             |
| `# hyper-test-concurrency: low` | Schedule with reduced parallelism, for a starvation-sensitive file.                                             |
| `# hyper-test-flaky: <reason>`  | Quarantine with a mandatory reason; the file still runs, retries once, and is counted in a visible flaky tally. |
| `# hyper-test-db: <mode>`       | `e2e` only — opt out of the per-file database. See [The e2e database model](#the-e2e-database-model).           |
| `# hyper-test-opt-in: <word>`   | A measurement, not a test: runs only when a pattern names it exactly (`hyper-test hyperpager_soak`, with or without `test_`) — never in a full run, never matched by a substring. |
| `# hyper-test-scans: <paths>`  | A file whose tree walk `hyper-test --affected` cannot place names what it scans (`hyperdjango/*.py services/`, or `scratch`), so a change there selects it. Gate: `tests/test_tree_walks_declare_scope.py`. |

---

## The e2e database model

Every `e2e` file gets **its own database**, created empty and dropped when the
run ends — the same contract `db_isolated` has. Databases are created in the
background as the run proceeds and each file waits only for its own, so the
hundreds of files that need no database never queue behind `CREATE DATABASE`.
An e2e file
boots a real app server that creates its own tables and usually seeds them, so
two files sharing one database race on DDL: one drops `hyper_groups` while the
other's `/login` is in flight, or two `CREATE TABLE`s collide on
`pg_type_typname_nsp_index`. Nothing about a file's contents changes this — the
database is never inferred from which service name happens to appear in a
string.

The default is overridden only by an explicit declaration:

| Declaration                            | Database                                                                                                                                                |
| -------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------- |
| _(none)_ / `# hyper-test-db: isolated` | One fresh database for this file alone.                                                                                                                 |
| `# hyper-test-db: group:<name>`        | One fresh database shared by every file declaring the same group; those files are serialized.                                                           |
| `# hyper-test-db: shared`              | The ambient `hyperdjango_test` database, for a file that must observe what another process put there; all such files are serialized against each other. |

A companion service that an e2e file launches is **not** an exception. It is a
subprocess of that file, and `AppRunner` hands every child the database the
test process itself resolved (`hyperdjango.conf.resolve_database_url`) as
`HYPER_DATABASE_URL` — the highest-precedence env locator — so the server
agrees with its test even when the test named the database in Python via
`HyperApp(database=...)` rather than in the environment. A child the caller
points elsewhere through `AppRunner(env=...)` keeps that override.

---

## Environment contract

The runner **owns** each test subprocess's environment. The ambient shell / CI
environment is **not** passed through, except a documented allowlist for
reaching Postgres: `PGHOST`, `PGUSER`, `PGPORT`, `PGPASSWORD`. Everything a test
observes about configuration is therefore what the runner set — never what the
invoking shell happened to export.

Database locators are assigned per kind, never inherited:

- **`unit` and `db_shared`** get DB locators **scrubbed** — `DATABASE_URL`,
  `HYPER_DATABASE_URL`, and `PGDATABASE` are removed — so they see the same
  clean environment as a fresh developer machine. A `unit` test that
  unexpectedly reaches the database takes the deterministic "no database
  configured" path instead of silently connecting to a foreign CI database;
  `db_shared` falls back to its hardcoded `hyperdjango_test`.
- **`db_isolated` and `e2e`** receive an **explicit per-run isolated**
  `DATABASE_URL` (with matching `HYPER_DATABASE_URL` / `PGDATABASE`), so
  concurrent files never share schema or rows. An `e2e` file that declares
  `# hyper-test-db: shared` is scrubbed and serialized instead — see
  [The e2e database model](#the-e2e-database-model).

Deployment-tuning variables (`HYPER_POOL_SIZE`, `HYPER_THREAD_POOL_SIZE`) are
**never** injected, so a test can assert the framework's built-in defaults.

This contract is mirrored in the `hyperdjango.testkit` module docstring, which
is the authoritative source.

---

## CI ladder

The native extension is built at three optimization levels, each a rung the
suite runs at, per platform:

| Rung             | Build                        | Catches                                           |
| ---------------- | ---------------------------- | ------------------------------------------------- |
| `test-safe`      | ReleaseSafe                  | Undefined behaviour and bounds violations.        |
| `test-sanitized` | ReleaseSafe + DebugAllocator | Heap misuse (use-after-free, leaks, double-free). |
| `test`           | ReleaseFast                  | Production codegen.                               |

**Reading a red run** starts by asking _which rung and which platform_ failed —
that localizes the bug class before you read a single line of the failure:

- **ReleaseSafe-only** (passes in ReleaseFast): undefined behaviour or a bounds
  violation that ReleaseSafe's checks trap and optimized codegen happens to
  paper over.
- **aarch64-ReleaseFast-only** (green on x86, green in ReleaseSafe): a codegen
  or UB bug whose symptom depends on the target's instruction selection and
  memory model.
- **single-platform timeout**: CPU starvation, not a logic bug — the file needs
  a `# hyper-test-timeout:` bump or `# hyper-test-concurrency: low`, not a code
  fix.

Consult this table first on any red run.

---

## Standards vs. bespoke

Each bespoke piece of the test infrastructure justifies itself against the
standard alternative:

| Piece                                                                       | Verdict          | Reason                                                                                                                                                                                                                                                                                                                                                                  |
| --------------------------------------------------------------------------- | ---------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Custom runner (subprocess-per-file, resource classes, DB/port provisioning) | **Keep bespoke** | We test a native extension under free-threading: a test can `SIGSEGV`. pytest-xdist shares long-lived workers, so one crash fails arbitrary co-scheduled tests and destroys crash attribution. Per-file processes give exact forensics, and direct `python scripts/test_X.py` runnability is how native bugs get isolated. xdist also has no resource-class scheduling. |
| pytest suites                                                               | **Keep**         | Fixtures and discovery are what Django-integration suites and the source-invariant gates (`tests/test_no_*.py`) need. Not expanded to the harness tests.                                                                                                                                                                                                                |
| Hypothesis (property/fuzz)                                                  | **Planned**      | Shrinking to minimal counterexamples, `@example` regression pinning, and a persistent example database are objectively stronger than hand-rolled random loops. It is a library, so it runs _inside_ harness files — process isolation preserved, no paradigm shift.                                                                                                     |

---

## Running individual tests

Any harness test is a plain program. Run one directly for the fastest feedback
and for isolating a native crash:

```bash
# unit
uv run python scripts/test_<name>.py

# db_isolated / db_shared / e2e — supply a database
DATABASE_URL="postgresql://$USER@localhost:5432/hyperdjango_test" \
  uv run python scripts/test_<name>.py
```

Exit `0` means pass. Do not run `hyper-test` concurrently with a direct run —
they collide on test databases and ports.
