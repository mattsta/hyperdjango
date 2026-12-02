"""``Meta.functions`` and ``Meta.views``: SQL functions and views from models.

A model declares the functions and views its table owns
(``hyperdjango.schema_objects``); ``hyper setup`` creates them once every table
exists (``create_schema_objects``).

What this file holds:

- a declaration that could not be one statement's worth of DDL is refused when
  it is made: a name or type that is not an identifier, a setting named
  ``search_path`` (the platform pins it), an empty body, two arguments of one
  name, a view query holding a ``;``, the blocks' dollar tags; a proxy may not
  declare them, and one name declared twice differently is refused;
- the objects are created as declared: callable, the function's settings and
  pinned ``search_path`` in ``proconfig``, comments on both;
- re-run, nothing is written: the function's ``pg_proc`` row and the view's
  ``pg_rewrite`` row keep their ``xmin``, and a view query that differs only
  in formatting is no change;
- a changed body is replaced in place; a changed signature replaces the old
  one, leaving no overload behind; a changed result type is dropped and
  recreated; a changed view query is replaced, and one whose columns changed
  shape is dropped and recreated;
- a probe view an interrupted run left in the session does not break the next.

Peak RSS: under 200 MB (two small tables, a few catalog reads).

Run: uv run hyper-test schema_objects
"""

# hyper-test: db_isolated

from __future__ import annotations

import asyncio

from hyperdjango.database import Database, set_db
from hyperdjango.doctor._checks_database import check_schema_objects
from hyperdjango.doctor._registry import CheckStatus, DoctorContext
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import (
    Field,
    create_schema_objects,
    create_table_for_model,
    model_schema_objects,
)
from hyperdjango.schema_object_drift import schema_object_drift
from hyperdjango.schema_objects import FunctionArg, SqlFunction, SqlView
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

NEXT_BODY = """
BEGIN
    RETURN QUERY
    UPDATE test_so_job SET state = 'claimed'
     WHERE id = (SELECT id FROM test_so_job WHERE queue = p_queue AND state = 'queued'
                  ORDER BY id FOR UPDATE SKIP LOCKED LIMIT 1)
    RETURNING *;
END;
"""

NEXT = SqlFunction(
    name="test_so_next",
    args=(FunctionArg("p_queue", "text"),),
    returns="test_so_job",
    setof=True,
    body=NEXT_BODY,
    settings=frozendict({"lock_timeout": "50ms"}),
    comment="Claim the next queued job of a queue.",
)

COUNT = SqlFunction(
    name="test_so_count",
    args=(FunctionArg("p_queue", "text"),),
    returns="bigint",
    body="SELECT count(*) FROM test_so_job WHERE queue = p_queue",
    language="sql",
    volatility="stable",
)

COUNTS = SqlView(
    name="test_so_counts",
    query="SELECT queue, count(*) AS total FROM test_so_job GROUP BY queue",
    comment="Jobs per queue.",
)


class Job(TimestampMixin):
    class Meta:
        table = "test_so_job"
        functions = (NEXT, COUNT)
        views = (COUNTS,)

    id: int = Field(primary_key=True, auto=True)
    queue: str = Field(default="default")
    state: str = Field(default="queued")


def _raises(kind: type[BaseException], build) -> str | None:
    try:
        build()
    except kind as exc:
        return str(exc)
    return None


def check_declarations() -> None:
    for what, build in (
        (
            "a name that is not an identifier",
            lambda: SqlFunction(name="x; drop", args=(), returns="int", body="1"),
        ),
        (
            "a type that smuggles a clause",
            lambda: FunctionArg("a", "text) RETURNS int AS $$x$$; --"),
        ),
        (
            "a search_path setting",
            lambda: SqlFunction(
                name="f",
                args=(),
                returns="int",
                body="SELECT 1",
                language="sql",
                settings=frozendict({"search_path": "public"}),
            ),
        ),
        (
            "an empty body",
            lambda: SqlFunction(name="f", args=(), returns="int", body="  "),
        ),
        (
            "two arguments of one name",
            lambda: SqlFunction(
                name="f",
                args=(FunctionArg("a", "int"), FunctionArg("a", "text")),
                returns="int",
                body="SELECT 1",
            ),
        ),
        (
            "a view query holding a ;",
            lambda: SqlView(name="v", query="SELECT 1; SELECT 2"),
        ),
        (
            "a body holding the block's tag",
            lambda: SqlFunction(
                name="f", args=(), returns="int", body="x $hyper_function_ddl$ y"
            ),
        ),
    ):
        check(
            f"refused when declared: {what}",
            _raises(ValueError, build) is not None,
            "accepted",
        )

    def on_proxy() -> None:
        class JobProxy(Job):
            class Meta:
                proxy = True
                views = (SqlView(name="test_so_other", query="SELECT 1 AS one"),)

    check(
        "a proxy may not declare functions or views",
        _raises(TypeError, on_proxy) is not None,
        "accepted",
    )

    def twice() -> None:
        class Other(TimestampMixin):
            class Meta:
                table = "test_so_other"
                views = (SqlView(name="test_so_counts", query="SELECT 1 AS one"),)

            id: int = Field(primary_key=True, auto=True)

        model_schema_objects([Job, Other])

    check(
        "one name declared twice differently is refused",
        _raises(TypeError, twice) is not None,
        "accepted",
    )
    declared = model_schema_objects([Job])
    check(
        "functions are created before views",
        [f.name for f in declared.functions] == ["test_so_next", "test_so_count"]
        and [v.name for v in declared.views] == ["test_so_counts"],
        f"{declared!r}",
    )


