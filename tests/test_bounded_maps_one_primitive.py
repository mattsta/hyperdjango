"""Gate: a bounded FIFO/LRU map is ``hyperdjango.boundedmap``, nowhere else.

``hyperdjango/`` and ``services/`` held nine hand-rolled bounded maps, each
with its own eviction loop and its own idea of what a concurrent reader may
do; one of them (the template loader's resolved-path cache, a builtin dict
evicted with ``next(iter(...))`` and no lock) raised ``RuntimeError`` out of a
render under concurrent stores and lost its bound
(``scripts/probe_shared_ordereddict.py``). They are one primitive now —
``BoundedMap`` (count and/or byte budget, FIFO or LRU, one writer, free
readers), held per thread (``ThreadBoundedMap``), behind its own lock
(``LockedBoundedMap``) or under the caller's lock.

Refused outside the owner, by AST (a comment or docstring naming them is not
code):

* ``x.popitem(last=False)`` / ``x.popitem(False)`` — oldest-first eviction;
* ``x.move_to_end(...)`` — LRU reordering;
* ``OrderedDict`` — imported, or reached as ``collections.OrderedDict``;
* front-of-dict eviction — ``next(iter(m))`` in a function that also
  ``del m[...]`` or ``m.pop(...)`` the same ``m``;
* clear-on-full — an ``if`` that tests ``len(m) >=`` (or ``>``) a bound and,
  as one of its own statements, empties a map (``x.clear()``) or rebinds one
  to an empty ``{}`` / ``dict()`` / ``set()``. That is a third eviction policy
  (everything goes when the bound is reached) and the platform keeps none: a
  full memo gives up its oldest entry (``BoundedMap``), so a hot entry is not
  thrown away with every cold one.

One line may be exempted by a ``# bounded-map: <why>`` comment on it or the
line above: an LRU reorder of a ``BoundedMap`` inlined under its owner's lock
where a measured hit cannot afford the extra frame, or a board that starts
over BEFORE an ask that would not fit it, because an entry lost mid-ask would
read as "nothing there" rather than "not known" (the marketplace's spot and
book boards). The allowlist names each file and why. A listed file that no
longer holds a finding fails too, so the list only shrinks.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

_ROOTS = ("hyperdjango", "services")

#: Files allowed hand-rolled eviction, and why.
_ALLOWED: dict[str, str] = {
    "hyperdjango/boundedmap.py": "the owner",
    "hyperdjango/ttlcache.py": (
        "TTLCache: expiry-ordered reclaim plus one second chance per read "
        "entry -- a TTL policy, not a FIFO/LRU bound"
    ),
    "hyperdjango/cache.py": (
        "LocMemCache's shared store: CLOCK (a reference bit set by lock-free "
        "reads, swept on insert), whose all-bits-set fallback takes the "
        "oldest -- chosen by scripts/bench_locmem_read_shapes.py"
    ),
}


def _is_next_iter(node: ast.AST) -> str | None:
    """The source of ``m`` when ``node`` is ``next(iter(m))`` over a name or
    attribute (a mapping's keys), else None."""
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "next"
        and len(node.args) == 1
        and isinstance(node.args[0], ast.Call)
        and isinstance(node.args[0].func, ast.Name)
        and node.args[0].func.id == "iter"
        and len(node.args[0].args) == 1
        and isinstance(node.args[0].args[0], (ast.Name, ast.Attribute))
    ):
        return ast.unparse(node.args[0].args[0])
    return None


def _removed_from(scope: ast.AST) -> set[str]:
    """Every mapping a scope deletes from or pops from, as source text."""
    removed: set[str] = set()
    for node in ast.walk(scope):
        if isinstance(node, ast.Delete):
            for target in node.targets:
                if isinstance(target, ast.Subscript):
                    removed.add(ast.unparse(target.value))
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "pop"
        ):
            removed.add(ast.unparse(node.func.value))
    return removed


def _marked(lines: list[str], lineno: int) -> bool:
    """A ``# bounded-map: <why>`` comment on the call's line or the line
    above exempts one LRU reorder of a ``BoundedMap`` inlined under its
    owner's lock -- the reason is required."""
    for line in lines[max(0, lineno - 2) : lineno]:
        _, marker, why = line.partition("# bounded-map:")
        if marker and why.strip():
            return True
    return False


