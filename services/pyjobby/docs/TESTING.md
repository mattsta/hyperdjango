# Jobs: testing

The suite is the platform's correctness proof: every file in
`services/pyjobby/pyjobby_tests/` (and `ops/` beneath it) runs against a real
PostgreSQL, no mocked database anywhere in the core paths. Live workers, real
NOTIFY delivery, real transactions, real SIGKILLs. `uv run hyper-test --list`
prints every file; a run's summary prints how many tests it ran.

Read the second half of this document _before_ you measure anything. Every
rule in it was gotten wrong here first, and each mistake produced a
confidently wrong number that someone then wrote down and defended.

## Testing your own jobs

How an application tests the jobs it writes — the rest of this page is the
engine's own suite. Three levels, cheapest first, and between the last two
the [inline runner](#running-jobs-inline): a job, a DAG run or an asset
materialization run inside the test, on its loop.

**1. The logic, as a function.** Keep what a job decides in plain functions
its `task()` calls, and test those directly: no database, no worker. A
`task()` that only orchestrates (steps, transactions, enqueues) is what the
next two levels are for.

**2. The enqueue, without running anything.** Enqueue through the queue the
application uses and read the row back: the job's name (its
`@job(name=...)`, else its dotted path), its queue, its arguments as stored
(JSON: what the worker will pass to `task()`), its keys and tags. This is
where an idempotency or pending key is proved:

```python
job_id = await receipts.enqueue(SendReceipt, idempotency_key="receipt:7", order_id=7)
again = await receipts.enqueue(SendReceipt, idempotency_key="receipt:7", order_id=7)
assert again == job_id
row = await db.query_one(
    "SELECT job_name, queue, kwargs FROM jorb WHERE id = $1", job_id
)
assert (row["job_name"], row["kwargs"]) == ("send_receipt", {"order_id": 7})
```

**3. End to end, on a real worker.** Give the test a database of its own
with the application's tables (the test runner's `isolated_database_url()`
and `hyper_setup()`), connect the application's database as its startup
would, write the declared schedules, start the queue's workers in the test
process, and wait for the result:

```python
"""shop's jobs run on a real worker.

# hyper-test: db_isolated
"""

import asyncio
import os

from hyperdjango.testkit import (
    check,
    finish,
    hyper_setup,
    isolated_database_url,
    run_main,
)

os.environ["DATABASE_URL"] = isolated_database_url()

from shop.app import app, receipts  # noqa: E402 -- after DATABASE_URL
from shop.jobs import SendReceipt  # noqa: E402


async def run() -> None:
    hyper_setup("shop.app:app", seed="shop.seed:run")
    await app.db.connect()
    await receipts.sync_schedules()  # what install(app)'s startup does
    receipts.start()
    try:
        job_id = await receipts.enqueue(SendReceipt, order_id=7)
        result = await receipts.client.wait_for_result(job_id, timeout=30)
        check(
            "the receipt job finishes with its order", result == {"order_id": 7}, result
        )

        swept = await receipts.fire_schedule("shop.close_stale_carts")
        check(
            "the hourly sweep runs now",
            await receipts.client.wait_for_result(swept, timeout=30) == 0,
        )
    finally:
        await asyncio.to_thread(receipts.stop, 15)
        await app.db.disconnect()


def main() -> bool:
    asyncio.run(run())
    return finish()


if __name__ == "__main__":
    run_main(main)
```

- `queue.fire_schedule(name)` fires a declared schedule now and returns its
  job's id: a test never waits for a cron tick.
- `client.wait_for_result(job_id, timeout=)` returns the task's result, or
  raises `JobFailedError` (it dead-lettered) / `JobCancelledError`.
- A failure path is tested by making the task raise and reading the row:
  `max_attempts=1` on the enqueue dead-letters it on the first failure
  (`hyper jobs dead-letters list` shows it, and `state = 'dead_lettered'`).
- `receipts.stop(timeout)` waits for each worker's running job; run it off
  the event loop (`asyncio.to_thread`), as above.
- A job class's own endpoint (`Job.web`) is an HTTP route of the
  application: test it with `TestClient(app)` signed in as an account
  holding the class's `web_permission`.

`docs/jobs.md`'s complete application is tested this way, from the page
itself (`pyjobby_tests/test_jobs_page_example.py`).

### Running jobs inline

