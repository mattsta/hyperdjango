"""A hash ring survives the churn a hash ring exists for.

`zig/src/hashring.zig` gave every ring one shared `name_buf` — 64 bytes per
node, 65,536 in all — and a bump pointer. `addNode` copied the node's name in
at the pointer and advanced it; `removeNode` decremented the node count, shifted
the `nodes` array, and left the pointer where it was. Nothing anywhere tested
the pointer against the end of the buffer.

So the pointer was monotonic for the life of the ring while the membership was
not, and node churn — a cache shard flapping, a rebalance, a health checker
dropping and re-adding a backend — walked it forward forever. About 1,040
add/remove cycles of one 63-byte name filled the field; after that the `@memcpy`
wrote into whatever followed it in the heap-allocated `HashRing`: the bump
pointer itself, `replicas`, the `hashes`/`node_indices` slices and the
`hashes_heap`/`indices_heap` owning pointers that are later handed to `free`.
On a checked build the out-of-bounds slice ended the process. On the shipped
ReleaseFast build it wrote silently: 1,200 cycles of a one-node ring reported
`replicas` as 110 — the byte `'n'` from the overflowing name — on a ring created
with 4, and 4,000 cycles put 186 KB past the end of the field. `replicas`
decides how many ketama points each virtual node contributes, so a ring that
kept answering was by then routing keys by a number nobody chose.

`ConsistentHashRing.add_node` / `remove_node` are public API and the shortest
path to it.

The fix is that a node's name is allocator-backed and owned by the node: a name
is duplicated into the ring's allocator on add and freed the moment the node
leaves, so nothing accumulates and there is no shared buffer to overflow. A
ring's lifetime is unbounded and its membership is not, which is exactly the
case a bump pointer cannot serve. `formatKey`, which builds the ketama key from
that name, now writes through `bounds.Builder` and refuses rather than
truncating — a truncated ring key is not a shorter key, it is a different one
that hashes somewhere else.

These checks prove the ring is intact after 2,000 add/remove cycles: the
`replicas` the ring was built with is still the number it reports, every lookup
during the churn names the node that is actually in the ring, the routing a
stable ring gave before the churn is the routing it gives after, and the node
name ceiling is still refused by name at exactly one byte over. Reverting the
per-node ownership fails this file: under ReleaseFast the `replicas` and routing
checks fail, and under the Debug build the out-of-bounds write ends the process,
which the runner reports as a file that did not complete.

Peak RSS from the run JSON: 0.0 MB over 0 samples — the file finishes inside
the runner's first sampling interval. Nothing here is large: the ring holds at
most two nodes at a time, each name is 63 bytes and is built one per cycle, and
the only list is 200 routing keys.

# hyper-test: unit
"""

from __future__ import annotations

from hyperdjango._hyperdjango_native import (
    _hashring_add_node,
    _hashring_free,
    _hashring_get_stats,
    _hashring_new,
    _hashring_remove_node,
)

from hyperdjango.cache import LocMemCache
from hyperdjango.cache_adapters import ConsistentHashRing
from hyperdjango.native import build_mode
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.memory import cap_own_data

#: Two nodes of 63 bytes each is all that is ever live; the churn list is the
#: only thing that grows and it is about 200 KiB. 512 MiB is far above that and
#: far below the host.
SELF_DATA_BUDGET_BYTES = 512 * 1024 * 1024

cap_own_data(SELF_DATA_BUDGET_BYTES)

#: Enough cycles to pass the old 65,536-byte buffer nearly twice over: the
#: overflow began at cycle 1,041 with names this long.
CYCLES = 2000

#: The longest name `addNode` accepts, which is what made the old buffer fill
#: fastest and is the value an operator hits with a long shard identifier.
NAME_LEN = 63

#: Neither is the default, so a ring reporting a default would also be a failure.
REPLICAS = 3
VNODES = 33

#: Keys spread widely enough that a ring whose point count changed underneath
#: would route at least one of them somewhere else.
ROUTING_KEYS = tuple(f"user:{i}" for i in range(200))


