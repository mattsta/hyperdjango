"""Every tree-scanning gate answers a vanished file with nothing, not a crash.

The gates in ``scripts/check_*.py`` walk the tree while other test files run;
some of those create and delete scripts of their own. A gate that raises on a
path that disappeared between its glob and its read takes the whole check
down with a file-not-found error instead of a verdict — it happened twice in
one day, in two different gates. Every ``check_file`` therefore reads through
``scripts/_treescan.read_source`` (or an equivalent guard) and returns an
empty result for a file that is gone; this test drives each one with a path
that does not exist.
"""

from __future__ import annotations

import importlib
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))


def _gate_modules() -> list[str]:
    names = []
    for path in sorted(_SCRIPTS.glob("check_*.py")):
        source = path.read_text(encoding="utf-8", errors="replace")
        if "\ndef check_file(" in source:
            names.append(path.stem)
    return names


@pytest.mark.parametrize("name", _gate_modules())
def test_a_vanished_file_yields_no_violations(name: str) -> None:
    module = importlib.import_module(name)
    gone = _SCRIPTS / "test_zz_vanished_between_glob_and_read.py"
    assert not gone.exists()
    result = module.check_file(gone)
    assert list(result) == [], (
        f"{name}.check_file reported on a file that does not exist: {result!r}"
    )


def test_every_gate_is_covered() -> None:
    assert len(_gate_modules()) >= 12, _gate_modules()
