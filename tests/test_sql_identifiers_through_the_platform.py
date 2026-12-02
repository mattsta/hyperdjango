"""Gate: a SQL identifier is validated by ``hyperdjango.sqlident``.

``sqlident.validate_identifier`` is the one rule (ASCII, ``[A-Za-z_]`` then
``[A-Za-z0-9_]``, at most 63 bytes -- NAMEDATALEN). Beside it sat six regexes:
index DDL (``models._SAFE_INDEX_IDENT_RE``) and the admin's FK queries
(``admin._SAFE_IDENT_RE``) without the 63-byte bound -- PostgreSQL silently
truncates a longer index column name -- and four lowercase-only copies for
names compared with the catalog (hash partitions, change-token triggers,
schema objects, a SearchSpec's text search configuration). The lowercase rule
is now ``validate_identifier(..., lowercase=True)``.

Refused in ``hyperdjango/`` and ``services/`` outside ``hyperdjango/sqlident.py``:
a compiled regex that is a whole-string identifier validator -- an identifier
character class (``[a-zA-Z_][a-zA-Z0-9_]``, ``[A-Za-z_]…``, ``[a-z_][a-z0-9_]``)
at the start of a pattern anchored at its end (``\\Z`` or ``$``).

Named exceptions (not SQL identifiers): a Python dotted import path in the job
admin, and a Prometheus label name in the telemetry collectors.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

_ROOTS = ("hyperdjango", "services")
_OWNER = "hyperdjango/sqlident.py"

#: Identifier-shaped validators that are not SQL identifiers, with why.
_NOT_SQL: dict[str, str] = {
    "hyperdjango/jobs/admin_api.py": "a Python dotted import path (module.attr)",
    "hyperdjango/telemetry/collectors.py": "a Prometheus label name",
}

_IDENT_STARTS = (
    "[a-zA-Z_][a-zA-Z0-9_]",
    "[A-Za-z_][A-Za-z0-9_]",
    "[a-z_][a-z0-9_]",
)


def _is_identifier_validator(pattern: str) -> bool:
    body = pattern.removeprefix("^")
    return body.startswith(_IDENT_STARTS) and (
        body.endswith("\\Z") or body.endswith("$")
    )


def violations_in(source: str, label: str) -> list[str]:
    if label == _OWNER or label in _NOT_SQL:
        return []
    tree = ast.parse(source, filename=label)
    found: list[str] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in ("compile", "match", "fullmatch")
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "re"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
            and _is_identifier_validator(node.args[0].value)
        ):
            found.append(
                f"{label}:{node.lineno}: an identifier regex {node.args[0].value!r}"
            )
    return found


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


def test_the_gate_refuses_a_private_identifier_regex() -> None:
    assert violations_in(
        'import re\nR = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*\\Z")\n', "a.py"
    )
    assert violations_in(
        'import re\nR = re.compile(r"[a-z_][a-z0-9_]{0,62}\\Z")\n', "b.py"
    )
    assert violations_in(
        'import re\nR = re.compile(r"[a-z_][a-z0-9_]*(\\.[a-z_][a-z0-9_]*)?\\Z")\n',
        "c.py",
    )
    assert not violations_in(
        'import re\nR = re.compile(r"\\s*(?P<col>[a-z_][a-z0-9_]*)\\s*")\n', "d.py"
    ), "a parser that extracts a name is not a validator"
    assert not violations_in(
        'import re\nR = re.compile(r"[a-z_][a-z0-9_]*\\Z")\n', _OWNER
    )


def test_identifiers_are_validated_through_the_platform() -> None:
    found = _scan()
    assert not found, (
        f"{len(found)} private SQL identifier regex(es). Validate with "
        "hyperdjango.sqlident.validate_identifier (kind=, source=, and "
        "lowercase=True for a name compared with the catalog):\n" + "\n".join(found)
    )
