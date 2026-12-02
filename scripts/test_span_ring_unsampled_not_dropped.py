"""The span ring's drop counter counts loss, not the sampler's decision.

# hyper-test: unit

Run: uv run hyper-test span_ring_unsampled_not_dropped
     uv run hyper-test span_ring_unsampled_not_dropped --build=debug

What was wrong
--------------
``span_ring.start()`` returns the same sentinel handle for two different
things: a span the SAMPLER declined, and a span the ring had no free slot for.
It also counted them in the same place. ``dropped_count`` — the number
``_span_dropped_count()`` reports, the one an operator watches to decide
whether ``TELEMETRY_SPAN_RING_CAPACITY`` is too small — was incremented on
both paths.

At the shipped default sample ratio of 1 %, that makes the number 99 %
sampling. It is already enormous on a perfectly healthy process and it barely
moves when the ring actually begins to overflow, so the one question it exists
to answer cannot be asked of it. The Python facade had worked this out
(``telemetry/health.py`` counts ``reason="ring_full"`` only when it knows the
span was sampled) and the native counter had not, so the two disagreed about
what a drop is.

Not counting the unsampled path also takes an atomic read-modify-write on a
process-wide counter off that path, which at the default ratio is the
production hot path.

What this proves
----------------
* **A declined span is counted nowhere.** Ten thousand unsampled starts move
  ``_span_dropped_count()`` by exactly zero, while the ring stays operational
  and every one of them answers with the sentinel handle. Both halves matter:
  a counter that stopped moving because the calls stopped happening would
  pass the first check alone.
* **A lost span is still counted exactly.** The ring is filled without
  draining and then overrun by a known number of sampled starts; the counter
  moves by exactly the number of sentinel handles that came back, and no more.
  That is the assertion the old code could not make, because the same counter
  was being moved by the sampling decision at the same time.
* **The two mixed.** A run that interleaves declined and sampled starts past
  the ring's capacity moves the counter by the overflow count alone.
* **The counter survives a reset and a drain** at zero when nothing was lost,
  so "0 drops" means what it says after the ring has been used.

Reverting the fix fails this: put the ``dropped_count`` bump back on the
unsampled branch and the first group fails on the first check, and the
exact-overflow checks fail with it because the declined spans are counted in
with the lost ones.

Measured peak RSS: 64 MB (one interpreter, the 6 MB span ring, no server).
"""

from hyperdjango._hyperdjango_native import (
    _span_drain,
    _span_dropped_count,
    _span_end,
    _span_is_operational,
    _span_reset_for_tests,
    _span_start,
)

from hyperdjango.native import build_mode
from hyperdjango.testkit import check, finish, run_main

#: How many declined starts to make. Large enough that a per-call bump would
#: be unmissable, small enough to stay well inside a second.
UNSAMPLED_STARTS = 10_000

#: How far past the ring to push, once it is full.
OVERRUN = 500


def test_a_declined_span_is_not_a_drop() -> None:
    _span_reset_for_tests()
    _span_drain()
    before = _span_dropped_count()
    sentinels = 0
    for i in range(UNSAMPLED_STARTS):
        if _span_start(0, i, 0, "declined", False) == 0:
            sentinels += 1
    after = _span_dropped_count()
    check(
        "every declined start answered with the sentinel handle",
        sentinels == UNSAMPLED_STARTS,
        f"{sentinels} of {UNSAMPLED_STARTS}",
    )
    check(
        "and not one of them was counted as a drop",
        after == before,
        f"counter moved by {after - before} over {UNSAMPLED_STARTS} declined spans",
    )
    check(
        "the ring is operational, so the calls really reached it",
        _span_is_operational(),
    )


def test_a_lost_span_is_counted_exactly() -> None:
    _span_reset_for_tests()
    _span_drain()
    before = _span_dropped_count()

    # Fill the ring without draining: every slot ends up held.
    held: list[int] = []
    filled = 0
    while True:
        handle = _span_start(0, filled + 1, 0, "fill", True)
        if handle == 0:
            break
        held.append(handle)
        filled += 1
        if filled > 1 << 22:  # a ring this big is not what is configured here
            break
    check("the ring took a run of spans before filling", filled > 0, str(filled))

    # Now overrun it by a known amount.
    lost = 1  # the start that broke the loop above was the first loss
    for i in range(OVERRUN):
        if _span_start(0, i, 0, "overflow", True) == 0:
            lost += 1
    after = _span_dropped_count()
    check(
        "the overrun was entirely sentinels",
        lost == OVERRUN + 1,
        f"{lost} lost of {OVERRUN + 1} attempted past the ring",
    )
    check(
        "the counter moved by exactly the number lost",
        after - before == lost,
        f"counter moved {after - before}, {lost} spans were lost",
    )

    for handle in held:
        _span_end(handle)
    _span_drain()


def test_declined_and_lost_in_one_run() -> None:
    _span_reset_for_tests()
    _span_drain()
    before = _span_dropped_count()

    held: list[int] = []
    declined = 0
    lost = 0
    # Alternate: one declined, one sampled, until well past the capacity.
    attempts = 0
    while attempts < (1 << 15) + OVERRUN:
        attempts += 1
        if _span_start(0, attempts, 0, "declined", False) == 0:
            declined += 1
        handle = _span_start(0, attempts, 0, "sampled", True)
        if handle == 0:
            lost += 1
        else:
            held.append(handle)
    after = _span_dropped_count()
    check(
        "the run declined the spans it was asked to",
        declined == attempts,
        str(declined),
    )
    check("the run lost spans once the ring filled", lost > 0, str(lost))
    check(
        "the counter moved by the lost ones and by nothing else",
        after - before == lost,
        f"counter moved {after - before}, {lost} lost, {declined} declined",
    )

    for handle in held:
        _span_end(handle)
    _span_drain()


def test_a_clean_run_reports_no_drops() -> None:
    """Start, end and drain inside the ring: the counter stays where it was."""
    _span_reset_for_tests()
    _span_drain()
    before = _span_dropped_count()
    for i in range(1000):
        handle = _span_start(0, i, 0, "clean", True)
        if handle:
            _span_end(handle)
        if i % 100 == 99:
            _span_drain()
    _span_drain()
    check(
        "a run that lost nothing reports nothing",
        _span_dropped_count() == before,
        f"counter moved by {_span_dropped_count() - before}",
    )


def main() -> bool:
    print("=" * 70)
    print(f"Span ring drop accounting — build under test: {build_mode}")
    print("=" * 70)
    test_a_declined_span_is_not_a_drop()
    test_a_lost_span_is_counted_exactly()
    test_declined_and_lost_in_one_run()
    test_a_clean_run_reports_no_drops()
    print()
    return finish()


if __name__ == "__main__":
    run_main(main)
