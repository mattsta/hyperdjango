"""Gate: byte sizes are read and printed through ``hyperdjango.units``.

The same spelling meant two sizes: the log sink's table read "MB" as 1024**2,
``ByteSize`` and the units module as 10**6, and ``humanize.filesizeformat`` and
``hyper jobs stats`` divided by 1024 and printed "MB". The data dimension in
``hyperdjango/units.py`` is the rule (SI prefixes decimal, IEC binary), and
``units.parse_byte_size`` / ``units.format_byte_size`` are the one grammar and
the one formatter.

Refused outside ``hyperdjango/units.py`` in ``hyperdjango/`` and
``services/``: a literal collection (dict, list, tuple, set -- or a list of
tuples) naming two or more byte units (``"KB": 1024``, ``("B", "KB", "MB")``,
``[(1024**2, "MB"), ...]``): the signature of a private unit table.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

_ROOTS = ("hyperdjango", "services")
_OWNER = "hyperdjango/units.py"

_BYTE_UNITS = frozenset(
    {"kb", "mb", "gb", "tb", "pb", "kib", "mib", "gib", "tib", "pib"}
)


def _unit_names(node: ast.AST) -> set[str]:
    """Byte-unit strings among a collection's elements (one tuple deep)."""
    if isinstance(node, ast.Dict):
        elements: list[ast.AST] = [k for k in node.keys if k is not None]
    elif isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        elements = list(node.elts)
    else:
        return set()
    found: set[str] = set()
    for element in elements:
        inner = element.elts if isinstance(element, ast.Tuple) else [element]
        for item in inner:
            if (
                isinstance(item, ast.Constant)
                and isinstance(item.value, str)
                and item.value.lower() in _BYTE_UNITS
            ):
                found.add(item.value.lower())
    return found


def violations_in(source: str, label: str) -> list[str]:
    if label == _OWNER:
        return []
    tree = ast.parse(source, filename=label)
    return [
        f"{label}:{node.lineno}: a byte-unit table {sorted(names)}"
        for node in ast.walk(tree)
        if len(names := _unit_names(node)) >= 2
    ]


def _scan() -> list[str]:
    out: list[str] = []
    for root in _ROOTS:
        for path in sorted(shipped(REPO_ROOT / root, "*.py")):
            relative = str(path.relative_to(REPO_ROOT))
            source = read_source(path)
            if source is None:
                continue
            out += violations_in(source, relative)
    return out


def test_the_gate_refuses_a_private_unit_table() -> None:
    assert violations_in('U = {"B": 1, "KB": 1024, "MB": 1024**2}\n', "a.py")
    assert violations_in('for u in ("B", "KB", "MB"):\n    pass\n', "b.py")
    assert violations_in('L = [(1024**2, "MB"), (1024, "KB")]\n', "c.py")
    assert violations_in('U = {"kib": 1024, "mib": 1024**2}\n', "d.py")
    assert not violations_in('U = {"KB": 1000, "MB": 10**6}\n', _OWNER)
    assert not violations_in('x = ("MB", "seconds")\n', "e.py"), "one unit"


def test_byte_sizes_go_through_the_platform() -> None:
    found = _scan()
    assert not found, (
        f"{len(found)} private byte-unit table(s). Read a size with "
        "hyperdjango.units.parse_byte_size and print one with "
        "hyperdjango.units.format_byte_size (SI decimal, IEC binary):\n"
        + "\n".join(found)
    )
