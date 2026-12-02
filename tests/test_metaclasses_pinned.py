"""Validation gate: every metaclass the platform defines or builds on is pinned.

``isinstance(x, C)``/``issubclass(X, C)`` against a class whose metaclass is not
``type`` itself looks ``__instancecheck__``/``__subclasscheck__`` up on the
metaclass whenever the answer is not an exact type match, and takes a
reference on the metaclass and on the descriptor it lands on. With either one
ordinary, a False ``isinstance`` against such a class read 5 % of the
machine's control at 24 threads; pinned, 96-106 %. Every model, enum, form and
serializer class has such a metaclass, and serializers, guards, validators and
JSON writers ask exactly this question of every value.

Held here: ``type``'s two descriptors and the metaclasses the platform's enums
are built on (pinned in :mod:`hyperdjango.immortal`), and every metaclass
defined in ``hyperdjango/`` or ``services/`` (pinned where it is defined). A
finding names the file and the class.
"""

import ast
import enum
import importlib
import sys
from pathlib import Path

from hyperdjango import enums
from hyperdjango.immortal import is_immortal

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(_SCRIPTS))
from _treescan import shipped  # noqa: E402

_ROOT = Path(__file__).resolve().parent.parent


def _base_name(node: ast.expr) -> str:
    return node.attr if isinstance(node, ast.Attribute) else ast.unparse(node)


def _metaclass_candidates(source: str) -> list[str]:
    """Module-level classes whose base reads as a metaclass by its name."""
    return [
        node.name
        for node in ast.parse(source).body
        if isinstance(node, ast.ClassDef)
        and any(
            (name := _base_name(base)) == "type"
            or name.endswith("Meta")
            or name.endswith("EnumType")
            for base in node.bases
        )
    ]


def test_the_lookup_targets_are_pinned() -> None:
    assert is_immortal(type.__dict__["__instancecheck__"])
    assert is_immortal(type.__dict__["__subclasscheck__"])
    assert is_immortal(enum.EnumType)
    assert is_immortal(type(enums.Enum))
    # `EnumType.__call__`'s default for `names`, passed on every enum call.
    assert is_immortal(enum._not_given)


def test_every_platform_metaclass_is_pinned() -> None:
    found: list[str] = []
    checked = 0
    for top in ("hyperdjango", "services"):
        for path in sorted(shipped((_ROOT / top), "*.py")):
            names = _metaclass_candidates(path.read_text())
            if not names:
                continue
            module = importlib.import_module(
                ".".join(path.relative_to(_ROOT).with_suffix("").parts)
            )
            for name in names:
                cls = module.__dict__[name]
                if not issubclass(cls, type):
                    continue
                checked += 1
                if not is_immortal(cls):
                    found.append(
                        f"{path.relative_to(_ROOT)}: class {name} — pin_class({name})"
                    )
    assert checked >= 5, f"only {checked} metaclasses found: the scan is broken"
    assert not found, "metaclasses left ordinary:\n  " + "\n  ".join(found)
