"""Gate: a bundled service's skeleton holds no dead pieces.

What was wrong. Three services passed ``templates=`` naming a directory that
held nothing and was not tracked (bookstore_api, multi_tenant, task_queue) — a
fresh checkout had no such directory at all; four carried a ``setup.py`` that
was only a usage docstring (``hyper setup`` reads the models, there is nothing
for the file to do); hyperticket had an empty ``tasks/export.py``;
websocket_chat was the one service directory with no ``__init__.py``; six
services mounted no API docs. The
deleted launch smoke test used to check the templates directories; nothing
did after it went.

What this holds, for every service the registry names:

* its directory is a package (a tracked ``__init__.py``) like every other;
* its app module mounts its API docs (``mount_docs(app)``) and installs the
  standard middleware stack (``use_web_stack``) — benchmark_app alone
  excepted, declared with its reason;
* a ``templates=`` given to ``HyperApp(...)`` as ``str(<dir> / "name")``
  names a directory holding at least one tracked file;
* no tracked module under ``services/`` other than an ``__init__.py`` is empty
  or only a docstring.
"""

from __future__ import annotations

import ast
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, repo_files, shipped  # noqa: E402

from hyperdjango.services_registry import SERVICES  # noqa: E402

SERVICES_DIR = REPO_ROOT / "services"


@dataclass(frozen=True, slots=True)
class TemplatesArg:
    """A ``templates=str(<dir> / "name")`` keyword of a ``HyperApp(...)`` call."""

    line: int
    name: str


def _service_dir(app_path: str) -> Path:
    module = app_path.partition(":")[0]
    return REPO_ROOT.joinpath(*module.split(".")).parent


def templates_args(source: str) -> list[TemplatesArg]:
    """Every ``HyperApp(templates=str(<anything> / "name"))`` in ``source``."""
    found: list[TemplatesArg] = []
    for node in ast.walk(ast.parse(source)):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "HyperApp"
        ):
            continue
        for keyword in node.keywords:
            value = keyword.value
            if (
                keyword.arg == "templates"
                and isinstance(value, ast.Call)
                and isinstance(value.func, ast.Name)
                and value.func.id == "str"
                and len(value.args) == 1
                and isinstance(value.args[0], ast.BinOp)
                and isinstance(value.args[0].op, ast.Div)
                and isinstance(value.args[0].right, ast.Constant)
                and isinstance(value.args[0].right.value, str)
            ):
                found.append(
                    TemplatesArg(line=keyword.lineno, name=value.args[0].right.value)
                )
    return found


def is_hollow(source: str) -> bool:
    """A module with no statements, or only its docstring."""
    body = ast.parse(source).body
    if not body:
        return True
    return (
        len(body) == 1
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    )


def _holds_a_package_of_its_name(directory: Path, tracked: frozenset[Path]) -> bool:
    """Whether a service directory holds a top-level package of its own name
    -- ``<name>/`` or its own test tree ``<name>_tests/`` (services/pyjobby:
    the job engine's tests, run with the service directory as their root)."""
    return (
        directory / directory.name / "__init__.py" in tracked
        or directory / f"{directory.name}_tests" / "__init__.py" in tracked
    )


def test_every_service_is_a_package() -> None:
    """Every service directory is a package -- except one that holds a
    top-level package of its own name, which must NOT be one: a regular
    package ``services/<name>`` shadows a package ``<name>`` (or
    ``<name>_tests``) for any import path with ``services/`` on it, and
    renames the test modules under it (``services.<name>.<name>_tests.x``
    beside ``<name>_tests.x``: two modules, two copies of their state). As a
    namespace directory it is still importable (``services.<name>.app``)."""
    tracked = repo_files(REPO_ROOT)
    missing: list[str] = []
    shadowing: list[str] = []
    for service in SERVICES.values():
        directory = _service_dir(service.app_path)
        is_package = directory / "__init__.py" in tracked
        if _holds_a_package_of_its_name(directory, tracked):
            if is_package:
                shadowing.append(service.name)
        elif not is_package:
            missing.append(service.name)
    assert missing == [], f"service directories with no __init__.py: {sorted(missing)}"
    assert shadowing == [], (
        f"service directories that shadow the package of their own name: "
        f"{sorted(shadowing)}"
    )


