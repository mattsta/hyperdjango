"""
Pytest configuration and fixtures for pyjobby tests, on the platform database.

Every test file runs as its own hyper-test job against the runner's leased
database and its OWN schema (``isolated_database_url()``: the schema is the
connection's search_path), so files never see each other's rows and nothing
here creates or drops a database. Isolation inside a file:

1. Unique queue/job names per test (via the test_id fixture).
2. Pre-test cleanup of every pyjobby table (a clean slate before each test).
3. One platform ``Database`` per test (pg.zig: its pool, its transactions —
   a verb's ``db.transaction()`` joins one the test opened).
"""

import asyncio
import contextlib
import gc
import hashlib
import os
import socket
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

import pytest
import pytest_asyncio
from hyperdjango.auth.user import RBAC_MODELS
from hyperdjango.database import Database, set_db
from hyperdjango.jobs import db as pjdb
from hyperdjango.jobs import schema as pjschema
from hyperdjango.jobs.backfills import top_up_backfill
from hyperdjango.jobs.client import JobClient
from hyperdjango.jobs.front import FrontSettings
from hyperdjango.jobs.keys import FRONT_MODELS
from hyperdjango.jobs.models import JORB_CLAIM_QUEUE_LOCK, MODELS
from hyperdjango.jobs.pj import Worker
from hyperdjango.models import generate_ddl_for_model, model_schema_objects
from hyperdjango.schema_setup import setup_schema
from hyperdjango.testkit import isolated_database_url, override_setting
from hypothesis import settings as hypothesis_settings

from pyjobby_tests.utils.front import (
    SECRET_KEY,
    FrontClient,
    FrontHarness,
    Role,
    provision_access,
)
from pyjobby_tests.utils.metrics import jobs_collectors_bound
from pyjobby_tests.utils.pages import ExamplePackages

# Hypothesis's per-example deadline (200ms by default) measures WALL CLOCK,
# and under pytest-xdist the wall clock measures the machine's load rather
# than the code: a pure-arithmetic example that takes microseconds alone
# blows 200ms while four workers saturate the box. That was this suite's
# recurring "one failure per full -n 4 run, always passes in isolation"
# family — every recent instance was a no-database hypothesis test.
# Per-example slowness is still bounded by the per-test timeout, so the
# deadline bought nothing here but noise. The "deadline-proof" profile
# exists to DEMONSTRATE the mechanism on demand:
# HYPOTHESIS_PROFILE=deadline-proof makes the same tests fail
# deterministically with DeadlineExceeded.
hypothesis_settings.register_profile("pyjobby", deadline=None)
hypothesis_settings.register_profile("deadline-proof", deadline=0.001, max_examples=20)
# env-boundary: the test run choosing its own Hypothesis profile.
hypothesis_settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "pyjobby"))


# ============================================================================
# Test Isolation Helpers
# ============================================================================


def unique_name(base: str) -> str:
    """
    Generate a unique name for test isolation.

    Args:
        base: Base name to make unique

    Returns:
        Unique name with UUID suffix
    """
    return f"{base}_{uuid.uuid4().hex[:8]}"


@contextlib.contextmanager
def reserved_unused_port() -> Iterator[int]:
    """A localhost TCP port that REFUSES connections for as long as the
    context is open.

    Binding, reading the port and closing again -- the obvious version --
    hands out a port nothing owns: under `-n auto` a sibling worker (or any
    process on the box) can take it between the close and the assertion, and
    then the "unreachable database" test connects to something real. So the
    socket stays bound for the whole test.

    Bound but never listen()ed, and deliberately WITHOUT SO_REUSEADDR:
      * no listener means the kernel answers a connect with RST, which is
        the ECONNREFUSED these tests are about;
      * no SO_REUSEADDR means any other bind of this port fails with
        EADDRINUSE instead of quietly sharing it, which is what makes the
        reservation a reservation.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        yield int(sock.getsockname()[1])
    finally:
        sock.close()


@pytest.fixture
def test_id(request) -> str:
    """
    Generate a unique test identifier based on test function name.

    This provides a stable, readable identifier for each test that can be
    used for queue names, job class prefixes, etc. to ensure test isolation.

    Returns:
        str: Unique test identifier (e.g., "test_worker_handles_exception_a1b2c3d4")
    """
    # Get test function name and add short UUID for uniqueness across runs
    test_name = request.node.name
    # Truncate long names and add UUID
    short_name = test_name[:30] if len(test_name) > 30 else test_name
    return f"{short_name}_{uuid.uuid4().hex[:8]}"


@pytest.fixture
def unique_queue(test_id: str) -> str:
    """
    Get a unique queue name for this test.

    Returns:
        str: Unique queue name that won't conflict with other tests
    """
    return f"q_{test_id}"


def _with_application_name(url: str, name: str) -> str:
    """``url`` with ``application_name=name`` among its query parameters (the
    runner's own parameters, its search_path options among them, kept)."""
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query) if k != "application_name"]
    query.append(("application_name", name))
    # quote, not quote_plus: a connection URI percent-decodes and nothing
    # more (libpq's rule), so a "+" would reach the server as itself.
    return urlunsplit(parts._replace(query=urlencode(query, quote_via=quote)))


