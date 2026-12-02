"""``Meta.triggers``: application triggers from the model that owns the table.

A model declares the triggers on its table (``SqlTrigger``, in
``hyperdjango.schema_objects``). ``hyper setup`` creates them after the functions
they run and before the views (``create_schema_objects``).

What this file holds:

- a declaration PostgreSQL would refuse, or that would collide with the
  framework, is refused when made: a ``hyper_`` name, ``update_of`` without
  an update event, a per-row truncate, a deferrable trigger that is not AFTER
  ... FOR EACH ROW, a WHEN holding a ``;``, an unknown event, one name twice;
- the triggers are created as declared, and behave so: WHEN gates a row, the
  arguments reach ``TG_ARGV``, a deferred constraint trigger fires at COMMIT
  and not before, UPDATE OF fires only for its column;
- re-run, nothing is written and nothing locked: the ``pg_trigger`` rows keep
  their ``xmin``, and the run completes while another session holds the SHARE
  ROW EXCLUSIVE lock CREATE TRIGGER needs, where a changed WHEN waits on it
  and is refused (the detector);
- a changed WHEN is replaced; an application trigger the model no longer
  declares is dropped, while the framework's own trigger on the table
  (``Meta.change_token``) stays, and a table whose model declares no
  triggers keeps a hand-made one.

Peak RSS: under 200 MB (three small tables, two connections).

Run: uv run hyper-test sql_triggers
"""

# hyper-test: db_isolated

from __future__ import annotations

import asyncio

from hyperdjango.database import Database, set_db
from hyperdjango.db import DatabaseError
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import (
    Field,
    create_schema_objects,
    create_table_for_model,
    model_schema_objects,
)
from hyperdjango.schema_object_drift import schema_object_drift
from hyperdjango.schema_objects import SqlFunction, SqlTrigger
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

LOG_BODY = """
BEGIN
    INSERT INTO test_tr_log (trigger_name, arg, row_id)
    VALUES (TG_NAME, TG_ARGV[0], NEW.id);
    RETURN NULL;
END;
"""

LOG = SqlFunction(name="test_tr_log_row", args=(), returns="trigger", body=LOG_BODY)

ENQUEUED = SqlTrigger(
    name="test_tr_enqueued",
    timing="after",
    events=("insert", "update"),
    update_of=("state",),
    function="test_tr_log_row",
    arguments=("enqueued",),
    when="NEW.state = 'queued'",
    deferrable="deferred",
    comment="Fires at COMMIT for a row entering queued.",
)

DONE = SqlTrigger(
    name="test_tr_done",
    timing="after",
    events=("update",),
    update_of=("state",),
    function="test_tr_log_row",
    arguments=("done",),
    when="NEW.state = 'done'",
)


class LogRow(TimestampMixin):
    class Meta:
        table = "test_tr_log"

    id: int = Field(primary_key=True, auto=True)
    trigger_name: str = Field()
    arg: str = Field()
    row_id: int = Field()


class Job(TimestampMixin):
    class Meta:
        table = "test_tr_job"
        change_token = "token"
        functions = (LOG,)
        triggers = (ENQUEUED, DONE)

    id: int = Field(primary_key=True, auto=True)
    state: str = Field(default="queued")
    note: str | None = Field(default=None)
    token: str = Field(default="", editable=False)


class Plain(TimestampMixin):
    class Meta:
        table = "test_tr_plain"

    id: int = Field(primary_key=True, auto=True)


def _raises(kind: type[BaseException], build) -> str | None:
    try:
        build()
    except kind as exc:
        return str(exc)
    return None


def _trigger(**changes) -> SqlTrigger:
    base = {
        "name": "t",
        "timing": "after",
        "events": ("insert",),
        "function": "f",
    }
    base.update(changes)
    return SqlTrigger(**base)


