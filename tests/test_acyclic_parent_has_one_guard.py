"""Gate: a table that declares ``Meta.acyclic_parent`` has one cycle guard.

What was wrong. ``hyper_tenants`` declares ``Meta.acyclic_parent``, so the
table's trigger already walks the parent chain under the hierarchy's advisory
lock and refuses a cycle (``HierarchyCycleError``) or a chain past the depth
bound (``HierarchyDepthError``). ``tenancy`` ran a second guard first, from a
pre-save signal: its own advisory lock (a raw key text, not
``advisory_key_text``), its own chain walk, its own exception. One tenant
write took two locks, and a refusal came back as one type or the other
depending on whether a transaction was open.

What this holds. A module that declares a model with ``Meta.acyclic_parent``
connects no save-signal receiver that reads the parent column: the table's
guard is the one refusal (``hyperdjango.hierarchy``). And no platform module
takes an advisory lock from a raw key literal.
"""

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

SAVE_SIGNALS = frozenset({"pre_save", "post_save"})


def _acyclic_columns(tree: ast.Module) -> set[str]:
    """The parent columns the module's models declare acyclic."""
    columns: set[str] = set()
    for node in ast.walk(tree):
        if not (isinstance(node, ast.ClassDef) and node.name == "Meta"):
            continue
        for stmt in node.body:
            if not (
                isinstance(stmt, ast.Assign)
                and any(
                    isinstance(t, ast.Name) and t.id == "acyclic_parent"
                    for t in stmt.targets
                )
            ):
                continue
            value = stmt.value
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                columns.add(value.value)
            elif (
                isinstance(value, ast.Call)
                and value.args
                and isinstance(value.args[0], ast.Constant)
                and isinstance(value.args[0].value, str)
            ):
                columns.add(value.args[0].value)
    return columns


def _save_receivers(tree: ast.Module) -> list[ast.AsyncFunctionDef | ast.FunctionDef]:
    found: list[ast.AsyncFunctionDef | ast.FunctionDef] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        for deco in node.decorator_list:
            target = deco.func if isinstance(deco, ast.Call) else deco
            if (
                isinstance(target, ast.Attribute)
                and target.attr == "connect"
                and isinstance(target.value, ast.Name)
                and target.value.id in SAVE_SIGNALS
            ):
                found.append(node)
    return found


def _functions(tree: ast.Module) -> dict[str, ast.AST]:
    return {
        node.name: node
        for node in tree.body
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
    }


def _reads_column(
    node: ast.AST,
    columns: set[str],
    module_functions: dict[str, ast.AST],
    seen: set[str],
) -> bool:
    """Whether ``node`` (or a module function it calls) reads one of ``columns``."""
    for inner in ast.walk(node):
        if isinstance(inner, ast.Attribute) and inner.attr in columns:
            return True
        if (
            isinstance(inner, ast.Call)
            and isinstance(inner.func, ast.Name)
            and inner.func.id in module_functions
            and inner.func.id not in seen
        ):
            seen.add(inner.func.id)
            if _reads_column(
                module_functions[inner.func.id], columns, module_functions, seen
            ):
                return True
    return False


def _modules() -> list[tuple[str, ast.Module]]:
    found: list[tuple[str, ast.Module]] = []
    for tree_name in ("hyperdjango", "services"):
        for path in shipped(ROOT / tree_name, "*.py"):
            rel = path.relative_to(ROOT).as_posix()
            source = read_source(path)
            if source is None:
                continue
            found.append((rel, ast.parse(source, filename=rel)))
    return found


def test_no_save_hook_walks_an_acyclic_parent() -> None:
    offenders: list[str] = []
    for rel, tree in _modules():
        columns = _acyclic_columns(tree)
        if not columns:
            continue
        functions = _functions(tree)
        for receiver in _save_receivers(tree):
            if _reads_column(receiver, columns, functions, set()):
                offenders.append(f"{rel}:{receiver.lineno} {receiver.name}")
    assert not offenders, (
        "a table declaring Meta.acyclic_parent is guarded by its trigger "
        "(hyperdjango.hierarchy); a save hook checking the parent chain is a "
        "second guard: " + ", ".join(offenders)
    )


def test_no_advisory_lock_from_a_raw_key_literal() -> None:
    offenders: list[str] = []
    for rel, tree in _modules():
        if rel == "hyperdjango/locks.py":
            continue
        for node in ast.walk(tree):
            # A platform lock key written as a quoted SQL literal (the
            # tenancy hierarchy's was) instead of advisory_key_text.
            if (
                isinstance(node, ast.Assign)
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)
                and node.value.value.startswith("'hyperdjango.")
            ):
                offenders.append(f"{rel}:{node.lineno}")
    assert not offenders, (
        "an advisory lock's key is locks.advisory_key_text(namespace, name), "
        "not a quoted literal: " + ", ".join(offenders)
    )