async def _function_xmin(db: Database, identity: str) -> str | None:
    return await db.query_val(
        "SELECT xmin::text FROM pg_proc WHERE oid = to_regprocedure($1)", identity
    )


async def _view_xmin(db: Database, name: str) -> str | None:
    return await db.query_val(
        "SELECT xmin::text FROM pg_rewrite WHERE ev_class = to_regclass($1)", name
    )


async def _overloads(db: Database, name: str) -> int:
    return await db.query_val(
        "SELECT count(*) FROM pg_proc WHERE proname = $1 "
        "AND pronamespace = current_schema()::regnamespace",
        name,
    )


async def _create(db: Database, *objects: SqlFunction | SqlView) -> None:
    for item in objects:
        await db.execute(item.create_sql())


async def check_live(db: Database) -> None:
    await create_table_for_model(Job, db=db, drop=True)
    await create_schema_objects([Job], db=db)
    await db.execute("INSERT INTO test_so_job (queue) VALUES ('a'), ('a'), ('b')")
    claimed = await db.query("SELECT id, state FROM test_so_next('a')")
    check(
        "the plpgsql function runs as declared",
        len(claimed) == 1 and claimed[0]["state"] == "claimed",
        f"{claimed!r}",
    )
    check(
        "the sql function runs as declared",
        await db.query_val("SELECT test_so_count('a')") == 2,
        "",
    )
    counts = await db.query("SELECT queue, total FROM test_so_counts ORDER BY queue")
    check(
        "the view reads as declared",
        [(r["queue"], r["total"]) for r in counts] == [("a", 2), ("b", 1)],
        f"{counts!r}",
    )
    schema = await db.query_val("SELECT current_schema()")
    config = await db.query_val(
        "SELECT proconfig FROM pg_proc WHERE oid = to_regprocedure('test_so_next(text)')"
    )
    check(
        "the settings and the pinned search_path are the function's",
        config == ["lock_timeout=50ms", f"search_path=pg_catalog, {schema}, pg_temp"],
        f"{config!r}",
    )
    check(
        "the function and the view carry their comments",
        await db.query_val(
            "SELECT obj_description(to_regprocedure('test_so_next(text)'), 'pg_proc')"
        )
        == NEXT.comment
        and await db.query_val(
            "SELECT obj_description(to_regclass('test_so_counts'), 'pg_class')"
        )
        == COUNTS.comment,
        "",
    )

    before = (
        await _function_xmin(db, "test_so_next(text)"),
        await _function_xmin(db, "test_so_count(text)"),
        await _view_xmin(db, "test_so_counts"),
    )
    await create_schema_objects([Job], db=db)
    reformatted = SqlView(
        name="test_so_counts",
        query="SELECT queue,\n       count(*) AS total\n  FROM test_so_job\n GROUP BY queue",
        comment="Jobs per queue.",
    )
    await _create(db, reformatted)
    after = (
        await _function_xmin(db, "test_so_next(text)"),
        await _function_xmin(db, "test_so_count(text)"),
        await _view_xmin(db, "test_so_counts"),
    )
    check(
        "re-run (and a view reformatted only) writes nothing",
        before == after and None not in before,
        f"{before} -> {after}",
    )

    changed_body = SqlFunction(
        name="test_so_count",
        args=(FunctionArg("p_queue", "text"),),
        returns="bigint",
        body="SELECT count(*) FROM test_so_job WHERE queue = p_queue AND state = 'queued'",
        language="sql",
        volatility="stable",
    )
    await _create(db, changed_body)
    check(
        "a changed body is replaced in place",
        await db.query_val("SELECT test_so_count('a')") == 1
        and await _overloads(db, "test_so_count") == 1,
        "",
    )
    new_signature = SqlFunction(
        name="test_so_count",
        args=(FunctionArg("p_queue", "text"), FunctionArg("p_state", "text")),
        returns="bigint",
        body="SELECT count(*) FROM test_so_job WHERE queue = p_queue AND state = p_state",
        language="sql",
        volatility="stable",
    )
    await _create(db, new_signature)
    check(
        "a changed signature replaces the old one, no overload left",
        await _overloads(db, "test_so_count") == 1
        and await db.query_val("SELECT test_so_count('a', 'claimed')") == 1,
        f"{await _overloads(db, 'test_so_count')} function(s) of the name",
    )
    new_result = SqlFunction(
        name="test_so_count",
        args=new_signature.args,
        returns="integer",
        body="SELECT count(*)::int FROM test_so_job WHERE queue = p_queue AND state = p_state",
        language="sql",
        volatility="stable",
    )
    await _create(db, new_result)
    result_type = await db.query_val(
        "SELECT prorettype::regtype::text FROM pg_proc "
        "WHERE oid = to_regprocedure('test_so_count(text, text)')"
    )
    check(
        "a changed result type is dropped and recreated",
        result_type == "integer" and await _overloads(db, "test_so_count") == 1,
        f"{result_type!r}",
    )

    narrower = SqlView(
        name="test_so_counts",
        query="SELECT queue, count(*) AS total FROM test_so_job WHERE state = 'queued' GROUP BY queue",
    )
    await _create(db, narrower)
    counts = await db.query("SELECT queue, total FROM test_so_counts ORDER BY queue")
    check(
        "a changed view query is replaced",
        [(r["queue"], r["total"]) for r in counts] == [("a", 1), ("b", 1)],
        f"{counts!r}",
    )
    reshaped = SqlView(name="test_so_counts", query="SELECT queue FROM test_so_job")
    await _create(db, reshaped)
    columns = await db.query_val(
        "SELECT array_agg(attname::text ORDER BY attnum) FROM pg_attribute "
        "WHERE attrelid = to_regclass('test_so_counts') AND attnum > 0"
    )
    check(
        "a view whose columns changed shape is dropped and recreated",
        columns == ["queue"],
        f"{columns!r}",
    )

    async with db.transaction():
        await db.execute("CREATE TEMP VIEW hyper_view_probe AS SELECT 1 AS stale")
        await db.execute(COUNTS.create_sql())
    check(
        "a probe view left in the session does not break the next run",
        await db.query_val(
            "SELECT count(*) FROM pg_attribute WHERE attrelid = to_regclass('test_so_counts') "
            "AND attname = 'total'"
        )
        == 1,
        "",
    )


