"""
A metric write on a hot path touches no line another thread writes, and loses
nothing for it.

# hyper-test: unit

What was wrong
--------------
Two metric kinds wrote shared state on every call. A labelled vector
(`CounterVec.inc_tuple`, `HistogramVec.observe_tuple`, `GaugeVec.set_tuple`)
resolved its label set through a map behind a reader/writer lock taken shared
per call — and a shared acquisition writes the lock's reader count, so every
worker bumping any labelled metric wrote one line: `CounterVec.inc_tuple` read
5–6 % of the machine's control at 24 threads, and a query-cache hit pays three
of them. A histogram observation was three atomic writes on lines every worker
shares — the count, a CAS loop on the float sum, the bucket — and read 4–5 %.
Plain counters were already per-thread cells.

The vectors now resolve through an insert-only open-addressing table read with
no lock (writers of a NEW label set serialise on a mutex and publish with
release), and a histogram's storage is one shard per thread slot, allocated on
first touch and summed at scrape. A gauge stays one cell: its contract is
last-writer-wins, which shards cannot keep.

What this proves
----------------
* No write is lost: N threads × M writes land exactly N × M in a counter, a
  counter vector's existing series, a histogram's count, every bucket, and its
  sum (values chosen exactly representable so the float sum is exact).
* Label sets created concurrently — many threads inserting distinct and
  overlapping combinations while others read, across the table's growth — each
  exist exactly once and carry exactly their writes.
* More threads than there are shard slots (so threads share a shard and race
  to publish it) still count exactly.
* The exposition keeps its format: cumulative buckets, `+Inf` equal to
  `_count`, `_sum`, and a vector's series in the order they first appeared;
  under concurrent writes every scrape still has `+Inf` at or above the last
  finite bucket.
* A gauge is last-writer-wins after concurrent writers.
* The hot writes (METH_FASTCALL now, no argument tuple) accept and refuse
  exactly what their PyArg_ParseTuple formats did: arity and type errors are
  TypeError, an unknown handle ValueError, an oversized one OverflowError, a
  bool amount counts 1, an int observation is a float, and a refused write
  moves nothing.

Measured peak_rss_mb: 181 (the 160-thread check's stacks dominate).
"""

import contextvars
import threading

from hyperdjango._hyperdjango_native import (
    _metric_counter_inc,
    _metric_counter_vec_inc,
    _metric_gauge_set,
    _metric_histogram_observe,
)

from hyperdjango.telemetry import disable, enable
from hyperdjango.telemetry.metrics import (
    Counter,
    CounterVec,
    Gauge,
    Histogram,
    HistogramVec,
    collect_prometheus_text,
)
from hyperdjango.testkit import check, finish, run_main

THREADS = 24
PER_THREAD = 20_000
#: More than the native shard slot count (COUNT_CELLS = 128).
WIDE_THREADS = 160
WIDE_PER_THREAD = 500


def _run(threads: int, work) -> None:
    barrier = threading.Barrier(threads)

    def body(index: int) -> None:
        barrier.wait()
        work(index)

    started = [
        threading.Thread(target=body, args=(i,), context=contextvars.Context())
        for i in range(threads)
    ]
    for t in started:
        t.start()
    for t in started:
        t.join()


def _scrape() -> str:
    return collect_prometheus_text().decode("utf-8")


def _family(text: str, name: str) -> list[str]:
    return [
        line
        for line in text.splitlines()
        if not line.startswith("#")
        and (
            line.startswith(name + " ")
            or line.startswith(name + "{")
            or line.startswith(name + "_")
        )
    ]


def test_counter_exact() -> None:
    counter = Counter("test_metric_shards_counter_total", "shards")

    def work(_index: int) -> None:
        for _ in range(PER_THREAD):
            counter.inc()

    _run(THREADS, work)
    check(
        "counter: every increment from every thread is counted",
        counter.value() == THREADS * PER_THREAD,
        f"got {counter.value()}, want {THREADS * PER_THREAD}",
    )


def test_counter_vec_existing_series_exact() -> None:
    vec = CounterVec("test_metric_shards_vec_total", "shards", ("backend", "op"))
    labels = ("locmem", "get")
    vec.inc_tuple(labels)

    def work(_index: int) -> None:
        for _ in range(PER_THREAD):
            vec.inc_tuple(labels)

    _run(THREADS, work)
    want = THREADS * PER_THREAD + 1
    check(
        "counter vec: every increment on an existing label set is counted",
        vec.value(labels) == want,
        f"got {vec.value(labels)}, want {want}",
    )


