"""Validation gate: a service's startup creates no tables and probes no schema.

What was wrong. ``hyper setup`` is the one DDL authority: it creates every
table the models declare (the RBAC tables among them) and the extensions they
need. Services still did schema work of their own when they booted:
bookstore_api and full_stack ran ``PermissionChecker(db).ensure_tables()`` in
a startup hook; semantic_search read ``pg_extension`` and websocket_chat and
semantic_search counted rows, caught ``DatabaseError`` and logged "run hyper
setup" — a probe per service, kept by copy, that let the service boot without
its tables and then fail every request. Whether the tables exist is now
``hyper doctor --app``'s ``database/app_tables``.

What this holds, over every module under ``services/`` except the seeds
(which run inside ``hyper setup``): no call to ``create_table_for_model`` or
``ensure_rbac_tables``; no ``.ensure_tables()`` on a name bound to a
``PermissionChecker(...)`` in the same function; no string that reads
``pg_extension``; no ``@app.on_startup`` hook that catches ``DatabaseError``.
A subsystem bootstrapping its own model tables before declaring into them
(``MeterEngine.ensure_tables`` ahead of ``define_meter``) is the subsystem's
verb, not a service's DDL, and is not refused.
"""

import ast
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "scripts"))

from _treescan import read_source, repo_files, shipped  # noqa: E402

_SERVICES = _ROOT / "services"

_DDL_CALLS = frozenset({"create_table_for_model", "ensure_rbac_tables"})

#: The ``ensure_table`` / ``ensure_tables`` verbs any platform object offers
#: (PermissionChecker, SecurityLog, a rate-limit backend …): in a service each
#: is DDL at boot. rest_api ran ``SecurityLog.ensure_table()`` every boot, past
#: a gate that only matched ``PermissionChecker(...).ensure_tables()``.
_ENSURE_CALLS = frozenset({"ensure_table", "ensure_tables"})

#: (path under services/, call as written) → why that subsystem verb is not a
#: service's DDL.
_SUBSYSTEM_VERBS: frozendict[tuple[str, str], str] = frozendict(
    {
        ("hyperticket/metering.py", "engine.ensure_tables()"): (
            "MeterEngine bootstraps its own model tables ahead of define_meter, "
            "which writes into them"
        ),
    }
)


def _called(node: ast.Call) -> str:
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return ""


def _is_startup_hook(func: ast.AsyncFunctionDef | ast.FunctionDef) -> bool:
    for decorator in func.decorator_list:
        target = decorator.func if isinstance(decorator, ast.Call) else decorator
        if isinstance(target, ast.Attribute) and target.attr == "on_startup":
            return True
    return False


def _catches_database_error(func: ast.AST) -> bool:
    for node in ast.walk(func):
        if isinstance(node, ast.ExceptHandler) and node.type is not None:
            names = [
                n.id if isinstance(n, ast.Name) else n.attr
                for n in ast.walk(node.type)
                if isinstance(n, ast.Name | ast.Attribute)
            ]
            if "DatabaseError" in names:
                return True
    return False


def findings(tree: ast.AST) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _called(node) in _DDL_CALLS:
            found.append((node.lineno, f"{_called(node)}()"))
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and "pg_extension" in node.value
        ):
            found.append((node.lineno, "a pg_extension probe"))
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in _ENSURE_CALLS
        ):
            receiver = ast.unparse(node.func.value)
            found.append((node.lineno, f"{receiver}.{node.func.attr}()"))
        if isinstance(node, ast.AsyncFunctionDef | ast.FunctionDef):
            if _is_startup_hook(node) and _catches_database_error(node):
                found.append((node.lineno, "a startup hook catching DatabaseError"))
    return found


def test_no_service_does_schema_work_when_it_boots() -> None:
    tracked = repo_files(_ROOT)
    offenders = []
    for path in sorted(shipped(_SERVICES, "*.py")):
        if path not in tracked or path.name == "seed.py":
            continue
        source = read_source(path)
        if source is None:
            continue
        rel = path.relative_to(_SERVICES).as_posix()
        offenders += [
            f"services/{rel}:{line}: {what}"
            for line, what in findings(ast.parse(source, filename=str(path)))
            if (rel, what) not in _SUBSYSTEM_VERBS
        ]
    assert not offenders, (
        "schema work is hyper setup's, and a missing table is hyper doctor "
        "--app's to report:\n" + "\n".join(offenders)
    )


def test_the_detector_sees_each_shape() -> None:
    source = (
        "@app.on_startup\n"
        "async def _startup():\n"
        "    checker = PermissionChecker(get_db())\n"
        "    await checker.ensure_tables()\n"
        "    await get_db().query_val('SELECT 1 FROM pg_extension')\n"
        "    try:\n"
        "        await Thing.objects.count()\n"
        "    except DatabaseError:\n"
        "        pass\n"
        "async def other():\n"
        "    await create_table_for_model(Thing)\n"
        "    await engine.ensure_tables()\n"
    )
    assert sorted(what for _, what in findings(ast.parse(source))) == [
        "a pg_extension probe",
        "a startup hook catching DatabaseError",
        "checker.ensure_tables()",
        "create_table_for_model()",
        "engine.ensure_tables()",
    ]
    # Any receiver: a SecurityLog's singular verb as much as a checker's.
    assert [what for _, what in findings(ast.parse("await log.ensure_table()\n"))] == [
        "log.ensure_table()"
    ]
