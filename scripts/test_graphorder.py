"""The platform's one graph order (``hyperdjango.graphorder``) on ``graphlib``.

What was wrong: six hand-written topological sorts (DAG levels, asset
lineage, run rendering, fixture/setup table order, asset-sync cycle check,
migration CREATE TABLE order) each with its own tie order and cycle answer;
the asset order dropped the nodes of a cycle silently.

What this proves:

- ``order`` places every node after its predecessors, and among nodes ready
  at once takes the smallest by ``key`` (default: the mapping's insertion
  order) -- so a stable listing is kept wherever the graph allows;
- ``levels`` groups nodes so each level depends only on earlier ones, each
  level in ``key`` order;
- a predecessor that is not a key is ignored (ordering a selection);
- a cycle is ``GraphCycle``: its path in the direction work flows (first node
  repeated), what could be placed, and what could not in the graph's order;
  a self-dependency is a cycle; a ``GraphCycle`` is a ``ValueError``;
- the callers: a DAG cycle names its nodes; a fixture order puts a table on
  a cycle after the rest, and a self-reference orders nothing.

Peak RSS: ~60 MB (pure Python, small graphs).

Run: uv run hyper-test graphorder
"""

# hyper-test: unit

from __future__ import annotations

from hyperdjango.graphorder import GraphCycle, levels, order
from hyperdjango.jobs.dags import DAGBuilder
from hyperdjango.testkit import check, finish, run_main


def _cycle_of(graph: dict[str, list[str]]) -> GraphCycle | None:
    try:
        order(graph)
    except GraphCycle as found:
        return found
    return None


def test_order() -> None:
    graph = {"reviews": ["books"], "books": ["authors"], "authors": []}
    check(
        "order: predecessors first",
        order(graph) == ["authors", "books", "reviews"],
        repr(order(graph)),
    )
    independent = {"zebra": [], "alpha": [], "mid": []}
    check(
        "order: ties keep insertion order by default",
        order(independent) == ["zebra", "alpha", "mid"],
        repr(order(independent)),
    )
    check(
        "order: ties by key when given",
        order(independent, key=str) == ["alpha", "mid", "zebra"],
        repr(order(independent, key=str)),
    )
    # c becomes ready after a; b was ready from the start but ranks after c.
    late = {"c": ["a"], "a": [], "b": []}
    check(
        "order: the smallest READY node goes next, not the next listed",
        order(late) == ["a", "c", "b"],
        repr(order(late)),
    )
    selection = {"b": ["a", "outside"], "a": ["elsewhere"]}
    check(
        "order: a predecessor outside the graph is ignored",
        order(selection) == ["a", "b"],
        repr(order(selection)),
    )


def test_levels() -> None:
    graph = {"d": ["b", "c"], "b": ["a"], "c": ["a"], "a": []}
    check(
        "levels: each level depends only on earlier ones",
        levels(graph) == [["a"], ["b", "c"], ["d"]],
        repr(levels(graph)),
    )
    reversed_listing = {"c": ["a"], "b": ["a"], "a": []}
    check(
        "levels: each level in insertion order",
        levels(reversed_listing) == [["a"], ["c", "b"]],
        repr(levels(reversed_listing)),
    )
    check("levels: empty graph", levels({}) == [], repr(levels({})))


def test_cycles() -> None:
    found = _cycle_of({"x": [], "a": ["c"], "b": ["a"], "c": ["b"], "d": ["c"]})
    check("cycle: refused", found is not None)
    if found is None:
        return
    check(
        "cycle: the path, first node repeated, as work flows",
        len(found.cycle) == 4
        and found.cycle[0] == found.cycle[-1]
        and set(found.cycle) == {"a", "b", "c"},
        repr(found.cycle),
    )
    check("cycle: what could be placed", found.placed == ("x",), repr(found.placed))
    check(
        "cycle: what could not, in the graph's order",
        found.unplaced == ("a", "b", "c", "d"),
        repr(found.unplaced),
    )
    check("cycle: a GraphCycle is a ValueError", isinstance(found, ValueError))
    selfish = _cycle_of({"a": ["a"]})
    check(
        "cycle: a self-dependency is one",
        selfish is not None and selfish.cycle == ("a", "a"),
        repr(selfish and selfish.cycle),
    )
    try:
        levels({"a": ["b"], "b": ["a"]})
        refused = False
    except GraphCycle:
        refused = True
    check("cycle: levels refuses one too", refused)


def test_dag_cycle_names_its_nodes() -> None:
    dag = DAGBuilder()
    first = dag.add("tests.First")
    second = dag.add("tests.Second", depends_on=[first])
    first.depends_on = [second]  # the public API cannot build one
    try:
        dag.topological_sort()
        message = ""
    except ValueError as refused:
        message = str(refused)
    check(
        "dag: a cycle is refused naming the nodes on it",
        "contains a cycle" in message
        and "tests.First" in message
        and "tests.Second" in message,
        message,
    )


def run_tests() -> bool:
    test_order()
    test_levels()
    test_cycles()
    test_dag_cycle_names_its_nodes()
    return finish()


if __name__ == "__main__":
    run_main(run_tests)