# The runner's leased database, with this file's own schema as its search_path,
# and an application_name of this process's own (the runner runs one file per
# process): files share the run database, so a test reading pg_stat_activity
# (tests/utils/faults.py) tells its own backends by this name.
TEST_DATABASE_URL = _with_application_name(
    isolated_database_url(), f"pyjobby_test_{os.getpid()}"
)

# ============================================================================
# Schema install (once per session, into this file's schema)
# ============================================================================


def _schema_fingerprint() -> str:
    """Content hash of what the models would build: every table's DDL, in
    the order ``hyper setup`` creates them, then every declared function,
    trigger and view statement -- so any change to a model, or to a function
    body it reads, re-fingerprints. The platform's account and RBAC tables
    are among them: the front's tests sign in, and ``hyper setup`` builds
    those tables beside PyJobby's, and so are the front's API keys
    (``hyperdjango.jobs.keys``)."""
    digest = hashlib.sha256()
    for model in [*RBAC_MODELS, *FRONT_MODELS, *MODELS]:
        for statement in generate_ddl_for_model(model):
            digest.update(statement.encode())
            digest.update(b"\0")
    for statement in model_schema_objects(MODELS).statements():
        digest.update(statement.encode())
        digest.update(b"\0")
    return digest.hexdigest()


#: Where the fingerprint of the install is kept: the file's schema's own
#: comment, so the harness adds no table to the schema it tests.
_SCHEMA_OID = "(SELECT oid FROM pg_namespace WHERE nspname = current_schema())"


async def _install_schema(database: Database) -> None:
    """Make this file's schema match the CURRENT models, rebuilding it when
    it does not.

    pyjobby is forward-only with one declared schema, so a test schema
    installed from an older revision is simply wrong -- and it fails in a way
    that looks like a product bug ("function does not exist") rather than a
    stale fixture. Fingerprinting what the models build and reinstalling on
    any change means editing a model is all a schema change ever requires.
    The rebuild drops and recreates THIS file's schema only (the runner
    leased it to this file), never anything another file or run holds.
    """
    installed = await database.query_val(
        f"SELECT obj_description({_SCHEMA_OID}, 'pg_namespace')"
    )
    want = _schema_fingerprint()
    if installed == want:
        return
    name = await database.query_val("SELECT current_schema()")
    await database.execute_script(
        [f'DROP SCHEMA "{name}" CASCADE', f'CREATE SCHEMA "{name}"']
    )
    await pjschema.install(database)
    # The accounts and the front's key models, as `hyper setup` builds them
    # (extensions, schema objects and comments included), not their bare DDL.
    await setup_schema((*RBAC_MODELS, *FRONT_MODELS), db=database)
    # Recorded only once the install succeeded: a failed one rebuilds again.
    await database.execute(f"COMMENT ON SCHEMA \"{name}\" IS '{want}'")


#: The scrape token the suite's fronts are configured with: the front's
#: /metrics is gated by the platform's TELEMETRY_SCRAPE_TOKEN, and a test
#: scrapes it as Prometheus does (FrontClient.scrape).
SCRAPE_TOKEN = "pyjobby-suite-scrape-token-0123456789"


@pytest.fixture(scope="session", autouse=True)
def scrape_token_configured():
    with override_setting("TELEMETRY_SCRAPE_TOKEN", SCRAPE_TOKEN):
        yield SCRAPE_TOKEN


