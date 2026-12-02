"""Validation gate: generic classes in ``hyperdjango/`` and ``services/`` are pinned.

A class with ``typing.Generic`` in its MRO — either spelling, and any subclass
of one — constructs at 2–3 % of the machine's control at twenty-four threads
unless the class is pinned, and at 99 % pinned (3.14t), 7 % against 111 % on
3.15 (the ``generic_class_construct*`` reference rows in
``benchmarks/scaling/workloads/typing_shapes.py``); an ordinary class
constructs at the control either way. Every such class is pinned
(``pin_class``, or ``immortal_compat.pin_class`` on the bootstrap spine)
right after it is defined.

Generic FUNCTIONS are no longer held here. On 3.14 a module-level PEP 695
function (``def f[T](...)``), which compiles ``CO_NESTED`` and gets no
deferred reference count, read 2 % of control called by name, and the
platform spelled them over module-level ``TypeVar``s. 3.15 loads a global by
name without taking a reference, so both spellings read at the control
(102 % / 112 %) and ruff's UP047 is on again.

A finding names the file and the class.
"""

import ast
import importlib
import sys
import typing
from pathlib import Path

from hyperdjango.immortal import is_immortal

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(_SCRIPTS))
from _treescan import shipped  # noqa: E402

_ROOT = Path(__file__).resolve().parent.parent
_TOPS = ("hyperdjango", "services")


def _module_scope(tree: ast.Module) -> list[ast.stmt]:
    """Every statement that runs at module scope — the body, and the bodies
    of the ``if``/``try``/``with`` blocks in it."""
    out: list[ast.stmt] = []
    stack: list[ast.stmt] = list(tree.body)
    while stack:
        node = stack.pop()
        out.append(node)
        if isinstance(node, ast.If):
            stack.extend(node.body)
            stack.extend(node.orelse)
        elif isinstance(node, ast.Try):
            stack.extend(node.body)
            stack.extend(node.orelse)
            stack.extend(node.finalbody)
            for handler in node.handlers:
                stack.extend(handler.body)
        elif isinstance(node, ast.With):
            stack.extend(node.body)
    return out


def _maybe_generic_classes(source: str) -> list[str]:
    """Module-level classes that may have ``typing.Generic`` in their MRO:
    type parameters, or a subscripted base."""
    return [
        node.name
        for node in _module_scope(ast.parse(source))
        if isinstance(node, ast.ClassDef)
        and (node.type_params or any(isinstance(b, ast.Subscript) for b in node.bases))
    ]


def _sources() -> list[tuple[Path, str]]:
    return [
        (path, path.read_text())
        for top in _TOPS
        for path in sorted(shipped((_ROOT / top), "*.py"))
    ]


def _module_name(path: Path) -> str:
    return ".".join(path.relative_to(_ROOT).with_suffix("").parts)


def test_generic_classes_are_pinned() -> None:
    found: list[str] = []
    checked = 0
    for path, source in _sources():
        names = _maybe_generic_classes(source)
        if not names:
            continue
        module = importlib.import_module(_module_name(path))
        for name in names:
            cls = module.__dict__[name]
            if typing.Generic not in cls.__mro__:
                continue
            checked += 1
            if not is_immortal(cls):
                found.append(
                    f"{path.relative_to(_ROOT)}: class {name} — pin_class({name}) "
                    "after the class"
                )
    assert checked, "no generic class found: the scan is broken, not the tree clean"
    assert not found, (
        "classes with typing.Generic in their MRO that are not pinned "
        "(2-3 % of control constructed from 24 threads, 99 % pinned):\n  "
        + "\n  ".join(found)
    )
