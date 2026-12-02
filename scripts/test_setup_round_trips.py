"""Setup's round trips are proportional to the tables it provisions, not to their statements.

# hyper-test: db_isolated

Run: uv run hyper-test setup_round_trips

What was wrong
--------------
``hyper setup`` of a service ran out of time in parallel runs while the same
file passed alone. Counted with ``scripts/measure_setup_roundtrips.py``, the
hyperticket setup made 3 178 round trips: every schema statement cost four
(``execute_bounded_ddl`` opened a transaction, set ``lock_timeout``, ran the
statement and committed — 229 statements, 994 round trips and 229 commits
to create 67 tables). On a busy host each round trip waits for the client
and the server process to be scheduled in turn — about 36 ms at a load of 30
on ten cores against 2 ms alone — so the count, not the work, set the wall
time, and the step outgrew its ceiling.

Now a table's statements travel as one message and run as one transaction
under one ``lock_timeout`` (``Database.execute_script``,
``execute_bounded_ddl_batch``).

Schema-repair planning, which every app start runs over its platform tables,
multiplied the same way: ``DatabaseIntrospector.introspect`` asked columns,
constraints, foreign-key targets, indexes and triggers table by table (182
catalog reads for 31 tables), and every partial or expression index it
compared cost a temporary table and six round trips of its own. Now each
catalog question is asked once for every table, and the declared indexes of
every table are deparsed together.

What this proves
----------------
* Creating a fixed set of tables costs at most two round trips per table —
  the catalog read of its existing indexes and the one message — fewer than
  its DDL statements, with no BEGIN/COMMIT round trips at all; re-running it
  on the existing tables costs the same; dropping costs one per table.
* A table's batch is one transaction: a failing statement leaves nothing of
  the batch behind, and the caller is told which statement it was.
* The ``lock_timeout`` a batch sets ends with it: the session's own setting
  is what it was.
* Planning the repair of four tables costs exactly the round trips planning
  two does, however many catalog rows each has, and finds nothing to repair
  on tables just created.
* ``execute_script`` is one round trip for several statements, and outside a
  transaction they commit together or not at all.

Peak RSS: under 150 MB — one small pool and four tables.
"""

from __future__ import annotations

import asyncio

from hyperdjango.counters import CounterCache
from hyperdjango.database import Database, set_db
from hyperdjango.db.pgzig_connection import DatabaseError
from hyperdjango.migrations import SchemaRepairer
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import (
    Field,
    Index,
    Model,
    create_table_for_model,
    drop_table_for_model,
    model_ddl,
)
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.testkit.wirecalls import WireLog, watch_wire_calls

DB_URL = isolated_database_url()


class SrForum(TimestampMixin, Model):
    class Meta:
        table = "sr_forums"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(default="", index=True)
    post_count: int = Field(default=0)


class SrPost(TimestampMixin, Model):
    class Meta:
        table = "sr_posts"
        append_only = True
        counters = (CounterCache(SrForum, "post_count", fk="forum_id"),)
        indexes = [Index(fields=("forum_id", "slug"), where="slug <> ''")]

    id: int = Field(primary_key=True, auto=True)
    forum_id: int | None = Field(default=None, foreign_key=SrForum)
    slug: str = Field(default="", index=True)


class SrTag(TimestampMixin, Model):
    class Meta:
        table = "sr_tags"
        unique_together = [("label", "kind")]

    id: int = Field(primary_key=True, auto=True)
    label: str = Field(default="")
    kind: str = Field(default="", index=True)


class SrNote(TimestampMixin, Model):
    class Meta:
        table = "sr_notes"
        indexes = [Index(expressions=("lower(body)",), name="sr_notes_lower_body")]

    id: int = Field(primary_key=True, auto=True)
    post_id: int | None = Field(default=None, foreign_key=SrPost)
    body: str = Field(default="")


MODELS: list[type[Model]] = [SrForum, SrPost, SrTag, SrNote]


def _statements() -> int:
    return sum(len(model_ddl(m)) for m in MODELS)


async def _lock_timeout(db: Database) -> str:
    return str(await db.query_val("SELECT current_setting('lock_timeout')"))


