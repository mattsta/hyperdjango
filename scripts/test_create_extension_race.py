"""Two setups creating the same extension at once both succeed.

# hyper-test: db_isolated

Run: uv run hyper-test create_extension_race

What was wrong
--------------
``hyper setup`` creates the extensions its models' constraints need with
``CREATE EXTENSION IF NOT EXISTS``. That statement reads the catalog before
it inserts, so two sessions creating the same extension at the same time
both find it missing, both create it, and the one that commits second fails
on the catalog's unique index. Setup let that error out, so N setups started
together against one fresh database (``scripts/measure_setup_roundtrips.py
--parallel 16``) failed on all but one, naming ``pg_extension_name_index``,
while the extension they asked for was installed.

What this proves
----------------
The race is staged exactly: one session creates the extension and holds its
transaction open; a second runs ``create_extension`` and is observed blocked
on the first; the first commits. The second returns normally — the one
failure that means "someone else made it" is taken as done — and the
extension is installed. A refusal of any other kind still raises: an
extension that does not exist is refused by name.

The extension is one nothing else in the suite installs, created in this
file's own schema and dropped at the end.

Peak RSS: under 120 MB — two small pools.
"""

from __future__ import annotations

import asyncio
import threading

from _orgs_race import PAUSE_DEADLINE_SECONDS, lane_url

from hyperdjango.database import Database
from hyperdjango.db.pgzig_connection import DatabaseError
from hyperdjango.models import create_extension
from hyperdjango.testkit import (
    check,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.pgactivity import BackendMatch, wait_for_backends

DB_URL = isolated_database_url()
EXTENSION = "tsm_system_rows"
RACER = "ext_race_second"


def _race_in_thread(outcome: list[str]) -> threading.Thread:
    """The second session, on its own thread, loop and connection."""

    async def second() -> None:
        db = Database(lane_url(DB_URL, RACER), max_size=2)
        await db.connect()
        try:
            await create_extension(db, EXTENSION)
            outcome.append("returned")
        except DatabaseError as exc:
            outcome.append(f"{type(exc).__name__}: {exc}")
        finally:
            await db.disconnect()

    thread = threading.Thread(target=lambda: asyncio.run(second()), daemon=True)
    thread.start()
    return thread


async def test_the_loser_of_the_race_succeeds(db: Database) -> None:
    await db.execute(f"DROP EXTENSION IF EXISTS {EXTENSION}")
    first = Database(lane_url(DB_URL, "ext_race_first"), max_size=2)
    await first.connect()
    outcome: list[str] = []
    thread: threading.Thread | None = None
    try:
        async with first.transaction():
            await first.execute(f"CREATE EXTENSION {EXTENSION}")
            thread = _race_in_thread(outcome)
            staged = True
            try:
                await wait_for_backends(
                    db,
                    BackendMatch(application_name=RACER, waiting_on_lock=True),
                    timeout_s=PAUSE_DEADLINE_SECONDS,
                    desc="second session blocked on the first's creation",
                )
            except TimeoutError:
                staged = False
            check(
                "the second session is blocked behind the first's open creation",
                staged,
            )
    finally:
        await first.disconnect()
    if thread is not None:
        thread.join(PAUSE_DEADLINE_SECONDS)
    check(
        "the session that lost the race returns normally",
        outcome == ["returned"],
        f"{outcome}",
    )
    check(
        "and the extension is installed",
        await db.query_val(
            "SELECT count(*) FROM pg_extension WHERE extname = $1", EXTENSION
        )
        == 1,
    )


async def test_other_refusals_still_raise(db: Database) -> None:
    outcome = "returned"
    try:
        await create_extension(db, "hyper_no_such_extension")
    except DatabaseError as exc:
        outcome = str(exc)
    check(
        "an extension that does not exist is refused by name",
        "hyper_no_such_extension" in outcome,
        outcome,
    )


async def _main() -> None:
    db = Database(DB_URL)
    await db.connect()
    try:
        await test_the_loser_of_the_race_succeeds(db)
        await test_other_refusals_still_raise(db)
    finally:
        await db.execute(f"DROP EXTENSION IF EXISTS {EXTENSION}")
        await db.disconnect()


def main() -> bool:
    asyncio.run(_main())
    return finish()


if __name__ == "__main__":
    run_main(main)
