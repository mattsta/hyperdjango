"""Gate: an operator, admin or REST listing never reads a whole table.

A listing's size is the table's size, and a table grows for the life of the
deployment. Read without a ceiling, the RBAC audit page loaded every audit row
to keep fifty, the REST list of a viewset with no pagination loaded every row
of its model into one response, the admin's inline block loaded every child of
a parent, and ``dumpdata`` held every row of every table and then one JSON
string of all of them. None of those is wrong on a test database; each is one
large tenant away from a process spending its memory on one request.

The rule this gate holds, over the listing paths named in ``SCOPES``:

* an ORM read that materialises a result (``.all()``) carries a ``.limit(...)``
  in its own chain — the bound is the database's, so a ``[:n]`` slice after
  the read does not count, it is the defect — or it goes through the bounded
  readers (``all_within``, ``aiterator``), or it states why it is bounded with
  a ``# bounded: <why>`` comment on the line or in the comment block above;
* a raw ``SELECT *`` handed to ``.query(...)`` carries a ``LIMIT``.

The detector is tested against the shape it exists to catch, so a change that
blinds it fails here too.
"""

from __future__ import annotations

import ast
import pathlib
import sys
from dataclasses import dataclass

_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "scripts"))

from _treescan import read_source  # noqa: E402

#: File → the top-level functions and classes whose bodies are listing paths
#: (``*`` = the whole file). A class name covers every method in it.
SCOPES: dict[str, tuple[str, ...]] = {
    "hyperdjango/rest.py": (
        "ListMixin",
        "_native_unpaginated_list",
        "PageNumberPagination",
        "LimitOffsetPagination",
        "CursorPagination",
        "ServerCursorPagination",
    ),
    "hyperdjango/views.py": ("ListView",),
    "hyperdjango/admin/__init__.py": ("*",),
    "hyperdjango/fixtures.py": (
        "_table_instances",
        "write_dump",
        "write_dump_natural",
        "dumpdata",
        "dumpdata_natural",
    ),
    "hyperdjango/timeline.py": ("TimelineManager",),
}

JUSTIFICATION = "bounded:"


@dataclass(frozen=True, slots=True)
class Violation:
    path: str
    line: int
    what: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.what}"


def _chain_calls(node: ast.expr) -> list[str]:
    """The method names called along a ``a.b(...).c(...)`` chain, innermost last."""
    names: list[str] = []
    current: ast.expr = node
    while True:
        if isinstance(current, ast.Call) and isinstance(current.func, ast.Attribute):
            names.append(current.func.attr)
            current = current.func.value
        elif isinstance(current, (ast.Attribute, ast.Await)):
            current = current.value
        else:
            return names


def _justified(lines: list[str], line: int) -> bool:
    """A ``# bounded:`` comment on the line or in the comment block above it."""
    if JUSTIFICATION in lines[line - 1]:
        return True
    index = line - 2
    while index >= 0 and lines[index].strip().startswith("#"):
        if JUSTIFICATION in lines[index]:
            return True
        index -= 1
    return False


def _sql_text(node: ast.expr) -> str | None:
    """The literal text of a SQL argument: a string, an f-string's constant
    parts, or implicit concatenation of either."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(
            part.value
            for part in node.values
            if isinstance(part, ast.Constant) and isinstance(part.value, str)
        )
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _sql_text(node.left), _sql_text(node.right)
        if left is None or right is None:
            return None
        return left + right
    return None


def check_source(path: str, source: str, names: tuple[str, ...]) -> list[Violation]:
    """Every unbounded listing read in ``source`` inside the named scopes."""
    tree = ast.parse(source)
    lines = source.splitlines()
    roots: list[ast.AST] = (
        [tree]
        if "*" in names
        else [
            node
            for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and node.name in names
        ]
    )
    found: list[Violation] = []
    for root in roots:
        for node in ast.walk(root):
            if not (
                isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            ):
                continue
            if node.func.attr == "all" and not node.args:
                chain = _chain_calls(node.func.value)
                if "limit" in chain or _justified(lines, node.lineno):
                    continue
                found.append(
                    Violation(
                        path,
                        node.lineno,
                        ".all() with no .limit() in its chain — bound it in SQL, "
                        "use all_within()/aiterator(), or state `# bounded: <why>`",
                    )
                )
            elif node.func.attr == "query" and node.args:
                text = _sql_text(node.args[0])
                if text is None:
                    continue
                normalized = " ".join(text.upper().split())
                if (
                    normalized.startswith("SELECT * FROM")
                    and " LIMIT " not in f"{normalized} "
                    and not _justified(lines, node.lineno)
                ):
                    found.append(Violation(path, node.lineno, "SELECT * with no LIMIT"))
    return found


def violations() -> list[Violation]:
    found: list[Violation] = []
    for relative, names in SCOPES.items():
        path = _ROOT / relative
        source = read_source(path)
        assert source is not None, f"{relative} named in SCOPES does not exist"
        if "*" not in names:
            tree = ast.parse(source)
            declared = {
                node.name
                for node in tree.body
                if isinstance(
                    node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
                )
            }
            missing = set(names) - declared
            assert not missing, f"{relative}: SCOPES names {sorted(missing)}, gone"
        found.extend(check_source(relative, source, names))
    return found


def test_listing_paths_read_bounded() -> None:
    """Every listing read on an operator, admin or REST path has a ceiling."""
    found = violations()
    assert not found, f"{len(found)} unbounded listing read(s):\n" + "\n".join(
        str(v) for v in found
    )


_UNBOUNDED = """
async def get_recent(db, limit):
    entries = await Entry.objects.using(db).order_by("-created_at").all()
    return entries[:limit]

async def inline(db, pk):
    return await db.query(f"SELECT * FROM child WHERE parent_id = $1 ORDER BY id", pk)
"""

_BOUNDED = """
async def get_recent(db, limit):
    return await Entry.objects.using(db).order_by("-created_at").limit(limit).all()

async def inline(db, pk, cap):
    return await db.query(f"SELECT * FROM child WHERE parent_id = $1 LIMIT $2", pk, cap)

async def chosen(db, ids):
    # bounded: one row per selected id, capped by the form parser
    return await Entry.objects.using(db).filter(id__in=ids).all()
"""


def test_detector_catches_the_shapes_it_exists_for() -> None:
    """The slice-after-read and the LIMIT-less SELECT * are both flagged."""
    found = check_source("fixture.py", _UNBOUNDED, ("*",))
    assert [v.line for v in found] == [3, 7], found


def test_detector_accepts_a_database_bound_or_a_stated_one() -> None:
    assert check_source("fixture.py", _BOUNDED, ("*",)) == []
