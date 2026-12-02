#!/usr/bin/env python3
# hyper-test: db_isolated
# hyper-test-isolation: database  # makes two schemas of its own in one database: the housekeeping check must answer for each apart
"""The doctor checks and listing an operator was missing.

What was wrong:
* there was no way to see what the doctor checks without running it, and a
  third of the checks had no description to show;
* ``config/database_url_format`` crashed on the documented failover URL
  (``host1:5432,host2:5432``) and passed URLs the driver refuses
  (``?connect_timeout=5``, ``?sslmode=fastest``); ``database/db_connect``
  connected with a hard-coded 5 s budget instead of ``CONNECT_TIMEOUT_MS``;
* nothing reported a ``/metrics`` route registered outside ``mount_metrics``
  (ungated), how the database session was carried (TLS/GSS) or whether the
  server is a standby, which CPU level the native extension was built for, a
  circuit holding a job class, or schedules nothing is connected to fire.

What this proves:
* ``list_checks`` lists every registered check -- the ``jobs`` and
  ``deadlines`` categories included -- and every one carries a docstring;
  ``hyper doctor --list --json`` prints them;
* the URL check reads a failover URL host by host and FAILs the driver's
  refusals by name; ``db_connect`` runs under ``CONNECT_TIMEOUT_MS``;
* ``database/connection_security`` reports the session from the server's side;
* ``security/metrics_ungated`` FAILs a hand-mounted ``/metrics`` and passes
  ``mount_metrics``;
* ``build/native_extension`` reports the build target (``metric_value``);
* ``jobs/circuits`` WARNs naming a held class; ``jobs/housekeeping``
  answers for its schema, never the database: with two schemas in one
  database, each with an overdue schedule, both WARN while nothing fires
  them; a scheduler pass on one (its firer lock held) makes that one PASS
  naming one firer while the other still WARNs -- the old count of sessions
  by ``application_name`` in ``pg_stat_activity`` passed both; an embedded
  housekeeping thread marks its schema while it runs the scheduler and drops
  the mark when its lease is released, and a closed standalone mark is gone.

Measured peak RSS: ~180 MB.
"""

import asyncio
import contextlib
import json
import subprocess
import sys

from hyperdjango.app import HyperApp
from hyperdjango.conf import search_path_url
from hyperdjango.database import Database
from hyperdjango.doctor import list_checks
from hyperdjango.doctor._checks_build import check_native_extension
from hyperdjango.doctor._checks_config import check_database_url
from hyperdjango.doctor._checks_database import (
    check_connection_security,
    check_db_connect,
)
from hyperdjango.doctor._checks_security import check_metrics_ungated
from hyperdjango.doctor._registry import CheckResult, CheckStatus, DoctorContext
from hyperdjango.jobs import db as jobs_db
from hyperdjango.jobs import schema as jobs_schema
from hyperdjango.jobs.admin_api import AdminAPI
from hyperdjango.jobs.doctor import CATEGORY, check_circuits, check_housekeeping
from hyperdjango.jobs.enqueue_rules import DEFAULT_PRIORITY_CEILING
from hyperdjango.jobs.housekeeping import HousekeepingDemand, acquire_housekeeping
from hyperdjango.jobs.scheduler import Scheduler
from hyperdjango.telemetry.sinks.prometheus import PrometheusSink
from hyperdjango.testkit import (
    await_until,
    check,
    finish,
    isolated_database_url,
    override_setting,
    run_main,
)

DB_URL = isolated_database_url()


def test_listing() -> None:
    listing = list_checks()
    categories = {c.category for c in listing.checks}
    undocumented = [f"{c.category}/{c.name}" for c in listing.checks if not c.summary]
    check(
        "every registered check is listed, jobs and deadlines among them",
        {"build", "database", "security", "jobs", "deadlines"} <= categories,
        str(sorted(categories)),
    )
    check("every registered check has a docstring", not undocumented, str(undocumented))
    shown = subprocess.run(
        [sys.executable, "-m", "hyperdjango.cli", "doctor", "--list", "--json"],
        capture_output=True,
        text=True,
        timeout=120,
    )
    names = {f"{c['category']}/{c['name']}" for c in json.loads(shown.stdout)["checks"]}
    check(
        "hyper doctor --list --json prints the registry",
        {"security/metrics_ungated", "deadlines/lag", "jobs/circuits"} <= names,
        shown.stderr[-500:],
    )