def check_declarations() -> None:
    for what, changes in (
        ("a hyper_ name", {"name": "hyper_mine"}),
        ("update_of without an update event", {"update_of": ("state",)}),
        ("a per-row truncate", {"events": ("truncate",)}),
        ("a deferrable BEFORE trigger", {"timing": "before", "deferrable": "deferred"}),
        (
            "a deferrable statement trigger",
            {"for_each": "statement", "deferrable": "deferred"},
        ),
        ("a WHEN holding a ;", {"when": "TRUE; DROP TABLE x"}),
        ("an unknown event", {"events": ("select",)}),
        ("an event twice", {"events": ("insert", "insert")}),
    ):
        check(
            f"refused when declared: {what}",
            _raises(ValueError, lambda changes=changes: _trigger(**changes))
            is not None,
            "accepted",
        )

    def twice() -> None:
        class Twice(TimestampMixin):
            class Meta:
                table = "test_tr_twice"
                triggers = (_trigger(), _trigger())

            id: int = Field(primary_key=True, auto=True)

    check(
        "one name twice in Meta.triggers is refused",
        _raises(ValueError, twice) is not None,
        "",
    )
    declared = model_schema_objects([LogRow, Job, Plain])
    check(
        "only the table whose model declares triggers is managed",
        declared.trigger_tables == ("test_tr_job",)
        and [b.trigger.name for b in declared.triggers]
        == ["test_tr_enqueued", "test_tr_done"],
        f"{declared.trigger_tables} {[b.trigger.name for b in declared.triggers]}",
    )


async def _log(db: Database) -> list[tuple[str, str]]:
    rows = await db.query("SELECT trigger_name, arg FROM test_tr_log ORDER BY id")
    return [(r["trigger_name"], r["arg"]) for r in rows]


async def _xmins(db: Database) -> dict[str, str]:
    rows = await db.query(
        "SELECT tgname, xmin::text AS x FROM pg_trigger "
        "WHERE tgrelid = to_regclass('test_tr_job') AND NOT tgisinternal"
    )
    return {r["tgname"]: r["x"] for r in rows}


async def _names(db: Database, table: str) -> set[str]:
    rows = await db.query(
        "SELECT tgname FROM pg_trigger WHERE tgrelid = to_regclass($1) "
        "AND NOT tgisinternal",
        table,
    )
    return {r["tgname"] for r in rows}


async def _runs_while_locked(db: Database, other: Database, statement: str) -> bool:
    async with other.transaction():
        await other.execute("LOCK TABLE test_tr_job IN SHARE ROW EXCLUSIVE MODE")
        try:
            async with db.transaction():
                await db.execute("SET LOCAL lock_timeout = '300ms'")
                await db.execute(statement)
        except DatabaseError:
            return False
    return True


async def check_live(db: Database, other: Database) -> None:
    for model in (LogRow, Job, Plain):
        await create_table_for_model(model, db=db, drop=True)
    await create_schema_objects([LogRow, Job, Plain], db=db)

    async with db.transaction():
        await db.execute("INSERT INTO test_tr_job (state) VALUES ('queued')")
        inside = await _log(db)
    check(
        "a deferred trigger has not fired inside the transaction",
        inside == [],
        f"{inside!r}",
    )
    check(
        "it fires at COMMIT, its argument in TG_ARGV",
        await _log(db) == [("test_tr_enqueued", "enqueued")],
        f"{await _log(db)!r}",
    )
    await db.execute("INSERT INTO test_tr_job (state) VALUES ('held')")
    await db.execute("UPDATE test_tr_job SET note = 'x' WHERE state = 'held'")
    check(
        "WHEN gates the row, and UPDATE OF fires only for its column",
        await _log(db) == [("test_tr_enqueued", "enqueued")],
        f"{await _log(db)!r}",
    )
    await db.execute("UPDATE test_tr_job SET state = 'done' WHERE state = 'held'")
    check(
        "the immediate trigger fires for its WHEN",
        await _log(db) == [("test_tr_enqueued", "enqueued"), ("test_tr_done", "done")],
        f"{await _log(db)!r}",
    )
    check(
        "the trigger carries its comment",
        await db.query_val(
            "SELECT obj_description(oid, 'pg_trigger') FROM pg_trigger "
            "WHERE tgrelid = to_regclass('test_tr_job') AND tgname = 'test_tr_enqueued'"
        )
        == ENQUEUED.comment,
        "",
    )

    before = await _xmins(db)
    await create_schema_objects([LogRow, Job, Plain], db=db)
    check(
        "re-run writes nothing",
        before == await _xmins(db)
        and {"test_tr_enqueued", "test_tr_done"} <= set(before),
        f"{before} -> {await _xmins(db)}",
    )
    bound = model_schema_objects([Job]).triggers
    check(
        "re-run locks nothing: it completes under the lock CREATE TRIGGER needs",
        await _runs_while_locked(db, other, bound[0].create_sql()),
        "it waited on the lock",
    )
    changed = SqlTrigger(
        name="test_tr_done",
        timing="after",
        events=("update",),
        update_of=("state",),
        function="test_tr_log_row",
        arguments=("done",),
        when="NEW.state = 'finished'",
    )
    check(
        "the detector: a changed WHEN waits on that lock",
        not await _runs_while_locked(db, other, changed.create_sql("test_tr_job")),
        "it completed under the lock",
    )
    await db.execute(changed.create_sql("test_tr_job"))
    definition = await db.query_val(
        "SELECT pg_get_triggerdef(oid) FROM pg_trigger "
        "WHERE tgrelid = to_regclass('test_tr_job') AND tgname = 'test_tr_done'"
    )
    check(
        "a changed WHEN is replaced",
        "'finished'" in definition and "'done'::text)" not in definition,
        definition,
    )

    await db.execute(
        "CREATE TRIGGER test_tr_extra AFTER INSERT ON test_tr_job "
        "FOR EACH ROW EXECUTE FUNCTION test_tr_log_row('extra')"
    )
    await db.execute(
        "CREATE TRIGGER test_tr_hand AFTER INSERT ON test_tr_plain "
        "FOR EACH ROW EXECUTE FUNCTION test_tr_log_row('hand')"
    )
    await create_schema_objects([LogRow, Job, Plain], db=db)
    job_triggers = await _names(db, "test_tr_job")
    check(
        "a trigger the model no longer declares is dropped; the framework's stays",
        "test_tr_extra" not in job_triggers
        and {"test_tr_enqueued", "test_tr_done"} <= job_triggers
        and any(name.startswith("hyper_change_token") for name in job_triggers),
        f"{sorted(job_triggers)}",
    )
    check(
        "a table whose model declares no triggers keeps a hand-made one",
        await _names(db, "test_tr_plain") == {"test_tr_hand"},
        f"{await _names(db, 'test_tr_plain')}",
    )


