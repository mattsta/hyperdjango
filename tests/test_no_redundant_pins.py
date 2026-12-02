"""Validation gate: ``pin_constants`` names nothing the interpreter keeps immortal anyway.

A pin is a claim that the object would otherwise be an ordinary, contended
reference count. For some values the interpreter has already made it
immortal, and the pin claims something false:

* ``None``, ``True``, ``False`` — static objects;
* an ``int`` in the small-int cache, -5..1024 on 3.15 (it was -5..256: a
  limit such as ``EMAIL_MAX_LENGTH = 320`` became cached by the upgrade);
* an interned ``str`` — on 3.14+ every string constant a code object holds is
  interned, and interned strings are immortal.

Twenty such names were found and removed on 3.15 (2026-10-09). A new one
fails here with its module and name. Measured pins of OTHER objects stay:
B7 showed 3.15 does not make an ordinary shared object immortal on its own
(module object read unpinned 4 % vs pinned 101 % of control).
"""

import ast
import importlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from _treescan import shipped  # noqa: E402

_ROOT = Path(__file__).resolve().parent.parent
_SMALL_INT_MIN = -5
_SMALL_INT_MAX = 1024


def _pinned_names(path: Path) -> list[str]:
    names: list[str] = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "pin_constants"
            and len(node.args) == 2
            and isinstance(node.args[1], (ast.Tuple, ast.List))
        ):
            names += [
                e.value
                for e in node.args[1].elts
                if isinstance(e, ast.Constant) and isinstance(e.value, str)
            ]
    return names


def _already_immortal(value: object) -> str:
    if value is None or isinstance(value, bool):
        return "a static object"
    if type(value) is int and _SMALL_INT_MIN <= value <= _SMALL_INT_MAX:
        return f"a cached small int ({_SMALL_INT_MIN}..{_SMALL_INT_MAX})"
    if type(value) is str and sys._is_interned(value):
        return "an interned (immortal) str"
    return ""


def test_no_pin_names_an_already_immortal_value() -> None:
    redundant: list[str] = []
    checked = 0
    for path in sorted(shipped((_ROOT / "hyperdjango"), "*.py")):
        names = _pinned_names(path)
        if not names:
            continue
        module = importlib.import_module(
            ".".join(path.relative_to(_ROOT).with_suffix("").parts)
        )
        for name in names:
            checked += 1
            why = _already_immortal(module.__dict__[name])
            if why:
                redundant.append(f"{path.relative_to(_ROOT)}: {name} is {why}")
    assert checked, (
        "no pin_constants call found: the scan is broken, not the tree clean"
    )
    assert not redundant, (
        "pins of values the interpreter keeps immortal anyway — remove them from "
        "the pin_constants call:\n  " + "\n  ".join(redundant)
    )
