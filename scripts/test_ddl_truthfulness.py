"""DDL says what happened: a refusal surfaces, a keyword column works, a default is the declared one.

Four defects, one subject — the schema a model declares and the schema the
database actually holds were allowed to differ with nothing saying so.

``create_table_for_model`` wrapped every generated statement in
``suppress(IntegrityError, ProgrammingError, RuntimeError)``. ProgrammingError
is this codebase's class for SYNTAX ERRORS and UNDEFINED OBJECTS, not only for
"already exists", so a CREATE TABLE or CREATE INDEX PostgreSQL refused simply
vanished, and ``hyper setup`` logged "<table> created" and exited zero. A UNIQUE
index that silently is not there is duplicate rows in production, and the
operator was told the table was created.

That suppression is also what turned the next two into silent failures. The ORM
never quoted identifiers — ``generate_ddl_for_model`` and every compiled INSERT,
UPDATE, DELETE and SELECT interpolated table and column names bare — while
``migrations._qi`` and ``fixtures`` did quote, so the three generators disagreed
about what a legal column name is. ``order``, ``user``, ``group``, ``end``,
``case`` are ordinary domain words; a model declaring one produced a table that
was never created, and the first request touching it failed with a parse error
naming a word the developer would not connect back to their model. And
``_python_default_to_sql`` had two branches that did not carry the declared
value: a dict default always emitted the EMPTY object, and a plain string
default whose text happened to end in ``()`` was emitted as raw unquoted SQL,
refusing the whole CREATE TABLE.

The fourth is the prepared-statement cache. It is keyed on SQL TEXT alone, and
PostgreSQL pins a statement's PARAMETER type OIDs at Parse time. The retry
covered four cached-plan SQLSTATEs, none of which a column TYPE change produces
— so an in-process ``ALTER COLUMN v TYPE integer -> bigint`` left every INSERT
through that statement text failing for the life of the process, with an error
naming a type the column no longer had. The Django backend's cursor path
cleared the cache after DDL; ``Database.execute`` never did, so the two dispatch
paths disagreed. The same defect is reached by ordinary code: reusing one table
name across test cases of differing column type pins the first case's parameter
types.

What these checks prove. A refused CREATE INDEX raises out of
``create_table_for_model`` naming the statement, and ``hyper setup`` exits
non-zero saying which table failed — while re-running well-formed DDL is still a
no-op, because idempotence is the one thing that may be swallowed. Fifteen
keyword-named columns each create a table and round-trip through save, filter,
update, order_by and values. A dict default and a ``()``-ending string default
read back from the catalog as the values that were declared. And an ALTER TYPE
followed by an INSERT through the same statement text succeeds, as does the
drop-and-recreate-with-a-different-type shape.

Reverting any one fix alone fails its own checks: restore the ``suppress`` and
the refusal checks pass silently; drop the quoting and every keyword column
fails to create; restore either default branch and the catalog check reads back
``{}`` or the CREATE TABLE is refused; drop the DDL cache clear and the ALTER
TYPE INSERT comes back "out of range for type integer".

Peak RSS: 156 MB (the `hyper setup` subprocess it runs is the bulk of it).

Run: uv run hyper-test ddl_truthfulness
"""

# hyper-test: db_isolated

import asyncio
import os
import subprocess
from pathlib import Path

from hyperdjango.database import Database, set_db
from hyperdjango.db.pgzig_connection import (
    DatabaseError,
    IntegrityError,
    ProgrammingError,
    is_already_exists,
)
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import (
    Field,
    Index,
    Model,
    create_table_for_model,
    generate_ddl_for_model,
)
from hyperdjango.testkit import (
    check,
    finish,
    isolated_database_url,
    run_main,
    setup_command,
)

DB_URL = isolated_database_url()
PROJECT_ROOT = Path(__file__).resolve().parent.parent

#: Ordinary domain words that are also SQL keywords. Every one of these was a
#: table that silently never got created.
KEYWORD_COLUMNS = (
    "order",
    "user",
    "group",
    "when",
    "end",
    "desc",
    "default",
    "check",
    "references",
    "limit",
    "offset",
    "case",
    "window",
    "table",
    "select",
)

CATALOG_DEFAULTS = """
SELECT a.attname AS column_name,
       pg_get_expr(d.adbin, d.adrelid) AS column_default
  FROM pg_attribute a
  LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
 WHERE a.attrelid = $1::regclass AND a.attnum > 0 AND NOT a.attisdropped
"""

TABLE_EXISTS = "SELECT to_regclass($1) IS NOT NULL"

INDEX_NAMES = """
SELECT indexname FROM pg_indexes
 WHERE schemaname = current_schema() AND tablename = $1
"""


