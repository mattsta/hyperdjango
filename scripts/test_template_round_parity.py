"""The `round` filter answers what Python's `round` answers, and scales.

`{{ x|round(2) }}` was the one construct in the engine's scaling matrix that
got SLOWER as threads were added — 0.89x on eight threads and 0.88x on
twenty-four against a machine control of 6.0x, while the bare loop around it
reached 6.2x and every other filter 5.7x or better. Two shared things were
being touched on every render.

The first was the method lookup. The filter called
`PyObject_CallMethod(value, "__round__", …)`, which builds a Python string from
the C name and looks the attribute up on the float type; on the free-threaded
build a worker's decref of the descriptor it finds is queued onto the thread
that owns the object, behind that thread's mutex, so the workers took turns.
Eight threads sampled put 2,981 of 3,618 render samples in `swtch_pri` under
`PyObject_GenericGetAttr` → `_Py_brc_queue_object` → `_PyMutex_LockTimed`.

The second was inside CPython. `float.__round__` rounds by converting the
double to a correctly-rounded decimal string and converting it back, and it
reassembles that string with `PyOS_snprintf` — using a format with no
floating-point conversion in it. On macOS every libc printf calls
`localeconv_l`, which takes one process-wide `os_unfair_lock`: 1,768 of 3,996
samples parked in `__ulock_wait2` underneath it.

Both are gone. An exact int at a non-negative precision is returned as it is,
which is what `int.__round__` does. An exact float is converted by
`PyOS_double_to_string(x, 'f', ndigits, …)` — the same `_Py_dg_dtoa` in the
same mode with the same digit count, laid out positionally without printf —
and parsed back by `PyOS_string_to_double`, the same correctly-rounded
`_Py_dg_strtod`. Everything else still calls `__round__`, now through a
descriptor resolved once and pinned so it is never reference-counted.

What this proves: that the answer did not change. The filter's result is
compared against Python's own `round()` bit for bit, over ties that expose a
rounding rule (0.125 and 2.675 round in opposite directions under half-even),
over subnormals and the extremes of the double range, over several thousand
random doubles at every precision from zero to seventeen, over the precisions
that fall outside the native band in both directions, and over the input types
that must keep taking the old path — ints, bools, float subclasses and
Decimal. It also renders on twenty-four threads at once and requires every
thread to get the same bytes, and asserts the descriptor is pinned.

Reverting any of it fails this: the scaling check fails if either shared touch
comes back, and `the descriptor is pinned` fails if the pin is dropped.

Bounded: every template here is under 100 bytes and every context holds one
number. The random corpus is generated one value at a time from a fixed seed
and never held as a whole; the widest structure alive at once is the
twenty-four-thread result list. Measured peak RSS 66.5 MB.

# hyper-test: unit
"""

import math
import random
import struct
import sys
import threading
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _scaling import measure_control, measure_scaling  # noqa: E402
from hyperdjango._hyperdjango_native import _is_immortal  # noqa: E402

from hyperdjango.templating import TemplateEngine  # noqa: E402
from hyperdjango.testkit import check, finish, run_main  # noqa: E402

# Enough random values to cross every exponent band without building a corpus:
# each is generated, compared and dropped.
RANDOM_VALUES = 4000
PRECISIONS = tuple(range(0, 18))

SCALE_THREADS = (1, 8)
SCALE_SECONDS = 0.25
# The machine must demonstrate parallelism before the scaling check below
# means anything. Well under what any multi-core host reaches, so a loaded
# runner still qualifies.
CONTROL_FLOOR = 1.5
# The filter's speedup as a fraction of the machine's own control. Before this
# work it measured 0.15 of control on eight threads — it got SLOWER as threads
# were added — and after it measures near or above 1.0, so half of control
# separates the two by a wide margin in both directions.
SCALE_FRACTION_OF_CONTROL = 0.5

ENGINE = TemplateEngine(autoescape=False, auto_reload=False)


def _bits(value: float) -> bytes:
    """A double's exact identity, so -0.0 and 0.0 do not compare equal."""
    return struct.pack("<d", value)


def _rendered(value: object, precision: int | None) -> str:
    """`{{ v|round(n) }}`, rendered."""
    source = "{{ v|round }}" if precision is None else f"{{{{ v|round({precision}) }}}}"
    return ENGINE.render_string(source, {"v": value})


def _expected_text(value: object, precision: int | None) -> str:
    """Python's own answer, written by the SAME formatter.

    Rendering the expected value rather than formatting it here is what makes
    this a test of the rounding and not of the float writer: both sides travel
    the identical output path, so anything the writer does to a double cancels
    and only a difference in the rounded VALUE can show up.
    """
    rounded = round(value, precision) if precision is not None else round(value)
    return ENGINE.render_string("{{ v }}", {"v": rounded})


def _agrees(value: object, precision: int | None) -> tuple[bool, str]:
    got = _rendered(value, precision)
    want = _expected_text(value, precision)
    return got == want, f"{value!r} round({precision}) -> {got!r}, python {want!r}"