def test_counter_vec_concurrent_creation() -> None:
    """Every thread creates the same 300 label sets in its own order while the
    others read them, driving the table through several doublings."""
    vec = CounterVec("test_metric_shards_create_total", "shards", ("k",))
    keys = [f"k{n}" for n in range(300)]
    rounds = 20

    def work(index: int) -> None:
        order = keys[index % len(keys) :] + keys[: index % len(keys)]
        for _ in range(rounds):
            for key in order:
                vec.inc_tuple((key,))

    _run(THREADS, work)
    wrong = {
        key: vec.value((key,)) for key in keys if vec.value((key,)) != THREADS * rounds
    }
    check(
        "counter vec: each concurrently created label set carries exactly its writes",
        not wrong,
        f"{len(wrong)} wrong, e.g. {list(wrong.items())[:5]}",
    )
    lines = _family(_scrape(), "test_metric_shards_create_total")
    check(
        "counter vec: each label set is exactly one series in the scrape",
        len(lines) == len(keys)
        and len({ln.rpartition(" ")[0] for ln in lines}) == len(keys),
        f"{len(lines)} lines for {len(keys)} label sets",
    )


def test_histogram_exact() -> None:
    hist = Histogram("test_metric_shards_seconds", "shards", buckets=(1.0, 2.0, 4.0))
    # 0.5 → le=1, 1.5 → le=2, 3.0 → le=4, 8.0 → +Inf only. All exact in binary.
    values = (0.5, 1.5, 3.0, 8.0)

    def work(_index: int) -> None:
        for n in range(PER_THREAD):
            hist.observe(values[n & 3])

    _run(THREADS, work)
    each = THREADS * PER_THREAD // 4
    total = THREADS * PER_THREAD
    want_sum = each * sum(values)
    lines = _family(_scrape(), "test_metric_shards_seconds")
    want = [
        f'test_metric_shards_seconds_bucket{{le="1"}} {each}',
        f'test_metric_shards_seconds_bucket{{le="2"}} {2 * each}',
        f'test_metric_shards_seconds_bucket{{le="4"}} {3 * each}',
        f'test_metric_shards_seconds_bucket{{le="+Inf"}} {total}',
        f"test_metric_shards_seconds_sum {int(want_sum)}",
        f"test_metric_shards_seconds_count {total}",
    ]
    check(
        "histogram: buckets, +Inf, sum and count are exact and cumulative",
        lines == want,
        f"got {lines}, want {want}",
    )


def test_histogram_vec_exact_and_ordered() -> None:
    vec = HistogramVec(
        "test_metric_shards_vec_seconds", "shards", ("method",), buckets=(1.0,)
    )
    methods = ("GET", "POST", "PUT")

    def work(index: int) -> None:
        for n in range(PER_THREAD):
            vec.observe_tuple((methods[(index + n) % 3],), 0.5 if n & 1 else 2.0)

    vec.observe_tuple(("GET",), 0.25)
    vec.observe_tuple(("POST",), 0.25)
    vec.observe_tuple(("PUT",), 0.25)
    _run(THREADS, work)
    counts = [
        line
        for line in _family(_scrape(), "test_metric_shards_vec_seconds")
        if "_count" in line
    ]
    per_method = THREADS * PER_THREAD // 3 + 1
    want = [
        f'test_metric_shards_vec_seconds_count{{method="{m}"}} {per_method}'
        for m in methods
    ]
    check(
        "histogram vec: each series counts exactly, listed in first-seen order",
        counts == want,
        f"got {counts}, want {want}",
    )


def test_more_threads_than_shard_slots() -> None:
    counter = Counter("test_metric_shards_wide_total", "shards")
    hist = Histogram("test_metric_shards_wide_seconds", "shards", buckets=(1.0,))

    def work(_index: int) -> None:
        for _ in range(WIDE_PER_THREAD):
            counter.inc()
            hist.observe(0.5)

    _run(WIDE_THREADS, work)
    want = WIDE_THREADS * WIDE_PER_THREAD
    lines = _family(_scrape(), "test_metric_shards_wide_seconds")
    check(
        "threads sharing a counter shard count exactly",
        counter.value() == want,
        f"got {counter.value()}, want {want}",
    )
    check(
        "threads racing to publish a histogram shard count exactly",
        f'test_metric_shards_wide_seconds_bucket{{le="1"}} {want}' in lines
        and f"test_metric_shards_wide_seconds_count {want}" in lines,
        f"got {lines}",
    )


