"""Validation gate: no test opens a trial or period that ends within a minute.

A test that opened a one-second trial (``start_trial(..., length=timedelta(
seconds=1))``) and then asserted "while it holds" was racing its own round
trips: every awaited write between the binding and the check spends the
second, and on a loaded host the period had ended before the check read it —
a failure that was only a slow machine. The same shape stood in a unit test
that warmed a plan snapshot ending thirty milliseconds out.

The platform's wall clock can be moved instead (``hyperdjango.testkit.clock``,
``shifted_wall_clock``): a period is opened for as long as a real one lasts and
its end is reached with ``clock.advance_past(period.valid_until)``, so the near
side holds by construction and the far side has ended by construction.

The rule this gate holds, over every test file (``scripts/test_*.py``,
``scripts/_*.py`` helpers and ``tests/``): a trial or period END set less than
a minute ahead is refused. Concretely, a literal ``timedelta`` of more than
zero and under sixty seconds — written inline or bound to a module constant —
may not be

* the ``length=`` of a ``start_trial`` call;
* added to anything in a ``valid_until=`` argument;
* added to anything in an assignment whose name is then passed as
  ``valid_until=`` in the same scope.

A period in the past (``utc_now() - timedelta(...)``) is not a race and is not
matched. The exemption list is EMPTY and stays so: a new entry needs a reason
the clock cannot serve.
"""

import ast
import sys
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

#: Anything under this is a race with the test's own round trips.
_FLOOR = timedelta(minutes=1)

_TIMEDELTA_ORDER = (
    "days",
    "seconds",
    "microseconds",
    "milliseconds",
    "minutes",
    "hours",
    "weeks",
)

#: Exempted sites, ``"path:line": reason``. Empty.
_EXEMPT: dict[str, str] = {}


@dataclass(frozen=True, slots=True)
class Finding:
    """One sub-minute period end, where it is and what shape it took."""

    path: str
    line: int
    shape: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.shape}"


def _literal_timedelta(node: ast.expr) -> timedelta | None:
    """The value of ``timedelta(<numeric literals>)``, else None."""
    if not isinstance(node, ast.Call):
        return None
    func = node.func
    name = (
        func.id
        if isinstance(func, ast.Name)
        else func.attr
        if isinstance(func, ast.Attribute)
        else ""
    )
    if name != "timedelta" or len(node.args) > len(_TIMEDELTA_ORDER):
        return None
    values: dict[str, float] = {}
    for key, arg in zip(_TIMEDELTA_ORDER, node.args, strict=False):
        if not isinstance(arg, ast.Constant) or not isinstance(arg.value, int | float):
            return None
        values[key] = arg.value
    for keyword in node.keywords:
        if keyword.arg not in _TIMEDELTA_ORDER:
            return None
        if not isinstance(keyword.value, ast.Constant) or not isinstance(
            keyword.value.value, int | float
        ):
            return None
        values[keyword.arg] = keyword.value.value
    return timedelta(**values)


class _Scanner:
    """One file's sub-minute period ends."""

    def __init__(self, path: str, tree: ast.Module) -> None:
        self.path = path
        self.tree = tree
        self.constants: dict[str, timedelta] = {}
        for stmt in tree.body:
            targets: list[ast.expr] = []
            value: ast.expr | None = None
            if isinstance(stmt, ast.Assign):
                targets, value = stmt.targets, stmt.value
            elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
                targets, value = [stmt.target], stmt.value
            if value is None:
                continue
            delta = _literal_timedelta(value)
            if delta is None:
                continue
            for target in targets:
                if isinstance(target, ast.Name):
                    self.constants[target.id] = delta
        self.findings: list[Finding] = []

    def _duration(self, node: ast.expr) -> timedelta | None:
        if isinstance(node, ast.Name):
            return self.constants.get(node.id)
        return _literal_timedelta(node)

    def _short(self, node: ast.expr) -> bool:
        delta = self._duration(node)
        return delta is not None and timedelta(0) < delta < _FLOOR

    def _short_end(self, node: ast.expr) -> bool:
        """``<anything> + <sub-minute duration>``, either order."""
        return (
            isinstance(node, ast.BinOp)
            and isinstance(node.op, ast.Add)
            and (self._short(node.left) or self._short(node.right))
        )

    def _flag(self, node: ast.AST, shape: str) -> None:
        self.findings.append(Finding(self.path, node.lineno, shape))

    def _scope(self, body: list[ast.stmt]) -> None:
        """One function (or the module): short ends bound to names, then uses."""
        short_names: dict[str, ast.AST] = {}
        nodes = [n for stmt in body for n in _walk_scope(stmt)]
        for node in nodes:
            if isinstance(node, ast.Assign) and self._short_end(node.value):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        short_names[target.id] = node
        for node in nodes:
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            callee = (
                func.id
                if isinstance(func, ast.Name)
                else func.attr
                if isinstance(func, ast.Attribute)
                else ""
            )
            for keyword in node.keywords:
                if (
                    callee == "start_trial"
                    and keyword.arg == "length"
                    and self._short(keyword.value)
                ):
                    self._flag(node, "start_trial(length=<under a minute>)")
                if keyword.arg != "valid_until":
                    continue
                if self._short_end(keyword.value):
                    self._flag(node, "valid_until=<now + under a minute>")
                elif (
                    isinstance(keyword.value, ast.Name)
                    and keyword.value.id in short_names
                ):
                    self._flag(
                        short_names[keyword.value.id],
                        f"{keyword.value.id} = <now + under a minute>, "
                        f"passed as valid_until=",
                    )

    def scan(self) -> list[Finding]:
        self._scope(self.tree.body)
        for node in ast.walk(self.tree):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                self._scope(node.body)
        return self.findings