async def check_drift(db: Database) -> None:
    """``schema_object_drift`` (and the doctor check over it) reports what
    setup would change, and leaves the schema exactly as it found it."""
    await create_schema_objects([Job], db=db)
    check(
        "a schema as declared has no drift",
        await schema_object_drift([Job], db=db) == (),
        f"{await schema_object_drift([Job], db=db)!r}",
    )
    ctx = DoctorContext(database_url=DB_URL)
    results = await asyncio.to_thread(check_schema_objects, ctx)
    check(
        "the doctor check passes on it",
        [r.status for r in results] == [CheckStatus.PASS],
        f"{results!r}",
    )
    hand_body = "SELECT 7::bigint"
    await db.execute(
        "CREATE OR REPLACE FUNCTION test_so_count(p_queue text) RETURNS bigint "
        f"LANGUAGE sql STABLE AS $$ {hand_body} $$"
    )
    drift = await schema_object_drift([Job], db=db)
    check(
        "a changed function body is reported, and the probe changed nothing",
        [d.describe() for d in drift]
        == ["function test_so_count(text): not as declared"]
        and hand_body
        in await db.query_val(
            "SELECT prosrc FROM pg_proc WHERE oid = to_regprocedure('test_so_count(text)')"
        ),
        f"{drift!r}",
    )
    await create_schema_objects([Job], db=db)
    await db.execute(
        "CREATE FUNCTION test_so_count(p_queue integer) RETURNS bigint "
        "LANGUAGE sql AS $$ SELECT 1::bigint $$"
    )
    drift = await schema_object_drift([Job], db=db)
    check(
        "a lingering past signature is reported",
        [d.kind for d in drift] == ["function"]
        and await _overloads(db, "test_so_count") == 2,
        f"{drift!r}",
    )
    await create_schema_objects([Job], db=db)
    await db.execute("DROP VIEW test_so_counts")
    drift = await schema_object_drift([Job], db=db)
    check(
        "a missing view is reported as missing",
        [d.describe() for d in drift] == ["view test_so_counts: missing"],
        f"{drift!r}",
    )
    results = await asyncio.to_thread(check_schema_objects, ctx)
    check(
        "the doctor check warns, naming it",
        [r.status for r in results] == [CheckStatus.WARN]
        and "view test_so_counts: missing" in results[0].detail,
        f"{results!r}",
    )
    await create_schema_objects([Job], db=db)


async def main_async() -> bool:
    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    try:
        await check_live(db)
        await check_drift(db)
        # Last: it registers a model declaring a conflicting view, which the
        # doctor check (process-wide) then reports.
        check_declarations()
        results = await asyncio.to_thread(
            check_schema_objects, DoctorContext(database_url=DB_URL)
        )
        check(
            "the doctor check fails on two conflicting declarations, naming them",
            [r.status for r in results] == [CheckStatus.FAIL]
            and "test_so_counts" in results[0].detail,
            f"{results!r}",
        )
    finally:
        await db.execute("DROP VIEW IF EXISTS test_so_counts")
        await db.execute("DROP TABLE IF EXISTS test_so_job CASCADE")
        await db.disconnect()
    return finish()


def main() -> bool:
    return asyncio.run(main_async())


if __name__ == "__main__":
    run_main(main)
