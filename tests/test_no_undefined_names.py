"""Validation gate: no module names something it never defined or imported.

Python 3.14 evaluates annotations lazily, so an annotation naming a class the
module never imported costs nothing until something reads it — and a name
used only on a rarely taken path (an APPEND_SLASH redirect carrying a query,
a failure branch's ``sys.exit``) raises ``NameError`` only when that path is
taken. Both have shipped: a function-local import removed without its
module-level twin left the in-process APPEND_SLASH redirect a 500.

ruff's F821 finds every such name statically; it is in the project's lint
selection, and this gate runs it over every tree the project ships or tests.
"""

import pathlib
import subprocess
import sys

_ROOT = pathlib.Path(__file__).resolve().parent.parent
_TREES = ("hyperdjango", "services", "scripts", "tests", "benchmarks")
_RUFF = pathlib.Path(sys.executable).parent / "ruff"


def test_no_undefined_names():
    found = subprocess.run(
        [
            str(_RUFF),
            "check",
            "--select",
            "F821",
            "--output-format",
            "concise",
            "--no-cache",
            *(str(_ROOT / tree) for tree in _TREES),
        ],
        cwd=_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert found.returncode == 0, (
        "undefined names (import them at the top of the module):\n"
        + found.stdout[-8000:]
        + found.stderr[-2000:]
    )