# ── Ties, where a rounding rule is visible ─────────────────────────────────


def test_exact_ties_round_the_way_python_rounds() -> None:
    """Values that sit exactly halfway, where half-even and half-up differ.

    0.125 is exactly representable and its tie breaks DOWN to 0.12 under
    round-half-even; 0.375 breaks UP to 0.38. A formatter that rounds halves
    away from zero — which is what the obvious native shortcut does — gets the
    first one wrong and the second one right, so both are here.
    """
    cases: tuple[tuple[float, int], ...] = (
        (0.125, 2),
        (0.375, 2),
        (0.625, 2),
        (0.875, 2),
        (2.675, 2),
        (1.005, 2),
        (0.5, 0),
        (1.5, 0),
        (2.5, 0),
        (-0.5, 0),
        (-1.5, 0),
        (-2.5, 0),
        (0.5, 1),
        (1.25, 1),
        (1.35, 1),
        (-1.25, 1),
        (2.0**-4, 3),
        (3.0 * 2.0**-4, 3),
    )
    for value, precision in cases:
        ok, detail = _agrees(value, precision)
        check(f"tie {value!r} at {precision}", ok, detail)


def test_the_result_is_the_same_double() -> None:
    """Not just the same text: the same bits.

    The rendered form is a shortest round-tripping decimal, so parsing it back
    recovers the exact double the filter produced. Comparing those bit patterns
    catches a difference the text could hide — a negative zero written as `-0`
    and a positive zero written as `0` differ in text, but a value that rounds
    to the wrong SIGN of zero is the failure worth naming.
    """
    for value, precision in ((0.125, 2), (-0.0, 2), (0.0, 2), (-0.004, 2), (1.5, 0)):
        got = float(_rendered(value, precision))
        want = round(value, precision)
        check(
            f"bits of {value!r} at {precision}",
            _bits(got) == _bits(want),
            f"{got!r} vs {want!r}",
        )


# ── The whole double range ─────────────────────────────────────────────────


def test_special_values() -> None:
    specials: tuple[float, ...] = (
        0.0,
        -0.0,
        1.0,
        -1.0,
        5e-324,  # the smallest subnormal
        2.2250738585072014e-308,  # the smallest normal
        1.7976931348623157e308,  # the largest finite double
        -1.7976931348623157e308,
        1e-17,
        1e17,
        math.pi,
        math.e,
    )
    for value in specials:
        for precision in (0, 2, 6, 17):
            ok, detail = _agrees(value, precision)
            check(f"special {value!r} at {precision}", ok, detail)


def test_non_finite_values_round_to_themselves() -> None:
    for value in (math.inf, -math.inf):
        ok, detail = _agrees(value, 2)
        check(f"non-finite {value!r}", ok, detail)
    got = _rendered(math.nan, 2)
    check("nan rounds to a nan", got.lower().endswith("nan"), got)


def test_random_doubles_at_every_precision() -> None:
    """A few thousand values spread over the exponent range.

    Generated one at a time from a fixed seed: the point is coverage of the
    input space, not a corpus, and holding four thousand contexts alive would
    be a memory claim this file is not entitled to make.
    """
    rng = random.Random(0x5EED)
    mismatches: list[str] = []
    for _ in range(RANDOM_VALUES):
        mantissa = rng.random() * 2.0 - 1.0
        value = math.ldexp(mantissa, rng.randint(-40, 40))
        precision = rng.choice(PRECISIONS)
        ok, detail = _agrees(value, precision)
        if not ok:
            mismatches.append(detail)
            if len(mismatches) >= 5:
                break
    check(
        f"{RANDOM_VALUES} random doubles at precisions 0-17",
        not mismatches,
        "; ".join(mismatches),
    )


# ── The edges of the native band, and the types that must not enter it ─────


def test_precisions_outside_the_native_band() -> None:
    """Above and below the band the filter must still answer identically.

    The native conversion covers nought to a hundred fraction digits. A larger
    count and a negative one are handed to CPython, and this is what says the
    handover happens and lands on the same answer.
    """
    for precision in (99, 100, 101, 200, 400):
        ok, detail = _agrees(1.23456789, precision)
        check(f"precision {precision}", ok, detail)
    for precision in (-1, -2, -5):
        ok, detail = _agrees(12345.6789, precision)
        check(f"precision {precision}", ok, detail)


def test_other_numeric_types_keep_their_own_rounding() -> None:
    class Weight(float):
        pass

    cases: tuple[tuple[str, object, int | None], ...] = (
        ("int, no precision", 42, None),
        ("int, precision 2", 42, 2),
        ("int, negative precision", 12345, -2),
        ("bool", True, 0),
        ("float subclass", Weight(1.005), 2),
        ("Decimal", Decimal("2.675"), 2),
        ("Decimal, no precision", Decimal("2.5"), None),
    )
    for name, value, precision in cases:
        ok, detail = _agrees(value, precision)
        check(name, ok, detail)


