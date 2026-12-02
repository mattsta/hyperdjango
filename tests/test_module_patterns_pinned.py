"""Validation gate: every module-level compiled pattern is pinned.

A ``re.compile`` at module level is a process-lifetime object, and the code
that matches with it reads it by name on every call — one reference count
every matching thread writes (rule 1, ``docs/performance-ramp.md``). The email
check measured it: ``is_valid_email`` read 7 % of the machine's control at 24
threads with its pattern ordinary and 119 % with the pattern and its length
constant pinned, and ``User(...)``, which runs it on every construction, went
from 54 % to 112 %.

So a module-level pattern is written ``immortal(re.compile(...))``, with
:func:`hyperdjango.immortal_compat.immortal` (which is the real one whenever
the extension is loaded, and safe on the bootstrap spine), or named in a
``pin_constants`` call. A finding names the file, the line and the name.
"""

import ast
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "scripts"))
from _treescan import shipped  # noqa: E402
from _under_conversion import exempt  # noqa: E402

_COMPILE = {"re.compile", "_re.compile"}


def unpinned_patterns(source: str, label: str) -> list[str]:
    """Module-level ``NAME = re.compile(...)`` not pinned, in one module."""
    tree = ast.parse(source)
    pinned: set[str] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "pin_constants"
        ):
            for arg in node.args:
                if isinstance(arg, ast.Tuple):
                    pinned |= {e.value for e in arg.elts if isinstance(e, ast.Constant)}
    found: list[str] = []
    for node in tree.body:
        if not isinstance(node, (ast.Assign, ast.AnnAssign)) or node.value is None:
            continue
        value = node.value
        if not (isinstance(value, ast.Call) and ast.unparse(value.func) in _COMPILE):
            continue
        target = node.targets[0] if isinstance(node, ast.Assign) else node.target
        name = ast.unparse(target)
        if name not in pinned:
            found.append(
                f"{label}:{node.lineno}: {name} — write immortal(re.compile(...))"
            )
    return found


def test_module_patterns_are_pinned() -> None:
    found = [
        finding
        for top in ("hyperdjango", "services")
        for path in sorted(shipped((_ROOT / top), "*.py"))
        if not exempt(path, "test_module_patterns_pinned")
        for finding in unpinned_patterns(path.read_text(), str(path.relative_to(_ROOT)))
    ]
    assert not found, (
        "module-level compiled patterns left ordinary (a shared reference "
        "count per match):\n  " + "\n  ".join(found)
    )


def test_the_finder_tells_pinned_from_ordinary() -> None:
    source = (
        "import re\n"
        "A = re.compile('a')\n"
        "B = immortal(re.compile('b'))\n"
        "C: re.Pattern[str] = re.compile('c')\n"
        "D = re.compile('d')\n"
        "pin_constants(globals(), ('D',))\n"
    )
    names = [
        line.split(": ")[1].split(" ")[0] for line in unpinned_patterns(source, "s")
    ]
    assert names == ["A", "C"], names
