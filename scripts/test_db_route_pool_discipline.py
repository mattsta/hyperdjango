"""A native auto-CRUD route leaves its connection where the ORM can use it next.

What was wrong. ``handleDbRoute``'s row-returning operations read the row they
were going to send and stopped there. A PostgreSQL extended-protocol result is
not finished when its first ``DataRow`` has been read: ``CommandComplete`` and
``ReadyForQuery`` are still on the wire, and pg.zig only returns the connection
to ``.idle`` when ``Result.next()`` reads them — which is to say, when the
caller keeps calling ``next()`` until it answers null, or calls ``drain()``.
``Result.deinit()`` deliberately does not, because it cannot report a failure.
So a ``select_one`` that FOUND its row returned with the connection still in
``.query`` state and two unread messages behind it, while the same route's 404
— which calls ``next()`` a second time and gets null — returned it clean.

That connection is not returned to the pool afterwards. A Zig HTTP worker
thread owns one connection for its whole life (``tryThreadOwned`` /
``claimThreadSlot``), so nothing resets it; the desync is permanent for that
thread. The next query on it, from anywhere, fails ``canQuery()`` and comes
back ``error.ConnectionBusy`` — reported to Python as ``RuntimeError: Query
failed`` with no PostgreSQL error behind it, because ``queryOpts`` clears
``conn.err`` before it checks the state and there was never a server error to
report.

Why it mattered. ``add_db_route`` was unusable in any application that also
used the ORM. One auto-CRUD request that found a row poisoned one worker
thread; under concurrency every worker thread served one within the first
moments of traffic, and from then on every ORM query in that process — every
page, every admin view, every health check — returned 500 for the life of the
process, with an error message that named no cause. It was reproducible enough
that ``scripts/bench_db_route_dispatch.py`` started a whole server process per
series to work around it.

The fix drains every result the route stops reading early, at the one place
each of them ends, so the connection a request borrowed is handed on in the
state it was borrowed in.

What this proves, over the wire against a live native server:

  * two hundred sequential auto-CRUD requests that each FIND a row, then an
    ORM request on the same table: 200 with the row in it. This is the whole
    defect, without any concurrency at all — the report's "sequential
    interleaving does not trigger it" was an artifact of asking for the same
    id every time and being answered from the native row cache after the
    first.
  * the same run's differential: auto-CRUD requests for rows that do NOT
    exist leave the ORM working. The two paths acquire and release the
    connection identically and differ only in whether a row came back, which
    is what rules the slot bookkeeping out and names the undrained result.
  * thirty-two concurrent connections driving the auto-CRUD route for several
    seconds, then the same load on the ORM route: zero non-2xx on both.
  * a list route asked for more rows than the old 64 KiB response buffer held
    answers every row (the responder grows its body or answers 500, it no
    longer stops early) and leaves the ORM working too.
  * the pool's own counters afterwards: every checked-out connection owned by
    exactly one thread slot (``in_use == thread_owned``), no more owners than
    connections, nothing left waiting, and no acquire that timed out.

Reverting the drains fails the sequential check first, with the 500 and the
empty PostgreSQL error the report describes.
"""

# hyper-test: e2e

import http.client
import json
import os
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import TEST_PORTS, AppRunner  # noqa: E402

from hyperdjango import HyperApp, Response  # noqa: E402
from hyperdjango.database import get_db  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.e2e import http_get  # noqa: E402

PORT = TEST_PORTS["db_route_pool"]
DB_URL = isolated_database_url()

TABLE = "dbrp_items"
#: Rows seeded. Every sequential probe asks for a different id so the native
#: row cache answers none of them — a cache hit touches no connection and
#: proves nothing either way.
ROWS = 400
#: Padding on every label, so ROWS rows are several times the list responder's
#: old 64 KiB output buffer.
LABEL_PAD = 300
#: Ids above this are absent from the table, so the route takes its 404 branch.
MISSING_BASE = 10_000

CONCURRENCY = 32
LOAD_SECONDS = 3.0


app = HyperApp(title="DbRoutePoolFixture", database=DB_URL)


