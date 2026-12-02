#!/usr/bin/env python3
# hyper-test: unit
"""No import statement sits inside a function of a request-path module, beyond the listed ones.

Run: uv run hyper-test no_nested_imports_on_request_paths

What was wrong
--------------
An import inside a function is not lazy loading on this platform; it is a
per-call trip through ``sys.modules`` and the import lock. The scale-out
plan measured one at about one per cent of the machine's control on
twenty-four threads, and the "bistable instance" the app module's
trace-id accessor documents — a whole process pinned at a third of its
throughput from birth — was one such import on the request path. The
project's conventions forbid them, and nothing enforced that: the app's
readiness probe imported the database accessor inside its closure, on
every readiness request, and the ``db`` property imported the pool class
inside itself.

The class was then retired: the request-path sites are all gone. The access
log middleware moved into its own submodule so the logging package — which
is on the bootstrap spine and cannot require the compiled extension — no
longer has to reach ``Response`` from inside ``__call__``; the expression
base classes the filter compiler recognises moved to ``exprcore`` so
``lookups`` and ``expressions`` no longer name each other; and the rest were
never cycles at all, only comments claiming to be.

The last real cycles went the same way. ``QuerySet.guard_filter`` asks the
``PolicyRegistry`` it is handed for the WHERE clause instead of importing the
SQL generator, so the ORM names nothing in the guard layer that sits above it;
the query compiler's nullability reader reads the leaf ``model_annotations``
instead of the model layer built on it; and a streaming response binds its
tenant through the leaf ``tenantref`` instead of the tenancy layer, which
reaches back to responses through its exceptions.

The gate itself had a blind spot. It skipped whole trees as "tooling", and
three of them were not: ``migrations.py`` is imported by the RBAC layer at
module top, ``db/`` is the Django database backend and its read-replica
router (which imported Django inside the per-read probe), and ``serving/`` is
the Django integration — its template backend imported the CSRF helpers on
every render. The tooling list now names only operator commands and test
infrastructure, and a check below refuses a tooling module that runtime code
imports at module top: a module the framework loads to serve is not tooling,
whatever its name.

What this proves
----------------
* The two app sites are gone: put either back and this names the line.
* No non-tooling module imports inside a function. The list below that used
  to name the exceptions is empty since 3.15: each was an import that had to
  wait for first use, and a PEP 810 ``lazy`` import at module top says that
  directly. A NEW nested import anywhere outside the tooling trees fails here
  with its file and line.
* No module the tooling list excludes is imported at module level by a module
  it does not exclude.

Measured peak RSS: 70 MB.
"""

import ast
import pathlib
from dataclasses import dataclass

from hyperdjango.testkit import check, finish, run_main
from scripts._treescan import read_source

_ROOT = pathlib.Path(__file__).resolve().parent.parent
_PACKAGE = _ROOT / "hyperdjango"

#: Operator commands and test infrastructure — never loaded to serve a request.
#: The last check below keeps it that way: a module on this list that runtime
#: code imports at module top fails the gate.
_TOOLING_PREFIXES = (
    "hyperdjango/cli.py",
    "hyperdjango/benchmark.py",
    "hyperdjango/services_runner.py",
    "hyperdjango/services_systemd.py",
    # `hyper systemd`: renders its unit through services_systemd's generator
    "hyperdjango/systemd.py",
    "hyperdjango/test_runner.py",
    "hyperdjango/db_doctor.py",
    "hyperdjango/db_extensions.py",
    "hyperdjango/testing.py",
    "hyperdjango/serving/management/",
    "hyperdjango/doctor/",
    # the job engine's doctor category: registers `hyper doctor --category
    # pyjobby` checks, loaded by the doctor, never to serve
    "hyperdjango/jobs/doctor.py",
    "hyperdjango/testkit/",
)


@dataclass(slots=True, frozen=True)
class Deferral:
    """One import statement that is still written inside a function body.

    ``reason`` says what stops it moving to the top of its module. An entry
    whose reason has gone away is retired by hoisting the import and deleting
    the entry; the third check below fails on an entry that no longer names a
    real import, so the list cannot be left stale.
    """

    module: str
    function: str
    reason: str

    @property
    def key(self) -> tuple[str, str]:
        return (self.module, self.function)


#: The standing inventory, and it is EMPTY. Every import that used to sit
#: inside a function — the two packages' lazy-export ``__getattr__`` hooks,
#: the channels and OAuth2 subsystems an app gets only by declaring them, the
#: cache <-> cache_adapters cycle, Django as an optional dependency — is a
#: PEP 810 ``lazy`` import at its module's top now (3.15): bound when the
#: module loads, imported the first time the name is used, and from then on
#: the object itself, with no per-call trip through the import machinery. A
#: deferral is spelled that way; this list stays empty.
_DEFERRALS: tuple[Deferral, ...] = ()

