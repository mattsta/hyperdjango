"""Gate: backoff arithmetic and retry jitter are written once, in
``hyperdjango/backoff.py``.

Capped exponential backoff was hand-written eight times -- deadlines,
changefeed, webhooks, the service client's request retry, hub reconnect and
re-drain, the fleet's restart, the worker's outcome write -- with four
exponent clamps (16, 30, 40, 62) against float overflow and four jitter
shapes (none, ``+ U[0, base)``, ``U[n/2, n)``, proportional). The rate-limit
client and the job engine's retry strategies each drew their own jitter.

The owner is :mod:`hyperdjango.backoff`: ``exponential`` (saturating, no
clamp needed), ``spread`` (THE jitter: additive above the nominal, so a
configured or instructed wait is a floor) and ``jitter`` (the uniform draw,
for pacings that are not backoffs).

Refused in ``hyperdjango/`` and ``services/`` (their test directories aside):

* ``min(...)`` around ``2 ** <non-constant>`` -- a capped exponential;
* ``x = min(x * 2, ...)`` -- a loop-doubled one;
* a random draw (``random_uniform``, ``random_unit``, ``random.random``,
  ``random.uniform``) outside the owner, except the draws below that are not
  a wait's jitter.
"""

from __future__ import annotations

import ast
import math
import sys
from pathlib import Path

import pytest

from hyperdjango.backoff import exponential, jitter, spread

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

_ROOTS = ("hyperdjango", "services")
_TEST_DIRS = frozenset({"pyjobby_tests", "tests"})
OWNER = "hyperdjango/backoff.py"

#: Random draws that are not a wait's jitter, each with why.
NOT_JITTER: frozendict[str, str] = frozendict(
    {
        "hyperdjango/native/_crypto.py": "defines the draws",
        "hyperdjango/cache_adapters.py": (
            "XFetch's early-recompute draw: a probability, not a wait"
        ),
        "hyperdjango/signing.py": "shuffles key order; no wait",
        "services/metering_api/app.py": (
            "the demo endpoint's simulated token and duration figures; no wait"
        ),
        "hyperdjango/testkit/hostlanes.py": (
            "the test runner's lane poll: it runs before (and without) the "
            "native extension the owner's draw needs"
        ),
    }
)

_DRAW_NAMES = frozenset({"random_uniform", "random_unit"})
_STDLIB_DRAWS = frozenset({"random", "uniform"})


def _is_two(node: ast.expr) -> bool:
    return (
        isinstance(node, ast.Constant)
        and not isinstance(node.value, bool)
        and isinstance(node.value, int | float)
        and node.value == 2
    )


def _is_min(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "min"
    )


def _is_draw(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Name):
        return func.id in _DRAW_NAMES
    return (
        isinstance(func, ast.Attribute)
        and isinstance(func.value, ast.Name)
        and func.value.id == "random"
        and func.attr in _STDLIB_DRAWS
    )


def _doubles(target: str, node: ast.expr) -> bool:
    """``target * 2`` or ``2 * target``."""
    if not (isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mult)):
        return False
    sides = (node.left, node.right)
    return any(_is_two(side) for side in sides) and any(
        isinstance(side, ast.Name) and side.id == target for side in sides
    )


def offences(source: str, label: str, *, draws: bool = True) -> list[str]:
    found: list[str] = []
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if _is_min(node):
            for inner in ast.walk(node):
                if (
                    isinstance(inner, ast.BinOp)
                    and isinstance(inner.op, ast.Pow)
                    and _is_two(inner.left)
                    and not isinstance(inner.right, ast.Constant)
                ):
                    found.append(f"{label}:{node.lineno}: capped 2 ** n")
                    break
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and _is_min(node.value)
        ):
            assert isinstance(node.value, ast.Call)
            name = node.targets[0].id
            if any(_doubles(name, arg) for arg in node.value.args):
                found.append(f"{label}:{node.lineno}: {name} = min({name} * 2, ...)")
        if draws and _is_draw(node):
            found.append(f"{label}:{node.lineno}: random draw (a jitter?)")
    return found


def _scan() -> list[str]:
    found: list[str] = []
    for root in _ROOTS:
        for path in shipped(REPO_ROOT / root, "*.py"):
            rel = path.relative_to(REPO_ROOT)
            label = str(rel)
            if label == OWNER or _TEST_DIRS & set(rel.parts):
                continue
            source = read_source(path)
            if source is not None:
                found += offences(source, label, draws=label not in NOT_JITTER)
    return found


def test_the_gate_finds_each_shape() -> None:
    assert offences("d = min(base * 2 ** (n - 1), cap)\n", "a.py")
    assert offences("d = min(b * 2.0 ** min(n, 40), cap)\n", "b.py")
    assert offences("backoff = min(backoff * 2, cap)\n", "c.py")
    assert offences("x = min(2 * x, cap)\n", "d.py")
    assert offences("d = n + random_uniform(0, n)\n", "e.py")
    assert offences("d = n * f * random_unit()\n", "f.py")
    assert offences("time.sleep(p * (0.5 + random.random()))\n", "g.py")
    assert not offences("LIMIT = min(2 ** 31 - 1, cap)\n", "h.py")
    assert not offences("n = min(a * 2, b)\n", "i.py")


def test_the_owner_holds_it() -> None:
    source = read_source(REPO_ROOT / OWNER)
    assert source is not None
    assert "random_unit()" in source, "the owner draws the jitter"


def test_every_exemption_is_still_needed() -> None:
    for label in NOT_JITTER:
        source = read_source(REPO_ROOT / label)
        assert source is not None, f"{label} is gone; drop its exemption"
        hits = offences(source, label)
        assert any("random draw" in hit for hit in hits), (
            f"{label} draws nothing now; drop its exemption"
        )


def test_backoff_lives_only_in_the_owner() -> None:
    found = _scan()
    assert not found, (
        "backoff arithmetic or a jitter draw outside hyperdjango/backoff.py -- "
        "use exponential(), spread() or jitter():\n" + "\n".join(found)
    )


def test_exponential_doubles_and_saturates() -> None:
    assert [exponential(n, first=1.0, cap=8.0) for n in (1, 2, 3, 4, 5)] == [
        1.0,
        2.0,
        4.0,
        8.0,
        8.0,
    ]
    assert exponential(10**12, first=30.0, cap=86400.0) == 86400.0
    assert exponential(3, first=0.0, cap=60.0) == 0.0
    assert exponential(3, first=100.0, cap=60.0) == 60.0
    assert exponential(3, first=1.0, cap=1e9, factor=3.0) == 9.0
    with pytest.raises(ValueError):
        exponential(0, first=1.0, cap=1.0)


def test_spread_never_undercuts_the_nominal() -> None:
    for _ in range(500):
        assert 10.0 <= spread(10.0, 0.5) < 15.0
        assert 3600.0 <= spread(3600.0, 0.1, at_most=5.0) < 3605.0
    assert spread(0.0, 1.0) == 0.0
    assert spread(4.0, 0.0) == 4.0
    assert spread(math.nan, 1.0) == 0.0
    for _ in range(100):
        assert 0.0 <= jitter(2.0) < 2.0
    assert jitter(0.0) == 0.0
    assert jitter(-1.0) == 0.0
