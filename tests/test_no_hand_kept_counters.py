"""Gate: a column a ``CounterCache`` keeps is written by nothing else.

A child model declares ``Meta.counters = (CounterCache(Parent, "column",
fk=..., where=...),)`` and the database keeps ``Parent.column`` with every
write of a child row. A handler that also moves it —
``Parent.objects.filter(...).update(column=F("column") + 1)`` beside the child
insert, or ``Parent(column=1)`` beside the first child — counts the row twice.
That is the hand-kept pattern the declaration replaced: hypernews had eleven
such sites, one of which (forum creation's ``subscriber_count=1`` beside the
creator's membership row) disagreed with the rest.

Refused, within a service directory: an ``.update(...)`` or a constructor
call of the parent model that names a column a ``CounterCache`` in the same
service keeps. The declaration is found statically (the ``CounterCache`` call
names the parent class and the column), so no service is imported. To repair
a count, ``hyperdjango.counters.reconcile_counters(Parent)``.
"""

import ast
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, repo_files, shipped  # noqa: E402

SERVICES = REPO_ROOT / "services"


@dataclass(frozen=True, slots=True)
class Write:
    """One hand write of a counter column."""

    path: str
    column: str
    line: int


def _called(node: ast.Call) -> str | None:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def declared_counters(tree: ast.AST) -> set[tuple[str, str]]:
    """(parent class name, column) of every ``CounterCache(...)`` in ``tree``."""
    found: set[tuple[str, str]] = set()
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and _called(node) == "CounterCache"):
            continue
        args = {i: a for i, a in enumerate(node.args)}
        kwargs = {k.arg: k.value for k in node.keywords}
        parent = kwargs.get("parent", args.get(0))
        column = kwargs.get("column", args.get(1))
        if (
            isinstance(parent, ast.Name)
            and isinstance(column, ast.Constant)
            and isinstance(column.value, str)
        ):
            found.add((parent.id, column.value))
    return found


def hand_writes(
    tree: ast.AST, path: str, counters: set[tuple[str, str]]
) -> list[Write]:
    """Every ``.update()`` or parent-constructor call naming a counter column."""
    columns = {column for _parent, column in counters}
    found: list[Write] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        called = _called(node)
        for keyword in node.keywords:
            if keyword.arg is None:
                continue
            if (
                called == "update"
                and keyword.arg in columns
                or (called, keyword.arg) in counters
            ):
                found.append(Write(path, keyword.arg, node.lineno))
    return found


def _service_writes() -> list[Write]:
    tracked = repo_files(REPO_ROOT)
    found: list[Write] = []
    for service in sorted(p for p in SERVICES.iterdir() if p.is_dir()):
        trees: dict[str, ast.AST] = {}
        for path in sorted(shipped(service, "*.py")):
            if path not in tracked:
                continue
            source = read_source(path)
            if source is not None:
                trees[str(path.relative_to(SERVICES))] = ast.parse(source)
        counters: set[tuple[str, str]] = set()
        for tree in trees.values():
            counters |= declared_counters(tree)
        if not counters:
            continue
        for path, tree in trees.items():
            found.extend(hand_writes(tree, path, counters))
    return found


def test_the_detector_finds_each_shape() -> None:
    tree = ast.parse(
        "class Post(Model):\n"
        "    class Meta:\n"
        '        counters = (CounterCache(Forum, "post_count", fk="forum_id"),)\n'
        'Forum.objects.filter(id=1).update(post_count=F("post_count") + 1)\n'
        'Forum(name="x", post_count=1)\n'
        'Forum.objects.filter(id=1).update(title="y")\n'
    )
    counters = declared_counters(tree)
    assert counters == {("Forum", "post_count")}, counters
    writes = hand_writes(tree, "x.py", counters)
    assert sorted(w.line for w in writes) == [4, 5], writes


def test_no_service_writes_a_counted_column_by_hand() -> None:
    offending = [f"services/{w.path}:{w.line}: {w.column}" for w in _service_writes()]
    assert not offending, (
        "a column a CounterCache keeps is written by hand; the database keeps "
        "it with every child write (repair with reconcile_counters):\n  "
        + "\n  ".join(offending)
    )
