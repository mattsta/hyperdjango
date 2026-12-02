"""Gate: every module that opens an inference request routes it under the
customer's routing policy.

A customer's routing policy is an enforcement boundary: a mandatory ZDR, an
EU-only allow list, an ``only`` list or a price cap must hold for every
request sold in its name. The policy is applied in ONE place — the candidate
pipeline of :mod:`services.marketplace.accept` (``screen_orders`` and the
stages after it), which resolves it with
:func:`services.marketplace.routing.routing_policy_for`. Batch submission
once built its requests without it: a batch was sold on the cheapest offer
whatever the organization's policy said, and nothing recorded it.

The rule, structurally: a module under ``services/`` or ``hyperdjango/`` that
constructs ``InferenceRequest(...)`` also calls the shared pipeline (one of
:data:`PIPELINE`). The next entry path cannot forget it.
"""

import ast
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

ROOTS: tuple[str, ...] = ("services", "hyperdjango")

PIPELINE: frozenset[str] = frozenset(
    {"routing_policy_for", "screen_offers", "screen_orders", "route_order"}
)
"""The calls that run the routing policy: its resolution, or the accept
pipeline stages that resolve and apply it."""


def _called(node: ast.Call) -> str | None:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def calls_of(source: str) -> set[str]:
    """The names every call in ``source`` calls (a bare name or an
    attribute's last part)."""
    return {
        name
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call) and (name := _called(node)) is not None
    }


def request_openers() -> dict[Path, set[str]]:
    """Every module that constructs an ``InferenceRequest``, with its calls."""
    found: dict[Path, set[str]] = {}
    for root in ROOTS:
        for path in sorted(shipped((REPO_ROOT / root), "*.py")):
            source = read_source(path)
            if source is None or "InferenceRequest(" not in source:
                continue
            calls = calls_of(source)
            if "InferenceRequest" in calls:
                found[path] = calls
    return found


def test_the_known_openers_are_seen() -> None:
    openers = {p.relative_to(REPO_ROOT).as_posix() for p in request_openers()}
    assert {
        "services/marketplace/accept.py",
        "services/marketplace/batch.py",
    } <= openers, sorted(openers)


def test_every_request_opener_runs_the_routing_policy() -> None:
    offenders = sorted(
        path.relative_to(REPO_ROOT).as_posix()
        for path, calls in request_openers().items()
        if not calls & PIPELINE
    )
    assert offenders == [], (
        "these modules open inference requests without running the customer's "
        "routing policy (call accept.screen_orders / screen_offers / route_order "
        "or routing.routing_policy_for):\n  " + "\n  ".join(offenders)
    )


def test_the_gate_sees_each_shape() -> None:
    source = (
        "from services.marketplace.models import InferenceRequest\n"
        "async def f(db):\n"
        "    r = InferenceRequest(uid='x')\n"
        "    s = await accept.screen_orders(orders)\n"
        "    return models.InferenceRequest(uid='y'), g()\n"
    )
    assert calls_of(source) >= {"InferenceRequest", "screen_orders", "g"}
    assert not calls_of("x = InferenceRequest\n")