async def test_create_is_proportional_to_tables(db: Database) -> None:
    for model in reversed(MODELS):
        await drop_table_for_model(model, db=db)
    before = await _lock_timeout(db)
    log = WireLog()
    with watch_wire_calls(log):
        for model in MODELS:
            await create_table_for_model(model, db=db)
    statements = _statements()
    control = [c.sql for c in log.calls if c.is_transaction_control]
    check(
        "creating the tables costs at most two round trips a table",
        log.count <= 2 * len(MODELS),
        f"{log.count} round trips for {len(MODELS)} tables",
    )
    check(
        "fewer round trips than DDL statements",
        log.count < statements,
        f"{log.count} round trips, {statements} statements",
    )
    check(
        "no BEGIN/COMMIT round trips: each table is one message",
        not control,
        f"{control}",
    )
    check(
        "no round trip was refused",
        not [c for c in log.calls if c.error],
        f"{[c.error for c in log.calls if c.error]}",
    )
    present = await db.query_val(
        "SELECT count(*) FROM unnest($1::text[]) t WHERE to_regclass(t) IS NOT NULL",
        [
            "sr_forums",
            "sr_posts",
            "sr_tags",
            "sr_notes",
            "idx_sr_forums_name",
            "idx_sr_posts_slug",
            "idx_sr_tags_kind",
            "sr_notes_lower_body",
        ],
    )
    check("every table and index exists", present == 8, f"{present}/8")
    after = await _lock_timeout(db)
    check(
        "the lock_timeout a batch set ended with it",
        after == before,
        f"before {before!r}, after {after!r}",
    )

    log.clear()
    with watch_wire_calls(log):
        for model in MODELS:
            await create_table_for_model(model, db=db)
    check(
        "re-running on the existing tables costs the same bound",
        log.count <= 2 * len(MODELS),
        f"{log.count} round trips",
    )


async def test_drop_is_one_round_trip_a_table(db: Database) -> None:
    log = WireLog()
    with watch_wire_calls(log):
        for model in reversed(MODELS):
            await drop_table_for_model(model, db=db)
    check(
        "dropping costs one round trip a table",
        log.count == len(MODELS),
        f"{log.count} round trips for {len(MODELS)} tables",
    )
    for model in MODELS:
        await create_table_for_model(model, db=db)


async def test_planning_does_not_grow_with_tables(db: Database) -> None:
    two = WireLog()
    with watch_wire_calls(two):
        await SchemaRepairer.plan_many(db, [SrPost, SrNote])
    four = WireLog()
    with watch_wire_calls(four):
        plans = await SchemaRepairer.plan_many(db, MODELS)
    check(
        "planning four tables costs what planning two does",
        four.count == two.count,
        f"two tables: {two.count}, four tables: {four.count}",
    )
    check(
        "and a freshly created table has nothing to repair",
        all(p.exists and not p.has_drift for p in plans),
        f"{[(p.table, p.has_drift) for p in plans]}",
    )


async def test_a_failing_batch_leaves_nothing_and_names_the_statement(
    db: Database,
) -> None:
    await drop_table_for_model(SrTag, db=db)
    # The table exists without the column its index is over: the batch's
    # CREATE TABLE is a no-op and its index statement fails.
    await db.execute(
        "CREATE TABLE sr_tags (id serial PRIMARY KEY, label text, "
        "created_at timestamptz, updated_at timestamptz)"
    )
    refused: DatabaseError | None = None
    try:
        await create_table_for_model(SrTag, db=db)
    except DatabaseError as exc:
        refused = exc
    # dynamic-attr: ``__notes__`` is CPython's optional exception-note list — it exists only once add_note() has been called
    notes = "\n".join(getattr(refused, "__notes__", ()))
    check(
        "the refusal names the statement it belongs to",
        refused is not None and "refused DDL statement for SrTag" in notes,
        notes or "no refusal",
    )
    await drop_table_for_model(SrTag, db=db)
    await create_table_for_model(SrTag, db=db)

    log = WireLog()
    outcome = "ran"
    with watch_wire_calls(log):
        try:
            await db.execute_script(
                [
                    "CREATE TABLE sr_atomic (id int)",
                    "CREATE INDEX sr_atomic_nope ON sr_atomic (nope)",
                ]
            )
        except DatabaseError as exc:
            outcome = type(exc).__name__
    check("a script is one round trip", log.count == 1, f"{log.count}")
    check(
        "a script that fails part-way is refused",
        outcome != "ran",
        outcome,
    )
    check(
        "and leaves nothing of itself behind",
        await db.query_val("SELECT to_regclass('sr_atomic')") is None,
    )


async def _main() -> None:
    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    try:
        await test_create_is_proportional_to_tables(db)
        await test_drop_is_one_round_trip_a_table(db)
        await test_planning_does_not_grow_with_tables(db)
        await test_a_failing_batch_leaves_nothing_and_names_the_statement(db)
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(_main())
    return finish()


if __name__ == "__main__":
    run_main(main)
