"""Validation gate: an id a service's input names is bounded by its table's key.

What was wrong. Body and query models across the services declared row ids as
``int = VField(ge=1)`` with no upper bound (hyperticket's ticket, status,
priority, team and user ids; hypernews' post and comment ids; multi_tenant's
project id …), or bounded them by a hand-written constant
(marketplace's ``SERIAL_ID_MAX = 2**31 - 1``, applied to tables some of which
are ``big=True``). An id past the column's range is no row's, and bound
against the column it is PostgreSQL's "out of range" error — a database error
on the request path where the answer is a 400 naming the field.
``models.row_id_ceiling(Model)`` reads the range from the key column's own
type.

What this holds, over every module under ``services/``:

1. a field of a validation model (a class whose body declares ``VField(...)``
   fields) that is an ``int`` named ``id`` or ``*_id`` states ``le=``;
2. no integer-range literal (``2**31 - 1``, ``2147483647``, ``2**63 - 1``,
   ``9223372036854775807``) is written as a ceiling: a row id reads its
   table's ``row_id_ceiling``, and a non-id column's range is the column's.
   A literal that is a domain bound, not a column's range, is listed in
   ``_DOMAIN_BOUNDS`` with its reason.
"""

import ast
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "scripts"))

from _treescan import read_source, repo_files, shipped  # noqa: E402
from _under_conversion import exempt  # noqa: E402

_SERVICES = _ROOT / "services"
_FIELD_CALLS = frozenset({"VField", "Field"})
_COLUMN_CEILINGS = frozenset({2**31 - 1, 2**31, 2**63 - 1, 2**63, 2**62})

#: (path, line text stripped) → why this literal is a domain bound.
_DOMAIN_BOUNDS: frozendict[tuple[str, str], str] = frozendict(
    {
        ("services/marketplace/federation/protocol.py", "SEQ_LIMIT = 2**62"): (
            "the IRX sequence space: a protocol rule every router applies, not "
            "a column's range"
        ),
    }
)


def _is_validation_model(cls: ast.ClassDef) -> bool:
    """A class body that declares a field with ``VField(...)`` — a body or
    query model (a table model declares ``Field(...)`` and owns its ids)."""
    for stmt in cls.body:
        if (
            isinstance(stmt, ast.AnnAssign)
            and isinstance(stmt.value, ast.Call)
            and isinstance(stmt.value.func, ast.Name)
            and stmt.value.func.id == "VField"
        ):
            return True
    return False


def _is_int(annotation: ast.expr) -> bool:
    text = ast.unparse(annotation).replace(" ", "")
    return text in ("int", "int|None", "Optional[int]")


def unbounded_ids(tree: ast.Module) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    for cls in ast.walk(tree):
        if not isinstance(cls, ast.ClassDef) or not _is_validation_model(cls):
            continue
        for stmt in cls.body:
            if not (
                isinstance(stmt, ast.AnnAssign)
                and isinstance(stmt.target, ast.Name)
                and _is_int(stmt.annotation)
            ):
                continue
            name = stmt.target.id
            if name != "id" and not name.endswith("_id"):
                continue
            value = stmt.value
            keywords = (
                {kw.arg for kw in value.keywords}
                if isinstance(value, ast.Call)
                and isinstance(value.func, ast.Name)
                and value.func.id in _FIELD_CALLS
                else set()
            )
            if "le" not in keywords and "lt" not in keywords:
                found.append((stmt.lineno, f"{cls.name}.{name}"))
    return found


def _literal_value(node: ast.expr) -> int | None:
    """The integer a constant expression like ``2**31 - 1`` evaluates to."""
    if isinstance(node, ast.Constant) and type(node.value) is int:
        return node.value
    if isinstance(node, ast.BinOp):
        left, right = _literal_value(node.left), _literal_value(node.right)
        if left is None or right is None:
            return None
        if isinstance(node.op, ast.Pow) and 0 <= right <= 64:
            return left**right
        if isinstance(node.op, ast.Sub):
            return left - right
    return None


def column_literals(tree: ast.Module) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    reported: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.BinOp | ast.Constant):
            value = _literal_value(node)
            if value in _COLUMN_CEILINGS and node.lineno not in reported:
                reported.add(node.lineno)
                found.append((node.lineno, ast.unparse(node)))
    return found


def _scan() -> tuple[list[str], list[str]]:
    tracked = repo_files(_ROOT)
    ids: list[str] = []
    literals: list[str] = []
    for path in sorted(shipped(_SERVICES, "*.py")):
        if exempt(path, "test_services_input_ids_are_bounded"):
            continue
        if path not in tracked:
            continue
        source = read_source(path)
        if source is None:
            continue
        rel = path.relative_to(_ROOT).as_posix()
        tree = ast.parse(source, filename=str(path))
        ids += [f"{rel}:{line}: {what}" for line, what in unbounded_ids(tree)]
        lines = source.splitlines()
        for line, text in column_literals(tree):
            if (rel, lines[line - 1].strip()) in _DOMAIN_BOUNDS:
                continue
            literals.append(f"{rel}:{line}: {text}")
    return ids, literals


def test_every_input_id_has_a_ceiling() -> None:
    ids, _ = _scan()
    assert not ids, (
        "bound each id by its table: le=row_id_ceiling(Model):\n" + "\n".join(ids)
    )


def test_no_hand_written_column_range() -> None:
    _, literals = _scan()
    assert not literals, (
        "a row id reads row_id_ceiling(Model); a column range is the column's:\n"
        + "\n".join(literals)
    )


def test_the_detectors_see_each_shape() -> None:
    source = (
        "class Body(ValidatedModel):\n"
        "    post_id: int = VField(ge=1)\n"
        "    parent_id: int | None = VField(default=None, ge=0, le=CEIL)\n"
        "    count: int = VField(ge=0)\n"
        "    id: int = VField(ge=1)\n"
        "class Row(Model):\n"
        "    user_id: int = Field(foreign_key=User)\n"
        "LIMIT = 2**31 - 1\n"
        "OTHER = 2147483647\n"
        "FINE = 2**10\n"
    )
    tree = ast.parse(source)
    assert sorted(what for _, what in unbounded_ids(tree)) == [
        "Body.id",
        "Body.post_id",
    ]
    assert sorted(what for _, what in column_literals(tree)) == [
        "2 ** 31 - 1",
        "2147483647",
    ]
