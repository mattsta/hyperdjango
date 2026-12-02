"""Gate: one supervisor starts app processes -- ``hyperdjango/services_runner.py``.

``services/live_config/run_mesh.py`` ran a second supervisor beside the
platform's: its own ``Service`` class (``Popen`` in a session of its own, a
group stop), its own readiness poll and its own port parser, to stand up
HyperSecret, HyperManager and a storefront. ``hyper service run`` already did
all of that for companions; the only step the mesh added was handing the
operator token and the namespace KEK around, and that is now declared in the
registry (``CompanionPath`` + ``ExposedPath``, ``PrestartStep``) and resolved
by the runner, which hands each process only the bindings it declares.

The rule: in the shipped platform and the bundled services, a process that
runs an app server is started by ``services_runner`` (``hyper service run``)
or by the test kit's ``AppRunner`` -- nothing else re-implements launch,
readiness and teardown. A spawn call (``subprocess.Popen``/``run``/``call``,
``asyncio.create_subprocess_exec``/``_shell``, ``os.posix_spawn``) is judged by
the program it runs, read through the names its arguments are assigned from in
the same function: an inline program that calls ``.run(host=``, the ``hyper``
server verbs (``run``/``start``), or a bundled service's app module.
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

#: The trees the rule holds: the platform and its bundled services.
_ROOTS = ("hyperdjango", "services")

#: The modules that start app processes, and why each may.
_STARTERS: dict[str, str] = {
    "hyperdjango/services_runner.py": (
        "the one service supervisor: `hyper service run` -- companions, "
        "prestart steps, readiness, supervised teardown"
    ),
    "hyperdjango/testkit/e2e.py": (
        "AppRunner, the tests' one launcher: reclaims the port and refuses a "
        "server it did not start"
    ),
    "hyperdjango/cli.py": (
        "`hyper start`: daemonises the ONE app an operator names (no "
        "companions, nothing supervised) and records its pid file"
    ),
}

#: ``module.function`` calls that start a process.
_SPAWNS = frozenset(
    {
        ("subprocess", "Popen"),
        ("subprocess", "run"),
        ("subprocess", "call"),
        ("subprocess", "check_call"),
        ("subprocess", "check_output"),
        ("asyncio", "create_subprocess_exec"),
        ("asyncio", "create_subprocess_shell"),
        ("os", "posix_spawn"),
        ("os", "posix_spawnp"),
    }
)

#: What a program that runs an app server looks like, in unparsed source.
_APP_PROGRAM = re.compile(
    r"\.run\(host="  # an inline program booting a HyperApp
    r"|'(?:hyperdjango\.cli|hyper)',\s*'(?:run|start)'"  # the hyper server verbs
    r"|\bservices\.\w+\.app\b"  # a bundled service's app module
)


def _is_spawn(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and (node.func.value.id, node.func.attr) in _SPAWNS
    )


def _scopes(tree: ast.Module) -> list[ast.AST]:
    """The module and every function in it: where a spawn's names resolve."""
    return [tree] + [
        n
        for n in ast.walk(tree)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]


def _assigned(scope: ast.AST) -> dict[str, list[str]]:
    """Each name assigned anywhere in ``scope`` mapped to the source of the
    values it takes -- an over-approximation (at module scope a name reused
    in two functions resolves to both), which can only flag more."""
    values: dict[str, list[str]] = {}
    for node in ast.walk(scope):
        targets: list[ast.expr] = []
        if isinstance(node, ast.Assign):
            targets = list(node.targets)
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets = [node.target]
        else:
            continue
        for target in targets:
            if isinstance(target, ast.Name):
                values.setdefault(target.id, []).append(ast.unparse(node.value))
    return values


def _program_text(call: ast.Call, names: dict[str, list[str]]) -> str:
    """The spawn call's source plus the values its names are assigned."""
    parts = [ast.unparse(call)]
    for node in ast.walk(call):
        if isinstance(node, ast.Name):
            parts.extend(names.get(node.id, ()))
    return "\n".join(parts)


#: Source that can hold a spawn call at all; the rest is not parsed.
_SPAWN_TEXT = re.compile(
    r"\b(?:subprocess|asyncio|os)\.\w*(?:Popen|run|call|check_|spawn|subprocess_)"
)


def app_starts(source: str, filename: str) -> list[int]:
    """Lines of the spawn calls in ``source`` whose program runs an app."""
    if not _SPAWN_TEXT.search(source):
        return []
    try:
        tree = ast.parse(source, filename=filename)
    except SyntaxError:
        return []
    found: set[int] = set()
    for scope in _scopes(tree):
        names = _assigned(scope)
        for node in ast.walk(scope):
            if _is_spawn(node) and _APP_PROGRAM.search(_program_text(node, names)):
                found.add(node.lineno)
    return sorted(found)


def _starts_by_file() -> dict[str, list[int]]:
    starts: dict[str, list[int]] = {}
    for root in _ROOTS:
        for path in shipped(REPO_ROOT / root, "*.py"):
            source = read_source(path)
            if source is None:
                continue
            rel = path.relative_to(REPO_ROOT).as_posix()
            lines = app_starts(source, rel)
            if lines:
                starts[rel] = lines
    return starts


@pytest.fixture(scope="module")
def starts() -> dict[str, list[int]]:
    """Every app start in the tree, read once for the module's tests."""
    return _starts_by_file()


def test_only_the_supervisor_and_the_testkit_start_apps(
    starts: dict[str, list[int]],
) -> None:
    offenders = [
        f"{rel}:{line}"
        for rel, lines in sorted(starts.items())
        if rel not in _STARTERS
        for line in lines
    ]
    assert not offenders, (
        "an app process is started outside hyperdjango/services_runner.py "
        "(`hyper service run`) and the test kit's AppRunner. Declare what the "
        "launcher adds in the service registry (companions, CompanionUrl/"
        "CompanionToken/CompanionPath bindings, a PrestartStep, a "
        "ServiceProcess) instead of supervising processes yourself:\n  "
        + "\n  ".join(offenders)
    )


def test_every_named_starter_still_starts_an_app(
    starts: dict[str, list[int]],
) -> None:
    """An exemption whose module no longer starts an app is stale."""
    stale = sorted(rel for rel in _STARTERS if rel not in starts)
    assert not stale, f"no longer start an app -- remove from _STARTERS: {stale}"


def test_the_gate_recognises_the_shapes() -> None:
    """The mesh launcher this gate replaced, `hyper start`'s argv, and a
    service app module are app starts; a job worker's spawn is not."""
    mesh = (
        "import subprocess, sys\n"
        "class Service:\n"
        "    def start(self):\n"
        "        script = f\"import {m} as _m; _m.app.run(host='127.0.0.1', port={p})\"\n"
        "        self._proc = subprocess.Popen([sys.executable, '-c', script])\n"
    )
    assert app_starts(mesh, "mesh.py") == [5]
    start = (
        "import subprocess, sys\n"
        "def cmd_start(args):\n"
        "    cmd = [sys.executable, '-m', 'hyperdjango.cli', 'run', '--app', args.app]\n"
        "    return subprocess.Popen(cmd)\n"
    )
    assert app_starts(start, "start.py") == [4]
    module = (
        "import subprocess, sys\n"
        "subprocess.run([sys.executable, '-m', 'services.hello.app'])\n"
    )
    assert app_starts(module, "module.py") == [2]
    worker = (
        "import subprocess\n"
        "def spawn(*args):\n"
        "    argv = ['hyper', 'jobs', 'worker', *args]\n"
        "    return subprocess.Popen(argv)\n"
    )
    assert app_starts(worker, "worker.py") == []
