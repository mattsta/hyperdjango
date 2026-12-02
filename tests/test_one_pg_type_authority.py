"""Validation gate: one table maps a Python type to its PostgreSQL type.

``hyperdjango.pgtypes.PG_TYPES`` is that table. The DDL generator reads the
column type an annotation declares through it, and the expression compiler
reads the cast a literal takes through it. They were two tables — one in the
migration engine keyed by type name, one beside the expression classes keyed
by type — kept apart only because each module imports the other's neighbours,
and a type added to one would have been silently missing from the other: a
column declared one way and a literal of the same Python type bound another.

The gate walks every module under ``hyperdjango/`` (and ``services/``) and
refuses a dict literal outside ``pgtypes.py`` that maps Python types — as
classes (``int``, ``decimal.Decimal``) or as their names (``"int"``,
``"Decimal"``) — to PostgreSQL type names. Tables keyed by PostgreSQL's own
catalogue names (``"int4"``, ``"float8"``) are a different question and are
not matched: their keys are not Python type names.

The allowlist is EMPTY and may only shrink.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, repo_files  # noqa: E402

from hyperdjango.pgtypes import COLUMN_TYPES_BY_NAME, PG_TYPES  # noqa: E402

SCAN_DIRS = ("hyperdjango", "services")
AUTHORITY = REPO_ROOT / "hyperdjango" / "pgtypes.py"

# Python types as a mapping key names them, bare or module-qualified.
_PY_TYPE_NAMES = frozenset(
    {kind.__name__ for kind in PG_TYPES} | {"uuid", "Decimal", "UUID"}
)
# Names that are both a Python type and a pg_catalog type name.
_CATALOGUE_NAMES = frozenset({"bool", "date", "time", "uuid"})
# The PostgreSQL types a Python type maps to, plus the widths and zoned forms
# a literal of one takes.
_PG_TYPE_NAMES = frozenset(
    {*PG_TYPES.values(), *COLUMN_TYPES_BY_NAME.values()}
    | {"BIGINT", "SMALLINT", "REAL", "TIMESTAMP", "TIMETZ", "VARCHAR", "JSON"}
)
# A table this many entries wide is a mapping, not an incidental pair.
_MIN_ENTRIES = 3

_ALLOWED: dict[str, str] = {}


def _key_is_python_type(key: ast.expr | None) -> bool:
    if isinstance(key, ast.Name):
        return key.id in _PY_TYPE_NAMES
    if isinstance(key, ast.Attribute):
        return key.attr in _PY_TYPE_NAMES
    if isinstance(key, ast.Constant) and isinstance(key.value, str):
        # A few Python type names are also PostgreSQL catalogue names; as a
        # string key they say nothing about which side the table maps from.
        return key.value in _PY_TYPE_NAMES and key.value not in _CATALOGUE_NAMES
    return False


def _value_is_pg_type(value: ast.expr) -> bool:
    return (
        isinstance(value, ast.Constant)
        and isinstance(value.value, str)
        and value.value.split("(", 1)[0].strip() in _PG_TYPE_NAMES
    )


def type_maps_in(source: str, filename: str) -> list[int]:
    """Line numbers of every Python-type → PostgreSQL-type dict literal."""
    found: list[int] = []
    for node in ast.walk(ast.parse(source, filename=filename)):
        if not isinstance(node, ast.Dict):
            continue
        pairs = sum(
            1
            for key, value in zip(node.keys, node.values, strict=True)
            if _key_is_python_type(key) and _value_is_pg_type(value)
        )
        if pairs >= _MIN_ENTRIES:
            found.append(node.lineno)
    return found


def _files() -> list[Path]:
    shipped = repo_files(REPO_ROOT)
    bases = [(REPO_ROOT / name).resolve() for name in SCAN_DIRS]
    return sorted(
        path
        for path in shipped
        if path.suffix == ".py" and any(path.is_relative_to(b) for b in bases)
    )


def test_detector_finds_a_second_map() -> None:
    by_type = (
        "import decimal\nM = {int: 'INTEGER', float: 'DOUBLE PRECISION', "
        "decimal.Decimal: 'NUMERIC'}\n"
    )
    by_name = "M = {'int': 'BIGINT', 'str': 'TEXT', 'datetime': 'TIMESTAMPTZ'}\n"
    catalogue = (
        "M = {'int4': 'INTEGER', 'float8': 'DOUBLE PRECISION', 'bool': 'BOOLEAN', "
        "'date': 'DATE', 'time': 'TIME'}\n"
    )
    labels = "M = {int: 'integer', str: 'string', bool: 'boolean'}\n"
    assert type_maps_in(by_type, "t.py") == [2]
    assert type_maps_in(by_name, "t.py") == [1]
    assert type_maps_in(catalogue, "t.py") == []
    assert type_maps_in(labels, "t.py") == []


def test_the_authority_is_one_table() -> None:
    # The detector sees the authority's own table, and only that one: the
    # name-keyed view is derived from it rather than written out again.
    assert len(type_maps_in(AUTHORITY.read_text(), str(AUTHORITY))) == 1


def test_no_second_python_to_pg_type_map() -> None:
    offenders: list[str] = []
    for path in _files():
        if path.resolve() == AUTHORITY.resolve():
            continue
        rel = str(path.relative_to(REPO_ROOT))
        if rel in _ALLOWED:
            continue
        source = read_source(path)
        if source is None:
            continue
        offenders.extend(f"{rel}:{line}" for line in type_maps_in(source, rel))
    assert not offenders, (
        "A second Python-type → PostgreSQL-type table; read hyperdjango.pgtypes "
        "instead: " + ", ".join(offenders)
    )


def test_allowlist_names_live_offenders() -> None:
    for rel in _ALLOWED:
        path = REPO_ROOT / rel
        source = read_source(path)
        assert source is not None and type_maps_in(source, rel), (
            f"{rel} no longer holds a type map; drop it from the allowlist"
        )