@app.on_startup
async def _seed() -> None:
    db = get_db()
    await db.execute(f"DROP TABLE IF EXISTS {TABLE}")
    await db.execute(f"CREATE TABLE {TABLE} (id int primary key, label text)")
    for row_id in range(1, ROWS + 1):
        await db.execute(
            f"INSERT INTO {TABLE} (id, label) VALUES ($1, $2)",
            row_id,
            f"row-{row_id}-{'x' * LABEL_PAD}",
        )


app.add_db_route(
    "GET", "/items/{id}", table=TABLE, op="select_one", pk_column="id", pk_param="id"
)
# The table is deliberately fatter than the responder's old 64 KiB output
# buffer, so the page is one that used to come back short.
app.add_db_route("GET", "/items", table=TABLE, op="select_list")


@app.get("/chain/{id:int}")
async def chain_row(request, id: int):
    """The same row through the ORM — the query the defect made impossible."""
    rows = await get_db().query_json(f"SELECT * FROM {TABLE} WHERE id = $1", id)
    return Response(body=rows, content_type="application/json")


@app.get("/pool")
async def pool_stats(request):
    """The pool's own bookkeeping, so ownership can be asserted, not assumed."""
    return Response.json(get_db().pool_stats())


# ── Wire helpers ─────────────────────────────────────────────────────────────


@dataclass(slots=True)
class LoadResult:
    """What a burst of concurrent requests came back with."""

    statuses: dict[int, int] = field(default_factory=dict)
    bodies: list[str] = field(default_factory=list)

    @property
    def total(self) -> int:
        return sum(self.statuses.values())

    @property
    def non_2xx(self) -> int:
        return sum(n for s, n in self.statuses.items() if not 200 <= s < 300)

    def summary(self) -> str:
        counts = ", ".join(f"{s}×{n}" for s, n in sorted(self.statuses.items()))
        first = self.bodies[0] if self.bodies else ""
        return f"{counts} of {self.total}" + (
            f" first failure: {first!r}" if first else ""
        )


def url(path: str) -> str:
    return f"http://127.0.0.1:{PORT}{path}"


def drive(path_for: Callable[[int], str], seconds: float) -> LoadResult:
    """`CONCURRENCY` kept-alive connections hammering `path_for(i)` for `seconds`.

    One connection per thread for the whole burst, not one per request: the
    point is concurrency on the SERVER's worker threads, and opening a fresh
    socket per request exhausts the client's ephemeral ports long before the
    server is under any interesting load.
    """
    result = LoadResult()
    lock = threading.Lock()
    deadline = time.monotonic() + seconds

    def record(status: int, body: str) -> None:
        with lock:
            result.statuses[status] = result.statuses.get(status, 0) + 1
            if not 200 <= status < 300 and len(result.bodies) < 3:
                result.bodies.append(body[:200])

    def worker(worker_id: int) -> None:
        conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=20)
        counter = 0
        try:
            while time.monotonic() < deadline:
                counter += 1
                conn.request("GET", path_for(worker_id * 100_000 + counter))
                response = conn.getresponse()
                body = response.read().decode("utf-8", "replace")
                record(response.status, body)
        finally:
            conn.close()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(CONCURRENCY)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return result


def orm_row(row_id: int) -> tuple[int, str]:
    response = http_get(url(f"/chain/{row_id}"))
    return response.status, response.body


# ── The corpus ───────────────────────────────────────────────────────────────


def check_sequential_found_rows() -> None:
    """The defect at its smallest: no concurrency, distinct ids, one ORM query."""
    statuses: set[int] = set()
    statuses.update(
        http_get(url(f"/items/{row_id}")).status for row_id in range(1, 201)
    )
    check(
        "every auto-CRUD request for a row that exists is 200",
        statuses == {200},
        f"got {sorted(statuses)}",
    )

    status, body = orm_row(1)
    check(
        "an ORM query still works after auto-CRUD requests that found rows",
        status == 200,
        f"got {status} {body[:300]!r}",
    )
    check(
        "and it returns the row, not an empty success",
        '"label"' in body,
        f"got {body[:300]!r}",
    )


