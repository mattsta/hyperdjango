"""A PostgreSQL error is classified by its SQLSTATE, on every query path.

# hyper-test: db_isolated

Run: uv run hyper-test pg_error_sqlstate

What was wrong
--------------
The native driver raised a bare ``RuntimeError`` holding only the server's
message, and ``_classify_pg_error`` picked the typed class by searching that
message for words ("duplicate key", "violates", "does not exist", "invalid ...
value", "connection", "permission denied"). A division by zero (SQLSTATE 22012,
message ``division by zero``) contains none of them, so it surfaced as a bare
``DatabaseError`` instead of a ``DataError`` on both the bare and the layered
query paths — and every class the words did not name fell the same way. The
converse was worse: a ``RAISE EXCEPTION 'duplicate key ...'`` (or any message
quoting such words — a value, an identifier) was filed as an
``IntegrityError`` and ``is_unique_violation`` answered True, so
``get_or_create`` would read a user's exception as a lost insert race. The
narrowing predicates (``is_unique_violation``, ``is_undefined_table``,
``is_already_exists``, the admin probes) keyed off the same text.

Why it mattered
---------------
PEP 249 categories follow the SQLSTATE class; code catching ``DataError`` for
bad input, ``TransactionRollback`` to retry a serialization failure, or
``OperationalError`` to fail over a replica got the wrong answer, and a message
is not an identity: it is localised by ``lc_messages`` and quotes user data.

What this proves (and since P1-21: every error carries ``server_message``,
the server's words without the driver's prefix and SQL excerpt, and
``operator_message(what)`` is ``"<what>: <server message> (SQLSTATE <code>)"``)
----------------
The native layer raises ``DbError`` carrying ``sqlstate`` and
``constraint_name``; for one real statement per SQLSTATE class — on the bare
path AND the layered path (an ``execute_wrapper`` installed) — the caller gets
the PEP 249 class that SQLSTATE class's meaning belongs to (or a named
subclass of it — every subclass is also checked to be its category), carrying ``.sqlstate`` (a
``str``) equal to the server's code: 22012 → DataError, 22023 →
InvalidParameterValue, 23505 → IntegrityError with the constraint named,
23503 → IntegrityError, 42601 / 42P01 / 42703 → ProgrammingError, 42P07 →
DuplicateTable, 0A000 → NotSupportedError, 40001 → TransactionRollback, 53100
→ OperationalError, 57014 → QueryCanceled, 25P02 / XX000 → InternalError. Messages built to
mislead (``duplicate key ... connection unavailable permission denied`` raised
as 22012, ``relation "t" does not exist`` raised as P0001) classify by code, and
the predicates do not claim them. A failure the server never answered (a
handle naming no connection) carries the client code 08003 and is an
``OperationalError``; a result that fails to decode carries no code and stays a
``DatabaseError``.

Peak RSS: 64 MB measured — a handful of one-row statements.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from hyperdjango._hyperdjango_native import DbError, _db_query

from hyperdjango.database import Database, _query_runs_bare
from hyperdjango.db.pgzig_connection import (
    DatabaseError,
    DataError,
    DuplicateTable,
    IntegrityError,
    InternalError,
    InvalidParameterValue,
    NotSupportedError,
    OperationalError,
    ProgrammingError,
    QueryCanceled,
    TransactionRollback,
    _classify_pg_error,
    is_already_exists,
    is_undefined_table,
    is_unique_violation,
)
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

PARENT = "sqlstate_parent"
CHILD = "sqlstate_child"


def _raise(code: str, message: str) -> str:
    """A DO block raising ``message`` with SQLSTATE ``code``."""
    escaped = message.replace("'", "''")
    return f"DO $$ BEGIN RAISE EXCEPTION '{escaped}' USING ERRCODE = '{code}'; END $$"


@dataclass(frozen=True, slots=True)
class Case:
    """One statement, the class it must raise, and the code it must carry.

    ``kind`` is the exact class raised. ``category`` is the PEP 249 class the
    SQLSTATE class's meaning belongs to, which ``kind`` must be or subclass: a
    narrower class (``QueryCanceled`` for 57014, ``DuplicateTable`` for 42P07)
    names the one condition without taking it out of its category, so code
    catching ``OperationalError`` to fail over still catches a cancelled
    statement. ``None`` means ``kind`` is itself the category.
    """

    label: str
    sql: str
    kind: type[DatabaseError]
    sqlstate: str
    select: bool = True
    constraint_name: str = ""
    category: type[DatabaseError] | None = None

    @property
    def pep249(self) -> type[DatabaseError]:
        return self.kind if self.category is None else self.category


CASES: tuple[Case, ...] = (
    Case("division by zero", "SELECT 1 / 0", DataError, "22012"),
    Case(
        "invalid input syntax",
        "SELECT 'nope'::int",
        DataError,
        "22P02",
    ),
    Case(
        "SET ROLE to a missing role",
        "SET ROLE sqlstate_no_such_role_xyz",
        InvalidParameterValue,
        "22023",
        select=False,
        category=DataError,
    ),
    Case(
        "unique violation",
        f"INSERT INTO {PARENT} (id, name) VALUES (2, 'taken')",
        IntegrityError,
        "23505",
        select=False,
        constraint_name=f"{PARENT}_name_key",
    ),
    Case(
        "foreign key violation",
        f"INSERT INTO {CHILD} (id, parent_id) VALUES (1, 999)",
        IntegrityError,
        "23503",
        select=False,
        constraint_name=f"{CHILD}_parent_id_fkey",
    ),
    Case("syntax error", "SELEC 1", ProgrammingError, "42601"),
    Case(
        "undefined table",
        "SELECT * FROM sqlstate_no_such_table",
        ProgrammingError,
        "42P01",
    ),
    Case(
        "undefined column",
        f"SELECT no_such_column FROM {PARENT}",
        ProgrammingError,
        "42703",
    ),
    Case(
        "duplicate table",
        f"CREATE TABLE {PARENT} (id int)",
        DuplicateTable,
        "42P07",
        select=False,
        category=ProgrammingError,
    ),
    Case(
        "feature not supported",
        f"SELECT count(*) FROM {PARENT} FOR UPDATE",
        NotSupportedError,
        "0A000",
    ),
    Case(
        "serialization failure",
        _raise("40001", "could not serialize access"),
        TransactionRollback,
        "40001",
        select=False,
        category=OperationalError,
    ),
    Case(
        "insufficient resources",
        _raise("53100", "disk full"),
        OperationalError,
        "53100",
        select=False,
    ),
    Case(
        "operator intervention",
        _raise("57014", "canceling statement"),
        QueryCanceled,
        "57014",
        select=False,
        category=OperationalError,
    ),
    Case(
        "invalid transaction state",
        _raise("25P02", "current transaction is aborted"),
        InternalError,
        "25P02",
        select=False,
    ),
    Case(
        "internal error",
        _raise("XX000", "internal"),
        InternalError,
        "XX000",
        select=False,
    ),
    # Messages written to mislead a word-matching classifier.
    Case(
        "22012 whose message says duplicate key / connection / permission denied",
        _raise(
            "22012",
            'duplicate key value violates unique constraint "x"; '
            "connection unavailable; permission denied; already exists",
        ),
        DataError,
        "22012",
        select=False,
    ),
    Case(
        "P0001 whose message says relation does not exist",
        _raise("P0001", 'relation "sqlstate_parent" does not exist'),
        ProgrammingError,
        "P0001",
        select=False,
    ),
    Case(
        "P0001 whose message says already exists",
        _raise("P0001", 'relation "sqlstate_parent" already exists'),
        ProgrammingError,
        "P0001",
        select=False,
    ),
)


async def _raised(call: Callable[[], Awaitable[object]]) -> BaseException | None:
    try:
        await call()
    except Exception as exc:  # noqa: BLE001 - the exception is the result
        return exc
    return None


def _passthrough(execute, sql, params):
    return execute(sql, params)


async def _run_case(db: Database, case: Case, path: str) -> None:
    if case.select:

        async def call() -> object:
            return await db.query(case.sql)
    else:

        async def call() -> object:
            return await db.execute(case.sql)

    raised = await _raised(call)
    where = f"[{path}] {case.label}"
    check(
        f"{where}: raises {case.kind.__name__}",
        type(raised) is case.kind,
        f"got {type(raised).__name__}: {raised!r}",
    )
    check(
        f"{where}: is a {case.pep249.__name__}",
        isinstance(raised, case.pep249),
        f"got {type(raised).__name__}",
    )
    got = raised.sqlstate if isinstance(raised, DatabaseError) else None
    check(
        f"{where}: carries sqlstate {case.sqlstate!r} as a str",
        type(got) is str and got == case.sqlstate,
        repr(got),
    )
    if case.constraint_name:
        named = raised.constraint_name if isinstance(raised, DatabaseError) else None
        check(
            f"{where}: names constraint {case.constraint_name}",
            named == case.constraint_name,
            repr(named),
        )
    said = raised.server_message if isinstance(raised, DatabaseError) else None
    check(
        f"{where}: carries the server's own message, without the driver's "
        "prefix or the SQL",
        type(said) is str
        and said != ""
        and not said.startswith("Query failed")
        and "[SQL:" not in said
        and said in str(raised),
        repr(said),
    )
    if isinstance(raised, DatabaseError):
        shown = raised.operator_message("running the probe")
        check(
            f"{where}: operator_message names what failed, the server's words "
            "and the SQLSTATE",
            shown == f"running the probe: {said} (SQLSTATE {case.sqlstate})",
            shown,
        )
    check(
        f"{where}: the native DbError is the cause",
        raised is not None and isinstance(raised.__cause__, DbError),
        repr(None if raised is None else raised.__cause__),
    )
    check(
        f"{where}: is_unique_violation only for 23505",
        is_unique_violation(raised) is (case.sqlstate == "23505"),
    )
    check(
        f"{where}: is_undefined_table only for 42P01",
        is_undefined_table(raised) is (case.sqlstate == "42P01"),
    )
    check(
        f"{where}: is_already_exists only for 42P07",
        is_already_exists(raised) is (case.sqlstate == "42P07"),
    )


async def _setup(db: Database) -> None:
    await db.execute(f"DROP TABLE IF EXISTS {CHILD}")
    await db.execute(f"DROP TABLE IF EXISTS {PARENT}")
    await db.execute(f"CREATE TABLE {PARENT} (id int PRIMARY KEY, name text UNIQUE)")
    await db.execute(
        f"CREATE TABLE {CHILD} (id int PRIMARY KEY, "
        f"parent_id int REFERENCES {PARENT}(id))"
    )
    await db.execute(f"INSERT INTO {PARENT} (id, name) VALUES (1, 'taken')")


async def _client_side(db: Database) -> None:
    """Failures the server never answered carry the client code, or none."""
    # A pinned handle that names no live connection: the native layer has
    # nothing to run on, which is SQLSTATE 08003.
    try:
        _db_query(-2, "SELECT 1", [])
        raised: BaseException | None = None
    except RuntimeError as exc:
        raised = exc
    check(
        "a handle naming no connection raises the native DbError",
        isinstance(raised, DbError),
        repr(raised),
    )
    if isinstance(raised, DbError):
        typed = _classify_pg_error(raised)
        check(
            "no connection (08003) → OperationalError",
            type(typed) is OperationalError and typed.sqlstate == "08003",
            f"{type(typed).__name__} {typed.sqlstate!r}",
        )

    decode = _classify_pg_error(RuntimeError("Failed to decode result column 1"))
    check(
        "an error carrying no code is a DatabaseError with sqlstate ''",
        type(decode) is DatabaseError and decode.sqlstate == "",
        f"{type(decode).__name__} {decode.sqlstate!r}",
    )

    # The pool still answers after every failure above.
    check("the connection is usable afterwards", await db.query_val("SELECT 1") == 1)


async def _main() -> None:
    db = Database(DB_URL)
    await db.connect()
    try:
        await _setup(db)
        check("the plain path is the bare one", _query_runs_bare(db))
        for case in CASES:
            await _run_case(db, case, "bare")
        with db.execute_wrapper(_passthrough):
            check("an execute_wrapper takes the layered path", not _query_runs_bare(db))
            for case in CASES:
                await _run_case(db, case, "layered")
        await _client_side(db)
    finally:
        await db.execute(f"DROP TABLE IF EXISTS {CHILD}")
        await db.execute(f"DROP TABLE IF EXISTS {PARENT}")
        await db.disconnect()


def main() -> bool:
    asyncio.run(_main())
    return finish()


if __name__ == "__main__":
    run_main(main)