def test_url_and_connect() -> None:
    failover = check_database_url(
        DoctorContext(
            # db-url-fixture: parsed only -- the doctor reads the URL, nothing connects.
            database_url="postgresql://u@db1:5432,db2:5433/app?target_session_attrs=read-write"
        )
    )[0]
    check(
        "a failover URL passes, reported host by host",
        failover.status is CheckStatus.PASS
        and "db1:5432, db2:5433" in failover.detail
        and "target_session_attrs read-write" in failover.detail,
        f"{failover.status} {failover.detail}",
    )
    for url, named in (
        # db-url-fixture: refused by the parser before any connect.
        ("postgresql://u@h/app?connect_timeout=5", "CONNECT_TIMEOUT_MS"),
        # db-url-fixture: refused by the parser before any connect.
        ("postgresql://u@h/app?sslmode=fastest", "sslmode"),
    ):
        refused = check_database_url(DoctorContext(database_url=url))[0]
        check(
            f"a parameter the driver refuses FAILs naming it ({named})",
            refused.status is CheckStatus.FAIL and named in refused.message,
            refused.message,
        )
    with override_setting("CONNECT_TIMEOUT_MS", 150):
        unreachable = check_db_connect(
            # db-url-fixture: an unroutable host -- the connect budget is the point.
            DoctorContext(database_url="postgresql://u@10.255.255.1:5432/app")
        )[0]
    check(
        "db_connect runs under CONNECT_TIMEOUT_MS, not a constant",
        unreachable.status is CheckStatus.FAIL
        and "budget 150ms" in unreachable.message,
        unreachable.message,
    )
    ctx = DoctorContext(database_url=DB_URL)
    connected = check_db_connect(ctx)[0]
    security = check_connection_security(ctx)[0]
    check(
        "connection_security reports the session from the server's side",
        connected.status is CheckStatus.PASS
        and security.status is CheckStatus.PASS
        and security.message.startswith("Session: ")
        and "IN RECOVERY" not in security.detail,
        f"{security.status} {security.message} {security.detail}",
    )


def test_metrics_and_build() -> None:
    sink = PrometheusSink()
    ungated = HyperApp()
    ungated.get("/metrics")(sink.handler)
    gated = HyperApp()
    gated.mount_metrics(sink.handler)
    bad = check_metrics_ungated(DoctorContext(app=ungated))[0]
    good = check_metrics_ungated(DoctorContext(app=gated))[0]
    check(
        "a /metrics route outside mount_metrics FAILs; mount_metrics passes",
        bad.status is CheckStatus.FAIL
        and "GET /metrics" in bad.message
        and good.status is CheckStatus.PASS,
        f"{bad.message} | {good.message}",
    )
    native = check_native_extension(DoctorContext())[0]
    check(
        "build/native_extension reports the build target",
        native.status is CheckStatus.PASS
        and native.metric_value
        and "built for" in native.detail,
        native.detail,
    )


#: The two schemas the housekeeping check is asked about, in one database.
FIRED = "doctor_jobs_fired"
IDLE = "doctor_jobs_idle"
#: The scheduler interval the embedded housekeeping runs at here.
HOUSEKEEPING_INTERVAL_SECONDS = 1.0
# timing-window: the longest the housekeeping thread may take to start, mark
# its schema, and drop the mark once released.
MARK_WAIT_SECONDS = 15.0


async def housekeeping_in(url: str) -> CheckResult:
    ctx = DoctorContext(database_url=url, category_filter=CATEGORY)
    return (await asyncio.to_thread(check_housekeeping, ctx))[0]


async def firers(db: Database) -> int:
    return await db.query_val(jobs_db.FIRERS_SQL, jobs_db.FIRER_LOCK_KEY)


async def test_jobs_checks() -> None:
    admin = Database(DB_URL)
    await admin.connect()
    try:
        for schema in (FIRED, IDLE):
            await admin.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
            await admin.execute(f"CREATE SCHEMA {schema}")
    finally:
        await admin.disconnect()
    urls = {schema: search_path_url(DB_URL, schema) for schema in (FIRED, IDLE)}
    dbs = {schema: Database(url) for schema, url in urls.items()}
    for schema, db in dbs.items():
        await db.connect()
        await jobs_schema.install(db)
        # Overdue by its next_run_at, and yearly: once a pass fires it, its
        # next tick is months away. It was minutely, and a second pass that
        # ran after the next minute boundary (two doctor checks apart, on a
        # slow runner) fired that new tick -- "again == 0" read 1 with the
        # mark held exactly once.
        await db.execute(
            "INSERT INTO jorb_schedule (name, job_name, cron, next_run_at) "
            f"VALUES ('{schema}-overdue', 'pkg.X', '0 0 1 1 *', "
            "now() - interval '1 hour')"
        )
    try:
        await jobs_checks_in(urls, dbs)
    finally:
        for db in dbs.values():
            await db.disconnect()


