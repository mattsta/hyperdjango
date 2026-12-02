"""The numbers a caller hands a hash ring are bounded where they arrive.

`ConsistentHashRing(replicas=N, vnodes=M)` and `add_node(..., weight=W)` are
public API with public defaults, and all three numbers went straight into the
native ring with nothing between the Python call and the machine.

`replicas` was the sharp one. A ketama point is four bytes of an MD5 digest and
a digest is sixteen, so four points is all a digest holds — but `buildRing`
looped `while (r < self.replicas)` and indexed `digest[3 + r * 4]`. A ring built
with five replicas read `digest[19]` of a 16-byte stack array: on the Debug and
ReleaseSafe builds this project ships, an `index out of bounds` panic that ends
the process on the first `add_node`; on ReleaseFast, four bytes of whatever
followed the digest on the stack, hashed into the ring as a routing position.
Nothing documented a maximum — `docs/cache-adapters.md` listed `replicas` as a
tunable with no range.

The counts were casts without ranges. `replicas` and `vnodes` reached
`allocRing(@intCast(replicas), @intCast(vnodes))` as a `u8` and a `u16`, and
`weight` reached `addNode(@intCast(weight))` as a `u16`, so `replicas=300`
became 44 and `weight=65536` became 0 — a node given no weight at all, which is
a node that receives no keys.

And the point arithmetic overflowed before any of that mattered. A node's share
of the ring was `(vnodes * node_count * weight) / weight_sum` computed in `u32`.
Two nodes with lopsided weights — the ordinary shape for a ring that is being
rebalanced — pass `u32` in the numerator while the QUOTIENT stays small: 65535 ×
2 × 65535 is 8.6 billion. The quotient is 131,067 points, a perfectly reasonable
ring; the product on the way to it is twice what a `u32` holds. Debug trapped,
ReleaseFast wrapped and sized the point arrays from the wrapped number.

The fix is that each number is refused where it arrives, naming the value and
the ceiling: `replicas` against `MD5_KETAMA_REPLICAS`, which is the digest's
width divided by a point's rather than a policy, and `vnodes`/`weight` against
the width of the field that holds them. The point count is computed in `u64` and
checked against `MAX_POINTS` before anything is cast down, so the ceiling is
applied to a number that cannot have wrapped on the way to it.

These checks prove: every out-of-range argument is refused by name and no ring
is built from it; every in-range argument including both boundaries still is;
a ring with lopsided weights builds and routes rather than trapping or wrapping;
and a ring built at the replica ceiling distributes keys across its nodes.
Reverting the refusals fails this file — under Debug by ending the process,
which the runner reports as a file that did not complete.

Peak RSS from the run JSON: 0.0 MB over 0 samples — the file finishes inside
the runner's first sampling interval. The largest thing it builds is one ring of
about 524,000 ketama points (a `u32` and a `u16` each, plus the sort's
temporaries), roughly 8 MB, built once and freed with the ring; every other
input here is two nodes.

# hyper-test: unit
"""

from __future__ import annotations

from hyperdjango._hyperdjango_native import (
    _hashring_add_node,
    _hashring_build,
    _hashring_free,
    _hashring_get_stats,
    _hashring_new,
)

from hyperdjango.cache import LocMemCache
from hyperdjango.cache_adapters import ConsistentHashRing
from hyperdjango.native import build_mode
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.memory import cap_own_data

#: The largest thing built here is one ring of ~524,000 points, about 8 MB with
#: the sort's temporaries. 512 MiB is far above that and far below the host.
SELF_DATA_BUDGET_BYTES = 512 * 1024 * 1024

cap_own_data(SELF_DATA_BUDGET_BYTES)

#: What a 16-byte MD5 digest holds, four bytes to a ketama point.
MAX_REPLICAS = 4

#: The width of the fields `vnodes` and `weight` land in.
MAX_U16 = 65535

ROUTING_KEYS = tuple(f"user:{i}" for i in range(400))


def _refusal(fn, *args: object) -> str:
    """What the platform said, or the empty string if it said nothing."""
    try:
        fn(*args)
    except (ValueError, RuntimeError, OverflowError) as exc:
        return str(exc)
    return ""


def test_a_replica_count_past_the_digest_is_refused() -> None:
    """Past `MD5_KETAMA_REPLICAS` there is no digest left to read."""
    for bad in (MAX_REPLICAS + 1, 8, 300, 0, -1):
        said = _refusal(ConsistentHashRing, {"a": LocMemCache()}, bad)
        check(
            f"a ring asked for {bad} replicas is refused",
            str(bad) in said and str(MAX_REPLICAS) in said,
            said or f"built a ring with replicas={bad}",
        )

    for good in (1, 2, MAX_REPLICAS):
        ring = ConsistentHashRing(nodes={"a": LocMemCache()}, replicas=good)
        check(
            f"a ring asked for {good} replicas is built and reports it",
            _hashring_get_stats(ring._handle)["replicas"] == good,
            f"reported {_hashring_get_stats(ring._handle)['replicas']}",
        )


