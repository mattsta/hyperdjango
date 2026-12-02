"""Cached statements re-hit from many threads never read a released name.

# hyper-test: db_isolated

Run: uv run hyper-test stmt_cache_concurrent_hits

What was wrong
--------------
Each connection keeps an LRU order of its prepared statements. On a cache hit,
``Conn.stmtCacheMoveToEnd`` (zig/src/pg/conn.zig) removed the stored key and
appended the CALLER's ``cache_name`` slice in its place — memory the caller
owns only for the length of that one query. From the first hit on, the order
list pointed into released memory, and the next lookup's ``mem.eql`` read it.
On one thread the bytes usually still spelled the name; with many threads the
allocator had handed them on and the read faulted (SIGSEGV in
``stmtCacheMoveToEnd``), about one run in two at 24 threads — found by the
closing scaling sweep, which died in ``db_query_json_plain_row``.

What this proves
----------------
24 threads, each re-running the same cached statement through ``query_json``
many times and giving its thread-owned connection back between batches,
finish without a crash, and every document is the fifty rows. The mechanism
itself is pinned deterministically by the Zig unit test
``lruMoveToEnd keeps the stored key, never the caller's slice``.

Peak RSS: under 150 MB — 24 threads, one small pool.
"""

from __future__ import annotations

import asyncio
import threading

from hyperdjango._hyperdjango_native import _db_release_thread_conn

from hyperdjango.database import Database
from hyperdjango.native import fast_json_loads
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

THREADS = 24
#: Rounds per thread; each round re-hits the cached statement BATCH times.
ROUNDS = 60
BATCH = 16
ROWS = 50
SQL = (
    "SELECT g AS n, 'row ' || g::text AS label, (g % 2 = 0) AS flag "
    f"FROM generate_series(1, {ROWS}) AS g"
)


def main() -> bool:
    db = Database(DB_URL, max_size=THREADS * 2)
    asyncio.run(db.connect())
    handle = db._pool_handle
    wrong: list[str] = []
    lock = threading.Lock()

    def worker() -> None:
        loop = asyncio.new_event_loop()
        try:
            for _ in range(ROUNDS):

                async def batch() -> None:
                    for _ in range(BATCH):
                        rows = fast_json_loads(await db.query_json(SQL))
                        if len(rows) != ROWS or rows[0]["label"] != "row 1":
                            with lock:
                                wrong.append(repr(rows[:1]))

                loop.run_until_complete(batch())
                _db_release_thread_conn(handle)
        finally:
            loop.close()

    threads = [threading.Thread(target=worker) for _ in range(THREADS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    asyncio.run(db.disconnect())

    check(
        f"{THREADS} threads x {ROUNDS * BATCH} cached hits finished without a crash",
        True,
    )
    check("every document is the fifty rows", not wrong, "; ".join(wrong[:3]))
    return finish()


if __name__ == "__main__":
    run_main(main)
