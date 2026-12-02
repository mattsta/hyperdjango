"""``Meta.comment`` and ``Field(description=)``: a table documents itself.

The table's ``COMMENT ON TABLE`` is its model's ``Meta.comment`` and each
column's ``COMMENT ON COLUMN`` its ``Field(description=...)`` — the text the
model's JSON schema shows (``hyperdjango.table_comments``).

What this file holds:

- a comment that is not text, is blank, or holds the block's dollar-quote tag
  or a NUL is refused when the class is created; a blank description is no
  comment;
- ``hyper setup``'s statements leave exactly the declared comments on the
  table, a quote and a newline included;
- re-run on a table already commented so, the statement takes NO lock: it
  completes while another session holds SHARE UPDATE EXCLUSIVE on the table,
  under a short ``lock_timeout``, where a changed comment waits on that lock
  and is refused;
- the repair brings back a comment changed by hand, and then has nothing to
  do; a column or table whose model declares no comment keeps the one it has;
- the migration path's CREATE TABLE writes the comments, and the differ's
  change reverses to what the table held.

Peak RSS: under 200 MB (two small tables, two connections).

Run: uv run hyper-test meta_comment
"""

# hyper-test: db_isolated

from __future__ import annotations

import asyncio

from hyperdjango.database import Database, set_db
from hyperdjango.db import DatabaseError
from hyperdjango.migrations import (
    DatabaseIntrospector,
    ModelExtractor,
    SchemaDiffer,
    SchemaRepairer,
    SetComments,
)
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import (
    Field,
    create_table_for_model,
    generate_ddl_for_model,
    model_comments,
)
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

TABLE_TEXT = (
    "Jobs. One row per job for its whole life; it's retried in place.\nSecond line."
)
EPOCH_TEXT = "Fencing token, NOT an attempt counter."


class Documented(TimestampMixin):
    class Meta:
        table = "test_comment_documented"
        comment = TABLE_TEXT

    id: int = Field(primary_key=True, auto=True)
    run_epoch: int = Field(default=0, description=EPOCH_TEXT)
    note: str | None = Field(default=None, description="")
    plain: str | None = Field(default=None)


class Silent(TimestampMixin):
    class Meta:
        table = "test_comment_silent"

    id: int = Field(primary_key=True, auto=True)


def _raises(kind: type[BaseException], build) -> str | None:
    try:
        build()
    except kind as exc:
        return str(exc)
    return None


def check_declarations() -> None:
    def with_comment(value):
        def build() -> None:
            class Bad(TimestampMixin):
                class Meta:
                    table = "test_comment_bad"
                    comment = value

                id: int = Field(primary_key=True, auto=True)

        return build

    for what, kind, value in (
        ("a comment that is not text", TypeError, 5),
        ("a blank comment", ValueError, "   "),
        ("the block's dollar-quote tag", ValueError, "x $hyper_comment_ddl$ y"),
        ("a NUL", ValueError, "a\x00b"),
    ):
        check(
            f"refused at class creation: {what}",
            _raises(kind, with_comment(value)) is not None,
            "accepted",
        )
    comments = model_comments(Documented)
    check(
        "the declared comments, and a blank description is none",
        comments is not None
        and comments.table_comment == TABLE_TEXT
        and dict(comments.column_comments) == {"run_epoch": EPOCH_TEXT},
        f"{comments!r}",
    )
    check(
        "a model that declares none has no comments", model_comments(Silent) is None, ""
    )


async def _comments(db: Database, table: str) -> tuple[str | None, dict[str, str]]:
    table_text = await db.query_val(
        "SELECT obj_description(to_regclass($1), 'pg_class')", table
    )
    rows = await db.query(
        "SELECT a.attname, col_description(a.attrelid, a.attnum) AS text "
        "FROM pg_attribute a WHERE a.attrelid = to_regclass($1) AND a.attnum > 0 "
        "AND col_description(a.attrelid, a.attnum) IS NOT NULL",
        table,
    )
    return table_text, {row["attname"]: row["text"] for row in rows}