@pytest.fixture(scope="session", autouse=True)
def installed_schema() -> str:
    """Install the schema once for the session (its own loop: before any
    test's), and answer the database URL every fixture connects to."""

    async def _setup() -> None:
        database = await pjdb.open_database(TEST_DATABASE_URL, min_size=1, max_size=2)
        try:
            await _install_schema(database)
        finally:
            await database.disconnect()

    asyncio.run(_setup())
    return TEST_DATABASE_URL


# ============================================================================
# Database Cleanup - BEFORE each test for clean slate
# ============================================================================


async def _reset_claim_lock(database: Database) -> None:
    """Undo any in-place edit of jorb_claim_queue_lock an earlier test left behind.

    tests/test_claim_contention.py measures the claim lock against itself: it
    reinstates the old `pg_try_advisory_xact_lock` body as a comparison arm,
    and sweeps `lock_timeout` to justify the shipped 50 ms. Both are CATALOG
    changes -- permanent, visible to every backend, invisible to the schema
    fingerprint -- so both are restored in a `finally` there. A `finally` does
    not run after a SIGKILL, and the residue is a schema where every later
    claim stampedes or gives up in a millisecond while the suite goes on
    passing. One statement per test buys that back: the model's declaration
    of the function (:data:`hyperdjango.jobs.models.JORB_CLAIM_QUEUE_LOCK`, the shipped body
    and settings, never a snapshot a leaked session could have adopted) reads
    the catalog and replaces the function only where it differs. Scoped to
    this file's schema: another file's function is not this file's to judge.
    """
    await database.execute(JORB_CLAIM_QUEUE_LOCK.create_sql())


_CLEANUP_STATEMENTS = (
    # Delete in an order that respects foreign keys (jorb_step / jorb_event /
    # jorb_mailbox cascade from jorb).
    "DELETE FROM jorb_schedule_log",
    "DELETE FROM jorb_dependency",
    # jorb_sla_miss cascades from jorb_dag; the deadline ledger the engine
    # schedules SLAs and run timeouts on is the platform's and stands alone.
    "DELETE FROM hyper_deadlines",
    # The asset tables: an event's inputs and check answers cascade from it.
    "DELETE FROM jorb_asset_event",
    "DELETE FROM jorb_asset_latest",
    "DELETE FROM jorb_asset_partition",
    "DELETE FROM jorb_asset_check",
    "DELETE FROM jorb_asset_dependency",
    "DELETE FROM jorb_asset",
    "DELETE FROM jorb_automation_cursor",
    "DELETE FROM jorb_automation_decision",
    "DELETE FROM jorb_asset_freshness_miss",
    "DELETE FROM jorb_dag",
    "DELETE FROM jorb_backfill",
    "DELETE FROM jorb_dag_definition",
    "DELETE FROM jorb_schedule",
    # A stored result's job is ON DELETE SET NULL (its object outlives it
    # until the sweep): its rows go first.
    "DELETE FROM jorb_stored_result",
    "DELETE FROM jorb",
    "DELETE FROM jorb_history",
    "DELETE FROM jorb_worker",
    "DELETE FROM jorb_queue",
    "DELETE FROM jorb_circuit",
    "DELETE FROM jorb_circuit_failure",
    # Test-only side-effect tables (utils/side_tables.py), created on demand
    # by their fixtures from their models. DROPPED, not deleted: a changed
    # model would otherwise no-op against the stale table forever.
    "DROP TABLE IF EXISTS jorb_test_effect, example_order, example_row, guide_payment",
)


@pytest_asyncio.fixture(autouse=True, scope="function")
async def ensure_clean_database(request: pytest.FixtureRequest, installed_schema: str):
    """Clean this file's schema before every test (one round trip): tests may
    assert exact global counts (worker registry, queue controls, aggregate
    views) because nothing else writes this schema.

    A file marked ``owns_job_tables`` empties the tables itself, with one
    TRUNCATE before each seed, and is not cleaned here: after a 20,000-row
    plan seed this DELETE is the most expensive statement the test pays
    (~450 ms alone, every cascade and the fork-lineage SET NULL run as a
    per-row trigger) for a table the next seed truncates anyway."""
    owns_tables = request.node.get_closest_marker("owns_job_tables") is not None
    database = await pjdb.open_database(installed_schema, min_size=1, max_size=2)
    try:
        if not owns_tables:
            await database.execute_script(list(_CLEANUP_STATEMENTS))
        await _reset_claim_lock(database)
    finally:
        await database.disconnect()
    yield


