"""A metric label cannot be chosen by a caller, and a label vector cannot grow
without bound.

Every distinct label combination permanently allocates a key and a metric — a
histogram combination allocates its buckets too — and nothing is ever evicted.
That is fine for a label the application controls and a denial of service for
one a client controls.

The HTTP request metrics took the method verbatim. The telemetry middleware
runs outside routing, so the label was bumped before anything judged the
method, and nothing does judge it: the native router carries an overflow list
for non-standard methods, so an unrecognised token is a 404 rather than a 400.
An unauthenticated loop sending random method tokens grew the resident set
without bound and made the scrape endpoint unusable — roughly 1.3 KB of
exposition per token, ingested by the operator's Prometheus as a new series
each. The first symptom is the monitoring falling over, and the metric that
would diagnose it is the broken one.

Two defences, because they fail differently. The call site interns the label,
so this particular vector is bounded by a nine-entry table. The registry caps
any vector, because it is a platform primitive any subsystem can reach for and
handing it the wrong string should not turn it into an unbounded allocator.

Run: uv run hyper-test metric_cardinality_bound
"""

# hyper-test: unit

from hyperdjango.telemetry import metrics as tel_metrics
from hyperdjango.telemetry.middleware import _METHOD_LABEL, _OTHER_METHOD
from hyperdjango.testkit import check, finish, run_main

# Must match MAX_SERIES_PER_VEC in zig/src/metrics_py.zig.
MAX_SERIES_PER_VEC = 2048

_counter = 0


def unique(prefix: str) -> str:
    """A metric name no other check in this file uses — the registry is
    process-global and never forgets a name."""
    global _counter
    _counter += 1
    return f"{prefix}_{_counter}"


def series_count(text: str, name: str) -> int:
    """How many exposition lines the named metric produced."""
    return sum(
        1
        for line in text.splitlines()
        if line.startswith(name) and not line.startswith("#")
    )


def test_a_nonstandard_method_becomes_one_shared_label() -> None:
    """The interning table, which is what bounds the HTTP vectors."""
    check(
        "the nine RFC methods map to themselves",
        all(_METHOD_LABEL.get(m) == m for m in ("GET", "POST", "DELETE", "OPTIONS")),
    )
    hostile = ("X58B992420056", "PROPFIND", "", "get", "GET ", "\x00", "A" * 512)
    labels = {_METHOD_LABEL.get(m, _OTHER_METHOD) for m in hostile}
    check(
        "every non-standard token folds into ONE label",
        labels == {_OTHER_METHOD},
        f"labels={sorted(labels)} — the caller chooses the series name",
    )


def test_a_counter_vector_stops_allocating_at_the_cap() -> None:
    """The backstop: the registry itself refuses to grow without bound."""
    tel_metrics.enable()
    name = unique("hyperdjango_test_cardinality_counter")
    vec = tel_metrics.CounterVec(name, "cap probe", label_names=("k",))

    over = MAX_SERIES_PER_VEC + 500
    for i in range(over):
        vec.inc_tuple((f"v{i}",))

    text = tel_metrics.collect_prometheus_text().decode()
    count = series_count(text, name)
    check(
        f"{over} distinct labels produce at most the cap, not {over} series",
        count <= MAX_SERIES_PER_VEC + 1,
        f"{count} series — the vector grew without bound",
    )
    check(
        "and the cap actually engaged",
        count < over,
        f"{count} series for {over} labels",
    )


def test_observations_past_the_cap_are_still_counted() -> None:
    """Folding, not dropping: the operator must still see it happening."""
    tel_metrics.enable()
    name = unique("hyperdjango_test_cardinality_overflow")
    vec = tel_metrics.CounterVec(name, "overflow probe", label_names=("k",))

    over = MAX_SERIES_PER_VEC + 300
    for i in range(over):
        vec.inc_tuple((f"v{i}",))

    text = tel_metrics.collect_prometheus_text().decode()
    total = 0.0
    for line in text.splitlines():
        if line.startswith(name) and not line.startswith("#"):
            total += float(line.rsplit(" ", 1)[1])
    check(
        "every observation is still counted somewhere",
        total == float(over),
        f"summed to {total}, expected {over} — observations past the cap were "
        "dropped, so the exposition hides that unexpected labels are arriving",
    )


def test_a_histogram_vector_is_capped_too() -> None:
    """It costs a bucket array per combination, so it overflows first."""
    tel_metrics.enable()
    name = unique("hyperdjango_test_cardinality_hist")
    vec = tel_metrics.HistogramVec(name, "cap probe", label_names=("k",))

    over = MAX_SERIES_PER_VEC + 200
    for i in range(over):
        vec.observe_tuple((f"v{i}",), 0.01)

    text = tel_metrics.collect_prometheus_text().decode()
    distinct = {
        line.split("{", 1)[1].split("}", 1)[0]
        for line in text.splitlines()
        if line.startswith(f"{name}_count{{")
    }
    check(
        f"{over} distinct labels produce at most the cap of histograms",
        len(distinct) <= MAX_SERIES_PER_VEC + 1,
        f"{len(distinct)} histograms — each carries its own bucket array",
    )


def test_a_normal_vector_is_unaffected() -> None:
    """The cap must be invisible to every legitimate use."""
    tel_metrics.enable()
    name = unique("hyperdjango_test_cardinality_normal")
    vec = tel_metrics.CounterVec(name, "normal probe", label_names=("method", "status"))
    for method in ("GET", "POST", "PUT"):
        for status in ("200", "404", "500"):
            vec.inc_tuple((method, status))

    text = tel_metrics.collect_prometheus_text().decode()
    check(
        "nine legitimate combinations produce nine series",
        series_count(text, name) == 9,
        f"{series_count(text, name)} series",
    )


def main() -> bool:
    print("\n── the label the client controls ──")
    test_a_nonstandard_method_becomes_one_shared_label()
    print("\n── the registry backstop ──")
    test_a_counter_vector_stops_allocating_at_the_cap()
    test_observations_past_the_cap_are_still_counted()
    test_a_histogram_vector_is_capped_too()
    print("\n── and ordinary use is unaffected ──")
    test_a_normal_vector_is_unaffected()
    return finish()


if __name__ == "__main__":
    run_main(main)
