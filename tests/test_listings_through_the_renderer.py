"""Gate: a command prints a listing through the platform's one renderer.

What was wrong. Three ways a command printed a listing: the job engine's
``termout.print_table`` (fitted columns), ``hyper orgs``'s fixed-width
f-strings that cut a name at 28 characters with no marker, and the
dead-letter verbs' ``k=v`` lines -- and ``hyper routes``, ``hyper service
list`` and ``hyper benchmark`` padded their own headers too. Their ``--json``
went through three writers.

What this holds.

* No module in ``hyperdjango/`` or ``services/`` outside
  ``hyperdjango/termout.py`` builds a table header by hand: an f-string that
  pads two or more literal column names (``{'SLUG':<24} {'NAME':<28}``, or
  ``'NAME'.ljust(w)``). A listing is ``termout.print_table`` /
  ``format_table``.
* A command module (one that imports ``hyperdjango.commands``) writes its
  ``--json`` through ``echo_json`` / ``json_text``, never
  ``echo(fast_json_dumps(...).decode())``.
"""

import ast
import sys
from pathlib import Path

from hyperdjango.termout import format_table

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

#: The renderer itself.
RENDERER = "hyperdjango/termout.py"


def _padded_literal(node: ast.expr) -> bool:
    """A literal column name, padded: ``{'X':<9}`` or ``'X'.ljust(w)``."""
    if (
        isinstance(node, ast.FormattedValue)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
        and node.format_spec is not None
    ):
        return True
    return (
        isinstance(node, ast.FormattedValue)
        and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Attribute)
        and node.value.func.attr in {"ljust", "rjust"}
        and isinstance(node.value.func.value, ast.Constant)
        and isinstance(node.value.func.value.value, str)
    )


def hand_headers(tree: ast.Module) -> list[int]:
    """Lines of f-strings padding two or more literal column names."""
    return [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.JoinedStr)
        and sum(_padded_literal(part) for part in node.values) >= 2
    ]


def _echoes_raw_json(tree: ast.Module) -> list[int]:
    lines: list[int] = []
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "echo"
            and node.args
        ):
            continue
        for inner in ast.walk(node.args[0]):
            if (
                isinstance(inner, ast.Call)
                and isinstance(inner.func, ast.Name)
                and inner.func.id == "fast_json_dumps"
            ):
                lines.append(node.lineno)
                break
    return lines


def _modules() -> list[tuple[str, ast.Module]]:
    found: list[tuple[str, ast.Module]] = []
    for tree_name in ("hyperdjango", "services"):
        for path in shipped(ROOT / tree_name, "*.py"):
            rel = path.relative_to(ROOT).as_posix()
            if "/pyjobby_tests/" in rel or "/testkit/" in rel:
                continue
            source = read_source(path)
            if source is None:
                continue
            found.append((rel, ast.parse(source, filename=rel)))
    return found


def _drives_commands(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.ImportFrom) and node.module == "hyperdjango.commands"
        for node in ast.walk(tree)
    )


def test_no_table_header_is_padded_by_hand() -> None:
    offenders = [
        f"{rel}:{line}"
        for rel, tree in _modules()
        if rel != RENDERER
        for line in hand_headers(tree)
    ]
    assert not offenders, (
        "a listing is hyperdjango.termout.print_table / format_table, not a "
        "hand-padded header: " + ", ".join(offenders)
    )


def test_command_json_goes_through_echo_json() -> None:
    offenders = [
        f"{rel}:{line}"
        for rel, tree in _modules()
        if _drives_commands(tree)
        for line in _echoes_raw_json(tree)
    ]
    assert not offenders, (
        "a command writes --json with hyperdjango.commands.echo_json: "
        + ", ".join(offenders)
    )


def test_the_detector() -> None:
    tree = ast.parse(
        "a = f\"{'SLUG':<24} {'NAME':<28}\"\n"
        "b = f\"  {'NAME'.ljust(w)}  PORT  {'NEEDS'.ljust(n)}\"\n"
        "c = f\"  {key + ':':<32} {shown}\"\n"
        "d = f\"{'total':12} {count}\"\n"
    )
    assert hand_headers(tree) == [1, 2]


def test_the_renderer_never_cuts_a_row_that_fits() -> None:
    lines = format_table(
        ["SLUG", "NAME"], [["acme", "A name longer than twenty-eight characters"]]
    )
    assert "A name longer than twenty-eight characters" in lines[2]