Between levels 2 and 3: run a job, a DAG run or an asset materialization
**inside the test, on its event loop**, with no worker thread -- Dagster's
`execute_in_process` / `materialize`, Airflow's `dag.test()`. Nothing is a
stand-in: `hyperdjango.jobs.testing` enqueues with the engine's statements,
claims with `jorb_claim`, runs the job through the worker's own execution
(argument binding, resources, stored results, attempt logs, hooks) and
records its outcome with the worker's own writes, on the test's database; the
DAG gates, branches, mapping, skips and child runs are the database's, as in
production. The warehouse of [writing-jobs.md](writing-jobs.md#resources-and-large-results),
tested with a fake warehouse:

<!-- testing-example: warehouse/test_jobs.py -->
```python
from hyperdjango.jobs import DagRunState
from hyperdjango.jobs.testing import drive_inline, run_dag_inline, run_inline

from warehouse.app import loads
from warehouse.jobs import ExportDay, Warehouse, daily


async def test_a_day_is_exported_and_loaded() -> None:
    fake = Warehouse(dsn="fake")

    rows = await run_inline(
        ExportDay, queue=loads, resources={Warehouse: fake}, day="2026-11-01"
    )
    assert [row["order"] for row in rows] == [1, 2, 3]

    run = await run_dag_inline(daily, queue=loads, resources={Warehouse: fake})
    assert run.state is DagRunState.FINISHED
    assert run.result("wh_load") == 3 and fake.loaded == {"orders": 3}


async def test_the_nightly_schedule_loads_a_day() -> None:
    fake = Warehouse(dsn="fake")
    await loads.sync_dags()  # what install(app)'s startup does
    await loads.sync_schedules()
    (nightly,) = loads.declared

    # The run the 03:00 tick starts -- not one the test started -- driven
    # by its id.
    run = await drive_inline(
        await loads.fire_schedule(nightly.name),
        queue=loads,
        resources={Warehouse: fake},
    )
    assert run.state is DagRunState.FINISHED
    assert run.result("wh_load") == 3 and fake.loaded == {"orders": 3}
```

- `await run_inline(Job, **kwargs)` -- the job's result (a stored one read
  back), or `JobFailedError` / `JobCancelledError` / `JobSkippedError` as
  `wait_for_result` raises them. One claim/execute/record cycle per attempt,
  and a retry's backoff is not waited out. The attempts follow the
  production order: `max_attempts=` when given, else the class's declared
  `max_attempts`, else the inline worker's one (a failure is final). With no
  `queue=` the job goes on a fresh queue of its own, so the claim takes
  nothing else.
