"""The native stats dicts hold exactly one reference to each value they carry.

What was wrong: ``_db_pool_stats`` (``zig/src/db.zig``) and
``_hashring_get_stats`` (``zig/src/hashring.zig``) built their dicts with
``PyDict_SetItemString(dict, name, py.newInt(...))``. PyDict_SetItemString
does not steal: the dict takes its own reference and the one the constructor
returned was never dropped. Every call leaked one int object per field — and
the telemetry pool sampler calls ``_db_pool_stats`` once per drain tick for
the life of the process. Small ints are immortal and hide it; any count past
1024 on 3.15 (acquire totals, nanosecond wait sums, ring point counts) is a real
object that was never freed.

The fix: every new-reference value passes through ``py.dictSetStringOwned`` /
``py.dictSetOwned``, which drop the caller's reference after the set;
``tests/test_native_nonstealing_newref.py`` refuses the inline shape anywhere
in ``zig/src``.

What this proves: a non-immortal int in each dict — the pool's
``acquire_count`` after 2000 pinned acquires, the ring's ``point_count`` over
two 200-vnode nodes — carries exactly the reference count of the same value
held the same way in a dict Python built (one from the dict, one from the
local), over many calls; before the fix each carried one more.

Peak RSS: ~80 MB; one small pool, one small ring.

Run: uv run hyper-test native_stats_refcount
"""

# hyper-test: db_isolated

from __future__ import annotations

import sys

from hyperdjango._hyperdjango_native import (
    _db_close_pool,
    _db_conn_acquire,
    _db_conn_release,
    _db_pool_stats,
    _hashring_add_node,
    _hashring_build,
    _hashring_free,
    _hashring_get_stats,
    _hashring_new,
)

from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.nativepool import isolated_native_pool

#: Pinned acquires, so the pool's acquire_count is past the small-int cache
#: (immortal -5..1024 on 3.15; was -5..256 on 3.14). `_judge` checks it is real.
ACQUIRES = 2000
#: Calls per stats function.
CALLS = 200


def _refs_in(mapping: dict[str, int], field: str) -> int:
    """The reference count of ``mapping[field]``, read the one way for both."""
    value = mapping[field]
    return sys.getrefcount(value)


def _judge(name: str, call, field: str) -> None:
    first = call()[field]
    check(f"{name}: {field} is a real object", not sys._is_immortal(first), first)
    exact = True
    seen: tuple[int, int] = (0, 0)
    for _ in range(CALLS):
        stats = call()
        control = {field: int(str(stats[field]))}
        seen = (_refs_in(stats, field), _refs_in(control, field))
        if seen[0] != seen[1]:
            exact = False
            break
    check(f"{name}: {field} is held once, over {CALLS} calls", exact, seen)


def main() -> int:
    pool = isolated_native_pool(2)
    try:
        for _ in range(ACQUIRES):
            _db_conn_release(_db_conn_acquire(pool))
        _judge("_db_pool_stats", lambda: _db_pool_stats(pool), "acquire_count")
    finally:
        _db_close_pool(pool)

    ring = _hashring_new(4, 200)
    try:
        _hashring_add_node(ring, "node-a", 1, 200, None)
        _hashring_add_node(ring, "node-b", 1, 200, None)
        _hashring_build(ring)
        _judge("_hashring_get_stats", lambda: _hashring_get_stats(ring), "point_count")
    finally:
        _hashring_free(ring)
    return finish()


if __name__ == "__main__":
    run_main(main)
