"""Validation gate: a test that boots a server does it through ``AppRunner``.

Four standalone suites launched their fixture app by hand — ``subprocess.Popen``
around an inline program calling ``app.run(...)``, then a loop polling the port
until something answered. "Something" was the defect: a server orphaned by an
earlier run on the same port answered the poll first, the hand-launched child
died on the bind a moment later, and the whole suite was served by a process
whose database had been dropped when its run ended. Its connection-free routes
passed; its database route hung until the client timed out; and because the
failure surfaced while a Debug build was under test, it read as the Debug
build being slow.

``AppRunner`` reclaims the reserved port before launching, waits for TCP and
for readiness with a real deadline, raises with the child's own output when the
child dies, and — the step that makes the rest mean anything — requires
``/_ready`` to name the pid of the child it started. A test may not re-implement
a subset of that. This gate is the AST form of the rule: no test file may call
``subprocess.Popen`` with a program that runs an app.
"""

import ast
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from _treescan import shipped  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = REPO_ROOT / "scripts"
TESTS = REPO_ROOT / "tests"

# Files that spawn a server on purpose, with the reason. A new entry needs a
# reason of the same kind: the file is proving something ABOUT a foreign server.
_ALLOWED = {
    # The detector for port ownership plays the other checkout's server itself:
    # it must spawn a process AppRunner did not start, to prove AppRunner
    # refuses it.
    "test_e2e_port_ownership.py": "spawns the foreign server the harness must refuse",
}


def _sources() -> list[Path]:
    return sorted(SCRIPTS.glob("test_*.py")) + sorted(shipped(TESTS, "test_*.py"))


def _is_popen(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "Popen"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "subprocess"
    )


def _launches_the_test_runner(node: ast.Call) -> bool:
    """A Popen of ``python -m hyperdjango.test_runner`` starts a nested RUNNER,
    not a server: its own files start their servers through AppRunner, and a
    test that proves how the runner stops has to signal the runner itself."""
    return "hyperdjango.test_runner" in ast.unparse(node)


def _runs_an_app(text: str) -> bool:
    """The file carries a program that starts a server: ``app.run(host=``."""
    return ".run(host=" in text


def _offenders() -> list[str]:
    found: list[str] = []
    for path in _sources():
        if path.name in _ALLOWED:
            continue
        text = path.read_text(encoding="utf-8")
        if not _runs_an_app(text):
            continue
        tree = ast.parse(text)
        for node in ast.walk(tree):
            if _is_popen(node) and not _launches_the_test_runner(node):
                found.append(f"{path.relative_to(REPO_ROOT)}:{node.lineno}")
    return found


def test_no_test_launches_a_server_by_hand():
    offenders = _offenders()
    assert not offenders, (
        "a test that boots a server uses hyperdjango.testkit.e2e.AppRunner "
        "(module_app= or app_source=), which reclaims the port and refuses a "
        "server it did not start. Hand-rolled Popen + poll launchers accepted "
        "an orphan's answer as their own child's:\n\n" + "\n".join(offenders)
    )


def test_the_gate_reads_the_suite():
    """A gate that scanned nothing would pass forever."""
    sources = _sources()
    assert any(p.name == "test_native_concurrency_stress.py" for p in sources)
    assert any(p.name == "test_e2e_port_ownership.py" for p in sources)


def test_the_gate_recognises_the_shape(tmp_path):
    """The exact launcher shape this gate replaced is an offender."""
    sample = tmp_path / "test_sample.py"
    sample.write_text(
        'import subprocess, sys\nAPP = """\napp.run(host="127.0.0.1", port=1)\n"""\n'
        'proc = subprocess.Popen([sys.executable, "-c", APP])\n',
        encoding="utf-8",
    )
    text = sample.read_text(encoding="utf-8")
    assert _runs_an_app(text)
    assert any(_is_popen(n) for n in ast.walk(ast.parse(text)))
