"""Gate: a coverage floor counts named examples, never random draws.

A Hypothesis property that counts how often it took a path —
``_RAISED[0] += 1`` — and a check that the count is at least some number —
``_RAISED[0] > 5`` — is a floor over RANDOM draws: a run whose draws happen to
miss the path fails with the property holding on every example. It happened:
"250 folded, 4 defaults raised" failed a full suite. The path a floor wants
covered is stated instead, as named ``@example`` cases that take it every run,
and the floor counts only those.

Refused, in every ``scripts/`` and ``tests/`` test file: a comparison
``_X[...] > N`` or ``_X[...] >= N`` (a module counter, upper-case after the
underscore, indexed) unless the file pins the path with ``@example`` AND the
statement holding the comparison carries ``# pinned: <which examples>`` (on
its own lines or in the comment block directly above it). A floor that
protects nothing — a property whose every example takes the one path — is
removed instead: reaching its check is the property holding.
"""

import ast
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _slop_markers import has_marker  # noqa: E402
from _treescan import read_source, shipped  # noqa: E402

MARKER = "pinned"
EXAMPLE = "@example("


@dataclass(frozen=True, slots=True)
class Floor:
    """One coverage floor that is not pinned to named examples."""

    line: int
    counter: str
    why: str


def _counter(node: ast.expr) -> str | None:
    """The counter a floor reads (``_RAISED`` of ``_RAISED[0]``), or None."""
    if not isinstance(node, ast.Subscript) or not isinstance(node.value, ast.Name):
        return None
    name = node.value.id
    if len(name) > 1 and name[0] == "_" and name[1:].replace("_", "").isupper():
        return name
    return None


def _floors(compare: ast.Compare) -> list[str]:
    """The counters ``compare`` holds to a floor: ``_X[i] > N``,
    ``_X[i] >= N``, or the same written bound-first (``N <= _X[i]``)."""
    found: list[str] = []
    left = compare.left
    for op, right in zip(compare.ops, compare.comparators, strict=True):
        counter = None
        if isinstance(op, ast.Gt | ast.GtE):
            counter = _counter(left)
        elif isinstance(op, ast.Lt | ast.LtE):
            counter = _counter(right)
        if counter is not None:
            found.append(counter)
        left = right
    return found


def check_source(source: str) -> list[Floor]:
    """Every unpinned coverage floor in ``source`` (see the module docstring)."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    lines = source.splitlines()
    pinned_by_example = EXAMPLE in source
    parents: dict[ast.AST, ast.AST] = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node
    out: list[Floor] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Compare):
            continue
        counters = _floors(node)
        if not counters:
            continue
        statement: ast.AST = node
        while not isinstance(statement, ast.stmt):
            statement = parents[statement]
        marked = has_marker(
            lines, statement.lineno, statement.end_lineno or statement.lineno, MARKER
        )
        if pinned_by_example and marked:
            continue
        why = (
            "the file names no @example that takes the path"
            if not pinned_by_example
            else "the statement carries no `# pinned: <which examples>`"
        )
        out.extend(Floor(node.lineno, counter, why) for counter in counters)
    return out


def _test_files() -> list[Path]:
    return sorted(
        path
        for root in (REPO_ROOT / "scripts", REPO_ROOT / "tests")
        for path in shipped(root, "test_*.py")
    )


def test_no_coverage_floor_counts_random_draws() -> None:
    found: list[str] = []
    for path in _test_files():
        source = read_source(path)
        if source is None:
            continue
        found.extend(
            f"{path.relative_to(REPO_ROOT)}:{floor.line}: {floor.counter} — {floor.why}"
            for floor in check_source(source)
        )
    assert not found, (
        "a coverage floor over random Hypothesis draws fails by chance. Pin "
        "the path with named @example cases, floor only on those, and mark the "
        "statement `# pinned: <which examples>` — or remove a floor that "
        "protects nothing:\n  " + "\n  ".join(found)
    )


# Planted sources, spelled so this file holds no floor of its own.
_GE = ">="
_FLOOR = "_RAISED[0] " + _GE + " "


def test_the_gate_flags_what_it_must() -> None:
    random_floor = "def main():\n    check('raised', " + _FLOOR + "5)\n"
    assert [f.counter for f in check_source(random_floor)] == ["_RAISED"]

    strict = "def main():\n    check('raised', _WORST[0] " + ">" + " 50)\n"
    assert [f.counter for f in check_source(strict)] == ["_WORST"]

    keyed = "ok = _PATHS['take'] " + _GE + " 2\n"
    assert [f.counter for f in check_source(keyed)] == ["_PATHS"]

    bound_first = "ok = 5 " + "<=" + " _RAISED[0]\n"
    assert [f.counter for f in check_source(bound_first)] == ["_RAISED"]

    marked_without_examples = (
        "def main():\n    # pinned: _A, _B\n    ok = " + _FLOOR + "2\n"
    )
    found = check_source(marked_without_examples)
    assert found and "@example" in found[0].why, found

    examples_without_marker = (
        "@example(1)\ndef p(x): ...\n\ndef main():\n    ok = " + _FLOOR + "1\n"
    )
    found = check_source(examples_without_marker)
    assert found and "pinned" in found[0].why, found

    detached_marker = (
        "@example(1)\ndef p(x): ...\n\n"
        "def main():\n    # pinned: _A\n\n    ok = " + _FLOOR + "1\n"
    )
    assert check_source(detached_marker), "a detached comment vouched for a floor"


def test_the_gate_leaves_alone_what_it_must() -> None:
    pinned = (
        "@example(1)\ndef p(x): ...\n\n"
        "def main():\n"
        "    # pinned: _RAISE_UNDER_CEILING\n"
        "    ok = " + _FLOOR + "_NAMED_RAISES\n"
    )
    assert not check_source(pinned)

    inside_the_call = (
        "@example(1)\ndef p(x): ...\n\n"
        "def main():\n"
        "    check(\n"
        "        'raised',\n"
        "        # pinned: _RAISE_UNDER_CEILING\n"
        "        " + _FLOOR + "1,\n"
        "    )\n"
    )
    assert not check_source(inside_the_call)

    not_a_floor = (
        "def main():\n"
        "    assert _RAISED[0] == 0\n"
        "    assert _RAISED[0] " + "<" + " 5\n"
        "    assert counts[0] " + _GE + " 5\n"
        "    assert _raised[0] " + _GE + " 5\n"
    )
    assert not check_source(not_a_floor), check_source(not_a_floor)


def test_the_gate_reads_the_suite() -> None:
    """A gate that scanned nothing would pass forever."""
    assert len(_test_files()) > 100, len(_test_files())
