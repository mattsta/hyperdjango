"""The flags every ``hyper`` command spells one way, and the one "are you sure".

``hyper``'s built-in commands (``hyperdjango.cli``) and the Django management
commands are argparse parsers; the ``@command`` groups
(``hyperdjango.commands``) build their options from the signature. Both
spell a shared flag the same, declared on the LEAF -- the verb that answers --
never on a group parser. A leaf module (argparse and the standard streams
only), so building ``hyper``'s parser imports nothing that needs the native
extension: ``hyper version`` and ``hyper doctor`` run without it.

A destructive verb (one that deletes or takes something out of service) asks
first, through :func:`confirm_destructive`: on a terminal it asks, ``-y`` /
``--yes`` answers yes, ``--dry-run`` (where the verb has a preview) shows what
it would do and changes nothing. With nobody to answer -- no terminal -- and
no ``--yes``, it is refused by name (exit 2), never quietly skipped: a script
that meant it says so, one that did not learns it did nothing.
"""

import argparse
import sys
from typing import Final

#: The exit status of a destructive verb refused for want of ``--yes`` --
#: the usage status (``hyperdjango.commands.USAGE_ERROR``): the command line
#: was incomplete; nothing ran.
CONFIRMATION_REFUSED: Final = 2

#: The first words ``hyper``'s built-in argparse parser owns
#: (``hyperdjango.cli.build_parser``, which refuses to build when its verbs
#: and this set differ). ``hyper`` hands any other first word to the
#: ``@command`` registry, so a command or group whose first word is one of
#: these could never run: ``hyperdjango.commands`` refuses it at registration,
#: by name. The set only shrinks: a built-in that moves onto ``@command``
#: leaves it.
BUILTIN_COMMANDS: Final = frozenset(
    {
        "bench-scale",
        "benchmark",
        "collectstatic",
        "createsuperuser",
        "db",
        "dbshell",
        "doctor",
        "dumpdata",
        "inspectdb",
        "loaddata",
        "makemigrations",
        "migrate",
        "new",
        "profile",
        "release",
        "restart",
        "rollback",
        "routes",
        "run",
        "service",
        "setup",
        "shell",
        "showmigrations",
        "start",
        "status",
        "stop",
        "systemd",
        "version",
    }
)

#: What ``--yes`` says in every command's help.
YES_HELP: Final = (
    "Answer its confirmation yes (required where nobody can answer: no terminal)"
)


def add_json_flag(parser: argparse.ArgumentParser) -> None:
    """``--json`` on one command, after its verb: ``hyper orgs list --json``,
    as ``@command`` verbs take it (``hyper jobs queues list --json``). Only a
    verb that writes its answer through ``hyperdjango.commands.echo_json`` /
    ``json_text`` declares it, so the flag is never accepted and ignored.
    Gate: tests/test_cli_json_through_the_platform.py."""
    parser.add_argument(
        "--json",
        action="store_true",
        help="Write the answer as JSON (the HTTP API's writer)",
    )


def add_yes_flag(parser: argparse.ArgumentParser) -> None:
    """``-y`` / ``--yes`` on one destructive argparse verb -- the one that
    calls :func:`confirm_destructive` (gate:
    tests/test_destructive_verbs_confirm_one_way.py)."""
    parser.add_argument("-y", "--yes", action="store_true", help=YES_HELP)


def confirm_destructive(question: str, *, yes: bool) -> bool:
    """The platform's one "are you sure" for a destructive verb: True to go
    ahead, False when the person at the terminal said no (the caller reports
    that nothing changed).

    ``yes`` (``--yes``) answers it without asking. On a terminal ``question``
    is asked (``y``/``yes`` goes ahead; an empty answer, ``n``, or the end of
    input does not). With no terminal on stdin and no ``--yes`` there is
    nobody to ask: the verb is refused by name, exit
    :data:`CONFIRMATION_REFUSED`, before anything changes.
    """
    if yes:
        return True
    if not sys.stdin.isatty():
        sys.stderr.write(
            f"{question} -- refused: nobody is here to answer. Pass --yes to "
            f"go ahead without asking (or --dry-run, where the verb has one, "
            f"to see what it would do).\n"
        )
        raise SystemExit(CONFIRMATION_REFUSED)
    prompt = f"{question} [y/N]: "
    while True:
        sys.stdout.write(prompt)
        sys.stdout.flush()
        line = sys.stdin.readline()
        if not line:
            sys.stdout.write("\n")
            return False
        answer = line.strip().lower()
        if answer in ("", "n", "no"):
            return False
        if answer in ("y", "yes"):
            return True
        sys.stdout.write("Answer y or n.\n")


__all__ = [
    "BUILTIN_COMMANDS",
    "CONFIRMATION_REFUSED",
    "YES_HELP",
    "add_json_flag",
    "add_yes_flag",
    "confirm_destructive",
]
