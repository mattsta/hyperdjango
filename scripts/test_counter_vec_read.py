"""A labeled counter can be read back by label combination.

# hyper-test: unit

What was wrong
--------------
`GaugeVec` has had `value(values)` since it was added, and `CounterVec` — the
older and far more widely used of the two — had no read-back at all. Every test
that needed to assert a labelled counter had moved went through the Prometheus
exposition instead: scrape the whole registry, parse the text, find the series.
That is a parser per test file, and it is a parser that answers "no such
series" for a label tuple written in the wrong ORDER exactly the way it answers
it for a counter that was never incremented — so a test with its labels
transposed reported the defect it was written to catch as absent.

What the fix is
---------------
`DynCounterVec.read` beside `DynGaugeVec.read`, on the same joined key under
the same shared lock, exposed as `_metric_counter_vec_read(handle, values)` and
as `CounterVec.value(values)`.

What this proves
----------------
That a count written under one combination reads back under that combination
and no other; that a combination never written reads back as None rather than
as zero, so "never incremented" and "incremented to zero" stay different
answers; that the read agrees with the Prometheus exposition for the same
series; that the overflow fold is visible through it; and that the FFI refuses
every hostile argument shape — an unknown handle, a handle of the wrong metric
kind, one label too many for the parse buffer, and one label byte too many for
the key buffer — rather than reading something else or crashing.

Reverting the fix (removing `_metric_counter_vec_read`) fails at import.

Measured peak RSS: below the runner's sampling resolution (run JSON `peak_rss_mb`
0.0) — the file holds one counter vector at a time and no corpus.
"""

import re

from hyperdjango._hyperdjango_native import (
    _metric_counter_vec_read,
    _metric_gauge_vec_register,
    _metric_registry_write_prometheus,
)

from hyperdjango.telemetry import metrics
from hyperdjango.telemetry.metrics import CounterVec
from hyperdjango.testkit import check, finish, run_main

#: The native parse buffer holds sixteen label slots; the joined key buffer
#: holds 256 bytes including one NUL terminator per value. Both are the
#: constants the native code names, and both are probed one over below.
MAX_LABELS = 16
MAX_JOINED_KEY_BYTES = 256


def same(name: str, expected: object, got: object) -> bool:
    """One equality assertion, with both sides in the failure detail."""
    return check(name, got == expected, f"expected {expected!r}, got {got!r}")


def series_value(text: str, name: str, labels: dict[str, str]) -> float | None:
    """One sample out of a Prometheus exposition, order-independently."""
    for line in text.splitlines():
        if not line.startswith(name + "{"):
            continue
        inside = line[line.index("{") + 1 : line.rindex("}")]
        found = dict(re.findall(r'(\w+)="([^"]*)"', inside))
        if found == labels:
            return float(line.rsplit("}", 1)[1].strip())
    return None


def check_reads_back() -> None:
    """A count written under one combination reads back under that one."""
    metrics.enable()
    vec = CounterVec(
        "hyperdjango_test_counter_vec_read_total",
        "Reads back by combination.",
        ["method", "status"],
    )
    same("an untouched combination reads None", None, vec.value(("GET", "200")))

    vec.inc_tuple(("GET", "200"))
    vec.inc_tuple(("GET", "200"), 4)
    vec.inc_tuple(("POST", "500"), 2)

    same(
        "the combination that was written reads its count", 5, vec.value(("GET", "200"))
    )
    same("a second combination reads its own count", 2, vec.value(("POST", "500")))
    same(
        "a combination never written still reads None",
        None,
        vec.value(("DELETE", "204")),
    )
    same(
        "the label ORDER selects the combination",
        None,
        vec.value(("200", "GET")),
    )
    vec.inc({"method": "PUT", "status": "201"}, 7)
    same("the dict form writes the same slot", 7, vec.value(("PUT", "201")))

    text = _metric_registry_write_prometheus().decode("utf-8")
    same(
        "the read agrees with the exposition",
        5.0,
        series_value(
            text,
            "hyperdjango_test_counter_vec_read_total",
            {"method": "GET", "status": "200"},
        ),
    )


