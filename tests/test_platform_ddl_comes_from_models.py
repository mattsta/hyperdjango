"""Gate: no platform module writes CREATE TABLE / CREATE INDEX by hand.

What was wrong. "All DDL through hyper setup from models" held for services
and not for the platform itself: ``hyperdjango/flatpages.py`` created its
table and index from SQL strings in ``ensure_table()``, and the ``hyper
benchmark`` suite created four tables and eight indexes the same way — schema
no model declared, which ``hyper setup``, the migration differ, the schema
repairer and the doctor's drift check could not see.

What this holds. Every string literal in ``hyperdjango/**`` and ``services/**`` that begins a
``CREATE [UNLOGGED] TABLE`` or ``CREATE [UNIQUE] INDEX`` statement (docstrings
excluded; an f-string by its leading text) is in a module whose job is
rendering DDL from models or the catalogue — named below with the reason. A
new module that writes its own table fails here: declare a model.
"""

import ast
import pathlib
import re
import sys

_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "scripts"))
from _treescan import shipped  # noqa: E402
from _under_conversion import exempt  # noqa: E402

_PLATFORM = _ROOT / "hyperdjango"

#: A statement, not prose about one: upper-case SQL, a table name, or an index
#: name followed by ON (an f-string's formatted values read as "X").
_DDL = re.compile(
    r"\A\s*CREATE\s+(?:UNLOGGED\s+)?TABLE\s+(?:IF NOT EXISTS\s+)?\S"
    r"|\A\s*CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:CONCURRENTLY\s+)?"
    r"(?:IF NOT EXISTS\s+)?\S+\s+ON\b"
)

#: Modules that render DDL from a declaration, and why that is their job.
RENDERERS: dict[str, str] = {
    "hyperdjango/models.py": (
        "the model DDL generator — every table, index and M2M junction a "
        "model declares, and the vector indexes its fields declare"
    ),
    "hyperdjango/migrations.py": (
        "migration operations rendered from a model diff, and the migration "
        "ledger table the runner keeps"
    ),
    "hyperdjango/postgres.py": (
        "the GIN/GiST/BRIN/HASH/SP-GiST/B-tree Index classes a model's "
        "Meta.indexes holds, each rendering its own statement"
    ),
    "hyperdjango/hash_partition.py": (
        "the hash partitions Meta.hash_partitions declares"
    ),
    "hyperdjango/db/schema.py": (
        "the Django schema editor's statement templates (the Django backend)"
    ),
}


def _docstrings(tree: ast.AST) -> set[int]:
    """The ids of the docstring constants of every module, class and function."""
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(
            node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef
        ):
            body = node.body
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                ids.add(id(body[0].value))
    return ids


def ddl_literals(tree: ast.AST) -> list[int]:
    """Line numbers of string literals that begin a CREATE TABLE/INDEX."""
    skip = _docstrings(tree)
    # An f-string is judged by its leading text, once: the constants inside it
    # are its parts, not literals of their own.
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            skip.update(id(part) for part in node.values)
    lines: list[int] = []
    for node in ast.walk(tree):
        text = ""
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) in skip:
                continue
            text = node.value
        elif isinstance(node, ast.JoinedStr):
            text = "".join(
                part.value
                if isinstance(part, ast.Constant) and isinstance(part.value, str)
                else "X"
                for part in node.values
            )
        if text and _DDL.match(text):
            lines.append(node.lineno)
    return lines


def test_platform_ddl_is_rendered_from_declarations() -> None:
    offenders = []
    # The services are held to the same rule: their tables come from their
    # models through hyper setup, never from a string.
    for path in sorted(
        [*shipped(_PLATFORM, "*.py"), *shipped((_ROOT / "services"), "*.py")]
    ):
        if exempt(path, "test_platform_ddl_comes_from_models"):
            continue
        if "__pycache__" in path.parts:
            continue
        relative = str(path.relative_to(_ROOT))
        if relative in RENDERERS:
            continue
        tree = ast.parse(path.read_text(), filename=relative)
        offenders += [f"{relative}:{line}" for line in ddl_literals(tree)]
    assert not offenders, (
        "a table's DDL is its model's (hyper setup / create_table_for_model):\n"
        + "\n".join(offenders)
    )


def test_every_renderer_still_renders() -> None:
    stale = []
    for relative in RENDERERS:
        tree = ast.parse((_ROOT / relative).read_text(), filename=relative)
        if not ddl_literals(tree):
            stale.append(relative)
    assert not stale, f"no longer render DDL, drop them from RENDERERS: {stale}"


def test_the_detector() -> None:
    tree = ast.parse(
        '"""CREATE TABLE in a docstring is prose."""\n'
        'sql = "CREATE TABLE x (id int)"\n'
        'idx = f"CREATE UNIQUE INDEX {name} ON t (a)"\n'
        'prose = "Create table x"\n'
        'warning = "CREATE INDEX blocks writes on t"\n'
        'other = "SELECT 1"\n'
    )
    assert ddl_literals(tree) == [2, 3]
