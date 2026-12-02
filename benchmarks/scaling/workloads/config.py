"""Settings reads — the smallest shared read the platform does per request.

``get_setting`` is called several times on every request (``APPEND_SLASH`` in
the router, ``CACHE_KEY_PREFIX`` and ``CACHE_VERSION`` in the cache key,
``SESSION_SAVE_EVERY_REQUEST`` in the session store), and it is the canonical
shape of the thing that stops a path scaling: a module-level dict read.

Two curves, because the two tiers behave differently. ``DEFAULTS`` is read
fresh on every call so that a test patching it is seen; the Django and
environment override tiers are cached dicts. Both are shared reads and both
are measured, so a change to the resolution order is judged on what it does at
width rather than on how many microseconds it saves one thread.
"""

from collections.abc import Callable

from benchmarks.scaling.registry import ScalingWorkload, register
from benchmarks.scaling.workloads._fixtures import own_str
from hyperdjango.conf import get_setting

_COVERS = ("hyperdjango/conf.py",)


def make_get_setting_bool(_index: int) -> Callable[[int], None]:
    """``APPEND_SLASH`` — read by the router on every resolve."""
    read = get_setting
    name = own_str("APPEND_SLASH")

    def work(_i: int) -> None:
        read(name)

    return work


def make_get_setting_str(_index: int) -> Callable[[int], None]:
    """``CACHE_KEY_PREFIX`` — read on every cache key the platform builds."""
    read = get_setting
    name = own_str("CACHE_KEY_PREFIX")

    def work(_i: int) -> None:
        read(name)

    return work


@register
def _get_setting_bool() -> ScalingWorkload:
    return ScalingWorkload(
        name="get_setting_bool",
        area="config",
        make_work=make_get_setting_bool,
        description="get_setting('APPEND_SLASH'), the router's per-resolve read",
        covers=_COVERS,
    )


@register
def _get_setting_str() -> ScalingWorkload:
    return ScalingWorkload(
        name="get_setting_str",
        area="config",
        make_work=make_get_setting_str,
        description="get_setting('CACHE_KEY_PREFIX'), the cache-key read",
        covers=_COVERS,
    )