def test_templates_directories_hold_templates() -> None:
    tracked = repo_files(REPO_ROOT)
    offenders: list[str] = []
    for service in SERVICES.values():
        directory = _service_dir(service.app_path)
        app_file = directory / "app.py"
        source = read_source(app_file)
        if source is None:
            continue
        for arg in templates_args(source):
            folder = directory / arg.name
            if not any(path.is_relative_to(folder) for path in tracked):
                offenders.append(
                    f"{app_file.relative_to(REPO_ROOT)}:{arg.line}: templates= "
                    f"names {folder.relative_to(REPO_ROOT)}, which holds no tracked file"
                )
    assert offenders == [], (
        "drop the templates= argument of a service that renders no template, "
        "or add the templates:\n  " + "\n  ".join(offenders)
    )


def _calls(source: str, name: str) -> bool:
    return any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == name
        for node in ast.walk(ast.parse(source))
    )


def test_every_service_mounts_its_api_docs() -> None:
    """Every service publishes its OpenAPI document and Swagger page with
    ``mount_docs(app)`` — the HTML-first ones too (full_stack, forms_demo
    and hyperai always did): every route is described, its typed body and
    path parameters with it. hello, benchmark_app, deployment, hypernews,
    hyperticket and live_config mounted none."""
    missing: list[str] = []
    for service in SERVICES.values():
        source = read_source(_service_dir(service.app_path) / "app.py")
        if source is not None and not _calls(source, "mount_docs"):
            missing.append(service.name)
    assert sorted(missing) == [], f"services that do not mount_docs(app): {missing}"


#: Services that install no middleware stack, and why.
_NO_WEB_STACK: frozendict[str, str] = frozendict(
    {
        "benchmark_app": (
            "measures the native server's raw HTTP throughput; every layer "
            "would be part of what it measured"
        ),
    }
)


def test_every_service_installs_the_web_stack() -> None:
    """The middleware stack is ``use_web_stack``'s for every service — the
    starter (hello) too, since it is the skeleton a new service copies."""
    missing: list[str] = []
    for service in SERVICES.values():
        if service.name in _NO_WEB_STACK:
            continue
        source = read_source(_service_dir(service.app_path) / "app.py")
        if source is not None and not _calls(source, "use_web_stack"):
            missing.append(service.name)
    assert sorted(missing) == [], f"services with no use_web_stack(...): {missing}"
    assert all(name in SERVICES for name in _NO_WEB_STACK), "stale exception"


def test_no_hollow_service_module() -> None:
    tracked = repo_files(REPO_ROOT)
    hollow: list[str] = []
    for path in sorted(shipped(SERVICES_DIR, "*.py")):
        if path not in tracked or path.name == "__init__.py":
            continue
        source = read_source(path)
        if source is not None and is_hollow(source):
            hollow.append(str(path.relative_to(REPO_ROOT)))
    assert hollow == [], (
        "modules that are empty or only a docstring — delete them (a usage "
        "note belongs in the service's README):\n  " + "\n  ".join(hollow)
    )


def test_the_detectors_fire() -> None:
    args = templates_args(
        'app = HyperApp(title="x", templates=str(_APP_DIR / "templates"))\n'
    )
    assert [(a.line, a.name) for a in args] == [(1, "templates")]
    assert templates_args("app = HyperApp(templates=None)\n") == []
    assert is_hollow("")
    assert is_hollow('"""Usage: hyper setup --app x."""\n')
    assert not is_hollow('"""Doc."""\nX = 1\n')
