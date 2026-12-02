"""A background thread's queries cannot pile up in the performance middleware.

``PerformanceMiddleware.record_query`` takes its loose path whenever no request
window is open, which is every query the platform itself makes off a request:
the pool heartbeat, task-queue workers, ``on_startup`` hooks, the slow-query
writer, the metering flusher, the channel listener. Those entries were bucketed
in a dict keyed by ``id(threading.current_thread())`` and drained only by a
request served ON THAT THREAD — and a dedicated background thread never serves
one. So the bucket only grew: one ``(sql, duration_ms)`` tuple per background
query, full SQL text, retained for the life of the process. Measured at twelve
thousand tuples from six threads that had already exited.

The key was wrong as well as the growth. ``id(thread_obj)`` is an address
CPython recycles, so a request-serving thread could land on a dead background
thread's key and drain its entire backlog into its own request's
``X-Query-Count``.

Threads in this platform live for the serve, so the fix is not a reaper: the
table is fixed — one slot per worker thread the platform resolves plus a small
reserve, indexed by ``get_ident()``, a slot taken over rather than added to
when it belongs to somebody else, and a bounded number of entries per slot.

What this proves:

  * queries from threads that have exited do not accumulate: sixteen threads
    recording a thousand queries each leave a retained total bounded by the
    table's own size, not by the number of queries recorded;
  * recording far more queries does not retain more of them;
  * the contract the loose path exists for still holds — a query recorded with
    an explicit request id inside a request is attributed to that request and
    counted in ``X-Query-Count``;
  * and the totals still count every query that was recorded.

Reverting to the unbounded dict fails the first two checks with the retained
count equal to the number of queries recorded.

Measured peak RSS: 96 MB (from the run JSON ``peak_rss_mb``).

# hyper-test: unit
"""

import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hyperdjango import HyperApp  # noqa: E402
from hyperdjango.performance import (  # noqa: E402
    LOOSE_BUCKET_MAX,
    PerformanceMiddleware,
)
from hyperdjango.testing import TestClient  # noqa: E402
from hyperdjango.testkit import check, finish, run_main  # noqa: E402

#: Background threads to run and then join, each of which records queries and
#: never serves a request.
DEAD_THREADS = 16

#: Queries each of them records. Enough that an unbounded table is obvious.
QUERIES_PER_THREAD = 1000


def _retained(perf: PerformanceMiddleware) -> int:
    return sum(len(bucket.queries) for bucket in perf._loose_table)


def _record_from_threads(perf: PerformanceMiddleware, per_thread: int) -> None:
    def worker() -> None:
        for i in range(per_thread):
            perf.record_query(f"SELECT {i} FROM heartbeat", 0.4)

    threads = [threading.Thread(target=worker) for _ in range(DEAD_THREADS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()


def check_dead_threads_retain_nothing_unbounded() -> None:
    perf = PerformanceMiddleware(enabled=True)
    table_size = len(perf._loose_table)
    ceiling = table_size * LOOSE_BUCKET_MAX

    _record_from_threads(perf, QUERIES_PER_THREAD)
    recorded = DEAD_THREADS * QUERIES_PER_THREAD
    retained = _retained(perf)

    check(
        "every query was counted",
        perf._total_queries == recorded,
        f"counted {perf._total_queries} of {recorded}",
    )
    check(
        f"{recorded} queries from {DEAD_THREADS} exited threads retain at most "
        f"{ceiling} tuples",
        retained <= ceiling,
        f"retained {retained}",
    )
    check(
        "and far fewer than were recorded",
        retained < recorded,
        f"retained {retained} of {recorded} — the table grew with the queries",
    )

    # Ten times the traffic, the same bound. This is the property a dict keyed
    # by thread does not have.
    before = retained
    _record_from_threads(perf, QUERIES_PER_THREAD * 10)
    after = _retained(perf)
    check(
        "ten times the queries does not retain ten times the tuples",
        after <= ceiling and after <= before + table_size * LOOSE_BUCKET_MAX,
        f"retained {before} → {after} against a ceiling of {ceiling}",
    )


def check_the_explicit_request_id_contract_still_holds() -> None:
    app = HyperApp()
    perf = PerformanceMiddleware(slow_query_threshold_ms=1000)
    app.use(perf)

    @app.get("/loose")
    async def loose(request):
        rid = threading.get_ident()
        for i in range(4):
            perf.record_query(f"SELECT {i} FROM books WHERE id = {i}", 1.0, rid)
        return {"ok": True}

    client = TestClient(app)
    response = client.get("/loose")
    check("loose handler responded", response.ok, f"status {response.status}")
    check(
        "the request's own loose queries reached its X-Query-Count",
        response.headers.get("X-Query-Count") == "4",
        f"got {response.headers.get('X-Query-Count')}",
    )
    check(
        "and the slot was handed back empty",
        _retained(perf) == 0,
        f"{_retained(perf)} tuples left behind after the drain",
    )


def main() -> bool:
    print("=" * 70)
    print("PerformanceMiddleware: the loose table is bounded, not grown")
    print("=" * 70)
    check_dead_threads_retain_nothing_unbounded()
    check_the_explicit_request_id_contract_still_holds()
    return finish()


if __name__ == "__main__":
    run_main(main)
