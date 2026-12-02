"""Validation gate: one name space for ``hyper``'s commands.

``hyper`` parses its built-in verbs with argparse (``hyperdjango.cli``) and
hands any other first word to the ``@command`` registry
(``hyperdjango.commands``). The registry refused a duplicate ``@command`` but
knew nothing of the argparse names, so ``@command(name="migrate")`` registered
without error and could never run -- and docs/commands.md taught exactly that
example.

The built-in verbs are now declared once (``cliflags.BUILTIN_COMMANDS``):

* the registry refuses a command or group whose first word is one of them, by
  name, at registration;
* the built-in parser refuses to build when its verbs and the declaration
  differ, so a verb added to argparse is a verb the registry knows;
* no platform command group shares a first word with a built-in;
* the built-in parser's ``add_parser`` sites are held to a count that only
  shrinks: built-ins move onto ``@command``, none are added beside it.
"""

import ast
from pathlib import Path

import pytest

from hyperdjango.cli import build_parser
from hyperdjango.cliflags import BUILTIN_COMMANDS
from hyperdjango.commands import (
    PLATFORM_COMMAND_GROUPS,
    command,
    command_group,
    get_command,
)

CLI = Path(__file__).resolve().parent.parent / "hyperdjango" / "cli.py"

#: The ``add_parser`` calls in hyperdjango/cli.py. Lower it when a built-in
#: moves onto ``@command``; it never rises.
ALLOWED_ADD_PARSER = 45


def _noop() -> None:
    """A command body; registration is refused before it is looked at."""


@pytest.mark.parametrize("name", sorted(BUILTIN_COMMANDS))
def test_a_command_named_like_a_builtin_is_refused(name: str) -> None:
    for path in (name, f"{name} extra"):
        with pytest.raises(ValueError, match=f"`hyper {name}` is a built-in"):
            command(name=path)(_noop)
        assert get_command(path) is None
    with pytest.raises(ValueError, match=f"`hyper {name}` is a built-in"):
        command_group(name)


def test_the_parser_builds_exactly_the_declared_builtins() -> None:
    _parser, owned = build_parser()
    assert owned == BUILTIN_COMMANDS


def test_no_platform_group_is_a_builtin() -> None:
    assert not set(PLATFORM_COMMAND_GROUPS) & BUILTIN_COMMANDS


def test_the_builtin_parser_only_shrinks() -> None:
    tree = ast.parse(CLI.read_text(), filename=str(CLI))
    sites = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "add_parser"
    ]
    assert len(sites) <= ALLOWED_ADD_PARSER, (
        f"hyperdjango/cli.py has {len(sites)} add_parser calls, past the "
        f"{ALLOWED_ADD_PARSER} allowed: a new verb is an @command "
        f"(hyperdjango.commands), not another argparse parser"
    )
    assert len(sites) == ALLOWED_ADD_PARSER, (
        f"hyperdjango/cli.py has {len(sites)} add_parser calls: lower "
        f"ALLOWED_ADD_PARSER to it (the allowance only shrinks)"
    )
