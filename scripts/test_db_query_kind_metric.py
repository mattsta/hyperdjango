"""
Query latency is attributable to a statement kind, not one global curve.

# hyper-test: unit

What was wrong
--------------
`hyperdjango_db_query_duration_seconds` was a plain, label-free Histogram.
Every query in the process — a primary-key SELECT, a bulk UPDATE, a COMMIT —
landed in one distribution, so a regression in one statement was invisible
under the aggregate unless it moved the whole p99. "p99 went from 40 ms to
180 ms after Tuesday's deploy" had no attribution at all.

The three things that could have attributed it never reach an operator.
`PerformanceMiddleware` does normalize and aggregate SQL, into an in-memory
ring behind a dev-only dashboard, lost on restart and absent from the scrape.
`SlowQueryLog` and `QueryTimer` have no call site anywhere outside their own
module and tests. `hyper benchmark` is offline.

What this proves
----------------
* The duration histogram carries a `kind` label, and each statement lands
  under the kind its first keyword names — a SELECT under select, an INSERT
  under insert, and so on through the closed set.
* A statement whose keyword is outside that set counts as `other` rather than
  inventing a label: the label set stays closed, which is what keeps a metric
  registry from being sized by the SQL an application happens to emit.
* The statement text is never a label. Labelling by statement or fingerprint
  is the unbounded-cardinality failure that takes an exposition down, and the
  point of the kind is that it cannot become one.
* A query past the slow threshold bumps a slow counter under the same kind,
  and one under it does not.
* Leading whitespace, mixed case and a newline-indented statement all resolve
  to the same kind, because pretty-printed SQL is what an ORM actually emits.
* The kind memo answers repeats with the same pinned tuple and stays bounded
  on every thread, so a process issuing unique SQL cannot grow it without
  limit; twenty-four threads classifying unique statements at once each get
  the right kind and each thread's memo ends at its bound.
* `PerformanceMiddleware` still receives every query, unchanged: the two
  systems are complementary — the metric gives the rate an operator alerts
  on, the middleware keeps the statements and the N+1 detection — and this
  proves the telemetry wiring did not swallow the other consumer.
* Nothing is recorded while telemetry is disabled.

Reverting the histogram to a label-free one fails every kind assertion: the
labelled series do not exist and every statement is one curve again.
"""

import threading
import time

import hyperdjango.performance as _perf_module
from hyperdjango.database import (
    _QUERY_KIND_CACHE_MAX,
    _QUERY_KINDS,
    _SLOW_QUERY_THRESHOLD_NS,
    _query_kind,
    _query_kind_labels,
    _record_query_stats,
)
from hyperdjango.immortal import is_immortal
from hyperdjango.performance import PerformanceMiddleware
from hyperdjango.telemetry import disable, enable
from hyperdjango.telemetry.metrics import collect_prometheus_text
from hyperdjango.testkit import check, finish, run_main

DURATION_SERIES = "hyperdjango_db_query_duration_seconds_count"
SLOW_SERIES = "hyperdjango_db_slow_queries_total"

SELECT = "SELECT id FROM books WHERE id = $1"
INSERT = "INSERT INTO books (title) VALUES ($1)"
UPDATE = "UPDATE books SET title = $1 WHERE id = $2"
DELETE = "DELETE FROM books WHERE id = $1"
COMMIT = "COMMIT"
VACUUM = "VACUUM ANALYZE books"
INDENTED = "\n  select\n    b.id\n  from books b\n"


def _series(name: str, labels: dict[str, str]) -> float:
    text = collect_prometheus_text().decode("utf-8")
    for line in text.splitlines():
        if line.startswith("#") or not line.startswith(name + "{"):
            continue
        head, _, value_str = line.rpartition(" ")
        parts: dict[str, str] = {}
        for kv in head[len(name) + 1 : -1].split(","):
            if "=" in kv:
                key, raw = kv.split("=", 1)
                parts[key.strip()] = raw.strip().strip('"')
        if all(parts.get(k) == v for k, v in labels.items()):
            return float(value_str)
    return 0.0


def _record(sql: str, age_ns: int = 0) -> None:
    """Record one query as the query methods do, `age_ns` old."""
    _record_query_stats(sql, time.monotonic_ns() - age_ns)


def test_each_statement_lands_under_its_kind() -> None:
    for sql, kind in (
        (SELECT, "select"),
        (INSERT, "insert"),
        (UPDATE, "update"),
        (DELETE, "delete"),
        (COMMIT, "commit"),
        (VACUUM, "other"),
    ):
        before = _series(DURATION_SERIES, {"kind": kind})
        _record(sql)
        after = _series(DURATION_SERIES, {"kind": kind})
        check(
            f"a {kind} statement is counted under kind={kind}",
            after == before + 1,
            f"{before} -> {after} for {sql!r}",
        )


def test_the_statement_is_never_a_label() -> None:
    _record("SELECT secret_column FROM vault WHERE token = $1")
    text = collect_prometheus_text().decode("utf-8")
    check(
        "the statement text never reaches the exposition",
        "secret_column" not in text and "vault" not in text,
    )