class WellFormed(TimestampMixin, Model):
    """A model whose DDL PostgreSQL accepts — the idempotence control."""

    class Meta:
        table = "wp11_well_formed"
        indexes = [Index(fields=["label"], name="wp11_well_formed_label")]

    id: int = Field(primary_key=True, auto=True)
    label: str = Field(max_length=16, default="v")


class RefusedIndex(TimestampMixin, Model):
    """The CREATE TABLE succeeds; the CREATE INDEX names a column that is not there."""

    class Meta:
        table = "wp11_refused_index"
        indexes = [Index(fields=["column_that_does_not_exist"], name="wp11_bad_idx")]

    id: int = Field(primary_key=True, auto=True)
    label: str = Field(max_length=16, default="v")


class RefusedTable(TimestampMixin, Model):
    """The CREATE TABLE itself is refused — the column type does not exist."""

    class Meta:
        table = "wp11_refused_table"

    id: int = Field(primary_key=True, auto=True)
    label: str = Field(db_type="no_such_type_at_all")


class DeclaredDefaults(TimestampMixin, Model):
    """Both defaults that used not to survive the trip into the schema."""

    class Meta:
        table = "wp11_defaults"

    id: int = Field(primary_key=True, auto=True)
    conf: dict[str, int] = Field(default={"mode": 1, "retries": 3})
    label: str = Field(max_length=40, default="see notes ()")


def _keyword_model(name: str) -> type:
    """A model with one column named ``name``, built the way a developer would."""
    namespace = {
        "__annotations__": {"id": int, name: str},
        "id": Field(primary_key=True, auto=True),
        name: Field(max_length=20, default="v"),
        "Meta": type("Meta", (), {"table": f"wp11_kw_{name}"}),
    }
    return type(f"Wp11Keyword_{name}", (TimestampMixin, Model), namespace)


async def check_refusal_surfaces(db) -> None:
    """A statement PostgreSQL refuses must reach the caller, naming itself."""
    await db.execute("DROP TABLE IF EXISTS wp11_refused_index CASCADE")
    raised: DatabaseError | None = None
    try:
        await create_table_for_model(RefusedIndex, db=db)
    except DatabaseError as exc:
        raised = exc
    check(
        "a refused CREATE INDEX raises out of create_table_for_model",
        raised is not None,
        "create_table_for_model returned normally",
    )
    if raised is not None:
        # dynamic-attr: ``__notes__`` is CPython's optional exception-note list, present only once add_note() has been called
        notes = "\n".join(getattr(raised, "__notes__", ()))
        check(
            "the refusal names the statement that was refused",
            "CREATE INDEX" in notes and "wp11_bad_idx" in notes,
            f"notes were {notes!r}",
        )
        check(
            "the refusal names the model",
            "RefusedIndex" in notes,
            f"notes were {notes!r}",
        )
    present = await db.query(INDEX_NAMES, "wp11_refused_index")
    check(
        "the index the model declares is genuinely absent",
        all(row["indexname"] != "wp11_bad_idx" for row in present),
        f"indexes present: {[r['indexname'] for r in present]}",
    )

    await db.execute("DROP TABLE IF EXISTS wp11_refused_table CASCADE")
    raised = None
    try:
        await create_table_for_model(RefusedTable, db=db)
    except DatabaseError as exc:
        raised = exc
    check(
        "a refused CREATE TABLE raises out of create_table_for_model",
        raised is not None,
        "create_table_for_model returned normally",
    )
    exists = await db.query_val(TABLE_EXISTS, "wp11_refused_table")
    check(
        "the refused table does not exist afterwards",
        not exists,
        "the table was created after all — the check proves nothing",
    )


async def check_idempotence_still_swallowed(db) -> None:
    """Re-running well-formed DDL stays a no-op: that IS what may be suppressed."""
    await db.execute("DROP TABLE IF EXISTS wp11_well_formed CASCADE")
    await create_table_for_model(WellFormed, db=db)
    reran = True
    try:
        await create_table_for_model(WellFormed, db=db)
    except DatabaseError:
        reran = False
    check("re-running well-formed model DDL raises nothing", reran)
    exists = await db.query_val(TABLE_EXISTS, "wp11_well_formed")
    check("the well-formed table exists", bool(exists))

    check(
        "is_already_exists claims a duplicate relation (42P07)",
        is_already_exists(
            ProgrammingError('relation "x" already exists', sqlstate="42P07")
        ),
    )
    check(
        "is_already_exists claims a duplicate object (42710)",
        is_already_exists(
            ProgrammingError(
                'constraint "c" for relation "x" already exists', sqlstate="42710"
            )
        ),
    )
    check(
        "is_already_exists does NOT claim a syntax error (42601)",
        not is_already_exists(
            ProgrammingError('syntax error at or near "order"', sqlstate="42601")
        ),
    )
    check(
        "is_already_exists does NOT claim an undefined column (42703)",
        not is_already_exists(
            ProgrammingError('column "nope" does not exist', sqlstate="42703")
        ),
    )
    check(
        "is_already_exists does NOT claim a raised exception that SAYS already exists",
        not is_already_exists(
            ProgrammingError('relation "x" already exists', sqlstate="P0001")
        ),
    )
    check(
        "is_already_exists does NOT claim an application unique violation",
        not is_already_exists(
            IntegrityError(
                'duplicate key value violates unique constraint "books_isbn_key"',
                sqlstate="23505",
                constraint_name="books_isbn_key",
            )
        ),
    )
    check(
        "is_already_exists claims a catalog unique violation",
        is_already_exists(
            IntegrityError(
                "duplicate key value violates unique constraint "
                '"pg_type_typname_nsp_index"',
                sqlstate="23505",
                constraint_name="pg_type_typname_nsp_index",
            )
        ),
    )