def check_sequential_missing_rows() -> None:
    """The differential: the same acquire, the same release, no row returned."""
    statuses: set[int] = set()
    statuses.update(
        http_get(url(f"/items/{MISSING_BASE + offset}")).status for offset in range(200)
    )
    check(
        "every auto-CRUD request for a row that does not exist is 404",
        statuses == {404},
        f"got {sorted(statuses)}",
    )

    status, body = orm_row(2)
    check(
        "an ORM query still works after auto-CRUD requests that found nothing",
        status == 200,
        f"got {status} {body[:300]!r}",
    )


def check_list_route_whole_page() -> None:
    """A list bigger than the old 64 KiB buffer answers every row it was asked for.

    The list responder grows its body up to a stated ceiling and answers the
    whole page or a 500; it no longer stops early. The rows are several times
    the old buffer, so this is the page that used to come back short.
    """
    response = http_get(url(f"/items?limit={ROWS}&offset=0"))
    check(
        "the auto-CRUD list route answers 200",
        response.status == 200,
        f"got {response.status} {response.body[:300]!r}",
    )
    returned = response.body.count('"id"')
    check(
        "and it answered every row it was asked for",
        returned == ROWS,
        f"returned {returned} of {ROWS} rows",
    )

    status, body = orm_row(3)
    check(
        "an ORM query still works after a list route larger than the old buffer",
        status == 200,
        f"got {status} {body[:300]!r}",
    )


def check_under_concurrency() -> None:
    native = drive(lambda n: f"/items/{n % ROWS + 1}", LOAD_SECONDS)
    check(
        "the auto-CRUD route under 32 concurrent connections has no non-2xx",
        native.non_2xx == 0,
        native.summary(),
    )

    chain = drive(lambda n: f"/chain/{n % ROWS + 1}", LOAD_SECONDS)
    check(
        "the ORM route under the same load afterwards has no non-2xx",
        chain.non_2xx == 0,
        chain.summary(),
    )
    check(
        "the ORM route actually served traffic",
        chain.total > CONCURRENCY,
        f"only {chain.total} requests completed",
    )


def check_pool_bookkeeping() -> None:
    response = http_get(url("/pool"))
    check(
        "the pool reports its stats", response.status == 200, f"got {response.status}"
    )
    if response.status != 200:
        return
    stats: dict[str, int] = json.loads(response.body)

    total = stats["total"]
    check(
        "no more threads own a connection than the pool has connections",
        stats["thread_owned"] <= total,
        f"thread_owned={stats['thread_owned']} total={total}",
    )
    check(
        "every checked-out connection is owned by exactly one thread slot",
        stats["in_use"] == stats["thread_owned"],
        f"in_use={stats['in_use']} thread_owned={stats['thread_owned']}",
    )
    check(
        "nothing is left waiting on the pool",
        stats["waiters"] == 0,
        f"waiters={stats['waiters']}",
    )
    check(
        "no acquire timed out",
        stats["timeout_count"] == 0,
        f"timeout_count={stats['timeout_count']}",
    )


def run() -> None:
    # The no-row path FIRST, against a server nothing has touched yet: it takes
    # the identical acquire and release and is the control the found-row check
    # below is read against.
    check_sequential_missing_rows()
    check_sequential_found_rows()
    check_list_route_whole_page()
    check_under_concurrency()
    check_pool_bookkeeping()


def main() -> bool:
    scripts_dir = str(Path(__file__).resolve().parent)
    existing = os.environ.get("PYTHONPATH", "")
    pythonpath = scripts_dir + (os.pathsep + existing if existing else "")
    module = Path(__file__).stem
    env = {
        "PYTHONPATH": pythonpath,
        "DATABASE_URL": DB_URL,
        # The burst below is deliberately larger than any default quota.
        "HYPER_LOAD_TEST": "1",
    }
    with AppRunner(f"{module}:app", port=PORT, env=env):
        run()
    return finish()


if __name__ == "__main__":
    run_main(main)
