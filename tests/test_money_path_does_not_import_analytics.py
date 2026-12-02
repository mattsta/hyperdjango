"""Gate: the marketplace's money path never imports its analytics.

Analytics is telemetry: the router's attempt timings, the rollups folded from
them and from the ledger, the prices computed at read, the client
applications a customer registers, and every surface that reads them. None of
it may decide money. The one way to guarantee that is structural: the modules
that rate, settle, report, close periods and decide issues — ``rating``,
``settlement``, ``reports``, ``periods``, ``issues`` — must not reach any
analytics module through their imports, directly or through any module they
import. The ledger itself is the platform's (``hyperdjango.ledger``,
``hyperdjango.journal``) and imports no service at all.

Attribution at accept (``client_app_attribution``) is not analytics: it
freezes one dimension on the snapshot, reads no analytics state and writes
none. The accept path the money path reuses imports it, never
``client_apps`` (the registration verbs and the apps' reads).

The walk reads every ``import`` / ``from … import`` of each module (inside
functions too, though the codebase has none there) and follows the ones into
``services.marketplace``; ``from services.marketplace import x`` follows
``x`` when it is a module.
"""

import ast
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source  # noqa: E402

PACKAGE = "services.marketplace"
PACKAGE_DIR = REPO_ROOT / "services" / "marketplace"

MONEY_PATH: tuple[str, ...] = ("rating", "settlement", "reports", "periods", "issues")
"""The modules that decide money."""

ANALYTICS_NAMED: frozenset[str] = frozenset(
    {"analytics", "rollups", "price_metrics", "client_apps"}
)
"""Analytics modules by name; every ``analytics_*`` module is one too."""

PLATFORM_LEDGER: tuple[str, ...] = ("hyperdjango/ledger.py", "hyperdjango/journal.py")

ROUTING_POLICY_NAMED: frozenset[str] = frozenset(
    {
        "routing",
        "routing_api",
        "attributes",
        "attributes_api",
        "accept",
        "candidates",
        "perf_board",
        "route_decisions",
        "route_explain",
        "fallback",
        "routing_checks",
        "bids",
        "bids_api",
        "price_locks",
    }
)
"""The customer routing policy, the deployment-policy verbs, and the router
that applies them — accept, the candidate pipeline, the perf board it sorts
by (read from the analytics' cells), the route decisions it leaves, explain,
the fallback verb and the router's doctor checks: they
decide where a request may go, never what it costs once it went there (the
rater reads the promise and the mask FROZEN on the snapshot, and the mask
reader, ``attribute_bits``, is data the index carries)."""


def is_analytics(module: str) -> bool:
    """Whether ``services.marketplace.<name>`` is an analytics module."""
    name = module.removeprefix(PACKAGE + ".")
    return name in ANALYTICS_NAMED or name.startswith("analytics_")


def imports_of(source: str) -> set[str]:
    """The ``services.marketplace`` modules ``source`` imports."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom) and node.module is not None:
            if node.module == PACKAGE:
                found.update(f"{PACKAGE}.{alias.name}" for alias in node.names)
            elif node.module.startswith(PACKAGE + "."):
                found.add(node.module)
        elif isinstance(node, ast.Import):
            found.update(
                alias.name
                for alias in node.names
                if alias.name.startswith(PACKAGE + ".")
            )
    return found


def _path(module: str) -> Path:
    return PACKAGE_DIR / (module.removeprefix(PACKAGE + ".") + ".py")


def reached(start: tuple[str, ...]) -> dict[str, str]:
    """Every module the ``start`` modules reach, each with the module that
    first imported it (the chain is rebuilt from these)."""
    parent: dict[str, str] = {}
    frontier = [f"{PACKAGE}.{name}" for name in start]
    seen: set[str] = set(frontier)
    while frontier:
        module = frontier.pop()
        path = _path(module)
        if not path.exists():
            continue
        source = read_source(path)
        if source is None:
            continue
        for imported in sorted(imports_of(source)):
            if imported not in seen and _path(imported).exists():
                seen.add(imported)
                parent[imported] = module
                frontier.append(imported)
    return parent


def chain(module: str, parent: dict[str, str]) -> str:
    """How the money path reaches ``module``: ``a -> b -> module``."""
    links = [module]
    while links[-1] in parent:
        links.append(parent[links[-1]])
    return " -> ".join(reversed(links))


def test_every_money_module_exists() -> None:
    missing = [name for name in MONEY_PATH if not _path(f"{PACKAGE}.{name}").exists()]
    assert missing == [], f"money-path modules moved or renamed: {missing}"


def test_money_path_reaches_no_analytics_module() -> None:
    parent = reached(MONEY_PATH)
    offenders = sorted(m for m in parent if is_analytics(m))
    assert offenders == [], (
        "the money path imports analytics (telemetry must never decide "
        "money):\n  " + "\n  ".join(chain(m, parent) for m in offenders)
    )


def test_money_path_reaches_no_routing_policy_module() -> None:
    parent = reached(MONEY_PATH)
    offenders = sorted(
        m for m in parent if m.removeprefix(PACKAGE + ".") in ROUTING_POLICY_NAMED
    )
    assert offenders == [], (
        "the money path imports the routing policy (where a request may go never "
        "decides what it costs):\n  " + "\n  ".join(chain(m, parent) for m in offenders)
    )


def test_the_platform_ledger_imports_no_service() -> None:
    for relative in PLATFORM_LEDGER:
        source = read_source(REPO_ROOT / relative)
        assert source is not None, relative
        assert "services." not in "\n".join(
            line for line in source.splitlines() if line.startswith(("import", "from"))
        ), f"{relative} imports a service"


def test_the_gate_sees_each_shape() -> None:
    source = (
        "from services.marketplace.rollups import run_rollup\n"
        "import services.marketplace.analytics_read\n"
        "from services.marketplace import client_apps\n"
        "from hyperdjango.ledger import LedgerEntry\n"
        "def f():\n"
        "    from services.marketplace.price_metrics import blended\n"
    )
    assert imports_of(source) == {
        "services.marketplace.rollups",
        "services.marketplace.analytics_read",
        "services.marketplace.client_apps",
        "services.marketplace.price_metrics",
    }
    assert all(is_analytics(m) for m in imports_of(source))
    assert not is_analytics("services.marketplace.client_app_attribution")
    assert not is_analytics("services.marketplace.traffic")
    assert chain("c", {"c": "b", "b": "a"}) == "a -> b -> c"