@pytest.fixture(autouse=True)
def gc_after_each_test():
    """Leak-attribution mode, off by default: PYJOBBY_GC_EACH_TEST=1.

    A leaked connection's ResourceWarning fires whenever GC happens to run,
    which is usually many tests later -- the unraisable-exception plugin then
    fails an innocent test, and the report moves between runs. Collecting at
    every teardown makes the warning fire in the leaking test's own teardown,
    turning a floating canary into a name. Gated because a full collection
    per test costs real wall-clock across the suite.
    """
    yield
    # env-boundary: a test-run switch, not a deployment setting.
    if os.environ.get("PYJOBBY_GC_EACH_TEST"):
        gc.collect()


# ============================================================================
# Database Fixtures
# ============================================================================


@pytest_asyncio.fixture
async def database(installed_schema: str) -> AsyncIterator[Database]:
    """This test's platform Database on the file's schema; disconnected after."""
    connected = await pjdb.open_database(installed_schema, min_size=1, max_size=10)
    try:
        yield connected
    finally:
        await connected.disconnect()


@pytest.fixture
def database_url(installed_schema: str) -> str:
    """The URL of this file's database and schema: what a worker, a server,
    a CLI subprocess or a second session (``pjdb.open_database``) is given."""
    return installed_schema


@pytest_asyncio.fixture
async def db_connection(database: Database) -> AsyncIterator[Database]:
    """The test's Database (the name the suite's tests take it by)."""
    yield database


@pytest_asyncio.fixture
async def clean_db(database: Database) -> AsyncIterator[Database]:
    """The test's Database on a clean schema (ensure_clean_database ran)."""
    yield database


@pytest_asyncio.fixture
async def db_pool(database: Database) -> AsyncIterator[Database]:
    """The test's Database (the platform Database is its own pool)."""
    yield database


# ============================================================================
# Worker Configuration Fixtures
# ============================================================================


@pytest.fixture
def worker_params(unique_queue: str) -> dict:
    """
    Default worker parameters for testing.

    Uses unique queue name to ensure test isolation.

    Returns:
        dict: Worker configuration
    """
    return {
        "qname": unique_queue,
        "capabilities": ("test",),
        "fleet_index": 0,
        # the suite's job classes are imported from pyjobby_tests by path
        "job_packages": ("pyjobby_tests",),
        "poll_interval_seconds": 0.1,  # Fast for tests
        "priority_ceiling": 1000,
        "max_attempts": 10,
        "default_timeout_seconds": 3600,
    }


# ============================================================================
# Client Fixtures
# ============================================================================


@pytest_asyncio.fixture
async def job_client(database: Database):
    """A pool-backed JobClient, closed at teardown.

    In conftest because four files carried byte-identical private copies of
    it. (The pool is the fixture's, not the client's, so close() leaves it
    open by the ownership contract — teardown here is about the listener.)
    """

    client = JobClient(database)
    yield client
    await client.close()


@pytest_asyncio.fixture
async def front(database: Database) -> AsyncIterator[FrontHarness]:
    """The service's front in process, on the test's database (see
    utils/front.py): the platform's account and RBAC tables and PyJobby's
    roles provisioned in this file's schema, the metric collectors bound as
    the front's startup binds them (ttl 0: see jobs_collectors_bound)."""
    roles = await provision_access(database)
    with override_setting("SECRET_KEY", SECRET_KEY):
        set_db(database)
        try:
            harness = FrontHarness.build(FrontSettings(), database, roles)
            with jobs_collectors_bound(database):
                yield harness
            await harness.close_sockets()
        finally:
            set_db(None)


@pytest_asyncio.fixture
async def web_admin_client(front: FrontHarness) -> FrontClient:
    """A client signed in to the front as an operator (reads and acts).

    In conftest because several files drive the admin API with it."""
    return await front.client(Role.OPERATOR)


