"""
A labelled gauge is a real metric type in the native registry.

# hyper-test: unit

What was wrong
--------------
The native metric registry grew counter and histogram vectors and no gauge
vector. A gauge was written to the Prometheus exposition from its bare
registered name — one `# TYPE <name> gauge` line followed by one `<name>
<value>` sample — so a dimension that needed a labelled gauge had nowhere to
put the label. Folding it into the name would have emitted a second `# TYPE`
line for the same family, which Prometheus rejects, failing the whole scrape.

The workaround was a family of separately-registered gauges whose member NAME
carried the value: seven `hyperdjango_pool_waiters_<alias>` series instead of
one `hyperdjango_pool_waiters{pool="<alias>"}`. That made the ordinary
questions unaskable — `max by (pool) (hyperdjango_pool_waiters)` matched
nothing, a new alias appeared as a new metric rather than a new series, and
every dashboard had to be edited when a replica was added.

What this proves
----------------
* A `GaugeVec` emits exactly ONE `# TYPE` and ONE `# HELP` line for the whole
  family, however many label combinations it holds — the property whose
  absence was the reason the family shape existed.
* Each combination is a separate labelled sample carrying its own value, and
  setting one does not disturb another.
* `set` overwrites rather than accumulates, and a gauge vector holds negative
  values (a gauge is signed; a counter is not).
* Multiple labels round-trip in registration order.
* A combination never set is absent from the scrape rather than present as
  zero, so "this pool has no waiters" and "this pool does not exist" stay
  distinguishable.
* The pool gauges are the vector, under a `pool` label, and the module-global
  pool reports as `pool="default"` — not as an unlabelled series.
* Nothing is recorded while telemetry is disabled.

Reverting the gauge-vector arm in `writeEntry` (or the `GaugeVec` facade)
makes the exposition checks fail: the family either disappears from the
scrape or comes back as one unlabelled sample.
"""

from hyperdjango.database import _POOL_GAUGES, DEFAULT_POOL_ALIAS, _publish_pool_stats
from hyperdjango.telemetry import disable, enable
from hyperdjango.telemetry.metrics import GaugeVec, collect_prometheus_text
from hyperdjango.testkit import check, finish, run_main


def _scrape() -> str:
    return collect_prometheus_text().decode("utf-8")


def _type_lines(text: str, name: str) -> list[str]:
    return [ln for ln in text.splitlines() if ln.startswith(f"# TYPE {name} ")]


def _help_lines(text: str, name: str) -> list[str]:
    return [ln for ln in text.splitlines() if ln.startswith(f"# HELP {name} ")]


def _samples(text: str, name: str) -> dict[str, float]:
    """Labelled samples of one family: `{k="v",...}` to value."""
    out: dict[str, float] = {}
    for line in text.splitlines():
        if line.startswith("#") or not line.startswith(name):
            continue
        head, _, value_str = line.rpartition(" ")
        if not head.startswith(name + "{") or not head.endswith("}"):
            continue
        out[head[len(name) :]] = float(value_str)
    return out


def _unlabelled(text: str, name: str) -> bool:
    return any(line.startswith(name + " ") for line in text.splitlines())


def test_one_type_line_many_samples() -> None:
    vec = GaugeVec(
        "test_gauge_vec_pool_waiters",
        "Waiters per pool.",
        ("pool",),
    )
    vec.set({"pool": "default"}, 4)
    vec.set({"pool": "replica"}, 11)
    vec.set_tuple(("analytics",), 0)

    text = _scrape()
    name = "test_gauge_vec_pool_waiters"
    check(
        "the family declares its type exactly once",
        _type_lines(text, name) == ["# TYPE test_gauge_vec_pool_waiters gauge"],
        f"got {_type_lines(text, name)}",
    )
    check(
        "the family declares its help exactly once",
        len(_help_lines(text, name)) == 1,
        f"got {_help_lines(text, name)}",
    )
    samples = _samples(text, name)
    check(
        "every combination set is its own labelled sample",
        samples
        == {
            '{pool="default"}': 4.0,
            '{pool="replica"}': 11.0,
            '{pool="analytics"}': 0.0,
        },
        f"got {samples}",
    )
    check(
        "a labelled family emits no unlabelled sample",
        not _unlabelled(text, name),
    )


