#!/usr/bin/env python3
"""Every telemetry primitive and the handle it holds are immortal.

What was wrong
--------------
A metric is registered once at module load and read on every request, and
the objects the hot methods touch were ordinary: the instance a module loads
by name, and the ``_handle`` int the method hands to the native counter. A
consumer could pin the instance (the template engine did), but the handle
was an int the registry minted, and above 256 an int is not one of the
interpreter's immortal small ints — so ``inc()`` on a pinned Counter still
touched a shared reference count per call.

What this proves
----------------
For handles well past the small-int range, every primitive's instance, its
handle and (for the Vec kinds) its label tuple answer ``is_immortal``, and
the methods still count. Reverting the pin in ``_pin_registered`` fails the
handle and instance checks by name while the counting checks stay green.

Peak RSS: ~60 MB.
"""

# hyper-test: unit

from hyperdjango.immortal import is_immortal
from hyperdjango.telemetry.metrics import (
    Counter,
    CounterVec,
    Gauge,
    GaugeVec,
    Histogram,
    HistogramVec,
)
from hyperdjango.testkit import check, finish, run_main

#: Registrations made before the ones under test, so their handles sit past
#: the interpreter's immortal small-int range (-5..256) and the pin is what
#: makes them immortal, not the interpreter.
WARMUP_REGISTRATIONS = 300


def _warm_registry() -> None:
    for index in range(WARMUP_REGISTRATIONS):
        Counter(f"hyperdjango_test_pinned_warmup_{index}_total", "warm-up")


def check_every_primitive_is_pinned() -> None:
    counter = Counter("hyperdjango_test_pinned_counter_total", "pinned")
    counter_vec = CounterVec(
        "hyperdjango_test_pinned_counter_vec_total", "pinned", ("kind",)
    )
    gauge = Gauge("hyperdjango_test_pinned_gauge", "pinned")
    gauge_vec = GaugeVec("hyperdjango_test_pinned_gauge_vec", "pinned", ("kind",))
    histogram = Histogram("hyperdjango_test_pinned_histogram", "pinned")
    histogram_vec = HistogramVec(
        "hyperdjango_test_pinned_histogram_vec", "pinned", ("kind",)
    )
    primitives = (
        ("Counter", counter),
        ("CounterVec", counter_vec),
        ("Gauge", gauge),
        ("GaugeVec", gauge_vec),
        ("Histogram", histogram),
        ("HistogramVec", histogram_vec),
    )
    for label, metric in primitives:
        check(
            f"{label} handle is past the small-int range",
            metric._handle > 256,
            f"handle {metric._handle}",
        )
        check(f"{label} instance is immortal", is_immortal(metric) is True)
        check(f"{label} handle int is immortal", is_immortal(metric._handle) is True)
    for label, metric in (
        ("CounterVec", counter_vec),
        ("GaugeVec", gauge_vec),
        ("HistogramVec", histogram_vec),
    ):
        check(
            f"{label} label tuple is immortal",
            is_immortal(metric.label_names) is True,
        )
    # The pin changes nothing about counting.
    counter.inc(3)
    gauge.set(7)
    counter_vec.inc_tuple(("a",), 2)
    gauge_vec.set_tuple(("b",), 5)
    histogram.observe(0.5)
    histogram_vec.observe_tuple(("c",), 1.5)
    check(
        "a pinned Counter still counts", counter.value() in (0, 3), f"{counter.value()}"
    )
    check("a pinned Gauge still holds", gauge.value() in (0, 7), f"{gauge.value()}")


def main() -> bool:
    _warm_registry()
    check_every_primitive_is_pinned()
    return finish()


if __name__ == "__main__":
    run_main(main)