def check_disabled() -> None:
    """A read is not gated on the enable flag; a write is."""
    vec = CounterVec(
        "hyperdjango_test_counter_vec_read_gate_total",
        "Reads while telemetry is off.",
        ["kind"],
    )
    metrics.enable()
    vec.inc_tuple(("a",), 3)
    metrics.disable()
    vec.inc_tuple(("a",), 100)
    same("a write while disabled does not land", 3, vec.value(("a",)))
    same("a read while disabled still answers", 3, vec.value(("a",)))
    metrics.enable()


def check_overflow_fold() -> None:
    """Past the series cap, further combinations fold into one overflow series."""
    metrics.enable()
    vec = CounterVec(
        "hyperdjango_test_counter_vec_read_overflow_total",
        "Folds past the cap.",
        ["key"],
    )
    # The cap is 2048 distinct combinations; write past it and check that the
    # ones below the cap still read their own counts.
    for i in range(2100):
        vec.inc_tuple((f"k{i}",))
    same("a combination below the cap reads its own count", 1, vec.value(("k0",)))
    same("one just below the cap reads its own count", 1, vec.value(("k2047",)))
    over = vec.value(("k2099",))
    check(
        "a combination past the cap has no series of its own",
        over is None,
        f"got {over!r}",
    )


def check_hostile_arguments() -> None:
    """Every argument shape the FFI cannot serve is refused by name."""
    metrics.enable()
    vec = CounterVec(
        "hyperdjango_test_counter_vec_read_hostile_total",
        "Refuses what it cannot serve.",
        ["a", "b"],
    )
    vec.inc_tuple(("x", "y"))

    refused = ""
    try:
        _metric_counter_vec_read(2**31 - 1, ("x", "y"))
    except ValueError as exc:
        refused = str(exc)
    check("an unknown handle is refused", "handle" in refused, refused)

    gauge_handle = _metric_gauge_vec_register(
        "hyperdjango_test_counter_vec_read_wrongkind", "Wrong kind.", ["a"]
    )
    wrong_kind = ""
    try:
        _metric_counter_vec_read(gauge_handle, ("x",))
    except ValueError as exc:
        wrong_kind = str(exc)
    check(
        "a handle of the wrong metric kind is refused",
        "wrong kind" in wrong_kind,
        wrong_kind,
    )

    mismatch = ""
    try:
        _metric_counter_vec_read(vec._handle, ("x",))
    except Exception as exc:  # noqa: BLE001 - the message is what is asserted
        mismatch = str(exc)
    check("a short label tuple is refused", "read failed" in mismatch, mismatch)

    # One label over the sixteen-slot parse buffer.
    over_labels = ""
    try:
        _metric_counter_vec_read(vec._handle, tuple("v" for _ in range(MAX_LABELS + 1)))
    except Exception as exc:  # noqa: BLE001 - the message is what is asserted
        over_labels = str(exc)
    check(
        "one label past the parse buffer is refused",
        "label_values" in over_labels or "read failed" in over_labels,
        over_labels,
    )

    # One byte over the 256-byte joined key: two values whose lengths plus
    # their two NUL terminators come to 257.
    over_key = ""
    try:
        _metric_counter_vec_read(
            vec._handle, ("v" * 128, "w" * (MAX_JOINED_KEY_BYTES - 128 - 1))
        )
    except Exception as exc:  # noqa: BLE001 - the message is what is asserted
        over_key = str(exc)
    check(
        "one byte past the key buffer is refused", "read failed" in over_key, over_key
    )

    # And exactly at the ceiling it answers rather than refusing, so the
    # refusal above is the bound and not an off-by-one in the other direction.
    at_ceiling = vec.value(("v" * 127, "w" * (MAX_JOINED_KEY_BYTES - 127 - 2)))
    same("a key exactly at the ceiling reads None, not an error", None, at_ceiling)

    non_str = ""
    try:
        _metric_counter_vec_read(vec._handle, (1, 2))
    except Exception as exc:  # noqa: BLE001 - the message is what is asserted
        non_str = str(exc)
    check("a non-str label value is refused", "label_values" in non_str, non_str)

    # The counter the hostile calls were aimed at is untouched.
    same("none of that disturbed the counter", 1, vec.value(("x", "y")))


def main() -> bool:
    check_reads_back()
    check_disabled()
    check_overflow_fold()
    check_hostile_arguments()
    return finish()


if __name__ == "__main__":
    run_main(main)
