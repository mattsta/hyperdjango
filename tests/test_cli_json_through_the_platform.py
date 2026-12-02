"""Gate: a command's ``--json`` is written by the platform's one JSON writer.

``hyperdjango.commands.json_text`` / ``echo_json`` write through the native
writer the HTTP API answers with (``Response.json``), so ``hyper jobs dags
show 42 --json`` and ``GET /api/dag-runs/42`` spell every instant the same
way (ISO 8601, RFC 9557 with a zone) and a value with no JSON form is refused
by name. ``json.dumps(..., default=str)`` wrote an instant as
``"2026-11-10 12:00:00+00:00"`` and any other value as its ``str()`` -- the
round-trip rule broken on an operator's machine-readable output -- and a bare
``json.dumps`` raised on the first datetime.

The gate: no module that drives commands (one importing
``hyperdjango.commands``, or a ``cli.py``) calls ``json.dumps``; no shipped
module passes ``default=str`` to a JSON writer, outside the stated sites.
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import io
import sys
from datetime import UTC, datetime
from pathlib import Path

import hyperdjango.idempotency.commands  # noqa: F401 -- registers hyper idempotency
import hyperdjango.orgs.commands  # noqa: F401 -- registers hyper orgs
from hyperdjango.cli import build_parser
from hyperdjango.commands import (
    USAGE_ERROR,
    _group_registry,
    _parse_args,
    dispatch,
    json_text,
    resolve_command,
)

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

TREES = ("hyperdjango", "services")

#: ``default=str`` sites that are not an output contract, each with why.
DEFAULT_STR_ALLOWED: frozenset[str] = frozenset(
    {
        # The log sink's fallback for a build with no native extension: a
        # record's extra fields rendered for a person reading the log.
        "hyperdjango/logging/_native_compat.py",
        # A test diagnostic: the first characters of a body that was already
        # parsed from JSON, shown in an assertion message.
        "hyperdjango/testkit/reads.py",
    }
)


def _python_files() -> list[Path]:
    found: list[Path] = []
    for tree in TREES:
        found.extend(shipped(ROOT / tree, "*.py"))
    return found


def _drives_commands(tree: ast.Module, path: Path) -> bool:
    if path.name == "cli.py":
        return True
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "hyperdjango.commands":
            return True
    return False


def _json_dumps_calls(tree: ast.Module) -> list[int]:
    lines: list[int] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "dumps"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id in {"json", "_json", "_stdlib_json"}
        ):
            lines.append(node.lineno)
    return lines


def _default_str_calls(tree: ast.Module) -> list[int]:
    lines: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        for keyword in node.keywords:
            if (
                keyword.arg == "default"
                and isinstance(keyword.value, ast.Name)
                and keyword.value.id == "str"
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in {"dumps", "dump"}
            ):
                lines.append(node.lineno)
    return lines


def _parsed() -> list[tuple[str, Path, ast.Module]]:
    out: list[tuple[str, Path, ast.Module]] = []
    for path in _python_files():
        source = read_source(path)
        if source is None:
            continue
        out.append((path.relative_to(ROOT).as_posix(), path, ast.parse(source)))
    return out


def test_no_json_dumps_in_a_command_module() -> None:
    offenders = [
        f"{rel}:{line}"
        for rel, path, tree in _parsed()
        if _drives_commands(tree, path)
        for line in _json_dumps_calls(tree)
    ]
    assert not offenders, (
        "a command writes JSON through hyperdjango.commands.echo_json / "
        "json_text (the HTTP API's writer), never json.dumps: " + ", ".join(offenders)
    )


def test_no_default_str_rescue() -> None:
    offenders = [
        f"{rel}:{line}"
        for rel, _path, tree in _parsed()
        if rel not in DEFAULT_STR_ALLOWED
        for line in _default_str_calls(tree)
    ]
    assert not offenders, (
        "default=str writes a value with no JSON form as its str() -- refuse "
        "it by name (the round-trip rule): " + ", ".join(offenders)
    )


def test_allowlist_is_live() -> None:
    present = {rel for rel, _path, tree in _parsed() if _default_str_calls(tree)}
    stale = DEFAULT_STR_ALLOWED - present
    assert not stale, f"no longer passes default=str; drop it: {sorted(stale)}"


def test_the_writer_spells_an_instant_as_the_http_api_does() -> None:
    assert json_text({"at": datetime(2026, 11, 10, 12, 0, tzinfo=UTC)}) == (
        '{"at":"2026-11-10T12:00:00+00:00"}'
    )


# ── --json goes after the verb, on every command ──────────────────────────────


def _walk(
    parser: argparse.ArgumentParser, path: tuple[str, ...]
) -> list[tuple[tuple[str, ...], argparse.ArgumentParser, bool]]:
    """(path, parser, is_group) for ``parser`` and every parser below it.

    argparse keeps its subcommands only on its private action list; a test
    reading the parser it built is the one reader of it."""
    found = []
    groups = [
        action
        for action in parser._actions
        if isinstance(action, argparse._SubParsersAction)
    ]
    found.append((path, parser, bool(groups)))
    for action in groups:
        for name, child in action.choices.items():
            found.extend(_walk(child, (*path, name)))
    return found


def _declares_json(parser: argparse.ArgumentParser) -> bool:
    return any("--json" in action.option_strings for action in parser._actions)


def test_no_group_parser_takes_json() -> None:
    parser, _builtin = build_parser()
    offenders = [
        " ".join(("hyper", *path))
        for path, sub, is_group in _walk(parser, ())
        if is_group and _declares_json(sub)
    ]
    assert not offenders, (
        "--json goes on the verb (hyperdjango.cliflags.add_json_flag), never on "
        "a group: " + ", ".join(offenders)
    )


def test_json_is_declared_only_through_the_helper() -> None:
    offenders: list[str] = []
    for rel, _path, tree in _parsed():
        if rel == "hyperdjango/cliflags.py":
            continue
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "add_argument"
                and any(
                    isinstance(arg, ast.Constant) and arg.value == "--json"
                    for arg in node.args
                )
            ):
                offenders.append(f"{rel}:{node.lineno}")
    assert not offenders, (
        "declare --json with hyperdjango.cliflags.add_json_flag on the leaf: "
        + ", ".join(offenders)
    )


# ── every option goes after the verb: no group declares one ──────────────────


def _group_options(parser: argparse.ArgumentParser) -> list[str]:
    """The option strings a group parser itself declares (its -h aside)."""
    return [
        option
        for action in parser._actions
        if not isinstance(action, argparse._HelpAction | argparse._SubParsersAction)
        for option in action.option_strings
    ]


def test_no_group_parser_declares_an_option() -> None:
    parser, _builtin = build_parser()
    offenders = [
        f"{' '.join(('hyper', *path))}: {', '.join(_group_options(sub))}"
        for path, sub, is_group in _walk(parser, ())
        if is_group and _group_options(sub)
    ]
    assert not offenders, (
        "an option goes on the verb (shared through an argparse parent parser), "
        "never on a group -- it must follow the verb like --json: "
        + "; ".join(offenders)
    )


# ── the @command groups: every option follows the verb ────────────────────────

#: The ``@command`` groups that moved off argparse with the rule that every
#: option follows the verb: neither declares a group option.
VERB_ONLY_GROUPS = ("orgs", "idempotency")


def _parsed_command(argv: list[str]) -> dict[str, object]:
    """``hyper <argv>`` parsed by the command registry, without running it."""
    resolved = resolve_command(argv)
    assert resolved is not None, argv
    cmd, rest = resolved
    parsed = _parse_args(cmd, rest)
    assert not isinstance(parsed, str), (argv, parsed)
    return parsed


def _refused(argv: list[str]) -> bool:
    """Whether ``hyper <argv>`` is a usage error (exit 2) before anything ran."""
    with contextlib.redirect_stderr(io.StringIO()):
        return dispatch(argv).exit_code == USAGE_ERROR


def test_the_verb_only_groups_declare_no_option() -> None:
    for word in VERB_ONLY_GROUPS:
        groups = [
            g for g in _group_registry.snapshot().values() if g.name.split()[0] == word
        ]
        assert groups, word
        offenders = [g.name for g in groups if g.option_args]
        assert not offenders, (
            "an option goes on the verb that reads it, never on a group: "
            + ", ".join(offenders)
        )


def test_json_after_the_verb_parses_and_before_it_is_refused() -> None:
    for argv in (
        ["orgs", "list", "--json"],
        ["orgs", "audit", "acme", "--actor", "a", "--json"],
        ["orgs", "keys", "list", "acme", "--json"],
        ["orgs", "invites", "list", "acme", "--json"],
        ["orgs", "members", "suspend", "acme", "bob", "--json"],
        ["idempotency", "status", "--json"],
        ["idempotency", "purge", "--json"],
    ):
        assert _parsed_command(argv)["as_json"] is True, argv
    assert build_parser()[0].parse_args(["doctor", "--json"]).json is True
    assert _parsed_command(["orgs", "list"])["as_json"] is False
    for argv in (
        ["orgs", "--json", "list"],
        ["idempotency", "--json", "status"],
        # a verb that does not answer in JSON does not accept the flag
        ["orgs", "set-plan", "acme", "pro", "--json"],
    ):
        assert _refused(argv), argv


def test_every_option_follows_the_verb() -> None:
    parsed = _parsed_command(
        [
            "orgs",
            "audit",
            "acme",
            "--database",
            "postgresql://h/db",
            "--app",
            "app:app",
            "--actor",
            "admin",
            "--limit",
            "5",
            "--cursor",
            "c1",
        ]
    )
    assert (
        parsed["database"],
        parsed["app"],
        parsed["actor"],
        parsed["limit"],
        parsed["cursor"],
    ) == ("postgresql://h/db", "app:app", "admin", 5, "c1")
    assert (
        _parsed_command(["orgs", "set-plan", "acme", "pro", "--actor", "a"])["actor"]
        == "a"
    )
    assert (
        _parsed_command(["orgs", "keys", "revoke", "acme", "3", "--app", "x:y"])["app"]
        == "x:y"
    )
    assert _parsed_command(["orgs", "purge-keys", "--limit", "7"])["limit"] == 7
    assert (
        _parsed_command(["idempotency", "status", "--database", "postgresql://h/d"])[
            "database"
        ]
        == "postgresql://h/d"
    )
    plain = _parsed_command(["orgs", "export", "acme"])
    assert (plain["slug"], plain["database"], plain["actor"]) == ("acme", None, "")
    for argv in (
        ["orgs", "--actor", "a", "list"],
        ["orgs", "--database", "postgresql://h/db", "list"],
        ["idempotency", "--database", "postgresql://h/db", "status"],
        # a verb that does not page does not accept --cursor
        ["orgs", "purge-keys", "--cursor", "c1"],
        ["orgs", "set-plan", "acme", "pro", "--limit", "5"],
    ):
        assert _refused(argv), argv
