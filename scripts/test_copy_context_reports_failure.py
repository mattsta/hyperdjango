"""A COPY block that could not send its rows says so.

What was wrong
--------------
``cursor.copy("COPY … FROM STDIN")`` buffers everything ``write_row`` is given
and sends the whole COPY once, on the way out of the ``with`` block, inside
``_CopyContext.__exit__``. That flush ran under ``with suppress(Exception)``.

So a COPY the server refused — a value the column will not take, a constraint
violation, a connection that went away — lost every buffered row and the
``with`` block exited normally. The caller got a clean return from a write that
stored nothing.

Why it mattered
---------------
This is the cursor's COPY interface, the one the Django bridge exposes and the
one a caller reaches for when the data is large. Large is exactly the case where
nobody reads the rows back to check: a nightly import block runs, returns, and
the table is empty, with no exception anywhere and nothing in a log. A COPY
block either stores its rows or raises; code relying on that had its only
failure signal removed by this backend.

The fix
-------
``__exit__`` holds the flush error, releases the pinned connection in a
``finally`` so a refused COPY does not also leak the connection, and then
raises. A flush is attempted only when the block itself did not raise, so an
error here can never displace an exception already in flight.

What this proves
----------------
Every check asserts on what the caller gets and what the table holds, never on
the absence of an exception:

  * a COPY block that succeeds stores every row it buffered;
  * a COPY block whose flush is refused by the server RAISES out of the ``with``
    statement, and the table holds none of that block's rows — not some of them;
  * an exception raised inside the block still propagates unchanged and nothing
    is sent;
  * the connection is usable afterwards: a second COPY block on the same cursor
    following a refused one stores its rows, so the failing path releases the
    pinned connection rather than leaking it;
  * COPY TO on the same cursor still reads back the rows that did land.

Reverting only the fix — restoring the ``with suppress(Exception)`` around the
flush — fails the "flush failure propagates" checks: the block returns normally
from a write that stored nothing, which is the defect.

Run:  uv run hyper-test copy_context_reports_failure

Measured peak RSS: 63 MB (the runner's "Heaviest" table).
"""

# hyper-test: db_isolated

from urllib.parse import urlparse

from hyperdjango.db.pgzig_connection import PgZigConnection
from hyperdjango.testkit import (
    check,
    database_name,
    finish,
    isolated_database_url,
    run_main,
)

DB_URL = isolated_database_url()

#: One table per concern, in this file's own schema (the pool this class opens
#: takes its ``search_path`` from the resolved DATABASE_URL, which is the
#: locator below).
GOOD_TABLE = "test_copy_ctx_good"
BAD_TABLE = "test_copy_ctx_bad"


def _connect() -> PgZigConnection:
    """A backend connection built from this file's own locator.

    ``PgZigConnection`` takes libpq parts rather than a URL, so the parts come
    off the locator the runner handed this file — never off the ambient
    environment, which names no particular database.
    """
    parts = urlparse(DB_URL)
    conn = PgZigConnection(
        host=parts.hostname or "localhost",
        port=parts.port or 5432,
        dbname=database_name(DB_URL),
        user=parts.username or "",
        password=parts.password or "",
    )
    conn.connect()
    conn.autocommit = True
    return conn


def _count(cursor, table: str) -> int:
    cursor.execute(f"SELECT COUNT(*) FROM {table}")
    row = cursor.fetchone()
    return int(row[0])


class _BlockFailure(Exception):
    """Raised inside a COPY block, to prove the block's own error survives."""


def check_successful_block_stores_every_row(cursor) -> None:
    with cursor.copy(f"COPY {GOOD_TABLE} FROM STDIN") as copy:
        for i in range(5):
            copy.write_row(f"{i}\tname_{i}\n")
    check(
        "a COPY block that succeeds stores every buffered row",
        _count(cursor, GOOD_TABLE) == 5,
        f"got {_count(cursor, GOOD_TABLE)} rows",
    )


def check_refused_flush_raises(cursor) -> None:
    raised: BaseException | None = None
    try:
        with cursor.copy(f"COPY {BAD_TABLE} FROM STDIN") as copy:
            copy.write_row("1\tfirst\n")
            copy.write_row("2\tsecond\n")
            # The third row's first field is not an integer, so the server
            # refuses the COPY. Nothing in this block is wrong on its own:
            # the failure is discovered only when the buffer is sent, which is
            # at the end of the `with`.
            copy.write_row("not-an-integer\tthird\n")
    except BaseException as exc:  # noqa: BLE001 - recorded, then asserted on
        raised = exc

    check(
        "a refused COPY flush raises out of the with statement",
        raised is not None,
        "the block returned normally from a write that stored nothing",
    )
    held = _count(cursor, BAD_TABLE)
    check(
        "a refused COPY block leaves none of its rows in the table",
        held == 0,
        f"table holds {held} rows",
    )


def check_block_error_survives(cursor) -> None:
    raised: BaseException | None = None
    try:
        with cursor.copy(f"COPY {GOOD_TABLE} FROM STDIN") as copy:
            copy.write_row("90\tninety\n")
            raise _BlockFailure("the caller's own error")
    except BaseException as exc:  # noqa: BLE001 - recorded, then asserted on
        raised = exc

    check(
        "an error raised inside the block propagates unchanged",
        isinstance(raised, _BlockFailure),
        f"got {raised!r}",
    )
    check(
        "a block that raised sends nothing",
        _count(cursor, GOOD_TABLE) == 5,
        f"got {_count(cursor, GOOD_TABLE)} rows",
    )


def check_connection_survives_a_refusal(cursor) -> None:
    with cursor.copy(f"COPY {GOOD_TABLE} FROM STDIN") as copy:
        copy.write_row("100\tafter_failure\n")
    check(
        "a COPY block after a refused one still stores its rows",
        _count(cursor, GOOD_TABLE) == 6,
        f"got {_count(cursor, GOOD_TABLE)} rows",
    )


def check_copy_to_reads_back(cursor) -> None:
    with cursor.copy(f"COPY {GOOD_TABLE} TO STDOUT") as copy:
        lines = list(copy.rows())
    check(
        "COPY TO reads back every row that landed",
        len(lines) == 6,
        f"got {len(lines)} lines",
    )
    check(
        "COPY TO carries the row written after the refusal",
        any("after_failure" in line for line in lines),
        f"lines: {lines!r}",
    )


def main() -> bool:
    conn = _connect()
    cursor = conn.cursor()
    try:
        cursor.execute(f"DROP TABLE IF EXISTS {GOOD_TABLE}")
        cursor.execute(f"DROP TABLE IF EXISTS {BAD_TABLE}")
        cursor.execute(f"CREATE TABLE {GOOD_TABLE} (id INTEGER, name TEXT)")
        cursor.execute(f"CREATE TABLE {BAD_TABLE} (id INTEGER, name TEXT)")

        check_successful_block_stores_every_row(cursor)
        check_refused_flush_raises(cursor)
        check_block_error_survives(cursor)
        check_connection_survives_a_refusal(cursor)
        check_copy_to_reads_back(cursor)

        cursor.execute(f"DROP TABLE IF EXISTS {GOOD_TABLE}")
        cursor.execute(f"DROP TABLE IF EXISTS {BAD_TABLE}")
    finally:
        cursor.close()
        conn.close()
    return finish()


if __name__ == "__main__":
    run_main(main)
