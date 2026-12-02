"""``hyper setup --drop`` drops dependents first, so a live writer cannot deadlock it.

What was wrong
--------------
``e2e_metering_api`` once failed its second ``hyper setup --drop`` with "1 of
33 table(s) could not be created: hyper_meters". The mechanism, established by
reading the three parties:

  * the e2e file drives the service in-process between its two shapes
    (``run_parity``: ``service.prepare()`` then requests through
    ``TestClient``), and never shut that app down — so the MeterEngine's
    background flusher (``metering._MeterFlusher``, a daemon thread ticking every
    ``METERING_FLUSH_INTERVAL_SECONDS``) kept writing the events those requests
    buffered, into the same database, while the next ``hyper setup --drop``
    rebuilt it;
  * a flush is one INSERT into ``hyper_meter_events`` (and its values and
    aggregates): the statement locks the child table first and the parent
    ``hyper_meters`` second, when the foreign-key check runs;
  * ``hyper setup --drop`` dropped each table right before creating it, in
    CREATION order — ``DROP TABLE hyper_meters CASCADE`` first. That takes
    ``hyper_meters`` and then needs every referencing table to drop its
    constraint, including the one the flush holds; the flush is waiting for
    ``hyper_meters``. PostgreSQL breaks the cycle by failing one side, and when
    the DROP is the one, ``hyper_meters`` is left as it was and setup reports it
    could not be created — the one table named, since its dependents were
    rebuilt afterwards against the old one.

It needs the flush to be inside its statement at the moment the DROP of
``hyper_meters`` runs, which is why it appeared once, under load, when the
setup subprocess was slow enough to overlap the flusher's tick.

What the fix is
---------------
``hyper setup --drop`` now drops every table before creating any, in reverse
dependency order (``models.drop_order``): each DROP takes a referencing table
first, waits there for the writer, and the writer's check of the parent finds
it free. The e2e files that drive a service in-process shut it down afterwards
(``service.teardown()``), so the flusher writes what it buffered and stops.

What this proves
----------------
The interleaving is forced, not waited for by chance: a writer holds the child
table the way a flush statement does, the drop phase starts and is observed
blocked on a lock, and only then does the writer insert a row whose
foreign-key check needs the parent.

  * the old order (the parent's DROP first) deadlocks with that writer —
    PostgreSQL reports "deadlock detected" to one of the two;
  * ``drop_order`` does not: the writer's row commits, the drop phase then
    completes, and every metering table is gone.

Run: uv run hyper-test setup_drop_order
"""

# hyper-test: db_isolated

import asyncio
import threading
import time
from dataclasses import dataclass, field

from hyperdjango._hyperdjango_native import (
    _db_close_pool,
    _db_conn_acquire,
    _db_conn_execute,
    _db_conn_release,
    _db_query,
)

from hyperdjango.database import Database
from hyperdjango.fixtures import _sort_by_dependencies
from hyperdjango.metering import METERING_MODELS, Meter, MeterDimension
from hyperdjango.models import (
    create_table_for_model,
    drop_order,
    drop_table_for_model,
)
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.testkit.nativepool import isolated_native_pool
from hyperdjango.testkit.pgactivity import BackendMatch, count_backends_on_pool

DB_URL = isolated_database_url()

#: Poll interval while waiting for PostgreSQL to report the drop blocked.
POLL_S = 0.02
#: Polls before "the drop never blocked" is reported (a setup failure).
POLLS = 1500
#: Joins bound a hang so it is reported, never a pass condition.
HANG_REPORT_S = 60.0

MODELS = _sort_by_dependencies(list(METERING_MODELS))
PARENT = Meter._meta.table
CHILD = MeterDimension._meta.table


@dataclass(slots=True)
class Outcome:
    """What the drop phase did on its thread: the error it raised, if any."""

    error: str = ""
    pid: int = 0
    started: threading.Event = field(default_factory=threading.Event)


async def rebuild(db: Database) -> int:
    for model in drop_order(MODELS):
        await drop_table_for_model(model, db=db)
    for model in MODELS:
        await create_table_for_model(model, db=db)
    row = await db.query_one(
        f"INSERT INTO {PARENT} (name, description, is_active, created_at, "
        f"updated_at) VALUES ('drop-order', '', TRUE, now(), now()) RETURNING id"
    )
    return row["id"]


