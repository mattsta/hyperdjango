"""Every slot of a legally configured span ring is addressable, and drains.

What was wrong
--------------
A span handle packed the slot index into a fixed 16-bit field at the top of a
u64, so only 65 536 slot indices were representable — while the settings layer
validated ``TELEMETRY_SPAN_RING_CAPACITY`` up to 1 << 24 and the platform's own
tuning guidance ("capacity ~ peak_spans_per_sec x drain_interval x 1.5-2.0")
routinely lands an operator above 65 536. At a capacity of 131 072 the shift
discarded the high bits of every index at or above 65 536: the handle named a
different slot, the generation check in ``end()`` failed, the span was never
transitioned to ``complete``, its slot was never returned to ``free``, and
``dropped_count`` was NOT incremented. Half the ring sat permanently in
``recording`` and a quarter of the spans vanished while the drop counter and the
capacity gauge both reported a healthy ring.

The fix
-------
The handle's field widths are DERIVED from ``MAX_RING_CAPACITY`` at comptime —
``SLOT_BITS = log2(MAX_RING_CAPACITY)``, the rest to the generation — so the
slot field always covers every capacity ``configure`` accepts, and the two
numbers cannot be edited apart. ``_span_max_capacity()`` / ``_span_min_capacity()``
publish the range so ``conf.py``'s mirrors are checked rather than assumed.

What this proves
----------------
At a capacity of 131 072 — a legal power of two above the old 16-bit ceiling —
every span started and ended is drained, none is lost, and the drop counter
agrees. Reverting the handle derivation makes the drained count fall short of
the started count while ``dropped_count`` stays at zero, which is exactly the
defect.

Memory: the ring is 131 072 x 384 B = 48 MB, plus one dict per drained span.
Spans are started in one pass and drained in one, with no second copy retained,
and the file bounds its own RLIMIT_DATA at 2 GiB. The run finishes in ~0.4 s, so
the runner's sampler records peak_rss_mb 0.0 with 0 samples — the allocation is
the 48 MB ring plus the 90 000 drained dicts, not a measured number this file
can quote.

# hyper-test: unit
# hyper-test-concurrency: exclusive
"""

#: A ring of 131 072 x 384-byte slots is 48 MB; the drained dicts are the rest.
#: 2 GiB is far above that and far below the host, so this file cannot take the
#: machine down if the ring sizing is ever changed by mistake.
SELF_DATA_BUDGET_BYTES = 2 * 1024 * 1024 * 1024

from hyperdjango.testkit.memory import cap_own_data  # noqa: E402

cap_own_data(SELF_DATA_BUDGET_BYTES)

from hyperdjango._hyperdjango_native import (  # noqa: E402
    _span_capacity,
    _span_configure,
    _span_drain,
    _span_dropped_count,
    _span_end,
    _span_is_operational,
    _span_max_capacity,
    _span_min_capacity,
    _span_start,
)

from hyperdjango.conf import (  # noqa: E402
    SPAN_RING_MAX_CAPACITY,
    SPAN_RING_MIN_CAPACITY,
)
from hyperdjango.testkit import check, finish, run_main  # noqa: E402

#: A legal power of two ABOVE the old 16-bit slot field. The whole point.
CAPACITY = 131_072

#: More spans than the old handle could name, fewer than the ring holds, so a
#: lost span is a lost span and not a legitimate overflow drop.
SPANS = 90_000


def main() -> bool:
    check(
        "conf mirrors the native minimum capacity",
        _span_min_capacity() == SPAN_RING_MIN_CAPACITY,
        f"conf {SPAN_RING_MIN_CAPACITY} vs native {_span_min_capacity()}",
    )
    check(
        "conf mirrors the native maximum capacity",
        _span_max_capacity() == SPAN_RING_MAX_CAPACITY,
        f"conf {SPAN_RING_MAX_CAPACITY} vs native {_span_max_capacity()}",
    )
    check(
        "the configured ceiling is above the chosen capacity",
        _span_max_capacity() >= CAPACITY,
        f"max {_span_max_capacity()} < {CAPACITY}",
    )

    _span_configure(CAPACITY)
    started = 0
    sentinels = 0
    for i in range(SPANS):
        handle = _span_start(0, i + 1, 0, "big-ring", True)
        if handle == 0:
            sentinels += 1
            continue
        started += 1
        _span_end(handle)

    check("the ring is operational", _span_is_operational())
    check(
        "the ring runs at the configured capacity",
        _span_capacity() == CAPACITY,
        f"got {_span_capacity()}",
    )
    check(
        "no span was refused a slot",
        sentinels == 0,
        f"{sentinels} of {SPANS} spans got the sentinel handle",
    )

    drained = len(_span_drain())
    dropped = _span_dropped_count()
    check(
        "every started span is drained",
        drained == started,
        f"started {started}, drained {drained}, dropped_count {dropped}",
    )
    check(
        "nothing is lost without being counted",
        started - drained == dropped,
        f"started {started}, drained {drained}, dropped_count {dropped}",
    )

    # The slots above the old 16-bit ceiling are the ones that used to be
    # unreachable forever. A second full pass only completes if they were
    # returned to `free` by the drain.
    second = 0
    for i in range(SPANS):
        handle = _span_start(0, i + 1, 0, "second-pass", True)
        if handle != 0:
            _span_end(handle)
            second += 1
    check(
        "the drained slots are reusable",
        second == started,
        f"second pass claimed {second}, first claimed {started}",
    )
    check(
        "the second pass drains in full",
        len(_span_drain()) == second,
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
