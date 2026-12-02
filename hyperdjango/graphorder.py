"""Ordering a dependency graph: the platform's one way, on ``graphlib``.

Every place that puts things after what they depend on -- DAG levels, asset
lineage, the tables ``hyper setup`` creates and fixtures load, the CREATE
TABLE operations a migration emits, the tables ``inspectdb`` writes models
for, a DAG run's rendering -- orders through here. They used to carry six
hand-written sorts (Kahn's algorithm four times, a depth-first cycle walk and
a quadratic loop), each with its own tie order and its own idea of what a
cycle does; one of them silently dropped the nodes of a cycle.

The graph maps each node to the nodes it depends on (its predecessors), the
shape :class:`graphlib.TopologicalSorter` takes. A predecessor that is not a
key of the mapping is ignored: callers order a SELECTION of a larger graph
(the assets being materialized, the tables created this run), and an edge
leaving the selection imposes no order inside it.

Deterministic: among nodes ready at once, ``key`` decides; with no ``key`` it
is the mapping's insertion order, so a caller that lists its nodes in a
stable order keeps that order wherever the graph allows.

A cycle is :class:`GraphCycle` -- one refusal carrying the cycle's path (as
``graphlib`` found it) and what could and could not be placed, so a caller
that tolerates cycles (fixtures append the rest; migrations defer a foreign
key and sort again) decides from facts rather than re-walking the graph.
"""

from __future__ import annotations

import heapq
from collections.abc import Callable, Hashable, Iterable, Mapping
from graphlib import CycleError, TopologicalSorter

type Graph[T: Hashable] = Mapping[T, Iterable[T]]
#: What a ``key`` may sort ready nodes by.
type SortKey = int | str | tuple[int | str, ...]


class GraphCycle(ValueError):
    """The graph holds a cycle. ``cycle`` is its path with the first node
    repeated at the end, each node a predecessor of the next (``graphlib``'s
    order: the direction work flows); ``placed`` is the order of everything
    that could be placed, ``unplaced`` the rest in the graph's own order."""

    def __init__(
        self,
        cycle: tuple[Hashable, ...],
        placed: tuple[Hashable, ...],
        unplaced: tuple[Hashable, ...],
    ) -> None:
        self.cycle = cycle
        self.placed = placed
        self.unplaced = unplaced
        super().__init__(
            "the graph holds a cycle: " + " -> ".join(str(node) for node in cycle)
        )


def _prepare[T: Hashable](
    graph: Graph[T], key: Callable[[T], SortKey] | None
) -> tuple[TopologicalSorter[T], list[T], dict[T, int], tuple[T, ...]]:
    """The prepared sorter, the nodes by rank, each node's rank, and the
    cycle ``graphlib`` found (empty when none)."""
    nodes = list(graph)
    members = set(nodes)
    by_rank = sorted(nodes, key=key) if key is not None else nodes
    rank = {node: index for index, node in enumerate(by_rank)}
    sorter: TopologicalSorter[T] = TopologicalSorter()
    for node in nodes:
        sorter.add(node, *(dep for dep in graph[node] if dep in members))
    cycle: tuple[T, ...] = ()
    try:
        sorter.prepare()
    except CycleError as found:
        # graphlib reports the cycle and leaves the sorter usable: everything
        # the cycle does not block is still handed out by get_ready()/done().
        cycle = tuple(found.args[1])
    return sorter, by_rank, rank, cycle


def _refused[T: Hashable](
    graph: Graph[T], cycle: tuple[T, ...], placed: list[T]
) -> GraphCycle:
    done = set(placed)
    return GraphCycle(
        cycle, tuple(placed), tuple(node for node in graph if node not in done)
    )


def order[T: Hashable](
    graph: Graph[T], *, key: Callable[[T], SortKey] | None = None
) -> list[T]:
    """Every node after the nodes it depends on; among those ready at once,
    the smallest by ``key`` (default: the graph's insertion order) first.
    :class:`GraphCycle` when not every node can be placed."""
    sorter, by_rank, rank, cycle = _prepare(graph, key)
    ready = [rank[node] for node in sorter.get_ready()]
    heapq.heapify(ready)
    placed: list[T] = []
    while ready:
        node = by_rank[heapq.heappop(ready)]
        placed.append(node)
        sorter.done(node)
        for following in sorter.get_ready():
            heapq.heappush(ready, rank[following])
    if len(placed) != len(by_rank):
        raise _refused(graph, cycle, placed)
    return placed


def levels[T: Hashable](
    graph: Graph[T], *, key: Callable[[T], SortKey] | None = None
) -> list[list[T]]:
    """The nodes in levels: a level's nodes depend only on earlier levels, so
    they can run together; each level ordered by ``key`` (default: the
    graph's insertion order). :class:`GraphCycle` when not every node can be
    placed."""
    sorter, by_rank, rank, cycle = _prepare(graph, key)
    result: list[list[T]] = []
    placed = 0
    level = sorted(sorter.get_ready(), key=rank.__getitem__)
    while level:
        result.append(level)
        placed += len(level)
        sorter.done(*level)
        level = sorted(sorter.get_ready(), key=rank.__getitem__)
    if placed != len(by_rank):
        raise _refused(graph, cycle, [node for level in result for node in level])
    return result
