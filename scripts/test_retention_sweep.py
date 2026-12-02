"""``Meta.retention`` + one sweeper delete expired rows in bounded batches.

# hyper-test: db_isolated

What was wrong. "Delete this table's rows older than N days" was written again
by every owner of such a table: a vote-event pruner, an access-log trim task,
a hand-batched ``DELETE … LIMIT`` loop, twelve ``cleanup(days=)`` methods in
the platform itself. Each was scheduled (or not) on its own, none reported
what it removed, and most deleted a whole backlog in one statement that held
its row locks and its WAL for as long as the table was large.

What the platform does now. A model declares ``Meta.retention =
Retention(keep=..., field=..., where=Q(...), batch=...)``; the declaration is
checked when the class is built. ``add_retention_sweep`` declares one
schedule on an application's job queue; each pass deletes every declared table's
expired rows in batches of at most ``batch`` rows, at most ``max_batches``
per table per pass, and counts them per table. ``purge`` is the same batched
delete as a verb, for a window that is not one per table.

What this proves, against a live database: rows past the window go and rows
inside it stay; a pass stops at ``max_batches`` batches, names the table as
unfinished, and the next pass finishes it; ``where`` limits the sweep to the
rows it names; a ``keep`` callable is read at every pass; one table whose
sweep fails (its table was never created) is logged and does not stop the
others; ``purge`` removes exactly one tenant's expired activity events from
the platform trail, whose authority names this module; a table whose
authority does not is refused, as are a declaration naming a column the table
does not have, a declaration on such a table, and a batch below one; the
schedule is declared once under its fixed name, as the platform's job, at any
positive interval (an uneven 90 s too; a non-positive one is refused); and an
application with no job queue adds the same pass to its own TaskScheduler +
TaskQueue (``add_retention_sweep_in_process``), whose tick removes the rows
past the window.
"""

import asyncio
from datetime import UTC, datetime, timedelta

from hyperdjango.audit import ActivityEvent, EntityRef, record_activity
from hyperdjango.auth.user import User, UserGroup
from hyperdjango.database import Database, get_db, set_db
from hyperdjango.expressions import Q
from hyperdjango.jobs.queue import JobQueue, job_name_of
from hyperdjango.jobs.timing import ScheduleTiming
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.retention import (
    SWEEP_JOB_NAME,
    Retention,
    add_retention_sweep,
    add_retention_sweep_in_process,
    delete_passage,
    expire,
    purge,
    retained_models,
    sweep_retention,
)
from hyperdjango.retention_jobs import RetentionSweep
from hyperdjango.table_triggers import RETENTION_SWEEP_SETTING
from hyperdjango.tasks import TaskQueue, TaskScheduler
from hyperdjango.tenantref import tenant_context
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.write_authority import WriteAuthorityError

DB_URL = isolated_database_url()

_WINDOW_DAYS = {"days": 30}


class RtLog(TimestampMixin, Model):
    class Meta:
        table = "rt_logs"
        retention = Retention(keep=timedelta(days=30), batch=3)

    id: int = Field(primary_key=True, auto=True)
    note: str = Field(default="")


class RtScoped(TimestampMixin, Model):
    class Meta:
        table = "rt_scoped"
        retention = Retention(
            keep=lambda: timedelta(days=_WINDOW_DAYS["days"]),
            where=Q(kind="temp"),
        )

    id: int = Field(primary_key=True, auto=True)
    kind: str = Field(default="temp")


class RtBucketed(TimestampMixin, Model):
    """A table whose rows live for a span that depends on their kind: two
    rules, each narrowed to the rows it keeps."""

    class Meta:
        table = "rt_bucketed"
        retention = (
            Retention(keep=timedelta(days=2), field="bucket_start", where=Q(size="m")),
            Retention(keep=timedelta(days=90), field="bucket_start", where=Q(size="h")),
        )

    id: int = Field(primary_key=True, auto=True)
    size: str = Field(max_length=1)
    bucket_start: datetime = Field()