async def _runs_while_locked(db: Database, other: Database, statement: str) -> bool:
    """Whether ``statement`` completes on ``db`` while ``other`` holds SHARE
    UPDATE EXCLUSIVE on the table; False when it waited and was refused."""
    async with other.transaction():
        await other.execute(
            "LOCK TABLE test_comment_documented IN SHARE UPDATE EXCLUSIVE MODE"
        )
        try:
            async with db.transaction():
                await db.execute("SET LOCAL lock_timeout = '300ms'")
                await db.execute(statement)
        except DatabaseError:
            return False
    return True


async def check_live(db: Database, other: Database) -> None:
    for model in (Documented, Silent):
        await create_table_for_model(model, db=db, drop=True)
    table_text, columns = await _comments(db, "test_comment_documented")
    check(
        "the table holds exactly the declared comments",
        table_text == TABLE_TEXT and columns == {"run_epoch": EPOCH_TEXT},
        f"{table_text!r} {columns!r}",
    )
    guarded = model_comments(Documented).create_sql()
    check(
        "re-run on a table commented so, the statement takes no lock",
        await _runs_while_locked(db, other, guarded),
        "it waited on the lock",
    )
    await db.execute("COMMENT ON COLUMN test_comment_documented.run_epoch IS 'stale'")
    check(
        "the detector: a comment that differs waits on the lock",
        not await _runs_while_locked(db, other, guarded),
        "it completed under the lock",
    )

    plan = await SchemaRepairer.plan(db, Documented)
    check(
        "the repair plan names the comment that differs",
        plan.set_comments is not None
        and dict(plan.set_comments.drift.column_comments) == {"run_epoch": EPOCH_TEXT}
        and plan.set_comments.drift.table_comment is None,
        f"{plan.describe()}",
    )
    await SchemaRepairer.apply(db, plan)
    plan = await SchemaRepairer.plan(db, Documented)
    _, columns = await _comments(db, "test_comment_documented")
    check(
        "after the repair the comment is back and nothing is left to do",
        not plan.has_drift and columns["run_epoch"] == EPOCH_TEXT,
        f"{plan.describe()} {columns!r}",
    )

    await db.execute("COMMENT ON COLUMN test_comment_documented.plain IS 'by hand'")
    await db.execute("COMMENT ON TABLE test_comment_silent IS 'by hand'")
    documented = await SchemaRepairer.plan(db, Documented)
    silent = await SchemaRepairer.plan(db, Silent)
    check(
        "an undeclared comment is left as it is",
        not documented.has_drift and not silent.has_drift,
        f"{documented.describe()} {silent.describe()}",
    )

    migrated = SchemaDiffer._create_table_op(
        ModelExtractor.extract(Documented)
    ).up_sql()
    check(
        "the migration path's CREATE TABLE writes the comments",
        'COMMENT ON TABLE "test_comment_documented" IS' in migrated
        and 'COMMENT ON COLUMN "test_comment_documented"."run_epoch" IS' in migrated,
        migrated[-400:],
    )
    await db.execute("COMMENT ON TABLE test_comment_documented IS 'older'")
    live = await DatabaseIntrospector.introspect(
        db, only_tables=frozenset({"test_comment_documented"})
    )
    ops = [
        op
        for op in SchemaDiffer.diff([ModelExtractor.extract(Documented)], live)
        if isinstance(op, SetComments)
    ]
    check(
        "the differ sets the table comment and reverses to what it held",
        len(ops) == 1
        and ops[0].up_sql().startswith('COMMENT ON TABLE "test_comment_documented" IS ')
        and ops[0].down_sql()
        == "COMMENT ON TABLE \"test_comment_documented\" IS 'older';",
        f"{[(op.up_sql(), op.down_sql()) for op in ops]}",
    )
    create = generate_ddl_for_model(Documented)
    check(
        "setup's statements end with the guarded comment block",
        create[-1] == guarded,
        create[-1][:200],
    )


async def main_async() -> bool:
    check_declarations()
    db = Database(DB_URL)
    other = Database(DB_URL)
    await db.connect()
    await other.connect()
    set_db(db)
    try:
        await check_live(db, other)
    finally:
        for table in ("test_comment_documented", "test_comment_silent"):
            await db.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
        await other.disconnect()
        await db.disconnect()
    return finish()


def main() -> bool:
    return asyncio.run(main_async())


if __name__ == "__main__":
    run_main(main)
