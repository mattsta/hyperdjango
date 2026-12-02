"""Validation gate: enums in ``hyperdjango/`` and ``services/`` are the platform's.

``hyperdjango.enums`` defines ``Enum``, ``StrEnum`` and ``IntEnum`` whose
``value`` and ``name`` are builtin properties: the standard library's
``enum.property`` read ``member.value`` at 0.17x from eight threads of one
thread's rate on 3.14t, the platform's at 2.8x, and its classes and members
are pinned as they are created. A class built on the standard library's
``Enum``, ``StrEnum`` or ``IntEnum`` is refused here, naming the file, the
class and the platform base to use. ``Flag``/``IntFlag`` are not concerned.
"""

import ast
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "scripts"))
from _treescan import shipped  # noqa: E402
from _under_conversion import exempt  # noqa: E402

_NAMES = {"Enum", "StrEnum", "IntEnum"}
_EXEMPT = {_ROOT / "hyperdjango" / "enums.py"}


def _findings() -> list[str]:
    found: list[str] = []
    for top in ("hyperdjango", "services"):
        for path in sorted(shipped((_ROOT / top), "*.py")):
            if exempt(path, "test_enums_through_the_platform"):
                continue
            if path in _EXEMPT:
                continue
            tree = ast.parse(path.read_text())
            from_enum = {
                alias.asname or alias.name
                for node in ast.walk(tree)
                if isinstance(node, ast.ImportFrom) and node.module == "enum"
                for alias in node.names
                if alias.name in _NAMES
            }
            for node in ast.walk(tree):
                if not isinstance(node, ast.ClassDef):
                    continue
                for base in node.bases:
                    stdlib = (
                        isinstance(base, ast.Attribute)
                        and isinstance(base.value, ast.Name)
                        and base.value.id == "enum"
                        and base.attr in _NAMES
                    ) or (isinstance(base, ast.Name) and base.id in from_enum)
                    if stdlib:
                        found.append(
                            f"{path.relative_to(_ROOT)}:{node.lineno}: class "
                            f"{node.name} — use hyperdjango.enums"
                        )
    return found


def test_enums_are_the_platforms() -> None:
    found = _findings()
    assert not found, (
        "enum classes built on the standard library's Enum/StrEnum/IntEnum "
        "(their value/name do not scale; the platform's are pinned):\n  "
        + "\n  ".join(found)
    )