class RtAppendOnly(TimestampMixin, Model):
    """Append-only, and its rows still expire."""

    class Meta:
        table = "rt_append_only"
        append_only = True
        retention = Retention(keep=timedelta(days=30))

    id: int = Field(primary_key=True, auto=True)


class RtNeverCreated(TimestampMixin, Model):
    class Meta:
        table = "rt_never_created"
        retention = Retention(keep=timedelta(days=1))

    id: int = Field(primary_key=True, auto=True)


def _days_ago(n: int) -> datetime:
    return datetime.now(UTC) - timedelta(days=n)


async def _seed(model: type, ages: list[int], **fields: str) -> None:
    for age in ages:
        await model(created_at=_days_ago(age), **fields).save()


async def _sweeps() -> None:
    await _seed(RtLog, [40] * 10 + [5, 5])
    first = await sweep_retention(max_batches=2)
    check(
        "a pass stops at max_batches batches of batch rows",
        first.deleted.get("rt_logs") == 6,
        f"{first.deleted}",
    )
    check("... and names the table unfinished", "rt_logs" in first.unfinished)
    check(
        "a table whose sweep failed is skipped, not fatal",
        "rt_never_created" not in first.deleted,
    )
    second = await sweep_retention(max_batches=2)
    check("the next pass finishes it", second.deleted.get("rt_logs") == 4)
    check("... and it is no longer unfinished", "rt_logs" not in second.unfinished)
    left = await RtLog.objects.count()
    check("rows inside the window stay", left == 2, f"{left}")

    await _seed(RtScoped, [40, 40], kind="temp")
    await _seed(RtScoped, [40], kind="keep")
    await _seed(RtScoped, [10], kind="temp")
    await sweep_retention()
    kinds = sorted(r.kind for r in await RtScoped.objects.all())
    check(
        "where limits the sweep to the rows it names",
        kinds == ["keep", "temp"],
        f"{kinds}",
    )
    _WINDOW_DAYS["days"] = 5
    await sweep_retention()
    kinds = sorted(r.kind for r in await RtScoped.objects.all())
    check("a keep callable is read at every pass", kinds == ["keep"], f"{kinds}")

    for size, age in (("m", 1), ("m", 3), ("m", 40), ("h", 3), ("h", 40), ("h", 100)):
        await RtBucketed(size=size, bucket_start=_days_ago(age)).save()
    swept = await sweep_retention()
    left = sorted(
        (r.size, round((datetime.now(UTC) - r.bucket_start).days))
        for r in await RtBucketed.objects.all()
    )
    check(
        "a table of several rules sweeps each over the rows it names: minute "
        "rows past 2 days and hour rows past 90 go, the rest stay",
        left == [("h", 3), ("h", 40), ("m", 1)] and swept.deleted["rt_bucketed"] == 3,
        f"{left} {swept.deleted}",
    )
    await _seed(RtAppendOnly, [40, 40, 2])
    swept = await sweep_retention()
    check(
        "an append-only table that declares a retention is swept past its window",
        swept.deleted.get("rt_append_only") == 2
        and await RtAppendOnly.objects.count() == 1,
        f"{swept.deleted}",
    )
    refused = False
    try:
        await get_db().execute('DELETE FROM "rt_append_only"')
    # blind-except: the trigger's refusal, whatever the driver raises it as, is what is checked
    except Exception as exc:
        refused = "append-only" in str(exc)
    check("... and every other DELETE of it is still refused", refused)
    await _seed(RtAppendOnly, [40])
    refused = False
    try:
        async with get_db().transaction():
            await get_db().execute(
                f"SELECT set_config('{RETENTION_SWEEP_SETTING}', 'on', true)"
            )
            await get_db().execute('DELETE FROM "rt_append_only"')
    # blind-except: the trigger's refusal, whatever the driver raises it as, is what is checked
    except Exception as exc:
        refused = "append-only" in str(exc)
    check(
        "the sweep setting alone lets no row inside its window go: a session "
        "that sets it and deletes everything is refused, nothing deleted",
        refused and await RtAppendOnly.objects.count() == 2,
        f"{refused} {await RtAppendOnly.objects.count()}",
    )
    async with get_db().transaction():
        await get_db().execute(
            f"SELECT set_config('{RETENTION_SWEEP_SETTING}', 'on', true)"
        )
        gone = await get_db().execute(
            "DELETE FROM \"rt_append_only\" WHERE created_at < now() - interval '31 days'"
        )
    check(
        "... with it on, a row past the window passes the trigger (the window "
        "is written into it)",
        gone == 1 and await RtAppendOnly.objects.count() == 1,
        f"{gone}",
    )
    await _seed(RtAppendOnly, [40])
    far = await expire(RtAppendOnly, now=datetime.now(UTC) + timedelta(days=400))
    check(
        "a sweep given a clock past the database's deletes only what the "
        "database's clock has expired, and never aborts on a fresh row",
        far == 1 and await RtAppendOnly.objects.count() == 1,
        f"{far}",
    )
    passage = delete_passage("rt_append_only")
    check(
        "the trigger's passage is the rule over the old row, by the database's "
        "clock, in seconds (never days a time zone could stretch)",
        passage == '(old."created_at" < now() - interval \'2592000 seconds 0 '
        "microseconds')",
        f"{passage}",
    )
    check(
        "retained_models lists every rule of such a table",
        [rule.keep for rule in retained_models()["rt_bucketed"]]
        == [timedelta(days=2), timedelta(days=90)],
    )


