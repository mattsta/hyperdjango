"""``hyper`` command groups, typed options and plugin commands.

``hyperdjango.commands`` was flat: ``@command(name=)`` and a signature's
plain types. A plugin's operator CLI (PyJobby's is 48 click commands in nested
groups) could not be expressed. What this file holds:

- a command's name is a path of words (``tg jobs list``); the dispatcher runs
  the longest registered path the leading words name, with the rest as its
  arguments, and words that name a group print the group's commands under its
  ``command_group`` help; a name that is not words is refused;
- options: ``--max-depth`` and ``--max_depth`` both spell ``max_depth``;
  ``list[T]`` repeats and collects; ``Literal[...]`` refuses a value outside
  its choices; ``T | None`` is optional with a None default;
  ``Annotated[T, "help"]`` shows in ``--help``; a flag given a value is
  refused; a command returning an int exits with it;
- an unexpected failure is one line and a hint by default, and its
  traceback with ``--traceback`` (consumed by the framework) or the
  ``COMMAND_TRACEBACK`` setting;
- ``hyperdjango.commands`` entry points are imported, registering a plugin's
  commands;
- a group's options (a dataclass, ``command_group(..., options=)``) are
  accepted between the group's words and the command's or after the
  command's, reach a command as one instance, show in ``--help``, and a
  command parameter spelled like one is refused at registration;
- ``Option(short=, name=, aliases=, ge=, le=)`` and ``Argument()``: a short alias,
  another long spelling, a range, a positional argument and a variadic one
  (required unless defaulted, ``Missing argument JOB_IDS...``), a negative
  number taken as a value;
- a repeated option given no times is its declared default, as its container;
  a ``bool | None`` flag is tri-state (``--x`` / ``--no-x`` / neither: None)
  and a flag defaulting to True is turned off by ``--no-x``;
- usage errors exit 2; ``SystemExit`` inside a command is its exit code and the
  outcome's exception; the docstring is the help when ``help=`` is not given;
  a group's ``on_error`` answers its commands' exceptions (raising
  ``SystemExit``) or leaves them to the default report;
- a ``destructive=True`` verb asks through ``cliflags.confirm_destructive``
  (``-y/--yes`` answers; at a terminal y/n, blank and end of input are no;
  with no terminal and no ``--yes`` it is refused, exit 2), and the registry
  refuses a destructive verb without ``YesFlag`` and ``YesFlag`` on one that
  is not;
  ``echo`` drops colour where no terminal shows it, and
  ``testkit.invoke_command`` captures stdout, stderr, both interleaved, the
  exit code and the exception.

Peak RSS: under 100 MB.

Run: uv run hyper-test command_groups
"""

# hyper-test: unit

from __future__ import annotations

import asyncio
import contextlib
import io
import sys
import types
from dataclasses import dataclass
from typing import Annotated, Literal

from hyperdjango import cli, entrypoints
from hyperdjango import commands as cmds
from hyperdjango.cliflags import CONFIRMATION_REFUSED, confirm_destructive
from hyperdjango.commands import (
    Argument,
    Option,
    YesFlag,
    accepted_options,
    command,
    command_group,
    echo,
    format_help,
    get_command,
    group_help,
    resolve_command,
    run_command,
)
from hyperdjango.testkit import (
    check,
    finish,
    invoke_command,
    override_setting,
    run_main,
)

CALLS: list[tuple[str, dict[str, object]]] = []

command_group("tg", help="Test group: jobs and queues.")


@command(name="tg jobs list", help="List jobs.\nSecond line.")
def jobs_list(
    state: Literal["queued", "running"] = "queued",
    queue: Annotated[list[str], "a queue to include (repeatable)"] = [],  # noqa: B006
    max_depth: int = 10,
    limit: int | None = None,
    verbose: bool = False,
) -> int:
    CALLS.append(
        (
            "list",
            {
                "state": state,
                "queue": queue,
                "max_depth": max_depth,
                "limit": limit,
                "verbose": verbose,
            },
        )
    )
    return 3 if verbose else 0


