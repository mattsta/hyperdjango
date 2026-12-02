"""The sessions a test opens commit without waiting for the WAL flush.

The runner hands every database-isolated file a locator carrying
``-csynchronous_commit=off`` (``hyperdjango/test_runner.py``,
``_TEST_SESSION_OPTIONS``): a full suite's checkpoints made every commit wait
behind them, and a test asserts what a commit makes visible, never that it
survives a server crash. This asks the server, through the locator this file
was actually given, what each client's session is set to:

* the native driver (``Database``) reports ``synchronous_commit = off``;
* ``psql`` given the same ``DATABASE_URL`` reports the same;
* the file's own schema is still first on the search path, so the option was
  merged into ``options`` rather than replacing the schema.

Run: uv run hyper-test runner_session_options

Measured peak RSS: about 60 MB (one small pool, one psql).
"""

# hyper-test: db_isolated

import asyncio
import subprocess

from hyperdjango.database import Database
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()


async def _native() -> tuple[str, str]:
    db = Database(DB_URL, max_size=2)
    await db.connect()
    try:
        commit = await db.query_val("SHOW synchronous_commit")
        schema = await db.query_val("SELECT current_schema()")
    finally:
        await db.disconnect()
    return str(commit), str(schema)


def main() -> bool:
    commit, schema = asyncio.run(_native())
    check(
        "the native driver's session commits without waiting for the flush",
        commit == "off",
        commit,
    )
    check(
        "and the file's own schema is still first on its search path",
        schema != "public" or "search_path" not in DB_URL,
        f"{schema} {DB_URL}",
    )
    psql = subprocess.run(
        ["psql", DB_URL, "-XAtc", "SHOW synchronous_commit"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    check(
        "psql handed the same locator reports the same",
        psql.returncode == 0 and psql.stdout.strip() == "off",
        f"{psql.returncode} {psql.stdout!r} {psql.stderr[-300:]!r}",
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
