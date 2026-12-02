#!/usr/bin/env python3
# hyper-test: unit
# hyper-test-concurrency: exclusive
"""Every module in the package imports FIRST, in an interpreter that has
imported nothing else.

What was wrong
--------------
The package carried a standing set of imports written inside functions, each
one justified in a comment as breaking a cycle between two modules that
import each other. An import inside a function is not free on this platform:
it is a trip through ``sys.modules`` and the import lock on every call, and
the scale-out measurement puts one on a request path at about one per cent
of the machine's control at twenty-four threads. Retiring them means moving
the dependency until the import can sit at the top of its module, and the
only way to know a move is safe is to import the module FIRST — a cycle is
invisible to a process that already has the other half of it loaded, which
every ordinary test run does.

What this proves
----------------
Each module is imported in a fresh interpreter, alone, by name. If two
modules import each other at module level, whichever is asked for first sees
the other half-initialised and raises ImportError or AttributeError; this
names the module and prints the traceback. Re-introduce a module-level cycle
anywhere in the package and the run fails.

Measured peak RSS: 982 MB — eight interpreters at a time, each importing one
module subtree of a package this size. The file declares the exclusive lane
so it is never that alongside another heavy file.
"""

import concurrent.futures
import pathlib
import subprocess
import sys
from dataclasses import dataclass

from hyperdjango.testkit import check, finish, run_main

_ROOT = pathlib.Path(__file__).resolve().parent.parent
_PACKAGE = _ROOT / "hyperdjango"

#: How many interpreters run at once. Each is a bare `import <module>`, so
#: the bound is process startup cost rather than memory.
_WORKERS = 8

#: Modules that refuse to import on their own terms for a reason that is not
#: a cycle. The compiled extension is a build artifact rather than a module;
#: the Django model bridge builds a Django model class at import and so needs
#: a configured Django settings module; and the native-absent doctor checks
#: claim names the ordinary ones already hold, so importing that module while
#: its sibling is loaded is a deliberate double registration.
_SKIP_PREFIXES = (
    "hyperdjango._hyperdjango_native",
    "hyperdjango.serving",
    "hyperdjango.doctor._checks_native_absent",
    "hyperdjango.validation.model_validation",
)


@dataclass(slots=True, frozen=True)
class ImportFailure:
    """One module that could not be imported first, with the interpreter's output."""

    module: str
    output: str

    def __str__(self) -> str:
        return f"{self.module}\n{self.output.rstrip()}"


def _module_names() -> list[str]:
    names: list[str] = []
    for path in sorted(_PACKAGE.rglob("*.py")):
        rel = path.relative_to(_ROOT)
        parts = list(rel.parts)
        if parts[-1] == "__init__.py":
            parts.pop()
        else:
            parts[-1] = parts[-1][: -len(".py")]
        name = ".".join(parts)
        if name.startswith(_SKIP_PREFIXES):
            continue
        names.append(name)
    return names


def _import_alone(module: str) -> ImportFailure | None:
    """Import one module in a fresh interpreter. None when it imported clean."""
    proc = subprocess.run(
        [sys.executable, str(_ROOT / "scripts" / "_import_one.py"), module],
        capture_output=True,
        text=True,
        cwd=str(_ROOT),
        timeout=120,
    )
    if proc.returncode == 0:
        return None
    return ImportFailure(module=module, output=proc.stdout + proc.stderr)


def check_every_module_imports_first() -> None:
    names = _module_names()
    check("the package has modules to import", len(names) > 100, f"found {len(names)}")

    failures: list[ImportFailure] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=_WORKERS) as pool:
        for result in pool.map(_import_alone, names):
            if result is not None:
                failures.append(result)

    check(
        "every module imports in an interpreter that imported nothing else",
        not failures,
        "\n\n".join(str(f) for f in failures[:4]),
    )


def main() -> bool:
    check_every_module_imports_first()
    return finish()


if __name__ == "__main__":
    run_main(main)