def _walk_scope(node: ast.AST) -> list[ast.AST]:
    """Every node under ``node`` that is not inside a nested function."""
    found = [node]
    for child in ast.iter_child_nodes(node):
        if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
            continue
        found.extend(_walk_scope(child))
    return found


def scan_source(path: str, source: str) -> list[Finding]:
    """The sub-minute period ends in one file's source."""
    try:
        tree = ast.parse(source, filename=path)
    except SyntaxError:
        return []
    return _Scanner(path, tree).scan()


def _test_files() -> list[Path]:
    candidates = [
        *(REPO_ROOT / "scripts").glob("test_*.py"),
        *(REPO_ROOT / "scripts").glob("_*.py"),
        *shipped((REPO_ROOT / "tests"), "*.py"),
    ]
    return sorted(candidates)


def test_no_test_opens_a_period_that_ends_within_a_minute() -> None:
    findings: list[Finding] = []
    for path in _test_files():
        source = read_source(path)
        if source is None:
            continue
        rel = str(path.relative_to(REPO_ROOT))
        findings.extend(
            finding
            for finding in scan_source(rel, source)
            if f"{finding.path}:{finding.line}" not in _EXEMPT
        )
    assert not findings, (
        "a trial or period ending under a minute ahead races the test's own "
        "round trips; open it for a real length and reach its end with "
        "hyperdjango.testkit.clock.shifted_wall_clock().advance_past(...):\n"
        + "\n".join(str(finding) for finding in findings)
    )


def test_the_detector_finds_every_shape_it_names() -> None:
    """Each shape the gate refuses, as it stood in the tree, is found."""
    one_second_trial = (
        "async def t(service, op, org):\n"
        "    await service.start_trial(op, org, 'team', length=timedelta(seconds=1))\n"
    )
    constant_trial = (
        "SHORT = timedelta(milliseconds=500)\n"
        "async def t(org):\n"
        "    await start_trial(org, 'pro', PLANS, length=SHORT, engine=None)\n"
    )
    inline_end = (
        "async def t(org):\n"
        "    await set_plan(org, 'open', PLANS, valid_until=utc_now() + timedelta(seconds=5))\n"
    )
    named_end = (
        "def t():\n"
        "    end = utc_now() + timedelta(milliseconds=30)\n"
        "    _warm(ORG_A, _pro(valid_until=end))\n"
    )
    for label, source in (
        ("a one-second start_trial", one_second_trial),
        ("a sub-second module constant as length", constant_trial),
        ("an inline sub-minute valid_until", inline_end),
        ("a named sub-minute end passed as valid_until", named_end),
    ):
        assert scan_source("probe.py", source), f"{label} was not found"


def test_the_detector_passes_what_is_not_a_race() -> None:
    """Long periods, periods in the past and a minute exactly are not matched."""
    for source in (
        "async def t(s, o, g):\n"
        "    await s.start_trial(o, g, 'team', length=timedelta(days=14))\n",
        "async def t(org):\n"
        "    await set_plan(org, 'x', P, valid_until=utc_now() - timedelta(seconds=1))\n",
        "async def t(org):\n"
        "    await set_plan(org, 'x', P, valid_until=utc_now() + timedelta(minutes=1))\n",
        "def t():\n"
        "    aged = utc_now() + timedelta(seconds=5)\n"
        "    expire(expires_at=aged)\n",
    ):
        assert not scan_source("probe.py", source), source
