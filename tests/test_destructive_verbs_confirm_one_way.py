"""Gate: a destructive verb asks one way.

"Are you sure" had four conventions: prompt unless ``-f/--force`` (``hyper
jobs jobs delete``, ``queues purge``, ``schedules delete``, ``dead-letters
purge``), an opt-in ``--dry-run`` preview, preview-by-default plus
``--apply`` (``hyper orgs purge-deletions``, ``purge-keys``,
``purge-invites``), and acting at once (``hyper idempotency purge``, ``hyper
setup --drop``) -- so a script's ``hyper orgs purge-keys`` did nothing while
its ``hyper idempotency purge`` deleted.

One convention, the platform's (``hyperdjango.cliflags``): a destructive verb
asks through ``confirm_destructive(question, yes=...)``; ``-y/--yes``
answers for a script; with no terminal and no ``--yes`` it is refused (exit
2), never quietly skipped; ``--dry-run``, where a verb has a preview, changes
nothing. ``@command`` verbs declare ``destructive=True`` and take
``YesFlag`` (the registry refuses either without the other); argparse verbs
declare the flag with ``cliflags.add_yes_flag``.

The gate: the argparse verbs that destroy take ``--yes`` and no other
``hyper`` leaf does; the ``@command`` verbs that call ``confirm_destructive``
are ``destructive=True``; every call passes ``yes=``; no other confirmation
helper is left; and the helper's four answers.
"""

from __future__ import annotations

import argparse
import ast
import io
import sys
from pathlib import Path

import hyperdjango.idempotency.commands  # noqa: F401 -- registers hyper idempotency
import hyperdjango.jobs.cli  # noqa: F401 -- registers the jobs @command verbs
import hyperdjango.orgs.commands  # noqa: F401 -- registers hyper orgs
from hyperdjango.cli import build_parser
from hyperdjango.cliflags import CONFIRMATION_REFUSED, confirm_destructive
from hyperdjango.commands import list_commands

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

#: The argparse verbs that delete or take something out of service.
ARGPARSE_DESTRUCTIVE: frozenset[tuple[str, ...]] = frozenset(
    {
        ("setup",),
        ("service", "uninstall"),
    }
)

#: The @command verbs that delete or take something out of service.
COMMAND_DESTRUCTIVE: frozenset[str] = frozenset(
    {
        "jobs jobs delete",
        "jobs queues purge",
        "jobs schedules delete",
        "jobs dead-letters purge",
        "idempotency purge",
        "orgs purge-deletions",
        "orgs purge-invites",
        "orgs purge-keys",
        "orgs deactivate",
        "orgs suspend",
        "orgs schedule-deletion",
        "orgs members remove",
    }
)


def _walk(
    parser: argparse.ArgumentParser, path: tuple[str, ...]
) -> list[tuple[tuple[str, ...], argparse.ArgumentParser, bool]]:
    """Every parser below ``parser``. argparse keeps subcommands only on its
    private action list; this test reads the parser it built."""
    groups = [
        action
        for action in parser._actions
        if isinstance(action, argparse._SubParsersAction)
    ]
    found = [(path, parser, bool(groups))]
    for action in groups:
        for name, child in action.choices.items():
            found.extend(_walk(child, (*path, name)))
    return found


def _takes_yes(parser: argparse.ArgumentParser) -> bool:
    return any("--yes" in action.option_strings for action in parser._actions)


def test_the_argparse_verbs_that_destroy_take_yes_and_no_other() -> None:
    parser, _builtin = build_parser()
    taking = {path for path, sub, _group in _walk(parser, ()) if _takes_yes(sub)}
    assert taking == set(ARGPARSE_DESTRUCTIVE), (
        f"missing --yes: {sorted(ARGPARSE_DESTRUCTIVE - taking)}; "
        f"--yes where nothing asks: {sorted(taking - ARGPARSE_DESTRUCTIVE)}"
    )


def test_the_command_verbs_that_destroy_are_declared() -> None:
    declared = {cmd.name for cmd in list_commands() if cmd.destructive}
    assert declared >= COMMAND_DESTRUCTIVE, sorted(COMMAND_DESTRUCTIVE - declared)


def _parsed() -> list[tuple[str, ast.Module]]:
    out: list[tuple[str, ast.Module]] = []
    for tree in ("hyperdjango", "services"):
        for path in shipped(ROOT / tree, "*.py"):
            source = read_source(path)
            if source is None or "confirm" not in source:
                continue
            rel = path.relative_to(ROOT).as_posix()
            out.append((rel, ast.parse(source, filename=rel)))
    return out


def _calls(node: ast.AST, name: str) -> list[ast.Call]:
    return [
        call
        for call in ast.walk(node)
        if isinstance(call, ast.Call)
        and isinstance(call.func, ast.Name)
        and call.func.id == name
    ]


def test_every_ask_passes_yes_and_every_asking_command_is_destructive() -> None:
    no_yes: list[str] = []
    undeclared: list[str] = []
    for rel, tree in _parsed():
        for call in _calls(tree, "confirm_destructive"):
            if not any(k.arg == "yes" for k in call.keywords):
                no_yes.append(f"{rel}:{call.lineno}")
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            commands = [
                d
                for d in fn.decorator_list
                if isinstance(d, ast.Call)
                and isinstance(d.func, ast.Name)
                and d.func.id == "command"
            ]
            if not commands or not _calls(fn, "confirm_destructive"):
                continue
            if not any(
                k.arg == "destructive"
                and isinstance(k.value, ast.Constant)
                and k.value.value is True
                for d in commands
                for k in d.keywords
            ):
                undeclared.append(f"{rel}:{fn.lineno} {fn.name}")
    assert not no_yes, "confirm_destructive without yes=: " + ", ".join(no_yes)
    assert not undeclared, "an asking @command not destructive=True: " + ", ".join(
        undeclared
    )


def test_no_other_confirmation_helper() -> None:
    offenders: list[str] = []
    for rel, tree in _parsed():
        for node in ast.walk(tree):
            if (
                isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name == "confirm"
                and rel != "hyperdjango/sns.py"  # an SNS subscription's confirmation
            ):
                offenders.append(f"{rel}:{node.lineno}")
            if (
                isinstance(node, ast.ImportFrom)
                and node.module == "hyperdjango.commands"
                and any(alias.name == "confirm" for alias in node.names)
            ):
                offenders.append(f"{rel}:{node.lineno}")
    assert not offenders, (
        "ask through hyperdjango.cliflags.confirm_destructive: " + ", ".join(offenders)
    )


class _Terminal(io.StringIO):
    """Typed input at a terminal."""

    def isatty(self) -> bool:
        return True


def _ask(stdin: io.StringIO, *, yes: bool) -> bool | int:
    saved_in, saved_out, saved_err = sys.stdin, sys.stdout, sys.stderr
    sys.stdin, sys.stdout, sys.stderr = stdin, io.StringIO(), io.StringIO()
    try:
        return confirm_destructive("Delete it?", yes=yes)
    except SystemExit as exc:
        return int(exc.code)
    finally:
        sys.stdin, sys.stdout, sys.stderr = saved_in, saved_out, saved_err


def test_the_four_answers() -> None:
    assert _ask(io.StringIO(""), yes=True) is True
    assert _ask(io.StringIO("y\n"), yes=False) == CONFIRMATION_REFUSED
    assert _ask(_Terminal("y\n"), yes=False) is True
    assert _ask(_Terminal("\n"), yes=False) is False
    assert _ask(_Terminal("n\n"), yes=False) is False