def test_a_vnode_or_weight_count_past_its_field_is_refused() -> None:
    """The casts that used to wrap, at and past their boundary."""
    for bad in (MAX_U16 + 1, 100000, 0, -1):
        said = _refusal(ConsistentHashRing, {"a": LocMemCache()}, MAX_REPLICAS, bad)
        check(
            f"a ring asked for {bad} virtual nodes is refused",
            str(bad) in said and str(MAX_U16) in said,
            said or f"built a ring with vnodes={bad}",
        )

    ring = ConsistentHashRing(nodes={"a": LocMemCache()}, vnodes=MAX_U16)
    check(
        f"a ring asked for exactly {MAX_U16} virtual nodes is built",
        _hashring_get_stats(ring._handle)["default_vnodes"] == MAX_U16,
        f"reported {_hashring_get_stats(ring._handle)['default_vnodes']}",
    )

    handle = _hashring_new(MAX_REPLICAS, 40)
    try:
        for bad in (MAX_U16 + 1, -1):
            said = _refusal(_hashring_add_node, handle, "n", bad, 0, None)
            check(
                f"a node given a weight of {bad} is refused",
                str(bad) in said and str(MAX_U16) in said,
                said or f"added a node with weight={bad}",
            )
            said = _refusal(_hashring_add_node, handle, "n", 1, bad, None)
            check(
                f"a node given {bad} virtual nodes is refused",
                str(bad) in said and str(MAX_U16) in said,
                said or f"added a node with vnodes={bad}",
            )
        check(
            "and no refused node joined the ring",
            _hashring_get_stats(handle)["node_count"] == 0,
            f"node_count={_hashring_get_stats(handle)['node_count']}",
        )
        _hashring_add_node(handle, "heavy", MAX_U16, MAX_U16, None)
        _hashring_build(handle)
        check(
            "a node at both boundaries is accepted and built",
            _hashring_get_stats(handle)["node_count"] == 1
            and _hashring_get_stats(handle)["point_count"] > 0,
            f"{_hashring_get_stats(handle)}",
        )
    finally:
        _hashring_free(handle)


def test_lopsided_weights_build_a_ring_that_routes() -> None:
    """The product that overflowed a u32 while the quotient stayed small.

    65535 x 2 nodes x 65535 is 8.6 billion, twice what a `u32` holds, and the
    share it divides down to is 131,067 points — an ordinary ring. This is the
    shape a rebalance makes when one shard is being drained onto another.
    """
    heavy, light = LocMemCache(), LocMemCache()
    ring = ConsistentHashRing(replicas=MAX_REPLICAS, vnodes=MAX_U16)
    ring.add_node("heavy", heavy, weight=MAX_U16)
    ring.add_node("light", light, weight=1)

    stats = _hashring_get_stats(ring._handle)
    check(
        "a ring with lopsided weights builds",
        stats["node_count"] == 2 and stats["point_count"] > 0,
        f"node_count={stats['node_count']}, point_count={stats['point_count']}",
    )
    check(
        "and gives the heavy node far more of the ring than the light one",
        stats["distribution"]["heavy"] > stats["distribution"]["light"] * 100,
        f"heavy={stats['distribution']['heavy']}, light={stats['distribution']['light']}",
    )

    routed = {ring.get_node_name(key) for key in ROUTING_KEYS}
    check(
        "and every key routes to a node that is in it",
        routed and routed <= {"heavy", "light"},
        f"routed to {sorted(routed)}",
    )


def test_a_refused_add_leaves_the_ring_as_it_was() -> None:
    """A ring that turned an add down is a ring the add never touched.

    The Python dicts and the native ring are one node list seen twice. A name
    the dicts keep after the native side refused it is a node `node_count`
    reports, `get_node_name` can return and `get_node` can never resolve.
    """
    ring = ConsistentHashRing(nodes={"a": LocMemCache()})
    said = _refusal(ring.add_node, "b", LocMemCache(), MAX_U16 + 1)
    check(
        "an add with an out-of-range weight is refused",
        str(MAX_U16 + 1) in said,
        said or "accepted the add",
    )
    check(
        "and the ring still holds only the node it held before",
        ring.node_count == 1 and _hashring_get_stats(ring._handle)["node_count"] == 1,
        f"python node_count={ring.node_count}, "
        f"native node_count={_hashring_get_stats(ring._handle)['node_count']}",
    )
    check(
        "and every key still resolves to a live backend",
        all(ring.get_node(key) is not None for key in ROUTING_KEYS[:20]),
        "a key resolved to None after a refused add",
    )


def test_a_ring_at_the_replica_ceiling_still_spreads_keys() -> None:
    """The ceiling is a refusal, not a narrowing of what the ring can do."""
    ring = ConsistentHashRing(
        nodes={name: LocMemCache() for name in ("a", "b", "c")},
        replicas=MAX_REPLICAS,
    )
    counts: dict[str, int] = {"a": 0, "b": 0, "c": 0}
    for key in ROUTING_KEYS:
        counts[ring.get_node_name(key)] += 1
    check(
        f"a three-node ring at {MAX_REPLICAS} replicas uses all three nodes",
        all(count > 0 for count in counts.values()),
        f"{counts}",
    )


def main() -> bool:
    print(f"  native build under test: {build_mode}")
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    return finish()


if __name__ == "__main__":
    run_main(main)