def drop_phase(db: Database, old_order: bool, out: Outcome) -> None:
    """The drop phase on its own thread, as ``hyper setup --drop`` runs it."""

    async def run() -> None:
        out.pid = await db.query_val("SELECT pg_backend_pid()")
        out.started.set()
        if old_order:
            # The order setup used: each model dropped just before it is
            # created, creation order — the parent first.
            await create_table_for_model(Meter, db=db, drop=True)
        else:
            for model in drop_order(MODELS):
                await drop_table_for_model(model, db=db)

    try:
        asyncio.run(run())
    # blind-except: the outcome IS the assertion; the caller checks it.
    except Exception as exc:
        out.error = f"{type(exc).__name__}: {exc}"
    finally:
        out.started.set()


def blocked_on_lock(pool: int, pid: int) -> bool:
    return (
        count_backends_on_pool(pool, BackendMatch(pid=pid, waiting_on_lock=True)) == 1
    )


def race(db: Database, pool: int, meter_id: int, *, old_order: bool) -> tuple[str, str]:
    """Force the interleaving; return (drop phase error, writer error)."""
    writer = _db_conn_acquire(pool)
    writer_error = ""
    try:
        _db_conn_execute(writer, "BEGIN", [])
        # A flush statement's first lock: its target, the child table.
        _db_conn_execute(writer, f"LOCK TABLE {CHILD} IN ROW EXCLUSIVE MODE", [])
        out = Outcome()
        thread = threading.Thread(
            target=drop_phase, args=(db, old_order, out), daemon=True
        )
        thread.start()
        out.started.wait(HANG_REPORT_S)  # timing-window: reports a hang
        blocked = False
        for _ in range(POLLS):  # timing-window: bounds a drop that never blocks
            if out.pid and blocked_on_lock(pool, out.pid):
                blocked = True
                break
            if not thread.is_alive():
                break
            time.sleep(POLL_S)
        check(
            f"setup ({'old' if old_order else 'new'} order): the drop phase is "
            f"blocked on the writer's lock",
            blocked,
            out.error,
        )
        # The foreign-key check of this row needs the parent table.
        try:
            _db_conn_execute(
                writer,
                f"INSERT INTO {CHILD} (meter_id, name, dimension_type, unit, "
                f"default_agg, sort_order, created_at, updated_at) VALUES "
                f"($1, 'd', 'counter', 'events', 'sum', 0, now(), now())",
                [meter_id],
            )
            _db_conn_execute(writer, "COMMIT", [])
        # blind-except: the writer's outcome is recorded and asserted on.
        except Exception as exc:
            writer_error = f"{type(exc).__name__}: {exc}"
            _db_conn_execute(writer, "ROLLBACK", [])
    finally:
        _db_conn_release(writer)
    thread.join(HANG_REPORT_S)  # timing-window: reports a hang
    return out.error, writer_error


def tables_left(pool: int) -> list[str]:
    names = {model._meta.table for model in MODELS}
    rows = _db_query(
        pool,
        "SELECT relname FROM pg_class WHERE relkind = 'r' "
        "AND relnamespace = current_schema()::regnamespace",
        [],
    )
    return sorted(row[0] for row in rows if row[0] in names)


def main() -> bool:
    db = Database(DB_URL, max_size=4)
    asyncio.run(db.connect())
    pool = isolated_native_pool(4)
    try:
        meter_id = asyncio.run(rebuild(db))
        drop_error, writer_error = race(db, pool, meter_id, old_order=True)
        check(
            "the parent-first drop deadlocks with a writer holding a child",
            "deadlock detected" in drop_error + writer_error,
            (drop_error, writer_error),
        )

        meter_id = asyncio.run(rebuild(db))
        drop_error, writer_error = race(db, pool, meter_id, old_order=False)
        check(
            "the dependents-first drop does not: the writer commits",
            writer_error == "",
            writer_error,
        )
        check(
            "and the drop phase then completes",
            drop_error == "" and tables_left(pool) == [],
            (drop_error, tables_left(pool)),
        )
    finally:
        _db_close_pool(pool)
        asyncio.run(db.disconnect())
    return finish()


if __name__ == "__main__":
    run_main(main)