async def _purge_activity(db: Database) -> None:
    for tenant in (1, 2):
        with tenant_context(tenant_id=tenant):
            for _ in range(3):
                await record_activity("old", EntityRef("thing", tenant))
    # Age every event: the trail's own writer never backdates and the ORM's
    # set-based update is refused on it, so the test does it in SQL, as an
    # operator restoring old rows would.
    await db.execute("UPDATE hyper_activity_events SET created_at = $1", _days_ago(90))
    removed = await purge(
        ActivityEvent, before=_days_ago(30), where=Q(tenant_id=1), batch=2
    )
    check("purge removes the tenant's expired events", removed == 3, f"{removed}")
    tenants = sorted(e.tenant_id for e in await ActivityEvent.objects.all())
    check("... and only that tenant's", tenants == [2, 2, 2], f"{tenants}")


async def _refusals() -> None:
    refused = False
    try:
        await purge(UserGroup, before=_days_ago(1))
    except WriteAuthorityError:
        refused = True
    check(
        "purge of a table whose authority does not name retention is refused", refused
    )

    try:

        class RtBadColumn(TimestampMixin, Model):
            class Meta:
                table = "rt_bad_column"
                retention = Retention(keep=timedelta(days=1), field="expires_on")

            id: int = Field(primary_key=True, auto=True)

        refused = False
    except TypeError:
        refused = True
    check("a declaration naming a missing column is refused at class creation", refused)

    try:

        class RtOverruled(TimestampMixin, Model):
            class Meta:
                table = "rt_overruled"
                retention = (
                    Retention(keep=timedelta(days=1), where=Q(id=1)),
                    Retention(keep=timedelta(days=9)),
                )

            id: int = Field(primary_key=True, auto=True)

        refused = False
    except TypeError:
        refused = True
    check(
        "several rules where one names no rows (and would reach every row) are "
        "refused at class creation",
        refused,
    )
    try:

        class RtNoRules(TimestampMixin, Model):
            class Meta:
                table = "rt_no_rules"
                retention = ()

            id: int = Field(primary_key=True, auto=True)

        refused = False
    except TypeError:
        refused = True
    check("an empty tuple of rules is refused", refused)

    try:

        class RtAppendCallable(TimestampMixin, Model):
            class Meta:
                table = "rt_append_callable"
                append_only = True
                retention = Retention(keep=lambda: timedelta(days=1))

            id: int = Field(primary_key=True, auto=True)

        refused = False
    except TypeError:
        refused = True
    check(
        "a callable window on an append-only table is refused (its trigger fixes "
        "the window when it is installed)",
        refused,
    )

    try:

        class RtGuarded(TimestampMixin, Model):
            class Meta:
                table = "rt_guarded"
                write_authority = "hyperdjango.audit"
                retention = Retention(keep=timedelta(days=1))

            id: int = Field(primary_key=True, auto=True)

        refused = False
    except WriteAuthorityError:
        refused = True
    check(
        "a declaration on a table whose authority does not name retention is refused",
        refused,
    )

    try:
        Retention(keep=timedelta(days=1), batch=0)
        refused = False
    except ValueError:
        refused = True
    check("a batch below one is refused", refused)

    declared = retained_models()
    check(
        "every class-level declaration is registered",
        {"rt_logs", "rt_scoped", "rt_never_created"} <= set(declared),
        f"{sorted(declared)}",
    )