def test_scrape_during_writes_keeps_inf_above_buckets() -> None:
    hist = Histogram("test_metric_shards_live_seconds", "shards", buckets=(1.0,))
    stop = threading.Event()
    bad: list[str] = []

    def writer(_index: int) -> None:
        while not stop.is_set():
            for _ in range(1000):
                hist.observe(0.5)

    writers = [
        threading.Thread(target=writer, args=(i,), context=contextvars.Context())
        for i in range(8)
    ]
    for t in writers:
        t.start()
    try:
        for _ in range(200):
            lines = _family(_scrape(), "test_metric_shards_live_seconds")
            finite = int(lines[0].rpartition(" ")[2])
            inf = int(lines[1].rpartition(" ")[2])
            if inf < finite:
                bad.append(f"le=1 {finite} > +Inf {inf}")
    finally:
        stop.set()
        for t in writers:
            t.join()
    check(
        "every scrape under concurrent writes has +Inf at or above the last bucket",
        not bad,
        f"{len(bad)} torn scrapes, e.g. {bad[:3]}",
    )


def test_gauge_last_writer_wins() -> None:
    gauge = Gauge("test_metric_shards_gauge", "shards")

    def work(index: int) -> None:
        for n in range(1000):
            gauge.set(index * 1000 + n)

    _run(THREADS, work)
    gauge.set(7)
    check(
        "gauge: the last set is the value", gauge.value() == 7, f"got {gauge.value()}"
    )
    gauge.inc(3)
    check(
        "gauge: an add after a set moves it",
        gauge.value() == 10,
        f"got {gauge.value()}",
    )


def _raises(call, kind: type[BaseException]) -> str:
    try:
        call()
    except kind as exc:
        return f"ok: {exc}"
    except BaseException as exc:  # noqa: BLE001 - the type IS the subject
        return f"wrong type {type(exc).__name__}: {exc}"
    return "accepted"


def test_hot_writes_take_arguments_as_before() -> None:
    """The hot writes read their arguments from the vector call now; what a
    caller may pass, and what a wrong value raises, is what PyArg_ParseTuple
    gave (`l` handle, `K` amount, `L` value, `d` observation)."""
    counter = Counter("test_metric_shards_args_total", "shards")
    hist = Histogram("test_metric_shards_args_seconds", "shards", buckets=(1.0,))
    vec = CounterVec("test_metric_shards_args_vec_total", "shards", ("k",))
    gauge = Gauge("test_metric_shards_args_gauge", "shards")

    _metric_counter_inc(counter._handle, True)
    check("a bool amount counts as 1", counter.value() == 1, f"got {counter.value()}")
    _metric_histogram_observe(hist._handle, 2)
    lines = _family(_scrape(), "test_metric_shards_args_seconds")
    check(
        "an int observation is taken as a float",
        "test_metric_shards_args_seconds_sum 2" in lines,
        f"got {lines}",
    )
    _metric_gauge_set(gauge._handle, -5)
    check("a negative gauge value is kept", gauge.value() == -5, f"got {gauge.value()}")
    for name, call, kind in (
        ("too few arguments", lambda: _metric_counter_inc(counter._handle), TypeError),
        (
            "too many arguments",
            lambda: _metric_counter_inc(counter._handle, 1, 2),
            TypeError,
        ),
        ("a str handle", lambda: _metric_counter_inc("0", 1), TypeError),
        (
            "a float amount",
            lambda: _metric_counter_inc(counter._handle, 1.5),
            TypeError,
        ),
        (
            "a str observation",
            lambda: _metric_histogram_observe(hist._handle, "x"),
            TypeError,
        ),
        (
            "a vector with too few arguments",
            lambda: _metric_counter_vec_inc(vec._handle, ("a",)),
            TypeError,
        ),
        ("an unknown handle", lambda: _metric_counter_inc(999_999, 1), ValueError),
        ("a handle past a long", lambda: _metric_counter_inc(2**70, 1), OverflowError),
    ):
        outcome = _raises(call, kind)
        check(f"{name} raises {kind.__name__}", outcome.startswith("ok"), outcome)
    check(
        "a refused write moved nothing",
        counter.value() == 1 and vec.value(("a",)) is None,
        f"counter {counter.value()}, vec {vec.value(('a',))}",
    )


def main() -> bool:
    enable()
    try:
        test_counter_exact()
        test_counter_vec_existing_series_exact()
        test_counter_vec_concurrent_creation()
        test_histogram_exact()
        test_histogram_vec_exact_and_ordered()
        test_more_threads_than_shard_slots()
        test_scrape_during_writes_keeps_inf_above_buckets()
        test_gauge_last_writer_wins()
        test_hot_writes_take_arguments_as_before()
    finally:
        disable()
    return finish()


if __name__ == "__main__":
    run_main(main)
