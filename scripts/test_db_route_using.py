"""A native auto-CRUD route reads the database it was declared against.

``handleDbRoute`` acquired its connection through ``acquireConn()``, which
resolved ``active_pool_handle`` — the pool the PYTHON side configured most
recently. In a single-database app that is the app's pool and the answer is
right by coincidence. In an app with a primary and a replica, or a tenant pool,
or any second ``Database`` opened anywhere in the process, it is whichever pool
happened to be opened last before the request arrived: the route had no opinion
about which database it read, and neither did its declaration, because
registration carried no handle at all. A route serving a public article by slug
could answer from the analytics database, and the only evidence would be the
row.

A route's database is a property of the route. ``add_db_route(..., using=)``
takes a connection alias — the same vocabulary ``QuerySet.using()`` and the
connection manager already use — and the alias is resolved to its pool handle
ONCE, when the route is registered with the native server at startup. The
handle rides in ``DbRouteEntry`` and the responder acquires by it, so the answer
cannot change because something else opened a pool later. A route that names no
alias gets the app's own database BY HANDLE, not by "whichever was last" — that
distinction is not cosmetic: a handle of -1 takes the native fallback path,
which does not use the per-thread connection slot and exhausts the pool under
load.

An alias that is not configured, or whose pool is not open, is a startup error
naming the route, because a native route is bound to its pool at registration
and cannot pick one up later — failing to start is recoverable, and serving the
wrong database is not.

These checks give one app two pools that differ in exactly one observable way:
the same table, in two databases, holding a different row under the same
primary key. A route declared ``using="replica"`` must return the replica's row
and a route declared without an alias must return the primary's, from the same
process, over the same wire, in either order. The pools' own counters then say
the same thing independently — the replica's pool reports the replica database
and a thread slot held against it — so the answer cannot be a coincidence of
what was configured last. A second server, registering a route against an alias
nothing configured, must refuse to start and say which route and which alias.

Both databases come from the runner: the second is declared by the
hyper-test-databases marker below, so neither this process nor the server it
launches ever issues CREATE DATABASE.

Reverting the route to the active handle makes both routes answer from the same
pool: whichever was configured last, which is the replica, so the unaliased
route returns the replica's row.

Run: uv run hyper-test db_route_using
"""

# hyper-test: e2e
# hyper-test-isolation: database  # its point is that two DATABASES differ
# hyper-test-databases: replica

import asyncio
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import TEST_PORTS, AppRunner  # noqa: E402
from hyperdjango._hyperdjango_native import _db_pool_stats  # noqa: E402

from hyperdjango import HyperApp  # noqa: E402
from hyperdjango.database import Database, get_db  # noqa: E402
from hyperdjango.multi_db import get_connections  # noqa: E402
from hyperdjango.response import Response  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    database_name,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.e2e import http_get  # noqa: E402
from hyperdjango.testkit.reads import field, obj  # noqa: E402

PORT = TEST_PORTS["db_route_using"]
BAD_ALIAS_PORT = TEST_PORTS["db_route_using_bad_alias"]
DB_URL = isolated_database_url()
PRIMARY_DB = database_name(DB_URL)

#: The second database, from the runner's own provisioning batch (the
#: `# hyper-test-databases: replica` marker above). Issuing CREATE DATABASE
#: here instead is what made this the slowest file in the suite at 114 seconds:
#: the statement was submitted while the runner was still creating the run's
#: other three hundred databases, so it sat at the back of that queue, and the
#: matching DROP sat behind whatever was queued by then. Asking for it up front
#: costs nothing on this file's critical path, and the runner drops it with
#: every other database the run made.
REPLICA_URL = isolated_database_url(alias="replica")
REPLICA_DB = database_name(REPLICA_URL)

TABLE = "dbru_items"
PRIMARY_ROW = "from-the-primary"
REPLICA_ROW = "from-the-replica"

#: Set by the second server's launch, to register a route against an alias
#: nothing configured. The app must refuse to start.
BAD_ALIAS_ENV = "DBRU_BAD_ALIAS"

app = HyperApp(title="DbRouteUsingFixture", database=DB_URL)


def _wire_replica() -> None:
    """Open the replica pool BEFORE the routes are registered.

    Registration is when a route's alias is resolved, and registration happens
    while the server is being built — before any startup hook runs — so the
    connection has to exist by the time this module finishes importing.
    """
    asyncio.run(get_connections().configure({"replica": REPLICA_URL}))


if os.environ.get("HYPER_TEST_DBRU_CHILD") == "1":
    _wire_replica()

    @app.get("/pools")
    async def pools(request):
        """What each pool says about itself, from the server's own process."""
        primary = get_db().pool_handle
        replica = get_connections()["replica"].pool_handle
        return Response.json(
            {
                "primary_handle": primary,
                "replica_handle": replica,
                "primary": _db_pool_stats(primary),
                "replica": _db_pool_stats(replica),
            }
        )

    app.add_db_route(
        "GET",
        "/item/{id}",
        table=TABLE,
        op="select_one",
        pk_column="id",
        pk_param="id",
    )
    app.add_db_route(
        "GET",
        "/replica/item/{id}",
        table=TABLE,
        op="select_one",
        pk_column="id",
        pk_param="id",
        using="replica",
    )
    if os.environ.get(BAD_ALIAS_ENV) == "1":
        app.add_db_route(
            "GET",
            "/nowhere/{id}",
            table=TABLE,
            op="select_one",
            pk_column="id",
            pk_param="id",
            using="no_such_alias",
        )


