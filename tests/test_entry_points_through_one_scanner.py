"""Gate: plugins are discovered through one entry-point scanner.

What was wrong. The command groups, the doctor's checks and the messaging
channels each scanned their entry-point group themselves, with three failure
records (one loaded ``point.load()``, two imported ``point.value``, one
caught the metadata reader's own failure) -- and the messaging group was
named ``hyperdjango.channels``, the WebSocket pub/sub module's name.

What this holds. ``importlib.metadata.entry_points`` is called in
``hyperdjango/entrypoints.py`` only (``discover_entry_points(group) ->
failures``); the messaging group is ``hyperdjango.messaging``; and
the scanner answers a broken plugin by name instead of raising.
"""

import ast
import sys
from pathlib import Path

from hyperdjango.commands import ENTRY_POINT_GROUP as COMMANDS_GROUP
from hyperdjango.doctor._registry import ENTRY_POINT_GROUP as DOCTOR_GROUP
from hyperdjango.entrypoints import discover_entry_points, import_failure_reason
from hyperdjango.messaging import CHANNEL_ENTRY_POINT_GROUP

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

SCANNER = "hyperdjango/entrypoints.py"


def _calls_entry_points(tree: ast.Module) -> list[int]:
    lines: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "importlib.metadata":
            if any(alias.name == "entry_points" for alias in node.names):
                lines.append(node.lineno)
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "entry_points"
        ):
            lines.append(node.lineno)
    return lines


def test_only_the_scanner_reads_entry_points() -> None:
    offenders: list[str] = []
    for tree_name in ("hyperdjango", "services"):
        for path in shipped(ROOT / tree_name, "*.py"):
            rel = path.relative_to(ROOT).as_posix()
            if rel == SCANNER:
                continue
            source = read_source(path)
            if source is None or "entry_points" not in source:
                continue
            offenders.extend(
                f"{rel}:{line}"
                for line in _calls_entry_points(ast.parse(source, filename=rel))
            )
    assert not offenders, (
        "discover plugins with hyperdjango.entrypoints.discover_entry_points: "
        + ", ".join(offenders)
    )


def test_the_groups_are_named_for_what_they_hold() -> None:
    assert CHANNEL_ENTRY_POINT_GROUP == "hyperdjango.messaging"
    groups = {COMMANDS_GROUP, DOCTOR_GROUP, CHANNEL_ENTRY_POINT_GROUP}
    assert len(groups) == 3
    assert "hyperdjango.channels" not in groups


def test_an_empty_group_has_no_failures() -> None:
    assert discover_entry_points("hyperdjango.test-no-such-group") == ()


def test_a_missing_module_is_told_from_a_missing_dependency() -> None:
    absent = ModuleNotFoundError("No module named 'x_plugin'", name="x_plugin")
    assert "the module does not exist" in import_failure_reason("x_plugin", absent)
    dependency = ModuleNotFoundError("No module named 'requests'", name="requests")
    assert "a dependency is missing" in import_failure_reason("x_plugin", dependency)
