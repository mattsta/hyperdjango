"""Validation gate: ``/metrics`` is the platform's one route, ``app.mount_metrics``.

A scraper used to get a different answer per service: five registered the
Prometheus handler anonymously (``app.get("/metrics")``), one behind a
permission guard of its own, two behind a service-identity gate, and the jobs
front and one more behind the scrape token. The platform now owns the route
and its one rule (``hyperdjango.telemetry.scrape``): the
``TELEMETRY_SCRAPE_TOKEN`` presented as ``Authorization: Scrape <token>``, a
signed-in holder of a declared permission and a service identity holding the
``metrics`` scope (options of the same route), and
with no token configured ``DEBUG`` on; anything else is the unified 404.

The rule, over every module git counts under ``services/`` and
``hyperdjango/`` (the one definition, ``hyperdjango/telemetry/scrape.py``,
excepted), with NO allowlist: nothing registers a route at ``"/metrics"``
itself (``app.get("/metrics")`` or ``@app.get("/metrics")``) -- every one
is ``app.mount_metrics(handler[, permission=...][, identities=...])``.
"""

from __future__ import annotations

import ast
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, repo_files, shipped  # noqa: E402

#: The trees whose modules are judged.
TREES = (REPO_ROOT / "services", REPO_ROOT / "hyperdjango")

#: The one place the route is registered.
DEFINITION = REPO_ROOT / "hyperdjango" / "telemetry" / "scrape.py"

#: The route's path.
METRICS_PATH = "/metrics"

#: Route verbs a module could register ``/metrics`` with.
_ROUTE_VERBS = frozenset({"get", "route", "api_route"})


@dataclass(frozen=True, slots=True)
class Offence:
    """One place a module registers ``/metrics`` itself."""

    path: str
    line: int


def _is_metrics_route(node: ast.expr) -> bool:
    """``<x>.get("/metrics")`` and friends: a route verb named with the path
    alone (a test client's ``client.get("/metrics", headers=...)`` is a
    request, not a registration, and is told apart by what is done with it)."""
    if not isinstance(node, ast.Call):
        return False
    callee = node.func
    return (
        isinstance(callee, ast.Attribute)
        and callee.attr in _ROUTE_VERBS
        and len(node.args) == 1
        and isinstance(node.args[0], ast.Constant)
        and node.args[0].value == METRICS_PATH
    )


def offences_in(source: str, path: str) -> list[Offence]:
    """Every self-registered ``/metrics`` route ``source`` contains: the
    route call applied to a handler (``app.get("/metrics")(handler)``) or
    used as a decorator (``@app.get("/metrics")``)."""
    lines: set[int] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call) and _is_metrics_route(node.func):
            lines.add(node.func.lineno)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            lines.update(d.lineno for d in node.decorator_list if _is_metrics_route(d))
    return [Offence(path, line) for line in sorted(lines)]


def _offences() -> list[Offence]:
    tracked = repo_files(REPO_ROOT)
    found: list[Offence] = []
    for tree in TREES:
        for path in shipped(tree, "*.py"):
            if path not in tracked or path == DEFINITION:
                continue
            source = read_source(path)
            if source is None:
                continue
            found.extend(offences_in(source, str(path.relative_to(REPO_ROOT))))
    return found


def test_the_detector_finds_each_shape() -> None:
    source = (
        'app.get("/metrics")(sink.handler)\n'
        '@app.get("/metrics")\n'
        "async def scrape(request): ...\n"
        'app.get("/health")(ok)\n'
        "app.mount_metrics(sink.handler)\n"
        'client.get("/metrics", headers={"authorization": "Scrape x"})\n'
        'client.get("/metrics")\n'
    )
    assert [o.line for o in offences_in(source, "x.py")] == [1, 2]


def test_nothing_registers_metrics_itself() -> None:
    offending = [f"{o.path}:{o.line}" for o in _offences()]
    assert not offending, (
        "a module registers /metrics itself -- serve the exposition with "
        "app.mount_metrics(handler) (permission= for an operator's read), the "
        "platform's one route and rule:\n  " + "\n  ".join(offending)
    )