def _name(index: int) -> str:
    """A distinct 63-byte node name, so a lookup can name which one it found."""
    stem = f"shard-{index:06d}-"
    return stem + "x" * (NAME_LEN - len(stem))


def test_churn_leaves_the_ring_reporting_what_it_was_built_with() -> None:
    """2,000 add/remove cycles, then the ring's own numbers."""
    anchor = LocMemCache()
    transient = LocMemCache()
    ring = ConsistentHashRing(
        nodes={"anchor": anchor}, replicas=REPLICAS, vnodes=VNODES
    )
    before = tuple(ring.get_node_name(key) for key in ROUTING_KEYS)

    misrouted: list[str] = []
    for i in range(CYCLES):
        name = _name(i)
        ring.add_node(name, transient)
        # While the transient node is in the ring, every key must route to one
        # of the two nodes that are actually in it. A corrupted point array
        # answers with an index nobody put there.
        found = ring.get_node_name(ROUTING_KEYS[i % len(ROUTING_KEYS)])
        if found not in (name, "anchor"):
            misrouted.append(f"cycle {i}: routed to {found!r}")
        ring.remove_node(name)

    check(
        f"{CYCLES} add/remove cycles never route a key to a node that is not in the ring",
        not misrouted,
        "; ".join(misrouted[:3]) if misrouted else "every lookup named a live node",
    )

    stats = _hashring_get_stats(ring._handle)
    check(
        "the ring still reports the replica count it was built with",
        stats["replicas"] == REPLICAS,
        f"replicas={stats['replicas']}, built with {REPLICAS}",
    )
    check(
        "the ring still reports the vnode count it was built with",
        stats["default_vnodes"] == VNODES,
        f"default_vnodes={stats['default_vnodes']}, built with {VNODES}",
    )
    check(
        "only the anchor node is left",
        stats["node_count"] == 1 and ring.node_count == 1,
        f"native node_count={stats['node_count']}, python node_count={ring.node_count}",
    )

    after = tuple(ring.get_node_name(key) for key in ROUTING_KEYS)
    check(
        "a one-node ring routes every key exactly where it did before the churn",
        after == before,
        f"{sum(1 for a, b in zip(before, after) if a != b)} of {len(ROUTING_KEYS)} keys moved",
    )
    check(
        "and that node is the anchor",
        set(after) == {"anchor"},
        f"routed to {sorted(set(after))}",
    )


def test_a_name_at_the_ceiling_is_kept_and_one_over_is_refused() -> None:
    """The name ceiling, at the boundary, through the native entry point."""
    handle = _hashring_new(REPLICAS, VNODES)
    try:
        longest = "n" * NAME_LEN
        _hashring_add_node(handle, longest, 1, 0, None)
        stats = _hashring_get_stats(handle)
        check(
            f"a name of exactly {NAME_LEN} bytes is stored whole",
            list(stats["distribution"]) == [longest],
            f"distribution keys: {list(stats['distribution'])}",
        )

        refusal = ""
        try:
            _hashring_add_node(handle, "n" * (NAME_LEN + 1), 1, 0, None)
        except RuntimeError as exc:
            refusal = str(exc)
        check(
            f"a name of {NAME_LEN + 1} bytes is refused, naming the value and the ceiling",
            str(NAME_LEN + 1) in refusal and str(NAME_LEN) in refusal,
            refusal or "accepted with no refusal",
        )
        check(
            "and the refused name did not join the ring",
            _hashring_get_stats(handle)["node_count"] == 1,
            f"node_count={_hashring_get_stats(handle)['node_count']}",
        )
        check(
            "the name already in the ring still routes",
            _hashring_remove_node(handle, longest),
            "remove_node did not find the node it stored",
        )
    finally:
        _hashring_free(handle)


def main() -> bool:
    print(f"  native build under test: {build_mode}")
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    return finish()


if __name__ == "__main__":
    run_main(main)
