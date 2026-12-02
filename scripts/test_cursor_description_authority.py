"""A cursor's ``description`` describes the statement THAT cursor ran.

The Django-bridge cursor built ``description`` lazily, at the moment the
attribute was read, from ``_db_get_last_columns()`` — the native extension's
record of the column names of the last ``_db_query``. That record is a
thread-local, which means it is shared by every cursor on the thread and is
overwritten by whichever row-returning statement ran most recently. So a cursor
that had run ``SELECT id, title`` and then sat while anything else on the same
thread ran a query reported the OTHER statement's columns — silently, with the
right number of them or not.

Django reads ``cursor.description`` after the fetch, not during it: in
``cursor_iter``, in ``inspectdb``, in the aggregate and raw-query paths, and in
``CursorDebugWrapper``. Any work between the execute and that read moves the
thread-local, and the columns a QuerySet is hydrated with come from it.

The fix is to capture the column reference in ``execute()``, where it
unambiguously belongs to the statement just run, and build the PEP 249 ``Column``
tuples from that capture. The build stays lazy, so a cursor nobody asks still
pays nothing.

This test proves three things:

  * two cursors interleaved on ONE thread each describe their own statement;
  * a statement that returns no rows — DDL, an UPDATE, a DELETE — leaves
    ``description`` None, and stays None even when a SELECT on the same thread
    has just filled the thread-local;
  * under concurrency, threads alternating SELECT and DML against one pool
    never see another thread's columns and never see a non-None description on
    a DML cursor.

The third is the shape of a failure once observed under a saturated shared
PostgreSQL, which is why it is a real concurrent run rather than an argument.

Reverting the capture fails the interleave checks: the first cursor reports the
second statement's columns.

Run: uv run hyper-test cursor_description_authority
"""

# hyper-test: db_isolated

import os
import threading
from urllib.parse import unquote, urlparse

from hyperdjango.db.pgzig_connection import PgZigConnection
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

THREADS = 8
ROUNDS = 25


def _connect() -> PgZigConnection:
    parsed = urlparse(DB_URL)
    conn = PgZigConnection(
        host=parsed.hostname or "localhost",
        port=parsed.port or 5432,
        dbname=(parsed.path or "/").lstrip("/"),
        user=unquote(parsed.username or os.environ.get("USER", "postgres")),
        password=unquote(parsed.password or ""),
    )
    conn.connect()
    conn.autocommit = True
    return conn


def _names(description) -> list[str] | None:
    if description is None:
        return None
    return [col[0] for col in description]


def test_two_cursors_on_one_thread_describe_their_own_statement(
    conn: PgZigConnection,
) -> None:
    first = conn.cursor()
    second = conn.cursor()

    first.execute("SELECT 1 AS alpha, 2 AS bravo")
    second.execute("SELECT 3 AS charlie")

    # Read the FIRST cursor's description only after the second has run — which
    # is exactly what Django does when it reads description after the fetch.
    check(
        "interleave.the first cursor describes its own two columns",
        _names(first.description) == ["alpha", "bravo"],
        repr(_names(first.description)),
    )
    check(
        "interleave.and the second describes its one",
        _names(second.description) == ["charlie"],
        repr(_names(second.description)),
    )

    # And the rows each cursor holds still line up with the columns it reports.
    check(
        "interleave.the first cursor's rows match its own description",
        first.fetchall() == [(1, 2)],
        repr(first.fetchall()),
    )
    first.close()
    second.close()


def test_a_reused_cursor_forgets_the_previous_statement(
    conn: PgZigConnection,
) -> None:
    cursor = conn.cursor()
    cursor.execute("SELECT 1 AS alpha, 2 AS bravo")
    cursor.fetchall()
    cursor.execute("SELECT 3 AS charlie")
    check(
        "reuse.a second execute replaces the description",
        _names(cursor.description) == ["charlie"],
        repr(_names(cursor.description)),
    )
    cursor.close()


