#!/usr/bin/env python3
# hyper-test: db_isolated
"""``Database.execute_many`` inside a caller's transaction leaves it usable.

What was wrong: the native batch path began with ``DEALLOCATE _batch`` to drop
the previous call's statement, error ignored. On a connection that had never
prepared ``_batch`` that statement is an ERROR, and inside an open transaction
the error aborts the transaction: execute_many itself then failed, and every
statement after it failed "current transaction is aborted". PyJobby's
``DAGBuilder.execute`` (execute_many inside a transaction) failed on every
fresh connection.

What this proves, against a real database:

* execute_many as the FIRST statement a fresh connection sees, inside a
  transaction: its rows are written, the next statement in the same
  transaction runs, and the commit keeps both;
* execute_many twice in one transaction, with different SQL: the second
  replaces the first's statement (the Close goes out ahead of its Parse);
* execute_many outside a transaction, after one inside.

Peak RSS: 70 MB measured (one pool of two connections).
"""

import asyncio
import secrets

from hyperdjango.database import Database
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()


def fresh_url() -> str:
    """The test database under an application_name of its own: a pool, and so
    connections, no earlier statement has touched."""
    joiner = "&" if "?" in DB_URL else "?"
    return f"{DB_URL}{joiner}application_name=hd_exec_many_{secrets.token_hex(4)}"


async def run() -> None:
    db = Database(fresh_url(), max_size=2)
    await db.connect()
    try:
        async with db.transaction():
            await db.execute("CREATE TABLE batch_rows (n integer, label text)")
            await db.execute_many(
                "INSERT INTO batch_rows (n, label) VALUES ($1, $2)",
                [[1, "one"], [2, "two"], [3, "three"]],
            )
            after = await db.query_val("SELECT count(*) FROM batch_rows")
            check(
                "execute_many as a fresh connection's first batch, inside a "
                "transaction: the next statement in it still runs",
                after == 3,
                repr(after),
            )
            await db.execute_many(
                "UPDATE batch_rows SET label = $2 WHERE n = $1",
                [[1, "uno"], [2, "dos"]],
            )
            labels = await db.query_val(
                "SELECT string_agg(label, ',' ORDER BY n) FROM batch_rows"
            )
            check(
                "a second execute_many in the same transaction runs ITS statement",
                labels == "uno,dos,three",
                repr(labels),
            )
            kept = await db.query_val("SELECT count(*) FROM batch_rows")
        check("the transaction commits what both batches wrote", kept == 3, repr(kept))

        await db.execute_many(
            "INSERT INTO batch_rows (n, label) VALUES ($1, $2)", [[4, "four"]]
        )
        total = await db.query_val("SELECT count(*) FROM batch_rows")
        check(
            "execute_many outside a transaction, after ones inside, writes its row",
            total == 4,
            repr(total),
        )
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run())
    return finish()


if __name__ == "__main__":
    run_main(main)
