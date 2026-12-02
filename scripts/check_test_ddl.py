"""Scanner (and fixer) for a test's hand-written copy of a model's table.

A test that declares a model and then writes its table as a ``CREATE TABLE``
string tests the ORM against a schema the model does not build -- a column
nullable by hand that the model infers NOT NULL, a type, a default, a missing
``created_at``. The model is the schema (``create_table_for_model``,
``testkit.hyper_setup``), in tests as everywhere else.

``hand_written_model_tables()`` is what the gate
(``tests/test_test_ddl_comes_from_models.py``) reads: in ``scripts/``,
``tests/`` and the services' test trees, every literal that begins
``CREATE [UNLOGGED] TABLE <t>`` where ``<t>`` is the table of a model the same
file declares (its ``Meta.table``, else the class name lower-cased with an
``s``).

``--fix FILE ...`` rewrites the common shape in place::

    await db.execute("DROP TABLE IF EXISTS t")      # removed, when present
    await db.execute("CREATE TABLE t (...)")        # becomes:
    await create_table_for_model(Model, db=db, drop=True)

and adds the import. A site of another shape (a statement list run in a
loop, a synchronous runner) is printed for a hand edit. The model may then
need the nullability or default the hand-written table had -- that is the
point: the test's expectations move onto the model.

Usage:
    uv run python scripts/check_test_ddl.py --report
    uv run python scripts/check_test_ddl.py --fix scripts/test_x.py ...
"""

import argparse
import ast
import pathlib
import re
import sys
from dataclasses import dataclass

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
from _treescan import read_source, tree_files  # noqa: E402

#: The trees a test lives in.
TREES = ("scripts", "tests", "services")

#: ``CREATE TABLE <name>`` at the start of a literal (an f-string by its text).
_CREATE_TABLE = re.compile(
    r"\A\s*CREATE\s+(?:UNLOGGED\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?"
    r"\"?([A-Za-z_][A-Za-z0-9_]*)\"?",
    re.IGNORECASE,
)
#: ``DROP TABLE IF EXISTS <name> [CASCADE]`` as a whole literal.
_DROP_TABLE = re.compile(
    r"\A\s*DROP\s+TABLE\s+(?:IF\s+EXISTS\s+)?\"?([A-Za-z_][A-Za-z0-9_]*)\"?"
    r"(?:\s+CASCADE)?\s*;?\s*\Z",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class Site:
    """One hand-written CREATE TABLE for a declared model."""

    line: int
    table: str
    model: str


def is_test_file(rel: str) -> bool:
    if rel.startswith("services/"):
        return "/pyjobby_tests/" in rel or "/tests/" in rel
    return pathlib.PurePosixPath(rel).name.startswith("test_")


def model_tables(tree: ast.Module) -> dict[str, str]:
    """``{table: class name}`` of the models a file declares: a class with a
    base named ``Model`` or ending in ``Model``, its ``Meta.table`` or its
    default name."""
    tables: dict[str, str] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        bases = [
            b.id if isinstance(b, ast.Name) else b.attr
            for b in node.bases
            if isinstance(b, ast.Name | ast.Attribute)
        ]
        modelish = any(b == "Model" or b.endswith("Model") for b in bases)
        mixed_in = any(b.endswith("Mixin") for b in bases)
        if not (modelish or mixed_in):
            continue
        table = ""
        for item in node.body:
            if isinstance(item, ast.ClassDef) and item.name == "Meta":
                for stmt in item.body:
                    if (
                        isinstance(stmt, ast.Assign)
                        and any(
                            isinstance(t, ast.Name) and t.id == "table"
                            for t in stmt.targets
                        )
                        and isinstance(stmt.value, ast.Constant)
                        and isinstance(stmt.value.value, str)
                    ):
                        table = stmt.value.value
        # A class built only from mixins is a model when it names its table
        # (a mixin itself names none).
        if modelish or table:
            tables[(table or node.name.lower() + "s").lower()] = node.name
    return tables


def _text(node: ast.expr) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(
            part.value
            if isinstance(part, ast.Constant) and isinstance(part.value, str)
            else "X"
            for part in node.values
        )
    return ""


def created_tables(tree: ast.Module) -> list[tuple[int, str]]:
    """(line, table) of every literal that begins a CREATE TABLE."""
    parts: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            parts.update(id(part) for part in node.values)
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant | ast.JoinedStr) or id(node) in parts:
            continue
        match = _CREATE_TABLE.match(_text(node))
        if match is not None:
            found.append((node.lineno, match.group(1).lower()))
    return found