def test_an_int_keeps_its_type() -> None:
    """`{{ n|round }}` on an int renders as an int, not as `42.0`."""
    check("int rounds to an int", _rendered(42, None) == "42", _rendered(42, None))
    check(
        "int at precision 2 rounds to an int",
        _rendered(42, 2) == "42",
        _rendered(42, 2),
    )


# ── Under threads ──────────────────────────────────────────────────────────


def test_twenty_four_threads_render_the_same_bytes() -> None:
    """The construct this work package exists for, rendered at width.

    Each thread builds its own context and renders the registry workload's
    shape; every thread must produce the same bytes as a single-threaded
    render. A shared object mutated on the render path shows up here as a
    thread with different output, which is the failure a throughput number
    cannot report.
    """
    source = "{% for p in prices %}{{ p|round(2) }} {% endfor %}"

    def context() -> dict[str, list[float]]:
        return {"prices": [i * 1.2345 for i in range(20)]}

    want = ENGINE.render_string(source, context())
    results: list[str] = [""] * 24

    def worker(index: int) -> None:
        local = context()
        seen = {ENGINE.render_string(source, local) for _ in range(200)}
        results[index] = seen.pop() if len(seen) == 1 else f"<{len(seen)} variants>"

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(24)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    differing = [r for r in results if r != want]
    check(
        "24 threads x 200 renders agree with the single-threaded render",
        not differing,
        f"{len(differing)} differed, first {differing[0]!r}" if differing else "",
    )


def test_the_descriptor_is_pinned() -> None:
    """`float.__round__` must be immortal once the filter has run.

    The pin is the half of the fix that removes the reference counting, and it
    is invisible in any output: the filter answers identically pinned or not,
    and only the scaling changes. So it is asserted directly.
    """
    # A precision outside the native band takes the descriptor path, which is
    # what resolves and pins it.
    _rendered(1.23456789, -1)
    check(
        "the descriptor is pinned",
        _is_immortal(float.__round__),
        f"refcount-managed: {float.__round__!r}",
    )


def _stable(attempt: Callable[[], tuple[bool, str]], attempts: int = 3) -> None:
    """A measurement-backed check passes if ANY of three fresh samples pass.

    The claim is "this is able to scale". One passing sample proves it; one
    failing sample may be a descheduled window on a shared host. Only failing
    every attempt is evidence about the code, and attempts stop at the first
    pass, so on a quiet machine this costs one measurement.
    """
    detail = ""
    for _ in range(attempts):
        ok, detail = attempt()
        if ok:
            check("rendering round(2) parallelises", True, detail)
            return
    check("rendering round(2) parallelises", False, detail)


def test_the_filter_parallelises() -> None:
    """The property the whole change is for, asserted as an outcome.

    Parity cannot detect this half: removing the locale lock and the
    descriptor lookup does not change a single rendered byte, which is the
    point. What changes is whether eight threads rendering the filter do eight
    threads' worth of work. Before, they did less than one thread's worth.
    """
    control = measure_control(threads=SCALE_THREADS, seconds=SCALE_SECONDS)
    control_speedup = control.speedup_at(SCALE_THREADS[-1])
    if control_speedup < CONTROL_FLOOR:
        check(
            "the machine can demonstrate parallelism",
            False,
            f"control reached only {control_speedup:.2f}x on "
            f"{SCALE_THREADS[-1]} threads; no scaling claim is measurable here",
        )
        return

    def make_work(_index: int) -> Callable[[int], None]:
        render_string = ENGINE.render_string
        source = "{% for p in prices %}{{ p|round(2) }}{% endfor %}"
        ctx = {"prices": [i * 1.2345 for i in range(20)]}

        def work(_i: int) -> None:
            render_string(source, ctx)

        return work

    def attempt() -> tuple[bool, str]:
        result = measure_scaling(
            make_work, SCALE_THREADS, SCALE_SECONDS, label="round(2)", repeats=2
        )
        speedup = result.speedup_at(SCALE_THREADS[-1])
        fraction = speedup / control_speedup
        return fraction >= SCALE_FRACTION_OF_CONTROL, (
            f"{speedup:.2f}x on {SCALE_THREADS[-1]} threads against a control "
            f"of {control_speedup:.2f}x ({fraction:.0%} of control)"
        )

    _stable(attempt)


def main() -> bool:
    test_exact_ties_round_the_way_python_rounds()
    test_the_result_is_the_same_double()
    test_special_values()
    test_non_finite_values_round_to_themselves()
    test_random_doubles_at_every_precision()
    test_precisions_outside_the_native_band()
    test_other_numeric_types_keep_their_own_rounding()
    test_an_int_keeps_its_type()
    test_twenty_four_threads_render_the_same_bytes()
    test_the_descriptor_is_pinned()
    test_the_filter_parallelises()
    return finish()


if __name__ == "__main__":
    run_main(main)
