"""Validation gate: every module-level sentinel object is pinned.

A sentinel (``_MISSING = object()``) is a process-lifetime object that code
reads by name on every call, usually as a default argument or an identity
comparison, and each read takes a reference on it from every thread. The
stdlib's own ``enum._not_given`` default had exactly this shape: calling an
enum class read 3 % of the machine's control at 24 threads until the sentinel
was pinned, and 110 % after (``docs/performance-ramp.md`` rule 17).

So a module-level sentinel is written ``immortal(object())``, through
:mod:`hyperdjango.immortal_compat` on the bootstrap spine, or pinned by name
with ``immortal(NAME)`` or ``pin_constants``. A finding names the file, the
line and the name.
"""

import ast
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "scripts"))
from _treescan import shipped  # noqa: E402
from _under_conversion import exempt  # noqa: E402


def unpinned_sentinels(source: str, label: str) -> list[str]:
    """Module-level ``NAME = object()`` left ordinary, in one module."""
    tree = ast.parse(source)
    pinned: set[str] = set()
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)):
            continue
        if (
            node.func.id == "immortal"
            and node.args
            and isinstance(node.args[0], ast.Name)
        ):
            pinned.add(node.args[0].id)
        if node.func.id == "pin_constants":
            for arg in node.args:
                if isinstance(arg, ast.Tuple):
                    pinned |= {e.value for e in arg.elts if isinstance(e, ast.Constant)}
    found: list[str] = []
    for node in tree.body:
        if not isinstance(node, (ast.Assign, ast.AnnAssign)) or node.value is None:
            continue
        value = node.value
        if not (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Name)
            and value.func.id == "object"
            and not value.args
        ):
            continue
        target = node.targets[0] if isinstance(node, ast.Assign) else node.target
        name = ast.unparse(target)
        if name not in pinned:
            found.append(f"{label}:{node.lineno}: {name} — write immortal(object())")
    return found


def test_module_sentinels_are_pinned() -> None:
    found = [
        finding
        for top in ("hyperdjango", "services")
        for path in sorted(shipped((_ROOT / top), "*.py"))
        if not exempt(path, "test_module_sentinels_pinned")
        for finding in unpinned_sentinels(
            path.read_text(), str(path.relative_to(_ROOT))
        )
    ]
    assert not found, "module-level sentinels left ordinary:\n  " + "\n  ".join(found)


def test_the_finder_tells_pinned_from_ordinary() -> None:
    source = (
        "A = object()\n"
        "B = immortal(object())\n"
        "C: object = object()\n"
        "D = object()\n"
        "immortal(D)\n"
        "E = object()\n"
        "pin_constants(globals(), ('E',))\n"
    )
    names = [
        line.split(": ")[1].split(" ")[0] for line in unpinned_sentinels(source, "s")
    ]
    assert names == ["A", "C"], names