def _scheduling() -> None:
    queue = JobQueue(Database(DB_URL), name="rt.maintenance")
    name = add_retention_sweep(queue, every_seconds=60.0, max_batches=5)
    declared = queue.declared
    check(
        "the sweep is one schedule under its fixed name, as the platform's job",
        name == SWEEP_JOB_NAME
        and [d.name for d in declared] == [SWEEP_JOB_NAME]
        and declared[0].job_name == job_name_of(RetentionSweep)
        and declared[0].timing == ScheduleTiming.from_every(60.0)
        and dict(declared[0].kwargs) == {"max_batches": 5},
        repr(declared),
    )
    try:
        add_retention_sweep(queue, every_seconds=60.0)
        refused = False
    except ValueError:
        refused = True
    check("declaring it twice is refused", refused)
    uneven = JobQueue(Database(DB_URL), name="rt.other")
    add_retention_sweep(uneven, every_seconds=90.0)
    check(
        "an uneven interval is an interval schedule (90 s)",
        uneven.declared[0].timing.every_seconds == 90.0,
        repr(uneven.declared),
    )
    try:
        add_retention_sweep(
            JobQueue(Database(DB_URL), name="rt.none"), every_seconds=0.0
        )
        refused = False
    except ValueError:
        refused = True
    check("a non-positive interval is refused", refused)


async def _in_process_sweep() -> None:
    """The same pass on a per-process TaskScheduler + TaskQueue: added under
    the sweep's name, fired by the scheduler's own tick, it deletes what is
    past the window and keeps the rest."""
    await _seed(RtLog, [40, 40, 40])
    before = await RtLog.objects.count()
    queue = TaskQueue(workers=1)
    scheduler = TaskScheduler(queue, per_process=True)
    schedule_id = add_retention_sweep_in_process(
        scheduler, queue, every_seconds=0.5, max_batches=5
    )
    ids = scheduler.schedule_ids()
    check(
        "the in-process sweep is one schedule under the sweep's name",
        ids == {SWEEP_JOB_NAME: schedule_id},
        repr(ids),
    )
    try:
        add_retention_sweep_in_process(scheduler, queue)
        refused = False
    except ValueError:
        refused = True
    check("adding it twice to one scheduler is refused", refused)
    handle = await asyncio.to_thread(scheduler.run_tick, schedule_id)
    check("its tick enqueues a pass", handle is not None)
    if handle is not None:
        outcome = await asyncio.to_thread(handle.result, 60)
        check("the pass completes", outcome is None, repr(outcome))
    queue.stop(drain=True)
    left = await RtLog.objects.count()
    check(
        "the in-process pass removed the rows past the window, and only them",
        before - left == 3 and left == 2,
        f"before={before} left={left}",
    )


async def run() -> None:
    db = Database(DB_URL)
    set_db(db)
    await db.connect()
    try:
        await create_table_for_model(User, db=db, drop=True)
        await create_table_for_model(ActivityEvent, db=db, drop=True)
        await create_table_for_model(RtLog, db=db, drop=True)
        await create_table_for_model(RtScoped, db=db, drop=True)
        await create_table_for_model(RtBucketed, db=db, drop=True)
        await create_table_for_model(RtAppendOnly, db=db, drop=True)
        await db.execute('DROP TABLE IF EXISTS "rt_never_created"')
        await _sweeps()
        await _in_process_sweep()
        await _purge_activity(db)
        await _refusals()
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run())
    _scheduling()
    return finish()


if __name__ == "__main__":
    run_main(main)
