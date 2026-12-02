"""The cyclic collector, as a serving process uses it.

The free-threaded collector is not generational: every automatic collection
is a stop-the-world scan of the WHOLE tracked heap, and a booted application's
heap is mostly objects that live for the process — models, route tables,
compiled templates and specs, settings, the import graph. Each collection
walks all of them again to find the few request-scoped cycles that are
actually garbage, while every serving thread waits.

Freezing the boot heap moves those objects out of every later collection.
Measured on 3.15.0rc3 with ``services/bookstore_api`` booted in-process:
139,492 tracked objects after boot, and a full collection's median pause went
from 11.65 ms to 3.03 ms once they were frozen. The pause is paid by every
thread at once, so it lands in the tail latency of whatever is in flight.

The freeze happens ONCE per process, on the first boot that serves (the
native server and the ASGI lifespan both call :func:`freeze_boot_heap`), and
collects first, so the boot's own garbage is freed rather than frozen: a
frozen object is never collected. A TestClient or an in-process ``startup()``
does not freeze. ``GC_FREEZE_AFTER_BOOT`` turns it off.

Every collection is counted and timed into ``hyperdjango_gc_collections_total``
and ``hyperdjango_gc_pause_seconds`` (zero cost while telemetry is off), and
``hyperdjango_gc_frozen_objects`` records what the freeze took, so the effect
is read off the scrape of a serving process rather than assumed.
"""

import gc
import time
from dataclasses import dataclass

from hyperdjango.conf import get_setting
from hyperdjango.telemetry import metrics as _tel_metrics

#: Pause buckets in seconds: a clean frozen heap collects in a few
#: milliseconds, an unfrozen booted one in tens.
_GC_PAUSE_BUCKETS: tuple[float, ...] = (
    0.0005,
    0.001,
    0.002,
    0.005,
    0.01,
    0.02,
    0.05,
    0.1,
    0.25,
)

_gc_collections_total = _tel_metrics.Counter(
    "hyperdjango_gc_collections_total",
    "Cyclic garbage collections; each is a stop-the-world pause on the "
    "free-threaded build.",
)
_gc_pause_seconds = _tel_metrics.Histogram(
    "hyperdjango_gc_pause_seconds",
    "Duration of each cyclic garbage collection in seconds.",
    buckets=_GC_PAUSE_BUCKETS,
)
_gc_frozen_objects = _tel_metrics.Gauge(
    "hyperdjango_gc_frozen_objects",
    "Objects the boot-heap freeze moved out of every collection.",
)


@dataclass(slots=True)
class _CollectorState:
    """The process's collector bookkeeping.

    ``frozen`` and ``observing`` are written once, at boot, on the thread
    that boots. ``started_ns`` is written by the collection callback, which
    the interpreter runs around each collection one collection at a time.
    """

    frozen: bool = False
    observing: bool = False
    #: How many objects the boot's freeze took (gc.get_freeze_count() at that
    #: moment). The live count only falls after it -- a frozen object is
    #: exempt from collection, not from being freed by its refcount -- so a
    #: later boot reports what the freeze took, not what is left.
    frozen_count: int = 0
    started_ns: int = 0


_STATE = _CollectorState()


@dataclass(frozen=True, slots=True)
class BootFreeze:
    """What :func:`freeze_boot_heap` did."""

    #: Objects the process's boot freeze took (``gc.get_freeze_count()`` at
    #: that freeze; a later call reports the same number).
    frozen_objects: int
    #: An earlier boot in this process had already frozen the heap.
    already_frozen: bool
    #: ``GC_FREEZE_AFTER_BOOT`` is off; nothing was frozen.
    disabled: bool


def _on_collection(phase: str, info: dict[str, int]) -> None:
    if phase == "start":
        _STATE.started_ns = time.perf_counter_ns()
        return
    _gc_collections_total.inc()
    _gc_pause_seconds.observe((time.perf_counter_ns() - _STATE.started_ns) / 1e9)


def freeze_boot_heap() -> BootFreeze:
    """Freeze the booted application's heap out of every later collection.

    Called by each serving path once its startup has completed. Installs the
    collection observer on the first call either way; freezes at most once
    per process.
    """
    if not _STATE.observing:
        gc.callbacks.append(_on_collection)
        _STATE.observing = True
    if not get_setting("GC_FREEZE_AFTER_BOOT"):
        return BootFreeze(frozen_objects=0, already_frozen=False, disabled=True)
    if _STATE.frozen:
        return BootFreeze(
            frozen_objects=_STATE.frozen_count, already_frozen=True, disabled=False
        )
    # The boot's own garbage is collected, not frozen: a frozen object is
    # never collected again.
    gc.collect()
    gc.freeze()
    frozen = gc.get_freeze_count()
    _STATE.frozen_count = frozen
    _STATE.frozen = True
    _gc_frozen_objects.set(frozen)
    return BootFreeze(frozen_objects=frozen, already_frozen=False, disabled=False)