def sites(tree: ast.Module) -> list[Site]:
    tables = model_tables(tree)
    return [
        Site(line, table, tables[table])
        for line, table in created_tables(tree)
        if table in tables
    ]


def hand_written_model_tables() -> dict[str, list[str]]:
    """Every test file that writes CREATE TABLE for a model it declares:
    ``{file: ["line table", ...]}``."""
    out: dict[str, list[str]] = {}
    for tree_name in TREES:
        for path in tree_files(ROOT / tree_name, "*.py"):
            rel = path.relative_to(ROOT).as_posix()
            if "__pycache__" in path.parts or not is_test_file(rel):
                continue
            source = read_source(path)
            if source is None or "CREATE" not in source.upper():
                continue
            found = sites(ast.parse(source, filename=rel))
            if found:
                out[rel] = [f"{s.line} {s.table}" for s in found]
    return out


def _execute_call(stmt: ast.stmt) -> tuple[ast.expr, ast.expr] | None:
    """``(receiver, sql)`` of ``await <receiver>.execute(<sql>)`` as a
    statement, or None."""
    if not (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Await)):
        return None
    call = stmt.value.value
    if (
        isinstance(call, ast.Call)
        and isinstance(call.func, ast.Attribute)
        and call.func.attr == "execute"
        and len(call.args) == 1
        and not call.keywords
    ):
        return call.func.value, call.args[0]
    return None


def _sync_execute_call(stmt: ast.stmt) -> tuple[ast.expr, ast.expr] | None:
    """``(cursor, sql)`` of a synchronous ``<cursor>.execute(<sql>)``
    statement (a Django cursor), or None."""
    if not (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call)):
        return None
    call = stmt.value
    if (
        isinstance(call.func, ast.Attribute)
        and call.func.attr == "execute"
        and len(call.args) == 1
        and not call.keywords
    ):
        return call.func.value, call.args[0]
    return None


def _module_lists(tree: ast.Module) -> dict[str, list[ast.expr]]:
    """``{NAME: elements}`` of the module-level ``NAME = [...]`` lists."""
    found: dict[str, list[ast.expr]] = {}
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and isinstance(node.value, ast.List | ast.Tuple)
        ):
            found[node.targets[0].id] = list(node.value.elts)
    return found


def _sql_list_loop(
    stmt: ast.stmt, module_lists: dict[str, list[ast.expr]]
) -> tuple[ast.expr, list[ast.expr]] | None:
    """``(receiver, elements)`` of ``for x in <literals>: await
    <receiver>.execute(x)`` -- the literals inline, or a module-level list
    named by the loop -- or None."""
    if not (
        isinstance(stmt, ast.For)
        and isinstance(stmt.target, ast.Name)
        and len(stmt.body) == 1
    ):
        return None
    if isinstance(stmt.iter, ast.Name) and stmt.iter.id in module_lists:
        elements = module_lists[stmt.iter.id]
    elif isinstance(stmt.iter, ast.List | ast.Tuple):
        elements = list(stmt.iter.elts)
    else:
        return None
    call = _execute_call(stmt.body[0])
    if call is None:
        return None
    receiver, sql = call
    if not (isinstance(sql, ast.Name) and sql.id == stmt.target.id):
        return None
    return receiver, elements


def _statement_blocks(tree: ast.Module) -> list[list[ast.stmt]]:
    """Every list of statements in ``tree`` (a body, an else, a finally ...),
    read through the AST's own field iteration."""
    blocks: list[list[ast.stmt]] = []
    for node in ast.walk(tree):
        for _name, value in ast.iter_fields(node):
            if isinstance(value, list) and value and isinstance(value[0], ast.stmt):
                blocks.append(value)
    return blocks