def check_setup_command_reports_failure() -> None:
    """`hyper setup` must exit non-zero and name what it could not create."""
    argv = setup_command("_ddl_refusal_app:app", drop=True) + ["--database", DB_URL]
    completed = subprocess.run(  # noqa: S603 — fixed argv from setup_command
        argv,
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        timeout=180,
        env=_subprocess_env(),
    )
    output = completed.stdout + completed.stderr
    check(
        "hyper setup exits non-zero when a model's DDL is refused",
        completed.returncode != 0,
        f"returncode={completed.returncode}\n{output[-2000:]}",
    )
    check(
        "hyper setup names the table it could not create",
        "wp11_refused_index" in output,
        output[-2000:],
    )
    check(
        "hyper setup names the statement that was refused",
        "CREATE INDEX" in output,
        output[-2000:],
    )
    check(
        "hyper setup does not claim the table was created",
        "wp11_refused_index created" not in output,
        output[-2000:],
    )


def _subprocess_env() -> dict[str, str]:
    """The child's environment: this process's, with the database it must use."""
    env = dict(os.environ)
    env["DATABASE_URL"] = DB_URL
    scripts_dir = str(Path(__file__).resolve().parent)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = scripts_dir + (os.pathsep + existing if existing else "")
    return env


async def check_keyword_columns(db) -> None:
    """Every keyword-named column creates and round-trips through the ORM.

    Each step is asked for its OUTCOME — the row it wrote, the rows it read
    back, the count it touched — and a statement PostgreSQL refuses is recorded
    as that step's failure rather than ending the file, so one keyword failing
    still reports what the other fourteen did.
    """
    for name in KEYWORD_COLUMNS:
        model = _keyword_model(name)
        table = model._meta.table
        await db.execute(f'DROP TABLE IF EXISTS "{table}" CASCADE')
        try:
            await create_table_for_model(model, db=db)
        except DatabaseError as exc:
            check(f"column {name!r}: CREATE TABLE accepted", False, str(exc))
            continue

        exists = await db.query_val(TABLE_EXISTS, table)
        check(f"column {name!r}: the table exists", bool(exists))
        if not exists:
            continue

        try:
            instance = model(**{name: "written"})
            await instance.save(db)
            check(f"column {name!r}: save() wrote a row", instance.id is not None)

            found = await model.objects.filter(**{name: "written"}).all()
            check(
                f"column {name!r}: filter() found the row",
                len(found) == 1,
                f"got {len(found)} rows",
            )

            updated = await model.objects.filter(**{name: "written"}).update(
                **{name: "changed"}
            )
            check(
                f"column {name!r}: update() touched one row",
                updated == 1,
                f"rowcount was {updated}",
            )

            rows = await model.objects.order_by(name).values("id", name).all()
            check(
                f"column {name!r}: order_by()+values() read the new value back",
                len(rows) == 1 and rows[0][name] == "changed",
                f"got {rows!r}",
            )

            counted = await model.objects.filter(**{name: "changed"}).count()
            check(f"column {name!r}: count() matched", counted == 1, f"got {counted}")

            deleted = await model.objects.filter(**{name: "changed"}).delete()
            check(f"column {name!r}: delete() removed the row", deleted == 1)
        except DatabaseError as exc:
            check(f"column {name!r}: the ORM round-trip completed", False, str(exc))

        await db.execute(f'DROP TABLE IF EXISTS "{table}" CASCADE')


def check_keyword_ddl_is_quoted() -> None:
    """The generated DDL quotes the column, so it is a name and not a keyword."""
    model = _keyword_model("order")
    create_sql = generate_ddl_for_model(model)[0]
    check(
        "the CREATE TABLE quotes a keyword column",
        '"order"' in create_sql,
        create_sql,
    )
    check(
        "the CREATE TABLE quotes the table name",
        '"wp11_kw_order"' in create_sql,
        create_sql,
    )


