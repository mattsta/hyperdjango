"""Validation gate: a module-level table nothing writes is a frozendict.

Python 3.15 has an immutable mapping (PEP 814). A module-level ``dict``
literal that no code in the repository ever writes — a type map, a label
table, a status-code map — is a constant, and as a ``dict`` it is a constant
anything can mutate by accident, from any of twenty-four threads. As a
``frozendict`` the contract is the type: a write raises.

Measured before converting (the interpreter area's ``shared_*`` rows): a
frozendict reads exactly as a dict does — unpinned 3 %, pinned 103 % of
control — and a copy or ``**`` unpack locks it the same way. So this is about
immutability, not speed; the pins stay, and ``hyperdjango.immortal`` walks a
frozendict's keys and values like a tuple's members.

What this holds:

* every non-empty module-level dict literal or comprehension in
  ``hyperdjango/`` that no file in the repository writes (item assignment,
  ``del``, a mutating method, ``patch.dict``) is a ``frozendict`` — a NEW
  table written as a dict fails here with its file and line;
* every such table a module pins with ``pin_constants`` is immortal, and so
  is every key and value it holds.

A table that IS written (a registry, a cache) is out of scope by
construction: it is written, so it is not a constant.
"""

import ast
import importlib
import sys
from pathlib import Path

from hyperdjango.immortal import is_immortal

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "scripts"))
from _treescan import shipped  # noqa: E402
from _under_conversion import exempt  # noqa: E402

_SCANNED = ("hyperdjango", "scripts", "tests", "services", "benchmarks")
_MUTATORS = frozenset(
    {
        "update",
        "pop",
        "popitem",
        "setdefault",
        "clear",
        "__setitem__",
        "__delitem__",
        "__ior__",
    }
)


def _base_name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _written_names() -> frozenset[str]:
    """Every name some file writes through: item stores, deletes, mutating
    calls, augmented assignment, ``patch.dict``."""
    written: set[str] = set()
    for top in _SCANNED:
        for path in shipped((_ROOT / top), "*.py"):
            if exempt(path, "test_shared_tables_are_frozen"):
                continue
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"))
            except SyntaxError:
                continue
            for node in ast.walk(tree):
                targets: list[ast.expr] = []
                if isinstance(node, ast.Assign):
                    targets = node.targets
                elif isinstance(node, (ast.AugAssign, ast.AnnAssign)):
                    targets = [node.target]
                elif isinstance(node, ast.Delete):
                    targets = node.targets
                for target in targets:
                    if isinstance(target, ast.Subscript) and (
                        name := _base_name(target.value)
                    ):
                        written.add(name)
                    if isinstance(node, ast.AugAssign) and (name := _base_name(target)):
                        written.add(name)
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                    if node.func.attr in _MUTATORS and (
                        name := _base_name(node.func.value)
                    ):
                        written.add(name)
                    if (
                        node.func.attr == "dict"
                        and _base_name(node.func.value) == "patch"
                        and node.args
                        and (name := _base_name(node.args[0]))
                    ):
                        written.add(name)
    return frozenset(written)


def _module_tables(path: Path) -> list[tuple[int, str, ast.expr]]:
    """(line, name, value) for every module-level table literal."""
    found: list[tuple[int, str, ast.expr]] = []
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
        ):
            found.append((node.lineno, node.targets[0].id, node.value))
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.value is not None
        ):
            found.append((node.lineno, node.target.id, node.value))
    return found


def _unwrap_immortal(value: ast.expr) -> ast.expr:
    if (
        isinstance(value, ast.Call)
        and _base_name(value.func) == "immortal"
        and value.args
    ):
        return value.args[0]
    return value


def _pinned_names(path: Path) -> frozenset[str]:
    """Names a module passes to ``pin_constants(globals(), (...))``."""
    pinned: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if (
            isinstance(node, ast.Call)
            and _base_name(node.func) == "pin_constants"
            and len(node.args) == 2
            and isinstance(node.args[1], (ast.Tuple, ast.List))
        ):
            pinned.update(
                e.value
                for e in node.args[1].elts
                if isinstance(e, ast.Constant) and isinstance(e.value, str)
            )
    return frozenset(pinned)


def test_constant_tables_are_frozendicts() -> None:
    written = _written_names()
    still_dicts: list[str] = []
    # Services are held to the platform's rule: a table every thread reads
    # and nothing writes is a frozendict there too.
    tables = [
        *shipped((_ROOT / "hyperdjango"), "*.py"),
        *shipped((_ROOT / "services"), "*.py"),
    ]
    for path in sorted(tables):
        if exempt(path, "test_shared_tables_are_frozen"):
            continue
        for line, name, value in _module_tables(path):
            inner = _unwrap_immortal(value)
            is_dict_literal = (
                isinstance(inner, ast.Dict) and inner.keys
            ) or isinstance(inner, ast.DictComp)
            if is_dict_literal and name not in written:
                still_dicts.append(f"{path.relative_to(_ROOT)}:{line} {name}")
    assert not still_dicts, (
        "module-level tables nothing writes, still mutable dicts — wrap them in "
        "frozendict(...) (and annotate frozendict[K, V]):\n  "
        + "\n  ".join(still_dicts)
    )


def test_pinned_frozen_tables_stay_pinned() -> None:
    unpinned: list[str] = []
    checked = 0
    for path in sorted(shipped((_ROOT / "hyperdjango"), "*.py")):
        pinned = _pinned_names(path)
        if not pinned:
            continue
        module = importlib.import_module(
            ".".join(path.relative_to(_ROOT).with_suffix("").parts)
        )
        for name in pinned:
            table = module.__dict__.get(name)
            if not isinstance(table, frozendict):
                continue
            checked += 1
            loose = [
                repr(k)
                for k, v in table.items()
                if not (is_immortal(k) and is_immortal(v))
            ]
            if not is_immortal(table) or loose:
                unpinned.append(
                    f"{path.relative_to(_ROOT)} {name}: table pinned={is_immortal(table)}, loose={loose[:3]}"
                )
    assert checked, (
        "no pinned frozendict table found: the scan is broken, not the tree clean"
    )
    assert not unpinned, (
        "pinned frozendict tables with ordinary entries:\n  " + "\n  ".join(unpinned)
    )