def test_set_overwrites_and_isolates() -> None:
    vec = GaugeVec("test_gauge_vec_depth", "Depth.", ("queue",))
    vec.set_tuple(("a",), 5)
    vec.set_tuple(("b",), 9)
    vec.set_tuple(("a",), 2)
    check(
        "set overwrites rather than accumulating",
        vec.value(("a",)) == 2,
        f"got {vec.value(('a',))}",
    )
    check(
        "setting one combination leaves the others alone",
        vec.value(("b",)) == 9,
        f"got {vec.value(('b',))}",
    )
    vec.set_tuple(("a",), -3)
    check(
        "a gauge vector holds a negative value",
        vec.value(("a",)) == -3,
        f"got {vec.value(('a',))}",
    )
    check(
        "a combination never set reads as absent, not as zero",
        vec.value(("never",)) is None,
    )
    text = _scrape()
    check(
        "an unset combination is absent from the scrape",
        '{queue="never"}' not in _samples(text, "test_gauge_vec_depth"),
    )


def test_multiple_labels_round_trip() -> None:
    vec = GaugeVec("test_gauge_vec_two", "Two labels.", ("pool", "role"))
    vec.set({"pool": "main", "role": "writer"}, 7)
    vec.set({"role": "reader", "pool": "main"}, 8)
    text = _scrape()
    samples = _samples(text, "test_gauge_vec_two")
    check(
        "labels are emitted in registration order with their own values",
        samples
        == {
            '{pool="main",role="writer"}': 7.0,
            '{pool="main",role="reader"}': 8.0,
        },
        f"got {samples}",
    )
    check(
        "a dict in any order resolves to the declared order",
        vec.value(("main", "reader")) == 8,
        f"got {vec.value(('main', 'reader'))}",
    )


def test_pool_gauges_are_labelled() -> None:
    _publish_pool_stats(
        DEFAULT_POOL_ALIAS,
        {
            "total": 32,
            "in_use": 5,
            "available": 27,
            "waiters": 0,
            "max_waiters": 2,
            "acquire_count": 400,
            "timeout_count": 0,
        },
    )
    _publish_pool_stats(
        "replica",
        {
            "total": 8,
            "in_use": 8,
            "available": 0,
            "waiters": 3,
            "max_waiters": 6,
            "acquire_count": 90,
            "timeout_count": 1,
        },
    )
    text = _scrape()
    for name in ("hyperdjango_pool_total_connections", "hyperdjango_pool_waiters"):
        check(
            f"{name} declares its type exactly once",
            len(_type_lines(text, name)) == 1,
            f"got {_type_lines(text, name)}",
        )
        check(
            f"{name} emits no unlabelled sample",
            not _unlabelled(text, name),
        )
    check(
        "the default pool reports under pool=default, not under a bare name",
        _samples(text, "hyperdjango_pool_total_connections").get('{pool="default"}')
        == 32.0,
        f"got {_samples(text, 'hyperdjango_pool_total_connections')}",
    )
    check(
        "a second pool's waiters are its own, in the same family",
        _samples(text, "hyperdjango_pool_waiters")
        == {'{pool="default"}': 0.0, '{pool="replica"}': 3.0},
        f"got {_samples(text, 'hyperdjango_pool_waiters')}",
    )
    check(
        "every pool reading publishes under both aliases",
        all(
            set(_samples(text, g.name)) == {'{pool="default"}', '{pool="replica"}'}
            for g in _POOL_GAUGES.values()
        ),
    )


def test_zero_cost_when_disabled() -> None:
    vec = GaugeVec("test_gauge_vec_disabled", "Off.", ("k",))
    vec.set_tuple(("x",), 1)
    disable()
    try:
        vec.set_tuple(("x",), 99)
        vec.set_tuple(("y",), 5)
        check(
            "a set while disabled does not change the value",
            vec.value(("x",)) == 1,
            f"got {vec.value(('x',))}",
        )
        check(
            "a set while disabled does not create the series",
            vec.value(("y",)) is None,
        )
    finally:
        enable()


def main() -> bool:
    enable()
    try:
        test_one_type_line_many_samples()
        test_set_overwrites_and_isolates()
        test_multiple_labels_round_trip()
        test_pool_gauges_are_labelled()
        test_zero_cost_when_disabled()
    finally:
        disable()
    return finish()


if __name__ == "__main__":
    run_main(main)
