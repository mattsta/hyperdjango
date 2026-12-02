"""Validation gate: every ``scripts/test_*.py`` carries a canonical marker.

Wraps ``scripts/check_test_markers.py`` (the single marker authority) as a
subprocess and asserts a clean exit, so the CI lint job (``pytest
tests/test_no_*.py``) enforces the universal ``# hyper-test:`` classification
contract automatically. See that script for the rules; run it with ``--fix`` to
stamp or repair markers.
"""

import ast
import importlib.util
import subprocess
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_CHECKER = _ROOT / "scripts" / "check_test_markers.py"


def _checker_module():
    """Import the gate script by path, so its rules can be asked directly."""
    spec = importlib.util.spec_from_file_location("hyper_marker_gate", _CHECKER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_a_marker_is_a_comment_line_not_a_mention_in_prose():
    """A file that DESCRIBES the convention does not thereby declare a marker.

    The gate's patterns were unanchored, so the marker text quoted inside a
    module docstring counted as a marker: a test file whose docstring explained
    what `# hyper-test:` markers are was reported as carrying two of them and
    failed the gate — and with it the bootstrap-spine gate, which runs the gate
    as one of its spine entries. A marker is a comment line, so every pattern is
    anchored at the start of one.
    """
    module = _checker_module()
    lines = (
        '"""Four `# hyper-test:` markers sat on files the runner never looked at,\n'
        "and one carried `# hyper-test-timeout: 99` that never applied.\n"
        '"""\n'
        "# hyper-test: unit\n"
    ).splitlines()
    assert [ln for ln in lines if module._KIND_LINE_RE.search(ln)] == [
        "# hyper-test: unit"
    ]
    assert [ln for ln in lines if module._TIMEOUT_RE.search(ln)] == []
    assert module._KIND_VALID_RE.search("# hyper-test: unit").group(1) == "unit"
    assert module._KIND_VALID_RE.search("    # hyper-test: e2e").group(1) == "e2e"


def test_check_mode_imports_no_hyperdjango_at_module_level():
    """The CI lint job runs this gate with NO compiled native extension
    present. Any module-level ``hyperdjango`` import in the checker
    transitively loads the native module and breaks check mode there while
    passing everywhere a local build exists — the classify_test import must
    stay inside the --fix path only."""
    tree = ast.parse(_CHECKER.read_text())
    offenders = []
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith(
            "hyperdjango"
        ):
            offenders.append(node.module)
        if isinstance(node, ast.Import):
            offenders.extend(
                a.name for a in node.names if a.name.startswith("hyperdjango")
            )
    assert not offenders, (
        f"check_test_markers.py imports {offenders} at module level; "
        f"check mode must run without the native build (CI lint job)"
    )


def test_no_test_markers():
    proc = subprocess.run(
        [sys.executable, str(_CHECKER)],
        capture_output=True,
        text=True,
        cwd=str(_ROOT),
    )
    assert proc.returncode == 0, (
        "check_test_markers.py reported test-marker violations. Run "
        "`uv run python scripts/check_test_markers.py --fix` to stamp/repair "
        "markers:\n" + proc.stdout + proc.stderr
    )
