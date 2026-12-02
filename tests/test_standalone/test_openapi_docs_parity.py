"""The type-mapping tables in docs/openapi.md must be what openapi.py emits.

Those tables are the contract a reader plans against — they decide whether a
generated client expects a `string` with `format: date-time` or an integer —
and nothing tied them to the code, so they drifted and were corrected by hand.
This gate reads the tables out of the document and drives the real schema
resolver with each annotation they describe, in both directions: every row must
be true, and every mapping the code knows must have a row. Adding a type
without documenting it fails here, and so does documenting one the code does
not emit.
"""

import datetime
import decimal
import json
import pathlib
import re
import uuid
from typing import Optional

from hyperdjango.openapi import _TYPE_MAP, _TYPE_NAME_MAP, _python_type_to_schema

_ROOT = pathlib.Path(__file__).resolve().parents[2]
_DOC = _ROOT / "docs" / "openapi.md"

# The name a documentation cell uses for a type, resolved to the type itself.
# A lookup, not a second copy of the mapping under test: what each type maps TO
# comes from the code every time.
_NAMED_TYPES: dict[str, type] = {
    "str": str,
    "int": int,
    "float": float,
    "bool": bool,
    "bytes": bytes,
    "dict": dict,
    "frozendict": frozendict,
    "list": list,
    "datetime": datetime.datetime,
    "date": datetime.date,
    "time": datetime.time,
    "Decimal": decimal.Decimal,
    "UUID": uuid.UUID,
}

# The annotation each composite row is written as. Spelled out rather than
# eval'd so a reworded row fails the coverage assertion instead of quietly
# testing something else.
_COMPOSITE_ANNOTATIONS: dict[str, object] = {
    "int | None": int | None,
    # The document has a row for this exact spelling, and the row is what is
    # under test — rewriting it as `str | None` would test the neighbouring
    # row twice and leave this one unchecked.
    "Optional[str]": Optional[str],  # noqa: UP045
    "int | str": int | str,
    "list[int]": list[int],
    "dict[str, int]": dict[str, int],
    "frozendict[str, int]": frozendict[str, int],
}

_ESCAPED_PIPE = "\x00pipe\x00"


def _table_after(heading: str) -> list[list[str]]:
    """The cells of the first markdown table following ``heading``."""
    lines = _DOC.read_text(encoding="utf-8").splitlines()
    start = next(i for i, line in enumerate(lines) if line.strip() == heading)
    rows: list[list[str]] = []
    for line in lines[start + 1 :]:
        stripped = line.strip()
        if not stripped.startswith("|"):
            if rows:
                break
            continue
        cells = [
            c.strip().replace(_ESCAPED_PIPE, "|")
            for c in stripped.replace("\\|", _ESCAPED_PIPE).strip("|").split("|")
        ]
        rows.append(cells)
    # Drop the header row and its `---` separator.
    return rows[2:]


def _unwrap_code(cell: str) -> str:
    """The contents of a cell that is a single code span."""
    match = re.match(r"^`(.*)`$", cell)
    return match.group(1) if match else cell


def _scalar_rows() -> list[tuple[str, str, str]]:
    return [
        (_unwrap_code(a), _unwrap_code(b), _unwrap_code(c))
        for a, b, c in _table_after("## Type Mapping")
    ]


def test_the_scalar_table_has_the_rows_it_is_supposed_to_have():
    """A parser that silently read nothing would make every other test vacuous."""
    rows = _scalar_rows()
    assert len(rows) == 13, rows
    assert rows[0] == ("str", "string", "—"), rows[0]


def test_every_documented_scalar_type_emits_what_the_table_claims():
    for name, want_type, want_format in _scalar_rows():
        python_type = _NAMED_TYPES.get(name)
        assert python_type is not None, f"docs name an unknown type {name!r}"
        emitted = _python_type_to_schema(python_type)
        assert emitted.get("type") == want_type, (name, emitted)
        if want_format == "—":
            assert "format" not in emitted, (name, emitted)
        else:
            assert emitted.get("format") == want_format, (name, emitted)


def test_every_mapping_the_code_knows_is_documented():
    documented = {name for name, _, _ in _scalar_rows()}
    assert set(_TYPE_NAME_MAP) == documented, (
        "docs/openapi.md 'Type Mapping' is out of step with _TYPE_NAME_MAP: "
        f"code-only={set(_TYPE_NAME_MAP) - documented}, "
        f"docs-only={documented - set(_TYPE_NAME_MAP)}"
    )
    assert {t.__name__ for t in _TYPE_MAP} <= documented


def _composite_rows() -> list[tuple[str, str]]:
    # A schema cell may contain an unescaped `|` of its own (the `$ref` row
    # spells `Input|Output`), so everything past the first cell is the schema.
    return [
        (cells[0], "|".join(cells[1:]))
        for cells in _table_after("### Composite annotations")
    ]


def test_every_composite_row_with_a_literal_schema_is_accurate():
    checked = 0
    for raw_annotation, schema_cell in _composite_rows():
        if not re.fullmatch(r"`.*`", raw_annotation):
            continue  # "a dataclass", "an enum.Enum subclass" — a kind, not one
        annotation_text = _unwrap_code(raw_annotation)
        literal = re.match(r"^`(\{.*?\})`", schema_cell)
        if literal is None:
            continue  # the row describes the shape in prose, not as JSON
        if "<" in literal.group(1):
            continue  # a shape template with <placeholders>, not one schema
        assert annotation_text in _COMPOSITE_ANNOTATIONS, (
            f"docs/openapi.md documents {annotation_text!r} with a literal "
            "schema but this gate does not know how to build that annotation"
        )
        want = json.loads(literal.group(1))
        emitted = _python_type_to_schema(_COMPOSITE_ANNOTATIONS[annotation_text])
        assert emitted == want, (annotation_text, emitted, want)
        checked += 1
    assert checked == len(_COMPOSITE_ANNOTATIONS), checked