@command(name="tg jobs", help="The jobs group's own command.")
def jobs_root() -> None:
    CALLS.append(("root", {}))


@command(name="tg queues pause", help="Pause a queue.")
async def queues_pause(name: str) -> None:
    CALLS.append(("pause", {"name": name}))


def _run(name: str, args: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = asyncio.run(run_command(name, args))
    return code, out.getvalue(), err.getvalue()


def _dispatch(argv: list[str]) -> tuple[int, str]:
    out = io.StringIO()
    code = 0
    with contextlib.redirect_stdout(out):
        try:
            cli._dispatch_custom_command(argv[0], argv[1:])
        except SystemExit as exc:
            code = int(exc.code or 0)
    return code, out.getvalue()


def check_paths() -> None:
    resolved = resolve_command(["tg", "jobs", "list", "--verbose"])
    check(
        "the longest registered path the words name is the command",
        resolved is not None
        and resolved[0].name == "tg jobs list"
        and resolved[1] == ["--verbose"],
        f"{resolved!r}",
    )
    shorter = resolve_command(["tg", "jobs", "--help"])
    check(
        "a shorter path is a command of its own",
        shorter is not None and shorter[0].name == "tg jobs",
        f"{shorter!r}",
    )
    listing = group_help("tg")
    check(
        "a group's help lists its commands under the group's own help",
        listing is not None
        and "Test group: jobs and queues." in listing
        and any("jobs list" in l and "List jobs." in l for l in listing.splitlines())
        and "Second line" not in listing
        and any(
            "queues pause" in l and "Pause a queue." in l for l in listing.splitlines()
        ),
        f"{listing!r}",
    )
    check("words naming nothing are no group", group_help("nope") is None, "")
    for bad in ("", " tg", "tg  jobs", "tg -x"):
        try:
            command(name=bad)(lambda: None)
            refused = False
        except ValueError:
            refused = True
        check(f"refused command name {bad!r}", refused, "accepted")
    code, out = _dispatch(["tg", "queues", "pause", "default"])
    check(
        "`hyper tg queues pause default` runs the command",
        code == 0 and CALLS[-1] == ("pause", {"name": "default"}),
        f"{code} {CALLS[-1:]!r}",
    )
    code, out = _dispatch(["tg"])
    check(
        "`hyper tg` prints the group's commands",
        code == 0 and "queues pause" in out,
        out,
    )


@command(name="tg crash", help="Fails unexpectedly.")
def crash() -> None:
    raise ValueError("the unexpected thing")


def check_traceback() -> None:
    with override_setting("DEBUG", False):
        code, _, err = _run("tg crash", [])
    check(
        "an unexpected failure is one line and a hint by default (DEBUG off), exit 1",
        code == 1
        and "Command 'tg crash' failed: the unexpected thing" in err
        and "--traceback" in err
        and "Traceback" not in err,
        err,
    )
    code, _, err = _run("tg crash", ["--traceback"])
    check(
        "--traceback prints the traceback, naming where it was raised",
        code == 1 and "Traceback (most recent call last)" in err and "in crash" in err,
        err,
    )
    with override_setting("DEBUG", False), override_setting("COMMAND_TRACEBACK", True):
        code, _, err = _run("tg crash", [])
    check(
        "COMMAND_TRACEBACK does the same for every run",
        code == 1 and "Traceback (most recent call last)" in err,
        err,
    )


def check_options() -> None:
    code, _, err = _run(
        "tg jobs list",
        ["--state", "running", "--queue", "a", "--queue=b", "--max-depth", "7"],
    )
    check(
        "dashed spelling, repeated values, a choice, an optional default",
        code == 0
        and CALLS[-1]
        == (
            "list",
            {
                "state": "running",
                "queue": ["a", "b"],
                "max_depth": 7,
                "limit": None,
                "verbose": False,
            },
        ),
        f"{code} {err} {CALLS[-1:]!r}",
    )
    code, _, _ = _run("tg jobs list", ["--max_depth=3", "--limit", "5"])
    check(
        "underscore spelling, and an optional given",
        code == 0
        and CALLS[-1][1]["max_depth"] == 3
        and CALLS[-1][1]["limit"] == 5
        and CALLS[-1][1]["queue"] == [],
        f"{CALLS[-1:]!r}",
    )
    code, _, err = _run("tg jobs list", ["--state", "done"])
    check(
        "a value outside the choices is refused (a usage error, 2), naming them",
        code == 2 and "not one of queued, running" in err,
        err,
    )
    code, _, err = _run("tg jobs list", ["--verbose=yes"])
    check("a flag given a value is refused", code == 2 and "is a flag" in err, err)
    code, _, _ = _run("tg jobs list", ["--verbose"])
    check("a command returning an int exits with it", code == 3, f"{code}")
    definition = get_command("tg jobs list")
    text = format_help(definition) if definition is not None else ""
    check(
        "--help shows the option spelling, choices, repeatable and help",
        "--max-depth <int>" in text
        and "--state {queued|running}" in text
        and "--queue <str>  (repeatable)  a queue to include (repeatable)" in text,
        text,
    )


@dataclass(frozen=True, slots=True)
class _Point:
    name: str
    module: str


def check_entry_points() -> None:
    module = types.ModuleType("tg_plugin_commands")
    sys.modules["tg_plugin_commands"] = module

    def register() -> None:
        command(name="tg plugin hello", help="From a plugin.")(lambda: None)

    # The module's import registers its commands, as a real plugin's does.
    module.__dict__["_registered"] = False
    original = entrypoints.entry_points

    def fake_entry_points(group: str) -> list[_Point]:
        return (
            [_Point("tg_plugin", "tg_plugin_commands")]
            if group == cmds.ENTRY_POINT_GROUP
            else []
        )

    def fake_import(name: str) -> types.ModuleType:
        if name == "tg_plugin_commands" and not module.__dict__["_registered"]:
            register()
            module.__dict__["_registered"] = True
        return module

    entrypoints.entry_points = fake_entry_points  # dynamic-attr: test double for importlib.metadata.entry_points
    original_import = entrypoints.importlib.import_module
    entrypoints.importlib.import_module = (
        fake_import  # dynamic-attr: test double for the plugin's import
    )
    try:
        found = cmds.discover_entry_point_commands()
    finally:
        entrypoints.entry_points = original
        entrypoints.importlib.import_module = original_import
        sys.modules.pop("tg_plugin_commands", None)
    check(
        "an entry point's module is imported, registering its commands",
        found == ["tg plugin hello"] and get_command("tg plugin hello") is not None,
        f"{found!r}",
    )


@dataclass(frozen=True, slots=True)
class _TgoOptions:
    config: Annotated[str | None, Option("a config file", short="c")] = None
    database_url: Annotated[str | None, Option("a database", aliases=("dsn",))] = None
    loud: bool = False


command_group("tgo", help="Test group with options.", options=_TgoOptions)

SEEN: list[object] = []


@command(name="tgo show")
async def tgo_show(
    options: _TgoOptions,
    output_json: Annotated[bool, Option("as JSON", name="json")] = False,
    limit: Annotated[int, Option("at most", short="l", ge=1, le=100)] = 10,
) -> int:
    """Show what the group options were.

    The docstring is the help."""
    SEEN.append((options, output_json, limit))
    return 0


@command(name="tgo retry", destructive=True)
def tgo_retry(
    job_ids: Annotated[list[int], Argument("the jobs")],
    yes: YesFlag = False,
) -> int:
    """Retry jobs."""
    SEEN.append(("retry", job_ids, yes))
    if not confirm_destructive(f"Retry {len(job_ids)} job(s)?", yes=yes):
        echo("Cancelled")
        return 0
    echo("\033[92mretried\033[0m")
    return 0


@command(name="tgo prio")
def tgo_prio(
    job_id: Annotated[int, Argument()],
    priority: Annotated[int, Argument()],
    version: Annotated[str | None, Argument()] = None,
) -> None:
    SEEN.append(("prio", job_id, priority, version))


@command(name="tgo queues")
def tgo_queues(queue: tuple[str, ...] = ("default",)) -> None:
    SEEN.append(("queues", queue))


@command(name="tgo lanes")
def tgo_lanes(lane_limits: bool | None = None, verbose: bool = True) -> None:
    SEEN.append(("lanes", lane_limits, verbose))


@command(name="tgo bail")
def tgo_bail(code: int = 3) -> None:
    echo("before", err=True)
    sys.exit(code)


def check_group_options() -> None:
    for argv in (
        ["tgo", "--config", "a.toml", "--loud", "show", "--json"],
        ["tgo", "-c", "a.toml", "show", "--json", "--loud"],
        ["tgo", "show", "--config=a.toml", "--json", "--loud"],
        ["tgo", "show", "-c", "a.toml", "--json", "--loud"],
    ):
        run = invoke_command(argv)
        last = SEEN[-1] if SEEN else None
        check(
            f"group options before or after the command reach it: {argv!r}",
            run.exit_code == 0
            and isinstance(last, tuple)
            and last == (_TgoOptions(config="a.toml", loud=True), True, 10),
            f"{run!r} {last!r}",
        )
    invoke_command(["tgo", "show"])
    check(
        "group options not given are their defaults",
        SEEN[-1] == (_TgoOptions(), False, 10),
        f"{SEEN[-1]!r}",
    )
    run = invoke_command(["tgo", "show", "--help"])
    check(
        "--help shows the docstring, the spellings and the group's options",
        run.exit_code == 0
        and "The docstring is the help." in run.stdout
        and "--json" in run.stdout
        and "-l, --limit <int>" in run.stdout
        and "(1 <= x <= 100)" in run.stdout
        and "Options of tgo:" in run.stdout
        and "-c, --config <str>" in run.stdout,
        run.stdout,
    )
    run = invoke_command(["tgo"])
    check(
        "the group's listing shows its options and the docstring's first line",
        run.exit_code == 0
        and "Options of tgo:" in run.stdout
        and "Show what the group options were." in run.stdout
        and "The docstring is the help" not in run.stdout,
        run.stdout,
    )
    try:
        command(name="tgo clash")(_clashing_command)
        refused = ""
    except TypeError as exc:
        refused = str(exc)
    check(
        "a command parameter spelled like a group option is refused, naming both",
        "spells both group 'tgo''s option config and its parameter config" in refused,
        refused or "accepted",
    )
    for argv in (
        ["tgo", "--dsn", "postgresql://h/d", "show"],
        ["tgo", "show", "--dsn=postgresql://h/d"],
        ["tgo", "show", "--database-url", "postgresql://h/d"],
    ):
        run = invoke_command(argv)
        check(
            f"an Option alias is the same option: {argv!r}",
            run.exit_code == 0
            and SEEN[-1] == (_TgoOptions(database_url="postgresql://h/d"), False, 10),
            f"{run!r} {SEEN[-1]!r}",
        )
    run = invoke_command(["tgo", "show", "--help"])
    check(
        "--help lists an alias beside the option's spelling",
        "--database-url, --dsn <str>" in run.stdout,
        run.stdout,
    )
    check(
        "an alias is an accepted spelling",
        "dsn" in accepted_options(get_command("tgo show")),
    )
    try:
        command(name="tgo aliasclash")(_alias_clashing_command)
        refused = ""
    except TypeError as exc:
        refused = str(exc)
    check(
        "a parameter spelled like a group option's alias is refused, naming both",
        "'dsn' spells both" in refused,
        refused or "accepted",
    )


def _clashing_command(config: str = "") -> None:
    return None


def _alias_clashing_command(dsn: str = "") -> None:
    return None


def check_spellings_and_arguments() -> None:
    run = invoke_command(["tgo", "show", "-l", "0"])
    check(
        "a value below Option(ge=) is a usage error naming the option",
        run.exit_code == 2
        and "Invalid value for --limit: 0 is below the minimum 1" in run.stderr,
        run.stderr,
    )
    run = invoke_command(["tgo", "show", "--limit", "abc"])
    check(
        "a value that is not the type is a usage error naming option and value",
        run.exit_code == 2
        and "Invalid value for --limit: expected int, got 'abc'" in run.stderr,
        run.stderr,
    )
    run = invoke_command(["tgo", "show", "--nope"])
    check(
        "an unknown option is a usage error",
        run.exit_code == 2 and "Unknown argument: --nope" in run.stderr,
        run.stderr,
    )
    run = invoke_command(["tgo", "retry", "1", "2", "3", "-y"])
    check(
        "a variadic Argument collects every positional value",
        run.exit_code == 0 and SEEN[-1] == ("retry", [1, 2, 3], True),
        f"{run!r} {SEEN[-1]!r}",
    )
    run = invoke_command(["tgo", "retry"])
    check(
        "a variadic Argument without a default needs one value",
        run.exit_code == 2 and "Missing argument JOB_IDS..." in run.stderr,
        run.stderr,
    )
    run = invoke_command(["tgo", "retry", "x"])
    check(
        "a positional value that is not the type names the argument",
        run.exit_code == 2
        and "Invalid value for JOB_IDS...: expected int, got 'x'" in run.stderr,
        run.stderr,
    )
    invoke_command(["tgo", "prio", "5", "-3"])
    check(
        "a negative number is a value, and an optional Argument its default",
        SEEN[-1] == ("prio", 5, -3, None),
        f"{SEEN[-1]!r}",
    )
    invoke_command(["tgo", "prio", "5", "7", "v2"])
    check("an optional Argument given", SEEN[-1] == ("prio", 5, 7, "v2"), "")
    run = invoke_command(["tgo", "prio", "5"])
    check(
        "a missing scalar Argument is named",
        run.exit_code == 2 and "Missing argument PRIORITY" in run.stderr,
        run.stderr,
    )
    invoke_command(["tgo", "queues"])
    check(
        "a repeated option given no times is its default, as its container",
        SEEN[-1] == ("queues", ("default",)),
        f"{SEEN[-1]!r}",
    )
    invoke_command(["tgo", "queues", "--queue", "a", "--queue", "b"])
    check(
        "a repeated tuple option collects a tuple",
        SEEN[-1] == ("queues", ("a", "b")),
        "",
    )
    for argv, expected in (
        (["tgo", "lanes"], None),
        (["tgo", "lanes", "--lane-limits"], True),
        (["tgo", "lanes", "--no-lane-limits"], False),
    ):
        invoke_command(argv)
        check(
            f"a bool | None flag is tri-state: {argv[2:]!r} -> {expected!r}",
            SEEN[-1] == ("lanes", expected, True),
            f"{SEEN[-1]!r}",
        )
    invoke_command(["tgo", "lanes", "--no-verbose"])
    check(
        "a flag declared on is turned off by its --no- spelling",
        SEEN[-1] == ("lanes", None, False),
        f"{SEEN[-1]!r}",
    )
    definition = get_command("tgo lanes")
    text = format_help(definition) if definition is not None else ""
    check(
        "--help names both spellings of a tri-state flag",
        "--lane-limits / --no-lane-limits" in text,
        text,
    )
    show = get_command("tgo show")
    accepted = accepted_options(show) if show is not None else frozenset()
    lanes = accepted_options(definition) if definition is not None else frozenset()
    check(
        "accepted_options lists own, Option-named, group and --no- spellings",
        {"json", "limit", "config", "database-url", "database_url", "loud", "help"}
        <= accepted
        and "output_json" in accepted
        and {"no-lane-limits", "no-verbose"} <= lanes,
        f"{sorted(accepted)} {sorted(lanes)}",
    )


class _Missing(LookupError):
    """The domain error a group's handler answers for."""


def _tge_on_error(exc: Exception) -> None:
    if isinstance(exc, _Missing):
        echo(f"Error: answered by the group: {exc}", err=True)
        raise SystemExit(5)


command_group("tge", help="Test group with an error handler.", on_error=_tge_on_error)


@command(name="tge known")
def tge_known() -> None:
    raise _Missing("the table")


@command(name="tge other")
def tge_other() -> None:
    raise RuntimeError("not the group's")


def check_group_error_handler() -> None:
    run = invoke_command(["tge", "known"])
    check(
        "a group's on_error answers its domain's exception with its status",
        run.exit_code == 5
        and run.stderr == "Error: answered by the group: the table\n"
        and isinstance(run.exception, SystemExit),
        f"{run!r}",
    )
    run = invoke_command(["tge", "other"])
    check(
        "an exception the handler does not answer gets the default report",
        run.exit_code == 1
        and "Command 'tge other' failed: not the group's" in run.stderr
        and isinstance(run.exception, RuntimeError),
        f"{run!r}",
    )


def check_outcomes_and_io() -> None:
    run = invoke_command(["tgo", "bail", "--code", "4"])
    check(
        "SystemExit inside a command is its exit code and the outcome's exception",
        run.exit_code == 4
        and isinstance(run.exception, SystemExit)
        and run.stderr == "before\n",
        f"{run!r}",
    )
    run = invoke_command(["tgo", "retry", "9"], input="n\n", terminal=True)
    check(
        "a destructive verb asks at a terminal: n declines",
        run.exit_code == 0
        and "Retry 1 job(s)? [y/N]: " in run.stdout
        and "Cancelled" in run.stdout,
        run.output,
    )
    run = invoke_command(["tgo", "retry", "9"], input="maybe\nyes\n", terminal=True)
    check(
        "it asks again on an answer that is neither, then yes accepts",
        run.exit_code == 0
        and "Answer y or n." in run.stdout
        and "retried" in run.stdout,
        run.output,
    )
    run = invoke_command(["tgo", "retry", "9"], terminal=True)
    check(
        "at end of input at a terminal the answer is no",
        run.exit_code == 0 and "Cancelled" in run.stdout,
        run.output,
    )
    run = invoke_command(["tgo", "retry", "9"], input="y\n")
    check(
        "with no terminal and no --yes it is refused by name, exit 2",
        run.exit_code == CONFIRMATION_REFUSED
        and "--yes" in run.stderr
        and "retried" not in run.stdout,
        run.output,
    )
    refused: list[str] = []
    for spec in (
        {"destructive": True},  # asks, but nothing answers for a script
        {"destructive": False, "yes": True},  # --yes that nothing asks
    ):
        try:
            if spec.get("yes"):

                @command(name="tgo not-destructive")
                def _quiet(yes: YesFlag = False) -> None:
                    """Takes --yes but asks nothing."""

            else:

                @command(name="tgo no-yes", destructive=True)
                def _rude() -> None:
                    """Destructive without --yes."""

        except TypeError as exc:
            refused.append(str(exc))
    check(
        "the registry refuses a destructive verb without YesFlag, and YesFlag "
        "on one that is not destructive",
        len(refused) == 2,
        repr(refused),
    )
    check(
        "echo drops colour where the stream is not a terminal",
        "\033[" not in run.output,
        repr(run.output),
    )
    run = invoke_command(["tgo", "nope"])
    check(
        "an unknown command under a group is a usage error pointing at the group",
        run.exit_code == 2
        and "Unknown command: tgo nope" in run.stderr
        and "Run 'hyper tgo' for its commands." in run.stderr,
        run.stderr,
    )
    run = invoke_command(["tgo", "bail", "--code", "0"])
    check(
        "the interleaved output carries both streams",
        run.output == "before\n" and run.stdout == "",
        repr(run.output),
    )


def main() -> bool:
    check_paths()
    check_options()
    check_traceback()
    check_entry_points()
    check_group_options()
    check_spellings_and_arguments()
    check_outcomes_and_io()
    check_group_error_handler()
    return finish()


if __name__ == "__main__":
    run_main(main)
