# hyper-test: db_isolated
"""An application starts and stops through public verbs, on one database.

What was wrong. The boot and teardown sequence every serving path runs was
reachable only as ``app._startup()`` / ``app._shutdown()``, so the services
whose seeds and in-process tests need that sequence without a socket (hyperai,
metering_api, hyperticket, org_saas) each wrapped the private names in their
own ``prepare()`` / ``teardown()``, and a seed that raised never ran the
teardown at all. Separately, ``app.db`` and the process default database
(``get_db()``, which every model queries) were two ``Database`` objects on the
same connection string: a transaction the organizations layer opened on
``app.db`` was not one a model's write joined. Five services carried a
``set_db(app.db)`` startup hook, each with a paragraph explaining why.

What the fix is. ``app.startup()``, ``app.shutdown()`` and
``async with app.lifespan():`` run exactly the sequence the servers run, and
the lifespan's shutdown runs however its block leaves. The startup makes the
connected ``app.db`` the process default (``database.adopt_default_db``) unless
a default on another database or schema was installed on purpose, and the
shutdown puts back the default it displaced (``release_default_db``).

What this proves: the lifespan runs the startup hooks on entry and the
shutdown hooks on exit, including when the block raises; a lifespan opened
inside an open one (a command a test runs) runs neither, so the outer
block's database survives it; after startup
``get_db()`` is ``app.db``, and a setting made inside a transaction on
``app.db`` is what a query through ``get_db()`` reads, so they are one
connection in one transaction; a same-database default built before boot is
replaced for the life of the application and put back, still connected, when
it shuts down; and a default on another schema is left in place.
"""

import asyncio

from hyperdjango import HyperApp
from hyperdjango.database import Database, get_db, set_db
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()


class _Boom(RuntimeError):
    """Raised inside a lifespan block to prove shutdown still runs."""


async def _lifespan_runs_the_hooks() -> None:
    print("\n── the lifespan runs startup and shutdown ──")
    events: list[str] = []
    app = HyperApp(title="lifespan-hooks", database=DB_URL)

    @app.on_startup
    async def _up() -> None:
        events.append("startup")

    @app.on_shutdown
    async def _down() -> None:
        events.append("shutdown")

    async with app.lifespan() as served:
        check("the lifespan yields the application", served is app)
        check("startup hooks ran on entry", events == ["startup"], str(events))
    check("shutdown hooks ran on exit", events == ["startup", "shutdown"], str(events))

    events.clear()
    raised = False
    try:
        async with app.lifespan():
            raise _Boom("seed failed")
    except _Boom:
        raised = True
    check(
        "a block that raises still shuts down, and the error propagates",
        raised and events == ["startup", "shutdown"],
        str(events),
    )

    events.clear()
    async with app.lifespan():
        async with app.lifespan() as inner:
            nested = list(events)
        still = await app.db.query_val("SELECT 1")
        check(
            "a nested lifespan neither starts nor shuts down: the outer block's "
            "database is still connected after it",
            inner is app and nested == ["startup"] and still == 1,
            str(nested),
        )
    check(
        "the outermost block shuts down once",
        events == ["startup", "shutdown"],
        str(events),
    )


async def _app_db_is_the_default() -> None:
    print("\n── app.db is the process default ──")
    set_db(None)
    early = get_db()
    app = HyperApp(title="lifespan-db", database=DB_URL)
    check("a default built before boot is another object", early is not app.db)
    await app.startup()
    try:
        check("after startup get_db() is app.db", get_db() is app.db)
        async with app.db.transaction():
            await app.db.execute("SET LOCAL application_name = 'lifespan-probe'")
            seen = await get_db().query_val("SHOW application_name")
        check(
            "a query through get_db() runs in app.db's transaction",
            seen == "lifespan-probe",
            repr(seen),
        )
    finally:
        await app.shutdown()
    check(
        "after shutdown the displaced default is back, still connected",
        get_db() is early and await early.query_val("SELECT 1") == 1,
    )


async def _another_schema_stays() -> None:
    print("\n── a default on another schema is left alone ──")
    other = Database(DB_URL, search_path="lifespan_other_schema")
    set_db(other)
    app = HyperApp(title="lifespan-other", database=DB_URL)
    await app.startup()
    try:
        check("the deliberate default is still installed", get_db() is other)
    finally:
        await app.shutdown()
        set_db(None)


async def _run() -> None:
    await _lifespan_runs_the_hooks()
    await _app_db_is_the_default()
    await _another_schema_stays()


def main() -> int:
    asyncio.run(_run())
    return finish()


if __name__ == "__main__":
    run_main(main)