def fix(path: pathlib.Path) -> list[str]:
    """Rewrite ``path``'s fixable sites; the unfixable ones, as text."""
    source = path.read_text()
    tree = ast.parse(source)
    tables = model_tables(tree)
    lines = source.splitlines(keepends=True)
    edits: list[tuple[int, int, str]] = []  # (first line, last line, text)
    fixed: set[int] = set()
    for body in _statement_blocks(tree):
        for index, stmt in enumerate(body):
            call = _execute_call(stmt)
            if call is None:
                continue
            receiver, sql = call
            match = _CREATE_TABLE.match(_text(sql))
            if match is None or match.group(1).lower() not in tables:
                continue
            table = match.group(1).lower()
            first = stmt.lineno
            drop = False
            if index > 0:
                previous = _execute_call(body[index - 1])
                if previous is not None:
                    dropped = _DROP_TABLE.match(_text(previous[1]))
                    if dropped is not None and dropped.group(1).lower() == table:
                        first = body[index - 1].lineno
                        drop = True
            line = lines[stmt.lineno - 1]
            indent = line[: len(line) - len(line.lstrip())]
            receiver_text = ast.get_source_segment(source, receiver)
            text = (
                f"{indent}await create_table_for_model("
                f"{tables[table]}, db={receiver_text}"
                f"{', drop=True' if drop else ''})\n"
            )
            edits.append((first, stmt.end_lineno or stmt.lineno, text))
            fixed.add(sql.lineno)
    # The synchronous shape (a Django cursor): the model's own statements,
    # executed on the same cursor (generate_ddl_for_model -- what
    # create_table_for_model runs); a DROP before it stays.
    for body in _statement_blocks(tree):
        for stmt in body:
            call = _sync_execute_call(stmt)
            if call is None:
                continue
            cursor, sql = call
            match = _CREATE_TABLE.match(_text(sql))
            if match is None or match.group(1).lower() not in tables:
                continue
            line = lines[stmt.lineno - 1]
            indent = line[: len(line) - len(line.lstrip())]
            cursor_text = ast.get_source_segment(source, cursor)
            edits.append(
                (
                    stmt.lineno,
                    stmt.end_lineno or stmt.lineno,
                    f"{indent}for statement in generate_ddl_for_model("
                    f"{tables[match.group(1).lower()]}):\n"
                    f"{indent}    {cursor_text}.execute(statement)\n",
                )
            )
            fixed.add(sql.lineno)
    # The list shape: ``for sql in [<literals>]: await db.execute(sql)``. The
    # model tables' CREATEs leave the list; the loop is followed by one
    # create_table_for_model per model, in the list's order.
    module_lists = _module_lists(tree)
    for body in _statement_blocks(tree):
        for stmt in body:
            loop = _sql_list_loop(stmt, module_lists)
            if loop is None:
                continue
            receiver, elements = loop
            models: list[str] = []
            for element in elements:
                match = _CREATE_TABLE.match(_text(element))
                if match is not None and match.group(1).lower() in tables:
                    models.append(tables[match.group(1).lower()])
                    fixed.add(element.lineno)
                    edits.append(
                        (element.lineno, element.end_lineno or element.lineno, "")
                    )
            if not models:
                continue
            line = lines[stmt.lineno - 1]
            indent = line[: len(line) - len(line.lstrip())]
            receiver_text = ast.get_source_segment(source, receiver)
            names = ", ".join(models) + ("," if len(models) == 1 else "")
            end = stmt.end_lineno or stmt.lineno
            edits.append(
                (
                    end + 1,
                    end,
                    f"{indent}for model in ({names}):\n"
                    f"{indent}    await create_table_for_model(model, "
                    f"db={receiver_text})\n",
                )
            )
    for first, last, text in sorted(edits, reverse=True):
        lines[first - 1 : last] = [text]
    new = "".join(lines)
    for name in ("create_table_for_model", "generate_ddl_for_model"):
        if f"{name}(" in new and name not in source:
            new = _add_import(new, name)
    if edits:
        path.write_text(new)
    return [f"{s.line} {s.table}" for s in sites(tree) if s.line not in fixed]


def _add_import(source: str, name: str) -> str:
    """``from hyperdjango.models import <name>`` after the last top-level
    import (``ruff --fix`` sorts it)."""
    tree = ast.parse(source)
    anchor = 0
    for node in tree.body:
        if isinstance(node, ast.Import | ast.ImportFrom):
            anchor = node.end_lineno or node.lineno
    lines = source.splitlines(keepends=True)
    lines.insert(anchor, f"from hyperdjango.models import {name}\n")
    return "".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--report", action="store_true")
    parser.add_argument("--fix", nargs="*", default=[])
    parser.add_argument(
        "--fix-all", action="store_true", help="--fix every file --report names"
    )
    args = parser.parse_args()
    if args.fix_all:
        args.fix = [*args.fix, *sorted(hand_written_model_tables())]
    if args.report:
        found = hand_written_model_tables()
        for rel, hits in sorted(found.items()):
            for hit in hits:
                print(f"{rel}:{hit}")
        print(f"{sum(len(h) for h in found.values())} site(s) in {len(found)} file(s)")
    for name in args.fix:
        left = fix(ROOT / name)
        for hit in left:
            print(f"{name}:{hit} -- not the common shape; edit by hand")
    return 0


if __name__ == "__main__":
    sys.exit(main())