- `await run_dag_inline(dag, params=, logical_at=)` -- writes the DAG's
  definition (and those of the DAGs its child-run nodes start), triggers a run
  and drives it to its outcome, the run's `on_finished` / `on_failed` job
  included. Answers an `InlineRun`: `.state`, `.node_states` (each node's
  job's state: `finished`, `skipped`, `dead_lettered`, ...), `.results` and
  `.result(node)`.
- `await materialize_inline(["orders_daily"], partitions=[...])` -- syncs the
  assets and every declared asset upstream of them, then one materialization
  run per partition, each driven to its outcome; the runs, in order. The
  events are recorded by the statement finishing each job, as in production.
- `await drive_inline(dag_id)` -- drives a run the test did NOT start to its
  outcome, the same way: a schedule's firing (`queue.fire_schedule(name)`
  answers a DAG schedule's run id), a backfill's run, automation's
  materialization or `on_update` run (`evaluate_automations(client)` decides
  them; their ids are in `jorb_automation_decision.dag_run_id`), a
  `queue.trigger(...)`. Nothing is written first: the run is built from the
  definition or asset graph it was created from. Answers an `InlineRun`; an
  id no run holds is a `LookupError`.
- Each takes `queue=` (a `JobQueue`: its database, name and providers -- or a
  queue's name), `using=` (the Database; default the queue's, else
  `get_db()`) and `resources={Type: instance}`, which replace the queue's
  providers for that run only.
- **Nothing waits for time.** A retry's backoff and a rescheduled job's delay
  are made due at once (a real `UPDATE` of `run_at`); a durable sleep, a parked
  wait, a sensor still answering `False`, a run held by `max_active_runs` or a
  job no inline worker may claim ends the drive with `InlineRunStalled`,
  naming every job still in flight and its state -- never a hang.

This page's example, `docs/jobs.md`'s, and the complete examples of
[DAGS.md](DAGS.md) and [ASSETS.md](ASSETS.md) all run through it, from the
pages themselves (`pyjobby_tests/test_inline_page_examples.py`).

## The engine's suite

### Running it

PyJobby's tests run through the HyperDjango test runner, which treats
`services/pyjobby/pyjobby_tests/` as one of its pytest directories (with
PyJobby's own `pyproject.toml` as the pytest configuration) and runs every
file as its own job:

```bash
uv run hyper-test pyjobby                              # every PyJobby file
uv run hyper-test pytest:pyjobby:test_dxe_core         # one file
uv run hyper-test pytest:pyjobby:ops_test_smoke        # one file under ops/
uv run hyper-test --list                               # every job name
```

A full `uv run hyper-test` includes them. The runner provides the database
(see [below](#the-database-each-test-gets)); nothing needs setting up by
hand. Its session log (`logs/test_runs/…`) holds the whole transcript — run
it bare and read the log, never pipe it.

A file states what the runner must give it in comment lines at its top, which
the runner reads before it starts the file:

| Line                                    | What the runner does                                                     |
| --------------------------------------- | ------------------------------------------------------------------------ |
| `# hyper-test-opt-in: <marker>`         | runs the file only when named exactly, passing `-m <marker>` (below)      |
| `# hyper-test-concurrency: exclusive`   | runs it alone on the host: nothing else in flight (the throughput files)  |
| `# hyper-test-timeout: <seconds>`       | its own wall-clock bound instead of the runner's default                  |

A file that needs memory past the runner's per-file ceiling declares
`# hyper-test-max-rss-mb: N`.

### Coming from the standalone suite

The standalone PyJobby's harness (a Makefile, shell scripts that started and
reset a test PostgreSQL, `JOBS_TEST_DSN`, pytest-xdist with a database per
xdist worker, its own CI workflow) is gone; each of its jobs is the
platform runner's now:

| Standalone                                     | Here                                                                 |
| ---------------------------------------------- | -------------------------------------------------------------------- |
| `make setup-db`, `scripts/setup-test-db.sh`    | nothing: the runner leases a database from the host's pool           |
| `JOBS_TEST_DSN`                             | `hyperdjango.testkit.isolated_database_url()`, handed to every file   |
| `make test`, `make test-parallel` (xdist)      | `uv run hyper-test pyjobby` — every file its own job, run in parallel lanes |
| one database per xdist worker                  | one **schema** per file, on the run's database ([below](#the-database-each-test-gets)) |
| `make lint`, `make format`                     | `uv run ruff check .`, `uv run ruff format .` at the repository root |
| `make coverage`                                | a pytest run with `--cov` (the floor is `fail_under` in `services/pyjobby/pyproject.toml`) |
| the wheel-ships-SQL CI check                   | gone with the SQL files: the schema is the models, rebuilt per file  |

Six files run **only when named exactly**, each declaring
`# hyper-test-opt-in: <marker>`: the runner then passes `-m <marker>`, and no
full run or broad pattern selects them.

| Job                                       | Marker        | Why it is opt-in                                                  |
| ----------------------------------------- | ------------- | ----------------------------------------------------------------- |
| `pytest:pyjobby:test_performance_benchmarks` | `performance` | throughput measurements; see the next section                     |
| `pytest:pyjobby:test_notify_gating_throughput` | `performance` | what gating each NOTIFY is worth to enqueue and completion throughput |
| `pytest:pyjobby:test_claim_contention_throughput` | `performance` | the claim lock's bounded wait against the try-lock: workers used, wasted round trips, rate |
| `pytest:pyjobby:test_job_tags_throughput` | `performance` | what tagging costs a write |
| `pytest:pyjobby:ops_test_disruptive`      | `disruptive`  | restarts the host's PostgreSQL instance, every other database on it included |
| `pytest:pyjobby:ops_test_soak`            | `soak`        | holds sustained load for minutes (`PYJOBBY_SOAK_SECONDS`, `PYJOBBY_SOAK_RATE`) |

A `performance` test never lives beside correctness tests: the opt-in is per
file, so a measurement inside a mixed file could not be run at all. Each
subject's measurements are its `*_throughput.py` file.

### The `performance` marker

`addopts` in `pyproject.toml` carries
`-m "not performance and not disruptive and not soak"`, so throughput tests
never run in the default suite or in a full run. This is not squeamishness —
see [rule 7](#7-a-throughput-assertion-cannot-share-a-machine). Run them
deliberately, alone, and read the printed numbers in the session log:

```bash
uv run hyper-test pytest:pyjobby:test_performance_benchmarks
```

That reaches the file that declares the marker as its opt-in. Each subject's
measurements are in its own `*_throughput.py` file, beside the correctness
file whose helpers it imports (`TestNotifyGateThroughput` in
`test_notify_gating_throughput.py`; `TestClaimLockTimeout` and
`TestCappedClaimThroughput` in `test_claim_contention_throughput.py`), and
`addopts` deselects every `performance` test in every other runner
invocation: the runner adds `-m <marker>` only for a file that declares
`# hyper-test-opt-in:`.

`-m` is single-valued, so **any `-m` given replaces the exclusion** rather
than narrowing it. `-m "not slow"` silently re-admits every performance test
that is not also marked slow.

They are permanent, not disposable: `TestNotifyGateThroughput` rebuilds the
deleted `job_state_change` firehose to measure against, so the reason it was
deleted stays a measurement instead of decaying into a claim in a comment.

**What the marker holds is comparisons between configurations, and nothing
else.** A `performance` test never runs in a full run or in CI, so an invariant asserted only
inside one is an invariant no commit is ever checked against. Claim
exclusivity — _every job claimed exactly once under concurrent claimers, none
lost, none claimed twice, none left behind_ — used to be reachable only that
way, as a line inside the timeout sweep and the throughput comparison. It is
now `TestClaimExclusivityUnderContention` in `pyjobby_tests/test_claim_contention.py`,
which runs in every full run and in CI: twelve concurrent claimers draining
600 jobs, once against a capped queue (every claim takes the per-queue
advisory lock) and once against an uncapped one (no lock at all, exclusivity
resting on `FOR UPDATE … SKIP LOCKED`), in **0.4 s** together. Exactly-once is
an invariant, not a number — it does not become true at 2,000 jobs and false
at 600 — so scale here buys only the _chance to break it_, and both tests were
confirmed to fail against a `jorb_claim` with its row locking removed (2,487
and 2,888 claims for 600 jobs).

What is left behind the marker, in `test_claim_contention_throughput.py`, is the tuning evidence and nothing
that has to hold: `TestClaimLockTimeout` sweeps five `lock_timeout` settings to
justify the shipped 50 ms, and `TestCappedClaimThroughput` prices the bounded
wait against the try-lock it replaced. Their remaining full-drain assertions
are measurement preconditions — _this timed interval covers the same work as
the other conditions_ — not the invariant, which is why they now say so.

Both benchmarks edit the installed `jorb_claim_queue_lock` **in the catalog**
(`ALTER FUNCTION … SET lock_timeout`, `CREATE OR REPLACE` of the old try-lock
body). That is permanent for every later test on that schema, and invisible
to the schema fingerprint. The sweep scopes each change to a `claim_lock_timeout()` context
manager so the restore also runs on `KeyboardInterrupt` and on cancellation —
and because no `finally` survives a SIGKILL, an OOM kill or a test process
dying, `conftest._reset_claim_lock` reasserts the shipped definition (body
_and_ settings, from the model's declaration `hyperdjango.jobs.models.JORB_CLAIM_QUEUE_LOCK`) before every test
in the suite. Without that, one killed benchmark leaves a database where every
later claim stampedes or gives up in a millisecond, silently, forever.

## The database each test gets

Every test file runs as its own runner job against the run's leased database
and its **own schema**: the runner hands the file a URL
(`hyperdjango.testkit.isolated_database_url()`) whose `search_path` is that
schema, and every job-engine table the file touches lives there. That isolation
is required, not an optimization: `jorb_worker`, `jorb_queue`, and the
aggregate views are global to an install, so files sharing one schema would
see each other's rows and delete each other's data mid-test. It also lets
tests assert exact global counts. Nothing in the suite creates or drops a
database.

Inside a file the tests run one at a time, each with its own platform
`Database` on the file's schema (the `database` fixture; `db_pool`,
`db_connection` and `clean_db` are the same object under the names older
tests take it by).

**The schema fingerprint.** `conftest._install_schema` keeps, as the file's
schema's own comment, a SHA-256 of what the models would build: every
table's DDL (`generate_ddl_for_model`, in `hyper setup`'s order) and every
declared function, trigger and view statement. If it has changed, the file's
schema is dropped and recreated (`DROP SCHEMA … CASCADE` on the current
schema only) and rebuilt by `hyperdjango.jobs.schema.install()` — the platform's
`setup_schema` over the models, exactly what `hyper setup` runs. pyjobby is
forward-only with one declared schema, so a schema installed from an older
revision of the models is simply wrong — and it fails as `function does not
exist` / `column does not exist`, which reads like a product bug rather than
a stale fixture. Editing a model (or a function body it reads) is therefore
the whole of a schema change; nothing else needs touching.

### The trap: a URL without the file's schema

**A test that writes through the `database` fixture but reads through a URL
it built itself is testing nothing.** The file's schema is carried by its
URL's `search_path` options; a URL rebuilt from host, port and database name
drops them and reaches some other schema, and the assertion passes or fails
on unrelated rows. Every process a test starts — a worker, a server, a
`hyper jobs` subprocess, a second session — must be handed the same URL.

The rule: anything that needs a database URL takes the `database_url`
fixture. To point a command at a wrong database, port or role, use
`pyjobby_tests/utils/cli.py`'s `url_variant(database_url, ...)`, which
replaces only the named components and keeps the query string — the
`search_path` options among it.

### Cleanup is `DELETE`, and that matters

`ensure_clean_database` is autouse and runs `DELETE` (not `TRUNCATE`) before
every test. That is correct for correctness tests and quietly fatal for plan
tests — a deleted row is not a gone row. See
[rule 6](#6-truncate-before-seeding-a-ratio-threshold-does-not-rescue-you).

## Shared test infrastructure

Reusable pieces live in the suite itself; extend these rather than writing
one-off scaffolding.

| Piece                                  | What it gives you                                                                                                                                      |
| -------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `live_worker` fixture (`conftest.py`)  | a REAL `Worker` running in-process (registry, heartbeat, LISTEN wakeups, DXE checkpoint binding); call it again for a second worker                 |
| `wait_for_job_state(conn, id, states)` | poll a job to a target state with a useful failure message                                                                                             |
| `unique_queue` / `test_id` fixtures    | per-test namespacing so tests never collide on shared tables                                                                                           |
| `database` / `database_url` fixtures   | the file's platform `Database`, and the URL that reaches the same schema (hand it to every process a test starts)                                      |
| `job_client`, `client` fixtures        | a `JobClient` on the file's database                                                                                                                   |
| `front` / `web_admin_client` fixtures  | the service front in process (`pyjobby_tests/utils/front.py`: `FrontHarness`, signed-in `FrontClient`s by `Role`, `FrontSocket` for `/ws`, minted keys) |
| `pyjobby_tests/dxe_jobs.py`            | shared job classes (`OkJob`, `FailJob`, `SlowJob`, `StepPipelineJob`, `SleeperJob`, `PingJob`, `PongJob`, …) resolved by dotted path like production jobs |
| `pyjobby_tests/schema_fixtures.py`     | `ScratchSchemas`: throwaway schemas in the file's database, for tests that install into an empty schema or damage one on purpose                       |
| `pyjobby_tests/utils/factories.py`             | v1-safe row builders (aware UTC, non-NULL jsonb)                                                                                                       |
| `hyperdjango/jobs/procs.py`                     | launch real `hyper jobs ...` processes and reap their process groups                                                                                |
| `pyjobby_tests/utils/faults.py`                | fault injection and the side-effect ledger                                                                                                             |
| `pyjobby_tests/utils/plans.py`                 | seeding and assertions for query-plan tests                                                                                                            |
| `pyjobby_tests/utils/cli.py`                   | `jobs_cli` / `run_cli` (a `hyper jobs` command in process), `run_doctor` + `doctor_findings` (the CI report, parsed), `url_variant`             |
| `pyjobby_tests/utils/sessions.py`              | `held_transaction` / `on_own_thread`: a second session on a thread of its own, for two transactions that really contend                               |
| `pyjobby_tests/utils/claims.py`                | `claim_once` through the worker's own claim statement, and the queue's advisory key (`CLAIM_LOCK_KEY`)                                                  |
| `pyjobby_tests/utils/counting.py`              | `counted_client`: the database round trips a client call really makes                                                                                  |
| `pyjobby_tests/utils/dxe.py`                   | `bound_job`: a real `Job` bound to a real `Worker`, no claim loop, for replay decisions                                                              |
| `pyjobby_tests/utils/listening.py`             | `until_listening`: wait for the platform's LISTEN hub before a test NOTIFYs                                                                             |
| `pyjobby_tests/utils/logs.py`                  | `captured_log`: what the engine logs through the platform logger, line by line                                                                         |
| `pyjobby_tests/utils/metrics.py`               | `parse_samples` / `jobs_samples` for an exposition, `jobs_collectors_bound` to bind the collectors                                               |
| `pyjobby_tests/utils/retries.py`               | `assert_jittered`: the one-sided jitter window a retry delay must land in                                                                              |
| `pyjobby_tests/utils/side_tables.py`           | the application tables tests write beside the engine's (the effect ledger's `EffectRow`, …), as models built through the platform                      |
| `pyjobby_tests/utils/states.py`                | `admitted_states`: the job states the schema's CHECK admits, read from the catalog                                                                     |
| `hyperdjango.testkit.pgcluster`                | throwaway PostgreSQL clusters a test owns (TLS, standbys), for the driver's connection tests                                                           |

### `hyperdjango/jobs/procs.py` — real processes

A command that parses `--help` proves nothing. These helpers start the
actual command — through `command_argv(command, *args)`, the argv that runs
`hyper jobs <command>` through the installed `hyper` script in the
environment's `bin`, which finds the engine's commands among the platform's
own (`hyperdjango.commands.PLATFORM_COMMAND_GROUPS`), the same file `uv run
hyper` runs — wait for an
observable effect, and reap it:

- `spawn(*args)` — `start_new_session=True`, so the child gets its **own
  process group**. Every kill here is a group kill: the direct child is the
  `uv` wrapper, and killing only it leaves the fleet behind it polling and
  claiming other tests' jobs.
- `daemon(...)` — a context manager that **fails the test if the process died
  during startup**. A daemon that exits immediately (bad flag, unreadable
  config, import error) is otherwise indistinguishable from one running
  quietly.
- `wait_until(predicate)` — polls an async predicate and returns the truthy
  value so the caller can assert on it.
- `free_port()` / `port_is_open()` — for tests that bind a server.
- `write_config_toml(path, *, priority_ceiling=, app_version=,
  liveness_grace_seconds=, job_packages=)` — a `jobs.toml` declaring the
  keys given (a key left None is not written; `job_packages` is the
  `[worker] jobs` table, `("pyjobby_tests",)` for a test whose spawned worker
  runs the suite's job classes) and no database: every spawned process is
  handed the URL on its command line. Its parameters are `JobsConfig`'s own
  keys, so a harness cannot write one the loader refuses as unknown. A test
  that wants a `JOBS_*` override instead passes it in the spawned
  process's `env`.

### `pyjobby_tests/utils/faults.py` — break it for real

Durability claims are only worth the failures they have actually survived, so
nothing here is simulated:

- `kill_backends(database, pids)` — `pg_terminate_backend` on a worker's
  server-side backends, indistinguishable from a failover to the victim. It
  waits until they are gone from `pg_stat_activity`, so the fault has really
  landed when the call returns. `new_backends(database)` diffs
  `pg_stat_activity` around a worker's startup to identify exactly that
  worker's connections (files share the run database, so each test process
  tells its own backends by the `application_name` conftest puts in its URL).
- `sigkill_group(proc)` — `SIGKILL` to a real worker's process group. **No
  SIGTERM first**, deliberately: the graceful-shutdown handler must never run,
  so nothing deregisters from `jorb_worker` and no terminal state is written.
  That is the failure the monitor's dead-worker sweep exists for. Returns -9.
- `age_worker_heartbeats` / `age_claim` — backdate the registry or a claim so
  a test reaches the monitor's grace period without sleeping through it.
- `write_worker_config(tmp_path)` — the `jobs.toml` the real `hyper jobs worker`
  launcher requires; it names no database (the launcher gets
  `--database`) and no key, so every setting takes its default.

**The side-effect ledger** is the other half. Proving that a step "did not
re-execute" needs an observable effect _outside_ the checkpoint table —
otherwise the test asks the checkpoint table whether the checkpoint table is
right. `jorb_test_effect` is a test-only table (not in the engine's schema; its model is in `pyjobby_tests/utils/side_tables.py`), created
on demand and scoped by `tag` (tests pass their unique queue name), and jobs
append one row per real execution. `record_effect(database, ...)` writes
through the worker's own `Database` (inside a `transaction()` it is part of
the job's transaction); `record_effect_out_of_band(database_url, ...)` opens a
separate `Database` and commits immediately, which is what lets a test see
that a transactional write is _staged but not committed_ and kill at exactly
that instant.
`effect_counts` / `effect_counts_per_job` return dicts, for exact-value
assertions rather than "at least one".

### `pyjobby_tests/utils/plans.py` — plan assertions

- `seed_for_plans(database)` — 20,000 rows in the shape a real steady state has: a
  large terminal history, a small live set, timestamps spread over 60 days. It
  **`TRUNCATE`s first** and leaves the table `VACUUM (ANALYZE)`d, so the
  measurement does not depend on what ran before it.
- `reset_job_tables(database)` — `TRUNCATE … RESTART IDENTITY CASCADE`.
- `settle(database)` — `VACUUM (ANALYZE)`; never `VACUUM FULL` (exclusive lock,
  and not what production looks like). `ANALYZE` alone is not enough: only
  `VACUUM` sets the visibility map, and until it is set an index-only plan is
  costed as though every tuple needed a heap fetch — which is enough to make
  the planner pick a sequential scan and the gate report a design flaw that
  its own seeding created.
- `plan_for(database, sql, *args)` — `EXPLAIN (ANALYZE, BUFFERS, TIMING OFF)`.
- `rows_removed_by_filter(plan)` — summed across nodes; the discard can happen
  at any of them. See [rule 5](#5-no-seq-scan-is-necessary-and-not-sufficient).
- `buffers_in(plan)` — from the **root node only**. EXPLAIN reports buffers
  cumulatively up the tree, so summing every node counts each child once per
  ancestor and reports a query as several times more expensive than it is.
- `assert_no_seq_scan(plan)`, `assert_reads_far_less_than_a_scan(database, plan)`
  (the probe touched under a tenth of what reading the table costs, calibrated
  against the table's _current_ page count).

### `hyper jobs bench` — the permanent benchmark harness

Every number in `docs/SCALE.md` was once measured by a script that was then
thrown away. `hyper jobs bench` is the replacement: each subcommand _reproduces_ one
of those measurements.

| Subcommand         | What it measures                                                                                                                                                                                                                                                                                                              |
| ------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `hyper jobs bench enqueue` | insert throughput and what NOTIFY costs at the commit lock; three modes (`production`, `serial_contrast`, `bulk_contrast`) and five trigger variants                                                                                                                                                                          |
| `hyper jobs bench claim`   | claim throughput through the real `jorb_claim()`, lock contention, and what a capped queue _sustains_ — five interleaved arms                                                                                                                                                                                                 |
| `hyper jobs bench e2e`     | real `hyper jobs worker` worker processes: finished jobs/s, plus `enqueue_to_finished` and `claim_to_finished` latency separately                                                                                                                                                                                                           |
| `hyper jobs bench notify`  | notifications per job lifecycle, **unobserved and observed**, because on a demand-gated schema that question has two correct answers                                                                                                                                                                                          |
| `hyper jobs bench plans`   | `EXPLAIN (ANALYZE, BUFFERS)` every hot query in **two states** (caught up and backlogged); **exits non-zero on a sequential scan of any gated table, or on a discard budget overrun**. Its sweep cases are derived from monitor.py's `SWEEP_*_SQL` constants, so a new sweep with no gate entry is an error rather than a gap |
| `hyper jobs bench resolve` | per-job class resolution in four interleaved arms — cached, the `--reload` mtime check, no cache at all, and a real re-import. Each arm reports whether the class object was actually rebuilt, so an arm that stops doing what it is named cannot publish the wrong number                                                    |
| `hyper jobs bench replay`  | what a long checkpoint log costs to resume — a resume loads every step a job ever recorded, and a durable machine records one per transition _and_ one per idle wake, so this is the number that decides how long such a machine may live                                                                                     |
| `hyper jobs bench all`     | everything, with one summary table                                                                                                                                                                                                                                                                                            |

`hyper jobs bench plans` **is the gate** (a full test run drives it through
`pyjobby_tests/test_bench.py`), and it is the only subcommand safe to gate
on: it asserts plans, not durations.
Its `--planner-setting enable_indexscan=off` exists to prove the gate actually
fires.

Cross-cutting flags: `--json` (stable keys, for diffing two runs), `--repeat N`
and `--warmup/--no-warmup`, and the busy-database guard (`--max-existing-jobs`,
`--force`) which refuses to run alongside real work — that measures the
contention, not the platform. `hyper jobs bench enqueue` will not disable triggers
without `--allow-trigger-toggle`, and restores them from a `finally`, a SIGTERM
handler, _and_ an `atexit` hook on a fresh connection: a
`jorb_enqueued_notify` left disabled is a silent install-wide outage, not a
slow query.

`pyjobby_tests/test_bench.py` tests the harness itself at tiny N — the JSON keys, the
non-zero exit, the trigger restoration under an exception, and that cleanup
removes exactly what the run created. A benchmark nobody trusts is worse than
no benchmark, because its numbers get written into documents and then
defended.

## How to measure

Eight rules. Each one is here because breaking it produced a published number
that was wrong.

### 1. One transaction per job

A bulk insert amortises a single commit — and a single NOTIFY commit-lock
acquisition — over the whole batch. `docs/SCALE.md` once quoted **67k rows/s**
for enqueue from a 20,000-row single-statement insert. Real enqueue is roughly
**6x** slower than that; the bulk figure described a path nobody runs.

`hyper jobs bench enqueue` still measures it, labelled `bulk_contrast`, precisely so
it cannot be quoted as the answer. `production` is concurrent, one transaction
per job. Measure the shape production writes in.

### 2. Some costs only exist under concurrency

Committing a transaction that issued a `NOTIFY` takes a **global exclusive
lock** held to the end of that commit, because notifications must be delivered
in commit order and commit order is not settled until commits finish. Every
notifying commit therefore serialises against every other one.

A single client has nothing to serialise against. Measured serially, the
NOTIFY cost is **3%** — noise, "not worth touching". Measured concurrently on
the same schema it is **62%** (~2.6x). A serial number for a concurrent cost
is not merely imprecise; it points the wrong way.

Corollary: the lock is per **commit**, not per notification. Silencing one of several ungated channels recovered _nothing_
(the three-per-lifecycle `job_state_change` firehose: ceiling unmoved; gating
`jorb_done` while the firehose survived: 1.01x). Deleting the last ungated
channel recovered everything (**2.63–2.95x** on the completion path). Partial
trimming is worth exactly zero until a commit path reaches zero notifications.

### 3. Interleave the arms; report a median and its spread

Running all of arm A and then all of arm B lands every bit of machine drift —
accumulating dead tuples, an autovacuum waking up, a checkpoint, another
process starting — on the ratio you are about to publish.

`hyper jobs bench claim` once reported the uncapped rate moving **15x** on an entirely
unchanged schema, purely because the box got busy between the two halves.

So: alternate rounds (`for _ in range(repeat): for arm in arms:`), discard a
warm-up round, and reduce by **median plus spread**. A median with a 3x spread
is also noise, and a reader who cannot see the spread will believe the median.
`bench.summarize()` reports `spread_pct` for exactly this reason, and the
in-suite benchmarks use the same round-robin shape (`_measure()` in
`pyjobby_tests/test_notify_gating_throughput.py`, the timeout sweep in
`pyjobby_tests/test_claim_contention_throughput.py`).

### 4. Assert the plan, not a duration

Timings flake on a loaded CI box and pass on a fast one **with the index
dropped**. A plan is a fact; a duration is a statement about hardware.

"Did this query stop using its index" is also the regression that stays
correct while getting slower forever — the one you otherwise discover in
production, months in, when the table is finally big enough to matter.

Where a number is unavoidable, gate on the _waste_ rather than the rate. The
claim-lock timeout sweep measured 627 / 839 / 766 / 830 / 862 claims/s on a
quiet box and 219 / 616 / 691 / 618 / 239 on a loaded one — unusable — while
the empty-return counts stayed a clean step function in both. The assertions
are on the empty returns.

### 5. No-seq-scan is necessary and NOT sufficient

An index scan that reads every row and discards every row is **not a
sequential scan**, passes a seq-scan assertion, and costs the same.

This hid a real defect in the checkpoint sweep for a long time. The original
`jorb_step JOIN jorb` form planned as a merge join driven by `jorb_pkey`:
**20,000 rows removed by filter and 534–1,194 buffers to delete nothing**,
every cycle, growing with the table forever. It passed every seq-scan check it
was given.

Always pair the access-method assertion with `rows_removed_by_filter(plan)`,
and prefer an exact expectation (`== 0` in the steady state) over a bound.
Ordering counts too: `ORDER BY id` on the retention probe makes the planner
take the pkey and filter everything — 465 buffers, 20,000 rows discarded —
where ordering by the indexed expression is a **2-buffer** index scan.

### 6. Truncate before seeding; a ratio threshold does not rescue you

Plan tests are bloat-sensitive. The autouse cleanup uses `DELETE`, so each
20k-row seed lays its rows across the pages the last one left behind. After a
handful of plan tests the heap holds several times the live rows, the same
query touches proportionally more buffers, and assertions start failing purely
because of what ran earlier — the classic file that passes alone and fails in
a suite.

Plain `VACUUM` does not rescue it either: it marks pages reusable rather than
returning them, so the table stays large and the rows stay spread.

**And a ratio threshold does not rescue it.** Dead tuples inflate the table's
page count _and_ the buffers the probe touches, so both sides of
`touched * 10 < pages` move together and the assertion drifts out of meaning
in either direction. Calibrating against the current size (as
`assert_reads_far_less_than_a_scan` does) is still right — an absolute
threshold looks precise and is not, and a gate that only passes after
`VACUUM FULL` is a gate everyone learns to ignore — but it is a second line of
defence, not a substitute for starting from a truncated table.

Use `seed_for_plans()` / `reset_job_tables()`. `hyper jobs bench`'s own
`cleanup_queue()` VACUUMs after every run for the same reason: a tool that
silently degrades every other query on the database it shares is not usable
infrastructure.

### 7. A throughput assertion cannot share a machine

Under `-n 4`, a throughput test measures the contention between xdist workers,
not the code. The notify-gate benchmark reported **1.24x** for a change that
measures **2.63x** on a quiet box — a failing assertion for a real, large win.

A performance test that fails because the machine is busy trains everyone to
ignore performance tests. That is why they carry the `performance` marker,
are excluded by `addopts`, and why `test_performance_benchmarks.py` runs in the runner's exclusive lane (`# hyper-test-concurrency: exclusive`), alone on the host.

### 8. The test for a new index or rollup is _who pays when it is unused_

Not "is it cheap". Both of the following are "add an index or a table to make
a read cheaper", and only one of them was accepted:

- **Rejected — the cumulative per-queue counter rollup.** An O(1)
  database-sourced per-queue completion counter (no such series exists)
  means every state transition in a queue
  updates one row: ~1,100 updates/s funnelled onto a handful of tuples, on the
  write path, forever, to make a read cheaper that happens once per scrape.
  Every job pays whether or not anybody reads the counter.
- **Accepted — tags as `jorb_tag` rows.** A tag is a fact the database
  filters on, so it is rows with a B-tree lookup index rather than a field of
  a JSON document. An untagged enqueue is the same bare INSERT it always was
  (only a tagged job runs the statement that also writes its tag rows), so it
  charges nothing to the jobs that do not use it;
  `pytest:pyjobby:test_job_tags_throughput` measures the tagged arms with the
  arms interleaved (rule 3).

The full numbers and the rest of the write-path decisions are in
[SCALE.md](SCALE.md) — read them there rather than restating them here, so
there is one place to update when they are re-measured.

## What makes a test worth having

### Coverage is a diagnostic, not a target

The floor lives in `pyproject.toml` (`fail_under`, currently **89%**) so it can
only ratchet upward. It applies to a run that measures coverage; the
platform runner's jobs do not measure it.

**Read that number as a map of unexercised behavior, never as a score to
maximize.** Line coverage cannot see whether a subsystem is _wired up_ (a
module at 97% with no entry point is fully covered and never runs), whether
its state machine is _reachable_ (a query against a state nothing writes is
covered and a no-op), or whether the assertion that passed was _meaningful_
(a spawned process that dies before asserting still executes every line on
its way down). That is why the entry-point tests launch real
`hyper jobs` processes and assert observable effects, and why the mutation-control habit
below exists.

### What to do instead

1. Run coverage to **find** untested regions, then ask: _what contract is
   untested here?_ Write a test for that contract. Never write a test whose
   purpose is to touch a line.
2. **Mutation-test your own assertion.** Break the implementation on purpose —
   drop the index, delete the trigger, remove the fence, return the wrong
   epoch — and confirm the test fails. An assertion that has never been seen
   to fail is a hypothesis, not a test. Build the control into the test where
   you can: the epoch-fencing suite fires every fenced statement at a
   superseded epoch _and_ keeps a positive control at the current epoch, so a
   statement that simply stopped working could never pass.
3. **Prefer real processes and real databases to mocks.** Start the real
   `hyper jobs` process, drive the real command, kill the real process group, assert
   the observable outcome. A test that would still pass if the feature were
   unwired is not testing the feature. (This is the direct lesson of the 97%
   scheduler with no entry point.)
4. **Assert exact values**, not `is not None` / `isinstance` / `in (...)`. A
   type check passes against a broken implementation. Prefer
   `effect_counts(...) == {"first": 1, "second": 1}` over "at least one".
5. **Pin a defect's contrast, not just its fix.** The clearest example is
   `KILL_WINDOW_CASES` in `pyjobby_tests/test_dxe_faults.py`: the same fault (SIGKILL
   in the window between a job's database write and its checkpoint) injected
   into the same code shape, once with `step()` and once with `transaction()`.

   The ledger counts what really executed; the checkpoint table is never
   consulted for the claim.
   - `transaction()` — after the kill `{attempt: 1}` (the write is staged,
     invisible, and never commits); at the end `{attempt: 2, write: 1}` —
     **exactly once**.
   - `step()` — after the kill `{attempt: 1, write: 1}` (the write committed
     on its own); at the end `{attempt: 2, write: 2}` — **at least once**.

   That duplicate is not a bug in `step()`; it is what at-least-once means,
   and it is why `transaction()` exists. Pinning both rows is what stops the
   two primitives being "simplified" back into one.

6. Suspect any test that cannot fail: no assertion on the subject, an
   assertion satisfied by the setup alone, or a swallowed exception.
7. When a bug is found, the fix is a **behavioral** test at the contract level
   plus the source change — not a line-coverage bump.

## CI

PyJobby has no CI of its own: it is part of the HyperDjango repository's.
That workflow (`.github/workflows/ci.yml` at the repository root) runs
`ruff format --check .` and `ruff check .` over the whole tree, then the full
`uv run hyper-test` run under each native build (Debug, ReleaseSafe,
ReleaseFast) against PostgreSQL 18 — and a full run includes every PyJobby
file except the opt-in ones above. So:

1. Every file installs the schema through `hyperdjango.jobs.schema.install()` (what
   `hyper setup` runs) into its own schema, and
   `pyjobby_tests/ops/test_doctor_schema.py` drives `hyper jobs doctor` and
   `hyper jobs db setup` against installed and damaged schemas — proving a
   fresh install is actually usable, not just that the install returned.
2. Every invariant is in _that_ run (`performance` tests are excluded by
   `addopts`; see rule 7) — see [the `performance` marker](#the-performance-marker)
   for the rule that keeps it that way, and for the claim-exclusivity tests
   that moved there because of it.
3. The plan gates run inside it: `pyjobby_tests/test_bench.py` runs
   `hyper jobs bench plans` against a seeded schema and checks its verdict, and
   `pyjobby_tests/test_scale_plans.py` asserts the hot queries' plans
   directly. They are the only performance-adjacent checks a full run makes,
   because they assert plans rather than durations (rule 4).