async def check_drift(db: Database, other: Database) -> None:
    """The doctor's probe sees each kind of trigger drift, changing nothing."""
    models = [LogRow, Job, Plain]
    await create_schema_objects(models, db=db)
    check(
        "triggers as declared have no drift",
        await schema_object_drift(models, db=db) == (),
        "",
    )
    await db.execute("DROP TRIGGER test_tr_done ON test_tr_job")
    await db.execute(
        "CREATE TRIGGER test_tr_done AFTER UPDATE OF state ON test_tr_job FOR EACH ROW "
        "WHEN (NEW.state = 'other') EXECUTE FUNCTION test_tr_log_row('done')"
    )
    await db.execute(
        "CREATE TRIGGER test_tr_extra AFTER INSERT ON test_tr_job "
        "FOR EACH ROW EXECUTE FUNCTION test_tr_log_row('extra')"
    )
    drift = sorted(d.describe() for d in await schema_object_drift(models, db=db))
    check(
        "a changed WHEN and an undeclared trigger are reported",
        drift
        == [
            "trigger test_tr_done on test_tr_job: not as declared",
            "trigger test_tr_extra on test_tr_job: no longer declared",
        ],
        f"{drift!r}",
    )
    definition = await db.query_val(
        "SELECT pg_get_triggerdef(oid) FROM pg_trigger "
        "WHERE tgrelid = to_regclass('test_tr_job') AND tgname = 'test_tr_done'"
    )
    check("the probe left the trigger as it was", "'other'" in definition, definition)
    async with other.transaction():
        await other.execute("LOCK TABLE test_tr_job IN SHARE ROW EXCLUSIVE MODE")
        blocked = [
            d.describe()
            for d in await schema_object_drift(models, db=db)
            if d.name.startswith("test_tr_done")
        ]
    check(
        "a probe that cannot get its lock says so instead of waiting",
        blocked
        == [
            "trigger test_tr_done on test_tr_job: not probed: a lock was not granted in 2s"
        ],
        f"{blocked!r}",
    )
    await create_schema_objects(models, db=db)


async def main_async() -> bool:
    check_declarations()
    db = Database(DB_URL)
    other = Database(DB_URL)
    await db.connect()
    await other.connect()
    set_db(db)
    try:
        await check_live(db, other)
        await check_drift(db, other)
    finally:
        for table in ("test_tr_job", "test_tr_plain", "test_tr_log"):
            await db.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
        await db.execute("DROP FUNCTION IF EXISTS test_tr_log_row()")
        await other.disconnect()
        await db.disconnect()
    return finish()


def main() -> bool:
    return asyncio.run(main_async())


if __name__ == "__main__":
    run_main(main)
