"""The two lifetime primitives, measured as the substrate they are.

Neither of these is a per-request path of its own. They are the shapes every
Python-dominated per-request path is being rebuilt on, so their curves are the
ceiling those paths can reach and they belong in the standing measurement
rather than in a one-off script.

``thread_slot_get``     ``_tls_get(SLOT)`` — the native thread slot's hot read:
                        one C call into the calling thread's own storage. Every
                        Python-level per-thread shape reaches a shared container
                        to find the thread's entry and pays a contended
                        reference count for it; this one reaches nothing shared
                        at all, which is the property the curve has to show.
``immortal_dict_get``   a ``get`` on a module-level table that is pinned, with
                        pinned values, reached by name on every call with a key
                        the thread owns. That is exactly the shape of
                        ``get_setting`` — one shared table, one string key, one
                        value out — and ``get_setting_bool`` is the same read
                        through UNPINNED tables, so the two curves together say
                        what pinning a settings table is worth. On this machine
                        (2026-09-21) the primitives bench measures the identical
                        pair at 5.42x pinned against 0.15x unpinned at eight
                        threads: a 37x difference in throughput from nothing but
                        the pin.
"""

from collections.abc import Callable

from benchmarks.scaling.registry import ScalingWorkload, register
from benchmarks.scaling.workloads._fixtures import own_str
from hyperdjango.immortal import immortal, immortalize_values
from hyperdjango.native import _tls_get, _tls_set
from hyperdjango.threadstate import thread_slot

_SLOT_COVERS = ("hyperdjango/threadstate.py",)
_IMMORTAL_COVERS = ("hyperdjango/immortal.py",)

#: One slot for the process, allocated at import, which is how a consumer
#: allocates one.
_SLOT: int = thread_slot("benchmarks.scaling.thread_state.slot")

#: The pinned table. Built and pinned once; every thread reads it.
_TABLE: dict[str, object] = immortal(
    {"APPEND_SLASH": True, "CACHE_KEY_PREFIX": "hyperdjango", "CACHE_VERSION": 1}
)
immortalize_values(_TABLE)


class _Held:
    """What a thread parks in its slot. Identity is all that matters."""

    __slots__ = ("value",)

    def __init__(self) -> None:
        self.value = 0


def make_thread_slot_get(_index: int) -> Callable[[int], None]:
    """The read, with the slot populated the way a consumer populates it."""
    _tls_set(_SLOT, _Held())
    read = _tls_get
    slot = _SLOT

    def work(_i: int) -> None:
        read(slot)

    return work


def make_immortal_dict_get(_index: int) -> Callable[[int], None]:
    """One settings-shaped lookup, with a key this thread owns.

    The table is reached BY NAME on every call, not through a bound ``get``
    captured per thread, because that is what ``get_setting`` does — a settings
    read cannot hold a method from a previous request. Binding it per thread
    would remove the per-call load of a shared name, which is the only thing
    this workload is here to measure.
    """
    key = own_str("APPEND_SLASH")

    def work(_i: int) -> None:
        _TABLE.get(key)

    return work


@register
def _thread_slot_get() -> ScalingWorkload:
    return ScalingWorkload(
        name="thread_slot_get",
        area="thread_state",
        make_work=make_thread_slot_get,
        description="_tls_get(SLOT), the native thread slot's per-call read",
        covers=_SLOT_COVERS,
    )


@register
def _immortal_dict_get() -> ScalingWorkload:
    return ScalingWorkload(
        name="immortal_dict_get",
        area="thread_state",
        make_work=make_immortal_dict_get,
        description="a pinned module table read by key — the get_setting shape",
        covers=_IMMORTAL_COVERS,
    )
