"""Validation gate: a script provisions an app through ``hyper_setup``.

``hyperdjango.testkit.hyper_setup`` is the one way a test or a script runs
``hyper setup``: its ceiling comes from the budget the runner gives the file
(a literal 60 s sat inside the range a loaded host reaches), a starved attempt
is retried once (``--drop`` makes that safe), the child is killed as a group,
and a refusal raises ``HyperSetupError`` naming the app, every attempt and the
load. The helper replaced 59 hand-rolled ``subprocess.run([... "hyper",
"setup" ...], timeout=N)`` calls, but nothing kept new ones out: a full Debug
run lost ``visual_apps`` to ``TimeoutExpired`` after 60 seconds on a hand-rolled
call written before — and missed by — that migration, whose result it never
even read, so a refused setup would have started servers against no schema.

The rule, as AST: no list, tuple or call-argument sequence in ``scripts/`` or
``tests/`` holds ``"hyper"`` immediately followed by ``"setup"``. A file that
proves something ABOUT the command itself is named below with its reason.
"""

import ast
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

SCAN = (REPO_ROOT / "scripts", REPO_ROOT / "tests")

# Files that run the command itself on purpose. A new entry needs a reason of
# the same kind: the file tests the command or the helper, not an app.
_ALLOWED = {
    # The helper's own argv contract is asserted against the literal it builds.
    "scripts/test_hyper_setup_helper.py": "asserts the argv hyper_setup builds",
    # Drives the real command with the progress channel named, to prove the
    # command reports progress: the helper would consume the channel itself.
    "scripts/test_setup_stall_detector.py": "tests the command's progress channel",
}


def _sources() -> list[Path]:
    """The repository's own Python files under SCAN — never a developer's
    ignored scratch file (``scripts/*_trace.py``), which the repository does
    not ship (``repo_files``: tracked, or new and not ignored)."""
    found: list[Path] = []
    for base in SCAN:
        found.extend(shipped(base, "*.py"))
    return found


def _strings(elts: list[ast.expr]) -> list[str | None]:
    return [
        e.value if isinstance(e, ast.Constant) and isinstance(e.value, str) else None
        for e in elts
    ]


def _names_hyper_setup(elts: list[ast.expr]) -> bool:
    values = _strings(elts)
    return any(a == "hyper" and b == "setup" for a, b in zip(values, values[1:]))


def scan_source(text: str) -> list[int]:
    """Lines where a sequence spells the ``hyper setup`` command."""
    tree = ast.parse(text)
    lines: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.List | ast.Tuple):
            elts = node.elts
        elif isinstance(node, ast.Call):
            elts = node.args
        else:
            continue
        if _names_hyper_setup(elts):
            lines.append(node.lineno)
    return lines


def _offenders() -> list[str]:
    found: list[str] = []
    for path in _sources():
        rel = str(path.relative_to(REPO_ROOT))
        if rel in _ALLOWED or path.name == Path(__file__).name:
            continue
        text = read_source(path)
        if text is None:
            continue
        if '"setup"' not in text and "'setup'" not in text:
            continue
        found.extend(f"{rel}:{line}" for line in scan_source(text))
    return found


def test_scripts_provision_through_hyper_setup():
    offenders = _offenders()
    assert not offenders, (
        "Provision with hyperdjango.testkit.hyper_setup(app, seed=..., env=...) "
        "(re-exported by e2e_helper): its ceiling comes from the file's budget, "
        "a starved attempt is retried and a refusal raises by name. Hand-rolled "
        "`hyper setup` subprocess calls:\n\n" + "\n".join(offenders)
    )


def test_allowed_entries_still_run_the_command():
    stale = [
        rel
        for rel in _ALLOWED
        if not scan_source((REPO_ROOT / rel).read_text(encoding="utf-8"))
    ]
    assert not stale, f"no longer run the command — drop them from _ALLOWED: {stale}"


def test_the_gate_reads_each_shape():
    found = scan_source(
        "import subprocess\n"
        "subprocess.run(['uv', 'run', 'hyper', 'setup', '--app', 'a:app'])\n"
        "args = ('hyper', 'setup')\n"
        "run_cli('uv', 'run', 'hyper', 'setup', env=None)\n"
        "ok = ['hyper', 'doctor', 'setup']\n"
    )
    assert sorted(found) == [2, 3, 4], found