# ── Provisioning, from the test process ─────────────────────────────────────


async def _provision() -> None:
    """One table and one row in each database, differing in a single word.

    Both databases already exist — the runner made them — so this is table DDL
    only, which is cheap and never queues behind anything.
    """
    primary = get_db()
    await primary.execute(f"DROP TABLE IF EXISTS {TABLE}")
    await primary.execute(f"CREATE TABLE {TABLE} (id int primary key, label text)")
    await primary.execute(
        f"INSERT INTO {TABLE} (id, label) VALUES ($1, $2)", 1, PRIMARY_ROW
    )

    replica = Database(REPLICA_URL)
    await replica.connect()
    try:
        await replica.execute(f"DROP TABLE IF EXISTS {TABLE}")
        await replica.execute(f"CREATE TABLE {TABLE} (id int primary key, label text)")
        await replica.execute(
            f"INSERT INTO {TABLE} (id, label) VALUES ($1, $2)", 1, REPLICA_ROW
        )
    finally:
        await replica.disconnect()


def url(path: str, port: int = PORT) -> str:
    return f"http://127.0.0.1:{port}{path}"


def run_checks() -> None:
    # The aliased route first: if the two answers were going to agree by
    # accident, this is the order in which they would.
    replica = http_get(url("/replica/item/1"))
    check(
        "the route declared using= answers 200",
        replica.status == 200,
        f"got {replica.status}: {replica.body[:200]!r}",
    )
    check(
        "and returns the replica's row",
        REPLICA_ROW in replica.body,
        f"got {replica.body[:200]!r}",
    )

    primary = http_get(url("/item/1"))
    check(
        "the route with no alias answers 200",
        primary.status == 200,
        f"got {primary.status}: {primary.body[:200]!r}",
    )
    check(
        "and returns the primary's row, not the pool configured last",
        PRIMARY_ROW in primary.body,
        f"got {primary.body[:200]!r}",
    )

    # Again, in the other order: an answer that depends on which route ran
    # first is not a route bound to a pool.
    check(
        "the replica route still answers the replica",
        REPLICA_ROW in http_get(url("/replica/item/1")).body,
        "the second read disagreed with the first",
    )
    check(
        "the primary route still answers the primary",
        PRIMARY_ROW in http_get(url("/item/1")).body,
        "the second read disagreed with the first",
    )

    # The pools' own counters, from inside the server process.
    stats = http_get(url("/pools")).expect(200)
    check(
        "the two routes are served by two different pools",
        stats["primary_handle"] != stats["replica_handle"],
        f"both handles are {stats['primary_handle']}",
    )
    check(
        "the replica pool is open on the replica database",
        field(stats, "replica.database", str) == REPLICA_DB,
        f"got {field(stats, 'replica.database', str)!r}",
    )
    check(
        "the primary pool is open on the primary database",
        field(stats, "primary.database", str) == PRIMARY_DB,
        f"got {field(stats, 'primary.database', str)!r}",
    )
    check(
        "a worker thread holds a slot on the replica pool",
        field(stats, "replica.thread_owned", int) > 0,
        f"got {obj(stats, 'replica')!r}",
    )
    check(
        "and the replica pool was actually acquired from",
        field(stats, "replica.acquire_count", int) > 0,
        f"got acquire_count {field(stats, 'replica.acquire_count', int)!r}",
    )
    check(
        "neither pool timed out an acquire",
        field(stats, "replica.timeout_count", int) == 0
        and field(stats, "primary.timeout_count", int) == 0,
        f"replica {field(stats, 'replica.timeout_count', int)}, "
        f"primary {field(stats, 'primary.timeout_count', int)}",
    )


def check_unknown_alias_refuses(env: dict[str, str]) -> None:
    """A route against an alias nothing configured stops the server."""
    failure = ""
    runner = AppRunner(
        f"{Path(__file__).stem}:app",
        port=BAD_ALIAS_PORT,
        env={**env, BAD_ALIAS_ENV: "1"},
    )
    try:
        runner.start()
    except (RuntimeError, TimeoutError) as exc:
        failure = str(exc)
    finally:
        runner.stop()
    check(
        "a route naming an unconfigured alias refuses to start",
        failure != "",
        "the server started and would have served that route from some pool",
    )
    check(
        "the refusal names the alias and the route",
        "no_such_alias" in failure and "/nowhere/{id}" in failure,
        failure[-600:] if failure else "(no output)",
    )


def main() -> bool:
    scripts_dir = str(Path(__file__).resolve().parent)
    existing = os.environ.get("PYTHONPATH", "")
    pythonpath = scripts_dir + (os.pathsep + existing if existing else "")
    # The server child inherits this process's environment, so the runner's
    # HYPER_TEST_DB_URL_REPLICA reaches it and `_wire_replica` opens the same
    # database this process seeded. Nothing about the replica has to be passed
    # by hand.
    env = {
        "PYTHONPATH": pythonpath,
        "DATABASE_URL": DB_URL,
        "HYPER_TEST_DBRU_CHILD": "1",
    }
    asyncio.run(_provision())
    with AppRunner(f"{Path(__file__).stem}:app", port=PORT, env=env):
        run_checks()
    check_unknown_alias_refuses(env)
    return finish()


if __name__ == "__main__":
    run_main(main)