async def check_declared_defaults(db) -> None:
    """A dict default and a ``()``-ending string default reach the catalog intact."""
    await db.execute("DROP TABLE IF EXISTS wp11_defaults CASCADE")
    try:
        await create_table_for_model(DeclaredDefaults, db=db)
    except DatabaseError as exc:
        # A declared default PostgreSQL will not parse refuses the WHOLE table,
        # so this is reported as a failed check rather than allowed to end the
        # file — the point of the check is which default did it.
        check("the declared defaults produce a CREATE TABLE at all", False, str(exc))
        return

    defaults = {
        row["column_name"]: row["column_default"]
        for row in await db.query(CATALOG_DEFAULTS, "wp11_defaults")
    }
    conf_default = defaults.get("conf") or ""
    check(
        "the dict default reaches the catalog with its declared contents",
        '"retries": 3' in conf_default and '"mode": 1' in conf_default,
        f"catalog default was {conf_default!r}",
    )
    label_default = defaults.get("label") or ""
    check(
        "the ()-ending string default is a quoted literal, not raw SQL",
        label_default.startswith("'see notes ()'"),
        f"catalog default was {label_default!r}",
    )

    await db.execute("INSERT INTO wp11_defaults (id) VALUES (DEFAULT)")
    row = await db.query_one("SELECT conf, label FROM wp11_defaults")
    check(
        "a row taking the defaults holds the declared dict",
        row is not None and row["conf"] == {"mode": 1, "retries": 3},
        f"row held {None if row is None else row['conf']!r}",
    )
    check(
        "a row taking the defaults holds the declared string",
        row is not None and row["label"] == "see notes ()",
        f"row held {None if row is None else row['label']!r}",
    )
    await db.execute("DROP TABLE IF EXISTS wp11_defaults CASCADE")


async def check_stmt_cache_survives_ddl(db) -> None:
    """A cached statement must not outlive the schema it was parsed against."""
    await db.execute("DROP TABLE IF EXISTS wp11_widen CASCADE")
    await db.execute("CREATE TABLE wp11_widen (id serial primary key, v integer)")
    await db.execute("INSERT INTO wp11_widen (v) VALUES ($1)", 1)
    await db.execute("ALTER TABLE wp11_widen ALTER COLUMN v TYPE bigint")

    big = 9223372036854775807
    widened = True
    detail = ""
    try:
        await db.execute("INSERT INTO wp11_widen (v) VALUES ($1)", big)
    except DatabaseError as exc:
        widened = False
        detail = str(exc)
    check(
        "INSERT through the same statement text succeeds after ALTER TYPE",
        widened,
        detail,
    )
    if widened:
        rows = await db.query("SELECT v FROM wp11_widen ORDER BY id")
        check(
            "both the old and the widened value are in the table",
            [r["v"] for r in rows] == [1, big],
            f"rows were {[r['v'] for r in rows]}",
        )
    await db.execute("DROP TABLE IF EXISTS wp11_widen CASCADE")

    # The shape ordinary code reaches it by: one table name reused across cases
    # whose column types differ.
    await db.execute("DROP TABLE IF EXISTS wp11_reuse CASCADE")
    await db.execute("CREATE TABLE wp11_reuse (v integer)")
    await db.execute("INSERT INTO wp11_reuse (v) VALUES ($1)", 1)
    await db.execute("DROP TABLE wp11_reuse")
    await db.execute("CREATE TABLE wp11_reuse (v text)")
    reused = True
    detail = ""
    try:
        await db.execute("INSERT INTO wp11_reuse (v) VALUES ($1)", "hello")
    except DatabaseError as exc:
        reused = False
        detail = str(exc)
    check(
        "the same INSERT text works against a recreated table of another type",
        reused,
        detail,
    )
    if reused:
        row = await db.query_one("SELECT v FROM wp11_reuse")
        check(
            "the recreated table holds the text value",
            row is not None and row["v"] == "hello",
            f"row held {None if row is None else row['v']!r}",
        )
    await db.execute("DROP TABLE IF EXISTS wp11_reuse CASCADE")


async def run_db_checks() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        await check_refusal_surfaces(db)
        await check_idempotence_still_swallowed(db)
        await check_keyword_columns(db)
        await check_declared_defaults(db)
        await check_stmt_cache_survives_ddl(db)
    finally:
        await db.disconnect()


def main() -> bool:
    check_keyword_ddl_is_quoted()
    asyncio.run(run_db_checks())
    check_setup_command_reports_failure()
    return finish()


if __name__ == "__main__":
    run_main(main)