#: What a full map is emptied INTO when it is rebound rather than cleared.
_EMPTY_CONTAINER_CALLS = frozenset({"dict", "set"})


def _measured_lengths(test: ast.AST) -> set[str]:
    """Every ``m`` a condition compares ``len(m)`` of with ``>=`` or ``>`` --
    the test of a map that has reached its size."""
    measured: set[str] = set()
    for node in ast.walk(test):
        if not isinstance(node, ast.Compare) or not any(
            isinstance(op, (ast.GtE, ast.Gt)) for op in node.ops
        ):
            continue
        for side in (node.left, *node.comparators):
            for call in ast.walk(side):
                if (
                    isinstance(call, ast.Call)
                    and isinstance(call.func, ast.Name)
                    and call.func.id == "len"
                    and len(call.args) == 1
                ):
                    measured.add(ast.unparse(call.args[0]))
    return measured


def _empties(stmt: ast.stmt) -> str | None:
    """What ``stmt`` empties when it is ``x.clear()`` or a rebinding to an
    empty dict or set; else None."""
    if (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Call)
        and isinstance(stmt.value.func, ast.Attribute)
        and stmt.value.func.attr == "clear"
        and not stmt.value.args
    ):
        return ast.unparse(stmt.value.func.value)
    if isinstance(stmt, ast.Assign):
        value = stmt.value
        empty = (isinstance(value, ast.Dict) and not value.keys) or (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Name)
            and value.func.id in _EMPTY_CONTAINER_CALLS
            and not value.args
            and not value.keywords
        )
        if empty:
            return " = ".join(ast.unparse(t) for t in stmt.targets)
    return None


def violations_in(source: str, label: str) -> list[str]:
    tree = ast.parse(source, filename=label)
    lines = source.splitlines()
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            attr = node.func.attr
            if attr == "popitem":
                oldest = any(
                    kw.arg == "last"
                    and isinstance(kw.value, ast.Constant)
                    and kw.value.value is False
                    for kw in node.keywords
                ) or (
                    len(node.args) == 1
                    and isinstance(node.args[0], ast.Constant)
                    and node.args[0].value is False
                )
                if oldest:
                    found.append(f"{label}:{node.lineno}: popitem(last=False)")
            elif attr == "move_to_end" and not _marked(lines, node.lineno):
                found.append(f"{label}:{node.lineno}: move_to_end")
        elif isinstance(node, ast.If) and _measured_lengths(node.test):
            for stmt in node.body:
                emptied = _empties(stmt)
                if emptied is not None and not _marked(lines, stmt.lineno):
                    found.append(f"{label}:{stmt.lineno}: clear-on-full of {emptied}")
        elif isinstance(node, ast.ImportFrom) and node.module == "collections":
            if any(alias.name == "OrderedDict" for alias in node.names):
                found.append(
                    f"{label}:{node.lineno}: from collections import OrderedDict"
                )
        elif (
            isinstance(node, ast.Attribute)
            and node.attr == "OrderedDict"
            and isinstance(node.value, ast.Name)
            and node.value.id == "collections"
        ):
            found.append(f"{label}:{node.lineno}: collections.OrderedDict")
    for scope in ast.walk(tree):
        if not isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        removed = _removed_from(scope)
        for node in ast.walk(scope):
            front = _is_next_iter(node)
            if front is not None and front in removed:
                found.append(
                    f"{label}:{node.lineno}: front-of-dict eviction of {front}"
                )
    return found


def _scan() -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for root in _ROOTS:
        for path in sorted(shipped(REPO_ROOT / root, "*.py")):
            relative = str(path.relative_to(REPO_ROOT))
            source = read_source(path)
            if source is None:
                continue
            found = violations_in(source, relative)
            if found:
                out[relative] = found
    return out