@pytest_asyncio.fixture
async def client(database: Database):
    """
    Create a JobClient instance for testing.

    Uses the connection pool for database operations.

    Yields:
        JobClient: Client instance
    """

    client = JobClient(database)
    yield client


# ============================================================================
# Worker Fixtures
# ============================================================================


@pytest_asyncio.fixture
async def worker(database: Database, installed_schema: str, worker_params: dict):
    """A Worker on the test's Database, not running its loop: tests drive
    its statements directly (``system.database``). Stopped after."""
    system = Worker(database_url=installed_schema, database=database, **worker_params)
    yield system
    system.stop = True


@pytest_asyncio.fixture
async def create_isolated_worker(installed_schema: str):
    """Factory for Worker instances on unique queues, each with its OWN
    Database (as each worker process has), all disconnected at teardown.

    Usage:
        async def test_something(create_isolated_worker):
            system1 = await create_isolated_worker()
            system2 = await create_isolated_worker(capabilities=('gpu',))
    """
    created: list[Worker] = []

    async def _factory(
        queue_suffix: str | None = None,
        capabilities: tuple[str, ...] = ("test",),
        worker_id: int | None = None,
        **kwargs,
    ) -> Worker:
        unique_suffix = queue_suffix or uuid.uuid4().hex[:8]
        system = Worker(
            database_url=installed_schema,
            qname=f"isolated_{unique_suffix}",
            capabilities=capabilities,
            fleet_index=worker_id if worker_id is not None else len(created),
            poll_interval_seconds=0.1,
            max_attempts=kwargs.get("max_attempts", 10),
            default_timeout_seconds=kwargs.get("default_timeout_seconds", 3600),
            database=await pjdb.open_database(installed_schema, min_size=1),
            job_packages=("pyjobby_tests",),
        )
        created.append(system)
        return system

    yield _factory

    for system in created:
        system.stop = True
        if system.database is not None:
            await system.database.disconnect()


# ============================================================================
# Live Worker Fixture (DXE)
# ============================================================================


@pytest_asyncio.fixture
async def live_worker(installed_schema: str, unique_queue: str):
    """A fully running Worker on this test's unique queue.

    Runs the REAL worker loop (registry, heartbeat, LISTEN wakeups, DXE
    checkpoint binding) as an asyncio task inside the test process; it opens
    its own Database, as a worker process does. Yields a factory so tests
    needing several workers can start more on the same queue; all workers
    stop and deregister at teardown.

    Usage:
        async def test_x(live_worker, unique_queue, db_connection):
            worker = await live_worker()          # first worker
            other = await live_worker()           # optional second worker
    """
    started: list[tuple[Worker, asyncio.Task]] = []

    async def _await_registration(system: Worker, timeout: float = 10.0) -> None:
        """Block until this worker's jorb_worker row is VISIBLE to another
        session: the worker registers last, so that row is proof that every
        part of its startup a test depends on has happened (a fixed sleep was
        proof of nothing on a loaded box).

        The confirming Database is opened and closed inside the poll rather
        than kept for the fixture's lifetime: tests that identify a worker's
        backends by diffing pg_stat_activity around its startup (see
        pyjobby_tests/utils/faults.py::new_backends) would otherwise attribute
        this fixture's connection to the worker. Two connections, as every
        separate session asks for: on a multiplexing loop the probe statement
        runs off this thread, and a one-connection pool this thread already
        owns has none to give it ("Pool undersized").
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if system.worker_id is not None:
                probe = await pjdb.open_database(
                    installed_schema, min_size=1, max_size=2
                )
                try:
                    if await probe.query_val(
                        "SELECT 1 FROM jorb_worker WHERE id = $1", system.worker_id
                    ):
                        return
                finally:
                    await probe.disconnect()
            await asyncio.sleep(0.02)
        raise AssertionError(
            f"worker on queue {system.qname!r} did not register within "
            f"{timeout}s (worker_id={system.worker_id})"
        )

    async def _start(**overrides) -> Worker:
        params: dict = {
            "qname": unique_queue,
            "capabilities": ("test",),
            "fleet_index": len(started),
            "job_packages": ("pyjobby_tests",),
            "poll_interval_seconds": 0.2,
        }
        params.update(overrides)
        system = Worker(database_url=installed_schema, **params)
        task = asyncio.create_task(system.run())
        started.append((system, task))
        await _await_registration(system)
        return system

    yield _start

    for system, task in started:
        system.request_stop()
    for system, task in started:
        try:
            await asyncio.wait_for(task, timeout=5)
        except TimeoutError, asyncio.CancelledError:
            task.cancel()


@pytest_asyncio.fixture
async def prepared_worker(installed_schema: str, unique_queue: str):
    """A Worker with its own live Database and no claim loop.

    The DXE primitives that commit in the worker's transaction —
    transaction(), and every primitive built on it — are properties of the
    worker's Database, so testing them needs the real one, but not the loop.
    In conftest because two files need the same harness.
    """
    system = Worker(
        database_url=installed_schema,
        qname=unique_queue,
        capabilities=("test",),
        fleet_index=0,
        database=await pjdb.open_database(installed_schema, min_size=1),
        job_packages=("pyjobby_tests",),
    )
    try:
        yield system
    finally:
        assert system.database is not None
        await system.database.disconnect()


@pytest.fixture
def example(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Callable[[dict[str, str]], None]]:
    """Write a page's example files (``ExamplePage.files()``) as packages under
    ``tmp_path`` -- ``example(files)`` -- and forget every job, DAG, asset
    and result store they declared afterwards (``utils.pages``)."""
    packages = ExamplePackages(tmp_path, monkeypatch)
    try:
        yield packages.install
    finally:
        packages.forget()


async def wait_for_job_state(
    conn: Database,
    job_id: int,
    states: tuple[str, ...],
    timeout: float = 10.0,
    interval: float = 0.1,
):
    """Poll until the job reaches one of `states`; returns the full row.

    Reusable helper for any test that drives real workers."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        row = await conn.query_one("SELECT * FROM jorb WHERE id = $1", job_id)
        if row and row["state"] in states:
            return row
        await asyncio.sleep(interval)
    row = await conn.query_one("SELECT * FROM jorb WHERE id = $1", job_id)
    raise AssertionError(
        f"job {job_id} never reached {states} within {timeout}s "
        f"(state: {row['state'] if row else 'MISSING'})"
    )


