#!/usr/bin/env python3
"""Every import in the organizational layer is at the top of its module.

CLAUDE.md states it in capitals: NEVER IMPORT MODULES INSIDE FUNCTIONS OR
METHODS. Four sites in this scope did it anyway, and each carried a
justification that did not justify the import.

``OrgService.db`` explained why the database HANDLE is resolved at each use
rather than captured — which is true and load-bearing — and then put the import
of ``get_db`` inside the property along with the call. Hoisting the import
changes nothing about when ``get_db()`` runs; it only stops a property read,
one of the hottest things in the service, from going through the import system
first.

``pricing._report_rows`` said the metering dataclasses were "imported lazily so
this module stays a leaf". There is no cycle to stay a leaf against: metering
does not import pricing, and a gate already pins that direction from the other
side. The comment described a rule the import was not enforcing.

Both are hoisted, along with the two in ``metering.py`` that moved earlier.
This walks the syntax tree of every module in scope and fails on any import
statement inside a function or method, so the next one is caught at the gate
rather than in an audit.

# hyper-test: unit
"""

import ast
import pathlib
from dataclasses import dataclass

from hyperdjango.testkit import check, finish, run_main

PACKAGE = pathlib.Path(__file__).resolve().parent.parent / "hyperdjango"

#: The modules this gate covers: the organizational layer and the two modules
#: the same audit found doing it, which the layer's request path runs through.
SCOPE = (
    *sorted((PACKAGE / "orgs").glob("*.py")),
    PACKAGE / "pricing.py",
    PACKAGE / "metering.py",
)


@dataclass(slots=True, frozen=True)
class DeferredImport:
    """One import statement found inside a function body."""

    module: str
    function: str
    lineno: int

    def __str__(self) -> str:
        return f"{self.module}:{self.lineno} in {self.function}()"


def _deferred(path: pathlib.Path) -> list[DeferredImport]:
    found: list[DeferredImport] = []
    tree = ast.parse(path.read_text())
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        for inner in ast.walk(node):
            if isinstance(inner, ast.Import | ast.ImportFrom):
                found.append(DeferredImport(path.name, node.name, inner.lineno))
    return found


def main() -> bool:
    check(
        "the gate sees the modules it is meant to check",
        len(SCOPE) > 12 and all(path.exists() for path in SCOPE),
        f"{len(SCOPE)} module(s): {[p.name for p in SCOPE if not p.exists()]}",
    )

    offenders: list[DeferredImport] = []
    for path in SCOPE:
        offenders.extend(_deferred(path))
    check(
        "no module in the layer imports inside a function or a method",
        not offenders,
        "; ".join(str(o) for o in offenders) or "none",
    )

    # The gate must be able to SEE one, or it passes on an empty walk.
    sample = ast.parse("def f():\n    from x import y\n")
    probe = []
    for node in ast.walk(sample):
        if isinstance(node, ast.FunctionDef):
            probe.extend(
                1 for inner in ast.walk(node) if isinstance(inner, ast.ImportFrom)
            )
    check("and the walk really finds one when there is one", probe == [1], str(probe))
    return finish()


if __name__ == "__main__":
    run_main(main)