def test_a_statement_that_returns_no_rows_describes_nothing(
    conn: PgZigConnection,
) -> None:
    cursor = conn.cursor()

    # Fill the thread-local first, so "None" cannot come from it being empty.
    cursor.execute("SELECT 1 AS alpha")
    cursor.fetchall()

    cursor.execute("DROP TABLE IF EXISTS desc_authority_probe")
    check("dml.after DDL", cursor.description is None, repr(cursor.description))

    cursor.execute("CREATE TABLE desc_authority_probe (id SERIAL PRIMARY KEY)")
    check("dml.after CREATE", cursor.description is None, repr(cursor.description))

    cursor.execute("INSERT INTO desc_authority_probe DEFAULT VALUES")
    check("dml.after INSERT", cursor.description is None, repr(cursor.description))

    cursor.execute("UPDATE desc_authority_probe SET id = id")
    check("dml.after UPDATE", cursor.description is None, repr(cursor.description))

    cursor.execute("DELETE FROM desc_authority_probe")
    check("dml.after DELETE", cursor.description is None, repr(cursor.description))

    cursor.execute("DROP TABLE desc_authority_probe")
    cursor.close()


def test_threads_alternating_select_and_dml_never_cross(
    conn: PgZigConnection,
) -> None:
    """The concurrent shape: one pool, many threads, mixed statement kinds."""
    setup = conn.cursor()
    setup.execute("DROP TABLE IF EXISTS desc_concurrent_probe")
    setup.execute(
        "CREATE TABLE desc_concurrent_probe (id SERIAL PRIMARY KEY, marker INT)"
    )
    setup.close()

    wrong_select: list[str] = []
    wrong_dml: list[str] = []
    errors: list[str] = []
    ready = threading.Barrier(THREADS)

    def worker(index: int) -> None:
        # Each thread owns its own connection object, as a server worker does.
        own = _connect()
        cursor = own.cursor()
        alias = f"col_{index}"
        try:
            ready.wait(timeout=30)
            for _ in range(ROUNDS):
                cursor.execute(f"SELECT {index} AS {alias}")
                cursor.fetchall()
                names = _names(cursor.description)
                if names != [alias]:
                    wrong_select.append(f"thread {index} saw {names}")

                cursor.execute(
                    "INSERT INTO desc_concurrent_probe (marker) VALUES (%s)", [index]
                )
                if cursor.description is not None:
                    wrong_dml.append(f"thread {index} INSERT: {cursor.description}")

                cursor.execute(
                    "UPDATE desc_concurrent_probe SET marker = marker WHERE marker = %s",
                    [index],
                )
                if cursor.description is not None:
                    wrong_dml.append(f"thread {index} UPDATE: {cursor.description}")
        # blind-except: a worker thread's exception is invisible unless it is
        # collected; it is reported as a failed check below, never swallowed.
        except Exception as exc:
            errors.append(f"thread {index}: {type(exc).__name__}: {exc}")
        finally:
            cursor.close()
            own.close()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(THREADS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)

    check(
        "concurrent.every worker finished without error", not errors, repr(errors[:3])
    )
    check(
        "concurrent.no SELECT cursor reported another statement's columns",
        not wrong_select,
        f"{len(wrong_select)} crossings, e.g. {wrong_select[:3]}",
    )
    check(
        "concurrent.no DML cursor reported a description at all",
        not wrong_dml,
        f"{len(wrong_dml)} leaks, e.g. {wrong_dml[:3]}",
    )

    cleanup = conn.cursor()
    cleanup.execute("DROP TABLE IF EXISTS desc_concurrent_probe")
    cleanup.close()


def main() -> bool:
    conn = _connect()
    try:
        print("\n── one thread, two cursors ──")
        test_two_cursors_on_one_thread_describe_their_own_statement(conn)
        test_a_reused_cursor_forgets_the_previous_statement(conn)

        print("\n── statements that return nothing ──")
        test_a_statement_that_returns_no_rows_describes_nothing(conn)

        print(f"\n── {THREADS} threads x {ROUNDS} rounds ──")
        test_threads_alternating_select_and_dml_never_cross(conn)
    finally:
        conn.close()
    return finish()


if __name__ == "__main__":
    run_main(main)