_INVENTORY: frozenset[tuple[str, str]] = frozenset(d.key for d in _DEFERRALS)


def _nested_imports(source: str) -> list[tuple[int, str]]:
    """(line, enclosing function name) for every import inside a function."""
    found: list[tuple[int, str]] = []

    def visit(node: ast.AST, owner: str | None) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                visit(child, child.name)
            elif isinstance(child, (ast.Import, ast.ImportFrom)):
                if owner is not None:
                    found.append((child.lineno, owner))
            else:
                visit(child, owner)

    visit(ast.parse(source), None)
    return found


def _module_level_imports(source: str) -> list[tuple[int, str]]:
    """(line, dotted module) for every import that runs when the module loads.

    Function bodies are skipped (the check above owns those), and so is an
    ``if TYPE_CHECKING:`` body, which never runs. So is a PEP 810 ``lazy``
    import: it binds the name when the module loads and imports nothing
    until the name is used (``hyperdjango.TestClient`` reaches the test
    client only for the caller who asks for it).
    """
    found: list[tuple[int, str]] = []

    def visit(node: ast.AST) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                continue
            if isinstance(child, ast.If) and "TYPE_CHECKING" in ast.unparse(child.test):
                for orelse in child.orelse:
                    visit(orelse)
                continue
            if isinstance(child, (ast.Import, ast.ImportFrom)) and child.is_lazy:
                continue
            if isinstance(child, ast.Import):
                found.extend((child.lineno, alias.name) for alias in child.names)
            elif isinstance(child, ast.ImportFrom) and child.level == 0:
                base = child.module or ""
                found.append((child.lineno, base))
                found.extend(
                    (child.lineno, f"{base}.{alias.name}") for alias in child.names
                )
            else:
                visit(child)

    visit(ast.parse(source))
    return found


def _is_tooling(rel: str) -> bool:
    return rel.startswith(_TOOLING_PREFIXES)


def _tooling_module_names() -> frozenset[str]:
    """Dotted names of every module the tooling list excludes."""
    names: set[str] = set()
    for path in _PACKAGE.rglob("*.py"):
        rel = str(path.relative_to(_ROOT))
        if not _is_tooling(rel):
            continue
        parts = list(path.relative_to(_ROOT).parts)
        if parts[-1] == "__init__.py":
            parts.pop()
        else:
            parts[-1] = parts[-1][: -len(".py")]
        names.add(".".join(parts))
    return frozenset(names)


def check_inventory() -> None:
    new: list[str] = []
    seen: set[tuple[str, str]] = set()
    for path in sorted(_PACKAGE.rglob("*.py")):
        rel = str(path.relative_to(_ROOT))
        if _is_tooling(rel):
            continue
        source = read_source(path)
        if source is None:
            continue
        for line, owner in _nested_imports(source):
            seen.add((rel, owner))
            if (rel, owner) not in _INVENTORY:
                new.append(f"{rel}:{line} in {owner}")
    check(
        "no nested import outside the standing inventory", not new, ", ".join(new[:8])
    )
    check(
        "the app's readiness probe and db property import nothing inside themselves",
        ("hyperdjango/app.py", "readiness") not in seen
        and ("hyperdjango/app.py", "db") not in seen,
    )
    retired = sorted(f"{m}:{f}" for m, f in _INVENTORY - seen)
    check(
        "every inventory entry still exists (a retired one leaves the list)",
        not retired,
        ", ".join(retired[:8]),
    )


def check_tooling_is_not_runtime() -> None:
    """A module runtime code imports at module top is not tooling."""
    tooling = _tooling_module_names()
    check(
        "the tooling list names real modules",
        len(tooling) >= len(_TOOLING_PREFIXES),
        f"found {len(tooling)}",
    )
    reached: list[str] = []
    for path in sorted(_PACKAGE.rglob("*.py")):
        rel = str(path.relative_to(_ROOT))
        if _is_tooling(rel):
            continue
        source = read_source(path)
        if source is None:
            continue
        for line, name in _module_level_imports(source):
            if name in tooling:
                reached.append(f"{rel}:{line} imports {name}")
    check(
        "no runtime module imports a module the tooling list excludes",
        not reached,
        ", ".join(reached[:8]),
    )


def main() -> bool:
    check_inventory()
    check_tooling_is_not_runtime()
    return finish()


if __name__ == "__main__":
    run_main(main)
