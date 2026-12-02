"""What a call allocated — the condition a "refused before the work" test proves.

A ceiling exists so that a hostile number or size is refused BEFORE the
process builds something sized by it: a string of two billion spaces, a
hundred thousand ``str`` objects split out of one header, the digits of a
twenty-thousand-digit integer. Tests used to state that with a stopwatch — "the
refusal arrived within 0.1 s, so the allocation cannot have happened" — which is
a claim about how fast the machine is and fails on a loaded host with the
platform correct.

The allocation itself is what the ceiling prevents, and it is measurable
exactly: :func:`measure_allocation` runs a call and reports the most memory it
held at once beyond what was live when it started, on both heaps a request can
build on —

- the Python heap, through :mod:`tracemalloc` (every object, every ``str``,
  every list a filter or parser builds);
- the native template engine's heap, through its counting allocator
  (``_template_alloc_reset`` / ``_template_alloc_stats`` — this thread's
  counters, so a concurrent render elsewhere never reads here).

The numbers depend on the code path taken, never on the machine's speed, so a
test asserts a refusal allocated less than the smallest hostile size it guards
against — a condition, not a clock.

Usage:
    measured = measure_allocation(lambda: engine.render_string(src, ctx))
    check("refused", isinstance(measured.raised, ValueError))
    check("before the work", measured.peak_bytes < CEILING_BYTES)
"""

from __future__ import annotations

import tracemalloc
from collections.abc import Callable
from dataclasses import dataclass

from hyperdjango._hyperdjango_native import (
    _template_alloc_reset,
    _template_alloc_stats,
)

__all__ = ["MeasuredCall", "measure_allocation"]


@dataclass(frozen=True, slots=True)
class MeasuredCall:
    """One call's outcome and the most it held at once on each heap.

    ``raised`` is the exception the call raised (``None``: it returned);
    ``python_peak_bytes`` the Python heap's high-water mark over the call
    beyond what was live when it began; ``template_peak_bytes`` the same for
    the native template engine's heap on this thread."""

    raised: BaseException | None
    python_peak_bytes: int
    template_peak_bytes: int

    @property
    def peak_bytes(self) -> int:
        """The larger of the two heaps' high-water marks."""
        return max(self.python_peak_bytes, self.template_peak_bytes)


def measure_allocation(call: Callable[[], object]) -> MeasuredCall:
    """Run ``call`` and report what it allocated (see the module docstring).

    Any exception the call raises is captured, not propagated — the refusal
    is usually the point of the call. Tracing is started for the call and
    stopped after it, unless it was already running (then its peak is reset
    and it is left running)."""
    was_tracing = tracemalloc.is_tracing()
    if not was_tracing:
        tracemalloc.start()
    tracemalloc.reset_peak()
    python_before = tracemalloc.get_traced_memory()[0]
    _template_alloc_reset()
    template_before = _template_alloc_stats()[4]
    raised: BaseException | None = None
    try:
        call()
    # blind-except: the call's refusal IS its result — returned to the caller,
    # which asserts on its type; nothing is swallowed.
    except Exception as exc:  # noqa: BLE001
        raised = exc
    python_peak = tracemalloc.get_traced_memory()[1]
    template_peak = _template_alloc_stats()[5]
    if not was_tracing:
        tracemalloc.stop()
    return MeasuredCall(
        raised,
        max(0, python_peak - python_before),
        max(0, template_peak - template_before),
    )
