"""Gate: a dependency graph is ordered through ``hyperdjango.graphorder``.

The platform carried six hand-written topological sorts -- Kahn's algorithm
in the DAG builder, the asset graph, ``hyper jobs dags visualize`` and the
fixture/setup table order, a depth-first cycle walk for asset sync, and a
quadratic loop for migration CREATE TABLE order -- beside one use of
``graphlib.TopologicalSorter`` (``inspectdb``). Each had its own tie order and
its own answer to a cycle; one dropped the nodes of a cycle without a word.
``hyperdjango.graphorder`` (``order``, ``levels``, ``GraphCycle``) is now the
one way, on ``graphlib``.

Refused, in every tree we write (``hyperdjango/``, ``services/``,
``scripts/``, ``tests/``, ``benchmarks/``):

* importing ``graphlib`` anywhere but ``hyperdjango/graphorder.py``;
* a name ``in_degree`` / ``indegree`` (any case, any suffix such as
  ``in_degree_map``): the signature of a hand-rolled Kahn sort. A count of
  how many things depend on a node for some other purpose can take another
  name.
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

_ROOTS = ("hyperdjango", "services", "scripts", "tests", "benchmarks")

#: The one module that may import graphlib.
_OWNER = "hyperdjango/graphorder.py"

_KAHN_NAME = re.compile(r"in_?degree", re.IGNORECASE)


def violations_in(source: str, label: str) -> list[str]:
    """Every graphlib import (outside the owner) and in-degree name."""
    tree = ast.parse(source, filename=label)
    found: list[str] = []
    for node in ast.walk(tree):
        if label != _OWNER:
            if isinstance(node, ast.Import) and any(
                alias.name == "graphlib" for alias in node.names
            ):
                found.append(f"{label}:{node.lineno}: import graphlib")
            elif isinstance(node, ast.ImportFrom) and node.module == "graphlib":
                found.append(f"{label}:{node.lineno}: from graphlib import ...")
        name = (
            node.id
            if isinstance(node, ast.Name)
            else node.attr
            if isinstance(node, ast.Attribute)
            else node.arg
            if isinstance(node, ast.arg)
            else None
        )
        if name is not None and _KAHN_NAME.search(name):
            found.append(f"{label}:{node.lineno}: {name}")
    return found


def _scan() -> list[str]:
    out: list[str] = []
    for root in _ROOTS:
        for path in sorted(shipped(REPO_ROOT / root, "*.py")):
            relative = str(path.relative_to(REPO_ROOT))
            if relative == "tests/test_graph_order_through_the_platform.py":
                continue  # this file plants both in its detector test
            source = read_source(path)
            if source is None:
                continue
            out += violations_in(source, relative)
    return out


def test_the_gate_refuses_a_hand_rolled_sort() -> None:
    """The detector, on planted source."""
    kahn = (
        "def order(deps):\n"
        "    in_degree = {n: len(d) for n, d in deps.items()}\n"
        "    return [n for n in deps if in_degree[n] == 0]\n"
    )
    assert violations_in(kahn, "a.py"), "a Kahn in-degree table is refused"
    assert violations_in("from graphlib import TopologicalSorter\n", "b.py")
    assert violations_in("import graphlib\n", "c.py")
    assert violations_in("self.inDegree = 0\n", "d.py"), "any case"
    assert not violations_in("from graphlib import CycleError\n", _OWNER)
    assert not violations_in("degree = 3\nout_degree = 2\n", "e.py")


def test_graphs_are_ordered_through_the_platform() -> None:
    found = _scan()
    assert not found, (
        f"{len(found)} hand-rolled graph ordering(s). Order a dependency graph "
        "with hyperdjango.graphorder (order / levels; GraphCycle names a "
        "cycle and what could be placed):\n" + "\n".join(found)
    )