async def jobs_checks_in(urls: dict[str, str], dbs: dict[str, Database]) -> None:
    fired_db = dbs[FIRED]
    await AdminAPI(fired_db).set_queue_control(
        "b6", circuit_failure_threshold=3, circuit_recovery_seconds=600
    )
    await fired_db.execute(
        "INSERT INTO jorb_circuit (queue, job_name, state, opened_at, failure_count) "
        "VALUES ('b6', 'pkg.Broken', 'open', now(), 3)"
    )
    ctx = DoctorContext(database_url=urls[FIRED], category_filter=CATEGORY)
    held = (await asyncio.to_thread(check_circuits, ctx))[0]
    check(
        "jobs/circuits WARNs naming the held class",
        held.status is CheckStatus.WARN and "b6/pkg.Broken" in held.message,
        f"{held.status} {held.message}",
    )
    before = {schema: await housekeeping_in(url) for schema, url in urls.items()}
    check(
        "jobs/housekeeping WARNs in each schema: overdue schedules and nothing "
        "firing them",
        all(
            r.status is CheckStatus.WARN and "overdue" in r.message
            for r in before.values()
        ),
        repr({k: (r.status, r.message) for k, r in before.items()}),
    )

    # A standalone scheduler's pass on one schema, with the mark it holds
    # while it runs (run_scheduler gives the same).
    presence = jobs_db.FirerPresence(
        urls[FIRED], fired_db.search_path, jobs_db.SCHEDULER_APPLICATION_NAME
    )
    try:
        fired = await Scheduler(fired_db, presence=presence).fire_due()
        on_fired = await housekeeping_in(urls[FIRED])
        on_idle = await housekeeping_in(urls[IDLE])
        check(
            "a scheduler running on one schema: there the check PASSes naming "
            "one firer; the other schema of the same database still WARNs "
            "(overdue, nothing firing it)",
            fired == 1
            and on_fired.status is CheckStatus.PASS
            and "1 scheduler(s) firing" in on_fired.message
            and on_idle.status is CheckStatus.WARN
            and "overdue" in on_idle.message,
            f"{fired} | {on_fired.status} {on_fired.message} | "
            f"{on_idle.status} {on_idle.message}",
        )
        again = await Scheduler(fired_db, presence=presence).fire_due()
        check(
            "a pass taken again on the same session holds the mark once",
            again == 0 and await firers(fired_db) == 1,
            f"{again} {await firers(fired_db)}",
        )
    finally:
        await presence.close()
    check(
        "a closed mark is gone: the stopped scheduler is no longer counted",
        await firers(fired_db) == 0,
        str(await firers(fired_db)),
    )

    # An application's embedded housekeeping on the other schema.
    lease = acquire_housekeeping(
        urls[IDLE],
        HousekeepingDemand(
            scheduler_interval_seconds=HOUSEKEEPING_INTERVAL_SECONDS,
            priority_ceiling=DEFAULT_PRIORITY_CEILING,
            monitor=None,
            monitor_interval_seconds=HOUSEKEEPING_INTERVAL_SECONDS,
            name="doctor-housekeeping",
        ),
    )
    assert lease is not None
    idle_db = dbs[IDLE]
    try:
        with contextlib.suppress(TimeoutError):
            await await_until(
                lambda: firers_now(idle_db), MARK_WAIT_SECONDS, desc="the mark"
            )
        marked = await firers(idle_db)
        on_fired_while = await firers(fired_db)
    finally:
        await asyncio.to_thread(lease.release, MARK_WAIT_SECONDS)
    unmarked = await firers(idle_db)
    check(
        "an embedded housekeeping thread marks the schema it fires and only "
        "that one, and drops the mark when its lease is released",
        marked == 1 and on_fired_while == 0 and unmarked == 0,
        f"{marked} {on_fired_while} {unmarked}",
    )


async def firers_now(db: Database) -> bool:
    return await firers(db) == 1


def main() -> bool:
    test_listing()
    test_url_and_connect()
    test_metrics_and_build()
    asyncio.run(test_jobs_checks())
    return finish()


if __name__ == "__main__":
    run_main(main)