def test_the_detector_sees_every_shape() -> None:
    fifo = (
        "from collections import OrderedDict\n"
        "c = OrderedDict()\n"
        "def store(k, v):\n"
        "    if len(c) >= 8:\n"
        "        c.popitem(last=False)\n"
        "    c[k] = v\n"
    )
    assert len(violations_in(fifo, "a.py")) == 2
    lru = "import collections\nc = collections.OrderedDict()\nc.move_to_end(1)\n"
    assert len(violations_in(lru, "b.py")) == 2
    positional = "c.popitem(False)\n"
    assert len(violations_in(positional, "c.py")) == 1
    front_del = (
        "def store(front, k, v):\n"
        "    if len(front) >= 8:\n"
        "        del front[next(iter(front))]\n"
        "    front[k] = v\n"
    )
    assert len(violations_in(front_del, "d.py")) == 1
    front_pop = (
        "def store(self, k, v):\n"
        "    oldest = next(iter(self._cache))\n"
        "    self._cache.pop(oldest, None)\n"
    )
    assert len(violations_in(front_pop, "e.py")) == 1
    # Reading the first key, or the newest item, is not eviction.
    benign = (
        "def first(m):\n"
        "    return next(iter(m))\n"
        "def newest(m):\n"
        "    return m.popitem()\n"
        "def only(row):\n"
        "    return next(iter(row.values()))\n"
    )
    assert violations_in(benign, "f.py") == []
    # A marked, reasoned LRU reorder is exempt; a marker with no reason is not.
    marked = (
        "def hit(cache, k):\n"
        "    # bounded-map: the LRU read inlined under the owner's lock\n"
        "    cache.move_to_end(k)\n"
    )
    assert violations_in(marked, "h.py") == []
    unreasoned = "def hit(cache, k):\n    cache.move_to_end(k)  # bounded-map:\n"
    assert len(violations_in(unreasoned, "i.py")) == 1
    # A docstring naming the shapes is not code.
    prose = '"""popitem(last=False), move_to_end, OrderedDict"""\n'
    assert violations_in(prose, "g.py") == []
    # Emptying a map because it reached its size: cleared, or rebound empty
    # (a chained rebinding too), whichever map the test measured.
    cleared = (
        "def store(table, k, v):\n"
        "    if len(table) >= 512:\n"
        "        table.clear()\n"
        "    table[k] = v\n"
    )
    assert len(violations_in(cleared, "j.py")) == 1
    coupled = (
        "def store(state, k, v):\n"
        "    if len(state.handles) >= 512:\n"
        "        state.handles.clear()\n"
        "        state.keys.clear()\n"
    )
    assert len(violations_in(coupled, "k.py")) == 2
    rebound = (
        "def store(self, k):\n"
        "    table = self._seen\n"
        "    if len(table) > 64:\n"
        "        table = self._seen = set()\n"
        "    table.add(k)\n"
        "def slot():\n"
        "    held = read()\n"
        "    if held is None or len(held) >= 64:\n"
        "        held = {}\n"
        "    return held\n"
    )
    assert len(violations_in(rebound, "l.py")) == 2
    # A size test that empties nothing of its own, a queue's overflow policy
    # nested a level down, a truncated string, a full batch swapped out to be
    # flushed, and a marked, reasoned start-over are not clear-on-full.
    not_eviction = (
        "def offer(self, pending, msg):\n"
        "    if len(pending) >= self.max_queue:\n"
        "        if self.close_on_overflow:\n"
        "            pending.clear()\n"
        "        return\n"
        "def cut(text):\n"
        "    if len(text) > 40:\n"
        "        text = text[:37]\n"
        "    return text\n"
        "def flush(self):\n"
        "    if len(self._buffer) >= self._batch_size:\n"
        "        self._buffer = []\n"
        "def ask(board, unseen):\n"
        "    if len(board) + len(unseen) > 64:\n"
        "        # bounded-map: started over before the ask, never mid-ask\n"
        "        board.clear()\n"
    )
    assert violations_in(not_eviction, "m.py") == []


def test_bounded_maps_come_from_the_primitive() -> None:
    found = _scan()
    outside = {f: v for f, v in found.items() if f not in _ALLOWED}
    assert not outside, (
        "hand-rolled bounded maps outside hyperdjango.boundedmap (use "
        "BoundedMap / ThreadBoundedMap / LockedBoundedMap, or name the file "
        "and why in _ALLOWED):\n  "
        + "\n  ".join(line for lines in outside.values() for line in lines)
    )


def test_the_allowlist_is_not_stale() -> None:
    found = _scan()
    stale = sorted(f for f in _ALLOWED if f not in found)
    assert not stale, f"allowlisted files with nothing left to allow: {stale}"