#: How often :func:`drive_backfill` looks again and tops the backfill up.
BACKFILL_POLL_SECONDS = 0.1


async def drive_backfill(
    database: Database,
    client: JobClient,
    backfill_id: int,
    *,
    max_active_runs: int,
    timeout: float,
):
    """Top a backfill up until it finishes, as a scheduler's passes would;
    returns its finished ``jorb_backfill`` row (``state``, ``runs_created``).

    Holds the backfill to its ``max_active_runs`` at every look: never more
    of its runs queued or running at once than it allows."""
    deadline = time.monotonic() + timeout
    while True:
        row = await database.query_one(
            "SELECT state, runs_created FROM jorb_backfill WHERE id = $1", backfill_id
        )
        live = await database.query_val(
            "SELECT count(*) FROM jorb_dag WHERE backfill_id = $1 "
            "AND state IN ('queued', 'running')",
            backfill_id,
        )
        assert live <= max_active_runs, (
            f"backfill {backfill_id} has {live} live runs, over its "
            f"max_active_runs of {max_active_runs}"
        )
        if row["state"] == "finished":
            return row
        assert time.monotonic() < deadline, f"backfill stuck: {dict(row)}"
        await top_up_backfill(client, backfill_id)
        await asyncio.sleep(BACKFILL_POLL_SECONDS)


# ============================================================================
# Test Markers
# ============================================================================


def pytest_configure(config):
    """Register custom markers."""
    config.addinivalue_line("markers", "slow: slow running tests")
    config.addinivalue_line("markers", "integration: integration tests")
    config.addinivalue_line("markers", "concurrency: concurrency tests")
    config.addinivalue_line("markers", "e2e: end-to-end producer/consumer tests")
    config.addinivalue_line(
        "markers", "hypothesis: property-based tests using Hypothesis"
    )
    config.addinivalue_line("markers", "isolated: tests that require full isolation")
    config.addinivalue_line(
        "markers",
        "owns_job_tables: the file empties the job tables itself (a TRUNCATE "
        "before each seed); the per-test DELETE cleanup is skipped",
    )
