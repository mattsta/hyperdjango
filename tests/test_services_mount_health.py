"""Validation gate: every bundled service's health probes are the platform's.

What was wrong. Four services answered ``GET /health`` with a hand-written
``{"status": "ok"}`` handler and never mounted ``app.mount_health()``
(blog_platform, cms_lite, metering_api, marketplace), and live_config added a
``/healthz`` of its own beside the platform's. A hand-written liveness route
looks the same to a probe, but it leaves the service with no readiness route,
and readiness is the only thing that runs the checks an application registers
with ``app.add_health_check``: marketplace registered a settlement-scheduler
check that nothing ever ran, and metering_api's organization layer registered
one too. A load balancer pointed at either saw a healthy service whose
scheduler, or database, had stopped. An earlier audit had listed the same
routes (cycle0924, F_app_reproduction) and they stayed, because nothing held
the tree to the rule.

What the fix is. Every service calls ``app.mount_health()``; the platform
refuses at startup to boot an application whose registered checks no
readiness route runs (``UnservedHealthCheckError``, scripts/test_health_checks_served.py).

What this holds: no module under ``services/`` registers a health or readiness
route of its own (``/health``, ``/healthz``, ``/ready``, ``/readyz``,
``/livez``) through a route decorator or ``add_route``/``router.add``; a
test client requesting one (``client.get("/health")``, neither a decorator nor
called with a handler) is not a registration; every
registered service's app module calls ``mount_health``.
"""

import ast
import pathlib
import sys

import pytest

from hyperdjango.services_registry import SERVICES

_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "scripts"))

from _treescan import read_source, repo_files, shipped  # noqa: E402
from _under_conversion import exempt  # noqa: E402

_SERVICES = _ROOT / "services"

#: The probe paths the platform's ``mount_health`` owns (and the spellings an
#: application would reach for when writing its own).
_PROBE_PATHS = frozenset({"/health", "/healthz", "/ready", "/readyz", "/livez"})

#: Decorators and calls that register a route: ``@app.get(path)``,
#: ``app.add_route("GET", path, ...)``, ``app.router.add("GET", path, ...)``.
_DECORATOR_METHODS = frozenset(
    {"get", "post", "put", "patch", "delete", "route", "head"}
)
_REGISTER_METHODS = frozenset({"add_route", "add"})


def _registering_calls(tree: ast.AST) -> set[int]:
    """The ids of the calls whose result registers a handler: a decorator
    (``@app.get(path)``) or a call that is itself called
    (``app.get(path)(handler)``). ``client.get("/health")`` -- a test client
    REQUESTING a probe -- is neither."""
    registering: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            registering.update(id(d) for d in node.decorator_list)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Call):
            registering.add(id(node.func))
    return registering


def _registered_probe_paths(tree: ast.AST) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    registering = _registering_calls(tree)
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        method = node.func.attr
        literals = [
            arg.value
            for arg in node.args
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str)
        ]
        if method in _DECORATOR_METHODS and literals[:1] and id(node) in registering:
            path = literals[0]
        elif method in _REGISTER_METHODS and len(literals) >= 2:
            path = literals[1]
        else:
            continue
        if path in _PROBE_PATHS:
            found.append((node.lineno, path))
    return found


def _service_sources() -> list[tuple[pathlib.Path, str]]:
    """Every tracked service module and its source (one another test removed
    mid-scan is skipped, as every tree-scanning gate does)."""
    tracked = repo_files(_ROOT)
    found: list[tuple[pathlib.Path, str]] = []
    for path in sorted(shipped(_SERVICES, "*.py")):
        if exempt(path, "test_services_mount_health"):
            continue
        if path not in tracked:
            continue
        source = read_source(path)
        if source is not None:
            found.append((path, source))
    return found


def test_no_service_registers_its_own_probe_route() -> None:
    offenders = []
    for path, source in _service_sources():
        tree = ast.parse(source, filename=str(path))
        offenders += [
            f"{path.relative_to(_ROOT)}:{line}: {probe}"
            for line, probe in _registered_probe_paths(tree)
        ]
    assert not offenders, (
        "a service's health and readiness probes are app.mount_health()'s — "
        "the readiness route is what runs the registered checks:\n"
        + "\n".join(offenders)
    )


@pytest.mark.parametrize("name", sorted(SERVICES))
def test_every_service_mounts_the_platform_probes(name: str) -> None:
    service = SERVICES[name]
    module = _ROOT / (service.module.replace(".", "/") + ".py")
    tree = ast.parse(module.read_text(), filename=str(module))
    mounts = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "mount_health"
    ]
    assert mounts, f"{module.relative_to(_ROOT)} never calls app.mount_health()"


def test_the_detector_sees_each_registration_shape() -> None:
    source = (
        '@app.get("/health")\n'
        "async def h(request): ...\n"
        'app.add_route("GET", "/readyz", h)\n'
        'app.router.add("GET", "/healthz", h)\n'
        '@app.get("/healthy-cats")\n'
        "async def c(request): ...\n"
        'app.get("/ready")(h)\n'
        'client.get("/health")\n'
        'response = client.get("/ready")\n'
    )
    assert [p for _, p in _registered_probe_paths(ast.parse(source))] == [
        "/health",
        "/readyz",
        "/healthz",
        "/ready",
    ]