def test_slow_queries_are_counted_under_their_kind() -> None:
    slow_ns = int(_SLOW_QUERY_THRESHOLD_NS) + 5_000_000
    before_slow = _series(SLOW_SERIES, {"kind": "update"})
    _record(UPDATE, age_ns=slow_ns)
    check(
        "a query past the threshold is counted slow, under its kind",
        _series(SLOW_SERIES, {"kind": "update"}) == before_slow + 1,
        f"got {_series(SLOW_SERIES, {'kind': 'update'})}",
    )
    before_fast = _series(SLOW_SERIES, {"kind": "select"})
    _record(SELECT)
    check(
        "a fast query is not",
        _series(SLOW_SERIES, {"kind": "select"}) == before_fast,
        f"{before_fast} -> {_series(SLOW_SERIES, {'kind': 'select'})}",
    )


def test_statement_shape_does_not_change_the_kind() -> None:
    check(
        "leading whitespace and lowercase still resolve to select",
        _query_kind(INDENTED) == "select",
        f"got {_query_kind(INDENTED)!r}",
    )
    check(
        "a mixed-case keyword resolves the same way",
        _query_kind("SeLeCt 1") == "select",
        f"got {_query_kind('SeLeCt 1')!r}",
    )
    check(
        "a bare keyword with no arguments still resolves",
        _query_kind("COMMIT") == "commit",
        f"got {_query_kind('COMMIT')!r}",
    )
    check(
        "an empty statement is other, not a crash or an empty label",
        _query_kind("") == "other",
        f"got {_query_kind('')!r}",
    )
    check(
        "a leading CTE is other rather than guessing at its body",
        _query_kind("WITH t AS (SELECT 1) SELECT * FROM t") == "other",
        f"got {_query_kind('WITH t AS (SELECT 1) SELECT * FROM t')!r}",
    )


def test_the_kind_cache_is_per_thread_and_bounded() -> None:
    first = _query_kind_labels(SELECT)
    check(
        "a repeated statement reuses one label tuple",
        _query_kind_labels(SELECT) is first,
    )
    check(
        "the label tuple handed back is pinned: a hit writes no reference count",
        is_immortal(first),
    )
    for i in range(_QUERY_KIND_CACHE_MAX * 2):
        _query_kind_labels(f"SELECT {i} FROM generate_series(1, {i})")
    check(
        "unique statements cannot grow this thread's memo without bound",
        len(_QUERY_KINDS.mine()) == _QUERY_KIND_CACHE_MAX,
        f"got {len(_QUERY_KINDS.mine())}",
    )

    threads = 24
    wrong: list[str] = []
    sizes: list[int] = []
    lock = threading.Lock()
    start = threading.Barrier(threads)

    def worker(index: int) -> None:
        start.wait()
        bad: list[str] = []
        for i in range(_QUERY_KIND_CACHE_MAX * 4):
            kind = ("select", "insert", "update", "delete")[i % 4]
            sql = f"{kind.upper()} {index} {i}"
            if _query_kind_labels(sql) != (kind,):
                bad.append(sql)
        with lock:
            wrong.extend(bad)
            sizes.append(len(_QUERY_KINDS.mine()))

    pool = [threading.Thread(target=worker, args=(i,)) for i in range(threads)]
    for thread in pool:
        thread.start()
    for thread in pool:
        thread.join()
    check(
        "24 threads classifying unique statements each get the right kind",
        not wrong,
        f"{len(wrong)} wrong, first {wrong[:3]}",
    )
    check(
        "and each thread's memo holds exactly its bound",
        sizes == [_QUERY_KIND_CACHE_MAX] * threads,
        f"sizes {sorted(set(sizes))}",
    )


def test_performance_middleware_still_sees_every_query() -> None:
    perf = PerformanceMiddleware(slow_query_threshold_ms=1.0)
    previous = _perf_module._perf_middleware
    _perf_module._perf_middleware = perf
    try:
        before = _series(DURATION_SERIES, {"kind": "select"})
        _record(SELECT)
        check(
            "the metric still records while the middleware is active",
            _series(DURATION_SERIES, {"kind": "select"}) == before + 1,
        )
        check(
            "and the middleware received the same query",
            perf.get_stats()["total_queries"] >= 1,
            f"got {perf.get_stats()['total_queries']}",
        )
    finally:
        _perf_module._perf_middleware = previous


def test_nothing_recorded_while_disabled() -> None:
    disable()
    try:
        before = _series(DURATION_SERIES, {"kind": "select"})
        _record(SELECT)
        check(
            "a query recorded with telemetry off moves nothing",
            _series(DURATION_SERIES, {"kind": "select"}) == before,
        )
    finally:
        enable()


def main() -> bool:
    enable()
    try:
        test_each_statement_lands_under_its_kind()
        test_the_statement_is_never_a_label()
        test_slow_queries_are_counted_under_their_kind()
        test_statement_shape_does_not_change_the_kind()
        test_the_kind_cache_is_per_thread_and_bounded()
        test_performance_middleware_still_sees_every_query()
        test_nothing_recorded_while_disabled()
    finally:
        disable()
    return finish()


if __name__ == "__main__":
    run_main(main)
