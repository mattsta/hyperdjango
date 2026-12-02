"""
HyperDjango management commands framework.

Register custom management commands via the @command decorator:

    from hyperdjango.commands import command

    @command(name="seed", help="Seed the database with test data")
    async def seed_command(count: int = 100, verbose: bool = False):
        if verbose:
            print(f"Seeding {count} records...")

    @command(help="Clear expired sessions")
    async def cleanup():
        ...

Run commands programmatically:

    from hyperdjango.commands import run_command
    exit_code = await run_command("seed", ["--count=50", "--verbose"])

Or discover commands from module paths:

    from hyperdjango.commands import discover_commands
    discover_commands(["myapp.commands", "myapp.tasks"])

A command's name may be a path of words (``"jobs list"``), a group may declare
options every command under it accepts (``command_group("jobs",
options=JobsOptions)``), and ``Annotated[T, Option(...)]`` /
``Annotated[T, Argument(...)]`` give a parameter a short alias, another long
spelling, a range, or make it positional. See ``docs/commands.md``.
"""

import asyncio
import dataclasses
import importlib
import inspect
import re
import sys
import traceback
import types
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import (
    Annotated,
    Final,
    Literal,
    TextIO,
    Union,
    get_args,
    get_origin,
    get_type_hints,
)

from hyperdjango.cliflags import BUILTIN_COMMANDS, YES_HELP
from hyperdjango.command_config import (
    CommandConfigError,
    ConfigParam,
    Configured,
    build_config,
    config_sources,
    leaf_fields,
    render_toml,
)
from hyperdjango.conf import NONE_LITERAL, get_setting
from hyperdjango.entrypoints import (
    discover_entry_points,
    import_failure_reason,
    module_is_absent,
)
from hyperdjango.extensions import Registry
from hyperdjango.immortal import immortal
from hyperdjango.limits import Ceiling
from hyperdjango.types import JSONValue

# The platform's JSON writer (the HTTP API's). Lazy: the command registry is
# imported to list and parse commands, and only a command that writes JSON
# needs the native extension loaded.
lazy from hyperdjango.native import fast_json_dumps

#: The entry-point group a package names its command modules in (as the
#: doctor's ``hyperdjango.doctor``): importing the module registers its
#: ``@command``s, so an installed package's commands are ``hyper`` commands.
ENTRY_POINT_GROUP = "hyperdjango.commands"


@dataclass(frozen=True, slots=True)
class PlatformCommandGroup:
    """One of the platform's command groups outside the built-in CLI: the
    module that registers its commands, and its help: the line ``hyper
    --help`` shows for it without importing that module, and the group's own
    help once it is (:func:`command_group` refuses a second one). It says
    what the group is, never which verbs it has -- ``hyper <group> --help``
    lists those from the registry, so a hand list could only fall behind."""

    module: str
    help: str


#: The module registering the dead-letter verbs of the platform's queued
#: subsystems (``hyper messaging|outcalls|changefeed|deadlines|webhooks
#: dead-letters``).
DEAD_LETTER_COMMANDS_MODULE = "hyperdjango.deadletter_commands"

#: The platform's own command groups outside the built-in CLI -- the group's
#: first word and the module that registers it -- imported by the same
#: discovery as a plugin's but never looked up through distribution metadata
#: (the platform's commands do not depend on how the package was installed,
#: and a stale metadata directory earlier on the path cannot hide them). A
#: group is imported only for a command line that names it, or when every
#: command is asked for: loading the job engine's command tree registers its
#: models, which a process that never runs a ``hyper jobs`` command must
#: not carry (the doctor would judge their schema in every application).
PLATFORM_COMMAND_GROUPS: frozendict[str, PlatformCommandGroup] = frozendict(
    {
        "jobs": PlatformCommandGroup(
            "hyperdjango.jobs.commands",
            "The job engine: durable jobs on PostgreSQL, operated from here, "
            "and the processes that run them",
        ),
        "orgs": PlatformCommandGroup(
            "hyperdjango.orgs.commands",
            "Organizations without the admin site: every change goes through "
            "OrgService and is recorded against --actor",
        ),
        "idempotency": PlatformCommandGroup(
            "hyperdjango.idempotency.commands",
            "The Idempotency-Key store",
        ),
        "messaging": PlatformCommandGroup(
            DEAD_LETTER_COMMANDS_MODULE,
            "Message deliveries the platform gave up on",
        ),
        "outcalls": PlatformCommandGroup(
            DEAD_LETTER_COMMANDS_MODULE,
            "Outbound calls the platform gave up on",
        ),
        "changefeed": PlatformCommandGroup(
            DEAD_LETTER_COMMANDS_MODULE,
            "Change-feed records the hub refused",
        ),
        "deadlines": PlatformCommandGroup(
            DEAD_LETTER_COMMANDS_MODULE,
            "Deadlines whose handler failed for good",
        ),
        "webhooks": PlatformCommandGroup(
            DEAD_LETTER_COMMANDS_MODULE,
            "Webhook deliveries",
        ),
    }
)

#: The long name of the confirmation flag (:data:`YesFlag`).
YES_OPTION: Final = "yes"

#: The exit status of a command line that was wrong before anything ran (an
#: unknown command or option, a value that is not its option's type, a missing
#: argument): argparse's and POSIX utilities' usage status, distinct from a
#: command that ran and failed (1).
USAGE_ERROR = 2

#: A short alias: one ASCII letter after a single dash.
_SHORT = immortal(re.compile(r"[A-Za-z]\Z"))
#: A long spelling: lowercase words joined by dashes or underscores.
_LONG = immortal(re.compile(r"[a-z][a-z0-9_-]*\Z"))
#: ANSI SGR sequences, which ``echo`` removes where no terminal shows them.
_ANSI_SGR = immortal(re.compile(r"\x1b\[[0-9;]*m"))
#: A negative number, which is a value (``set-priority 5 -3``), never an
#: option: a short alias is a letter, so none spells one.
_NEGATIVE_NUMBER = immortal(re.compile(r"-[0-9]+(\.[0-9]+)?\Z"))


@dataclass(frozen=True, slots=True)
class Option:
    """How a parameter is spelled on the command line, in
    ``Annotated[T, Option(...)]``.

    ``short`` is a one-letter alias (``short="c"`` is ``-c``); ``name`` is the
    long spelling when it is not the parameter's (``name="json"`` lets a
    parameter called ``output_json`` be ``--json``); ``aliases`` are further
    long spellings accepted for it (``aliases=("colour",)`` lets
    ``--color`` also be ``--colour``); ``ge`` / ``le`` bound a number, a
    value outside them refused as a usage error.
    """

    help: str = ""
    short: str = ""
    name: str = ""
    aliases: tuple[str, ...] = ()
    ge: int | float | None = None
    le: int | float | None = None


@dataclass(frozen=True, slots=True)
class Argument:
    """A positional argument, in ``Annotated[T, Argument(...)]``.

    A scalar is the next positional value (optional when it has a default);
    ``list[T]`` collects every positional value left, and at least one is
    required unless it has a default. A positional argument has no ``--``
    spelling.
    """

    help: str = ""


@dataclass(frozen=True, slots=True)
class ArgDefinition:
    """Definition of a single command argument.

    ``type`` is the element type: ``list[int]`` is ``type=int`` with
    ``repeated`` (and ``container`` the list or tuple handed over);
    ``Literal["a", "b"]`` is ``type=str`` with ``choices``; ``int | None`` is
    ``type=int``, optional. ``positional`` arguments are given by position:
    every :class:`Argument`, and a parameter with no default (a defaulted
    non-flag one is positional too when the command has no variadic
    ``Argument``: see ``_positional_args``). ``bool | None``,
    and a ``bool`` defaulting to True, are ``negatable`` flags: ``--x`` True,
    ``--no-x`` False, neither the default.
    """

    name: str
    type: type
    default: object = None
    help: str = ""
    required: bool = False
    is_flag: bool = False
    repeated: bool = False
    choices: tuple[str, ...] = ()
    short: str = ""
    long: str = ""
    aliases: tuple[str, ...] = ()
    positional: bool = False
    positional_only: bool = False
    container: type = list
    ge: int | float | None = None
    le: int | float | None = None
    #: A declared ceiling (:class:`hyperdjango.limits.Ceiling`, e.g. the page
    #: size ``PageLimit``): ``[lo, setting]`` with the setting's value at parse.
    ceiling: Ceiling | None = None
    negatable: bool = False
    #: The value may be None and is not text, so the literal ``none``
    #: (:data:`hyperdjango.conf.NONE_LITERAL`) gives None on the command
    #: line -- the one spelling a TOML file and a variable use too.
    nullable: bool = False

    @property
    def option(self) -> str:
        """The spelling on the command line: ``--max-depth`` for ``max_depth``
        (or the :class:`Option`'s ``name``); a positional-only argument is
        named as its metavar."""
        if self.positional_only:
            return self.metavar
        return "--" + (self.long or self.name.replace("_", "-"))

    @property
    def metavar(self) -> str:
        """A positional argument's name in usage and errors: ``JOB_IDS...``."""
        return self.name.upper() + ("..." if self.repeated else "")


#: A command's own ``--print-config``: the parsed arguments and each
#: configured parameter's key sources in, the text to print out.
type PrintConfig = Callable[
    [Mapping[str, object], Mapping[str, Mapping[str, str]]], str
]


@dataclass
class CommandDefinition:
    """A registered command with its metadata and argument definitions.

    ``name`` may be a path of words: ``"jobs queues list"`` is run as
    ``hyper jobs queues list`` and listed under the groups ``jobs`` and
    ``jobs queues``. ``group_params`` maps each parameter that receives a
    group's options to that options class.
    """

    name: str
    help: str
    func: Callable[..., object]
    args: list[ArgDefinition] = field(default_factory=list)
    group_params: dict[str, type] = field(default_factory=dict)
    #: Each parameter annotated ``Annotated[Config, Configured(...)]`` and how
    #: its value is built (:mod:`hyperdjango.command_config`).
    config_params: dict[str, ConfigParam] = field(default_factory=dict)
    #: The flags those configurations add: a leaf field each (dotted path),
    #: and the file option when no group on the path declares it.
    config_args: list[ArgDefinition] = field(default_factory=list)
    #: What ``--print-config`` writes, when the command says more than its
    #: configurations: called with the parsed arguments and each configured
    #: parameter's key sources (``command_config.config_sources``); raises
    #: :class:`~hyperdjango.command_config.CommandConfigError` for a
    #: configuration it cannot describe. None: each configuration as TOML.
    print_config: PrintConfig | None = None
    #: Deletes or takes something out of service: it takes :data:`YesFlag`
    #: and asks through :func:`hyperdjango.cliflags.confirm_destructive`.
    destructive: bool = False


@dataclass(frozen=True, slots=True)
class CommandGroup:
    """A group of commands (a name prefix), the help ``hyper <group>`` prints
    above the commands it holds, and the options every command under it
    accepts.

    ``options`` is a dataclass; each field is an option (typed and spelled as
    a command parameter is), given after the group's words or after the
    command's (``hyper jobs --config f list`` / ``hyper jobs list --config
    f``). A command receives them as one instance, through a parameter
    annotated with the class.

    ``on_error`` sees every exception a command under the group raises
    (innermost group first). It ends the command by raising ``SystemExit``
    (having written what the operator should read) or returns to let the
    default report -- ``Command '…' failed: …``, exit 1 -- stand: one place a
    group turns its domain's errors into answers, which a command added later
    cannot forget to opt into.
    """

    name: str
    help: str = ""
    options: type | None = None
    option_args: tuple[ArgDefinition, ...] = ()
    on_error: Callable[[Exception], None] | None = None


@dataclass(frozen=True, slots=True)
class CommandOutcome:
    """How a command ended: its exit code, and the exception that ended it
    (``SystemExit`` included), None when it returned."""

    exit_code: int
    exception: BaseException | None = None


# Module-level command registry (thread-safe for Python 3.14t free-threading)
_command_registry: Registry[str, CommandDefinition] = Registry(
    subject="command", call="@command"
)
_group_registry: Registry[str, CommandGroup] = Registry(
    subject="command group", call="command_group"
)


def _check_path(name: str, what: str) -> str:
    words = name.split()
    if not words or " ".join(words) != name or any(w.startswith("-") for w in words):
        raise ValueError(
            f"{what} {name!r}: words separated by single spaces, none starting with '-'"
        )
    if words[0] in BUILTIN_COMMANDS:
        raise ValueError(
            f"{what} {name!r}: `hyper {words[0]}` is a built-in command "
            f"(hyperdjango.cli), which `hyper` runs before it looks at the "
            f"registry, so this could never run. Choose another first word."
        )
    return name


@dataclass(frozen=True, slots=True)
class _Described:
    """What a parameter's annotation says the parser needs."""

    element: type
    help: str
    repeated: bool
    container: type
    choices: tuple[str, ...]
    optional: bool
    option: Option | None
    argument: Argument | None
    ceiling: Ceiling | None


def _describe_annotation(annotation: object, func_name: str, param: str) -> _Described:
    """A parameter's annotation unwrapped: ``Annotated[T, "help" | Option |
    Argument]``, ``list[T]``/``tuple[T, ...]``, ``Literal[...]`` and
    ``T | None``, each to what the parser needs."""
    help_parts: list[str] = []
    option: Option | None = None
    argument: Argument | None = None
    ceiling: Ceiling | None = None
    if get_origin(annotation) is Annotated:
        base, *extras = get_args(annotation)
        for extra in extras:
            if isinstance(extra, Ceiling):
                ceiling = extra
            elif isinstance(extra, str):
                help_parts.append(extra)
            elif isinstance(extra, Option):
                option = extra
                if extra.help:
                    help_parts.append(extra.help)
            elif isinstance(extra, Argument):
                argument = extra
                if extra.help:
                    help_parts.append(extra.help)
        annotation = base
    if option is not None and argument is not None:
        raise TypeError(
            f"command {func_name}: {param} is both an Option and an Argument"
        )
    optional = False
    if get_origin(annotation) in (Union, types.UnionType):
        inner = [a for a in get_args(annotation) if a is not type(None)]
        if len(inner) != 1:
            raise TypeError(
                f"command {func_name}: --{param} is a union of several types"
            )
        annotation, optional = inner[0], True
    repeated = False
    container: type = list
    origin = get_origin(annotation)
    if origin in (list, tuple):
        args = [a for a in get_args(annotation) if a is not Ellipsis]
        annotation, repeated, container = (args[0] if args else str), True, origin
    choices: tuple[str, ...] = ()
    if get_origin(annotation) is Literal:
        values = get_args(annotation)
        if not all(isinstance(v, str) for v in values):
            raise TypeError(
                f"command {func_name}: --{param} Literal choices are strings"
            )
        choices, annotation = tuple(values), str
    if annotation is inspect.Parameter.empty:
        annotation = str
    if not isinstance(annotation, type):
        raise TypeError(
            f"command {func_name}: --{param} has no usable type ({annotation!r})"
        )
    return _Described(
        element=annotation,
        help=" ".join(help_parts),
        repeated=repeated,
        container=container,
        choices=choices,
        optional=optional,
        option=option,
        argument=argument,
        ceiling=ceiling,
    )


def _build_arg(
    name: str, annotation: object, default: object, has_default: bool, where: str
) -> ArgDefinition:
    """The ArgDefinition of parameter (or options field) ``name``."""
    d = _describe_annotation(annotation, where, name)
    option = d.option if d.option is not None else Option()
    if option.short and _SHORT.match(option.short) is None:
        raise ValueError(f"command {where}: {name}'s short alias must be one letter")
    if option.name and _LONG.match(option.name) is None:
        raise ValueError(f"command {where}: {name}'s long spelling {option.name!r}")
    for alias in option.aliases:
        if _LONG.match(alias) is None:
            raise ValueError(f"command {where}: {name}'s alias {alias!r}")
    if d.repeated and has_default:
        default = d.container(default)
    elif d.repeated:
        default = d.container()
    is_flag = d.element is bool and not d.repeated
    positional_only = d.argument is not None
    if positional_only and is_flag:
        raise TypeError(
            f"command {where}: {name} is a flag, so it cannot be positional"
        )
    required = not has_default and not d.optional
    if d.repeated and not positional_only:
        required = False  # a repeated option given no times is its default
    return ArgDefinition(
        name=name,
        type=d.element,
        default=default if has_default or d.repeated else None,
        help=d.help,
        required=required,
        is_flag=is_flag,
        repeated=d.repeated,
        choices=d.choices,
        short=option.short,
        long=option.name,
        aliases=tuple(option.aliases),
        # A parameter with no default is given by position too ("hyper greet
        # Alice"); an Argument only by position.
        positional=positional_only or (required and not is_flag and not d.repeated),
        positional_only=positional_only,
        container=d.container,
        ge=option.ge,
        le=option.le,
        ceiling=d.ceiling,
        # A flag that may be unsaid (None), or that is on unless turned off,
        # needs a spelling that turns it off.
        negatable=is_flag and (d.optional or default is True),
        nullable=(
            d.optional
            and not is_flag
            and not d.repeated
            and not d.choices
            and d.element is not str
        ),
    )


def _options_args(options: type, group: str) -> tuple[ArgDefinition, ...]:
    """A group options dataclass's fields as ArgDefinitions: each must have a
    default (a group option is never required) and none is positional."""
    if not dataclasses.is_dataclass(options):
        raise TypeError(f"command group {group!r}: options must be a dataclass")
    hints = get_type_hints(options, include_extras=True)
    built: list[ArgDefinition] = []
    for f in dataclasses.fields(options):
        if f.default is not dataclasses.MISSING:
            default = f.default
        elif f.default_factory is not dataclasses.MISSING:
            default = f.default_factory()
        else:
            raise TypeError(
                f"command group {group!r}: option {f.name} needs a default "
                "(a group option is never required)"
            )
        arg = _build_arg(f.name, hints[f.name], default, True, f"group {group}")
        if arg.positional:
            raise TypeError(f"command group {group!r}: option {f.name} is positional")
        built.append(arg)
    return tuple(built)


def command_group(
    name: str,
    help: str = "",
    *,
    options: type | None = None,
    on_error: Callable[[Exception], None] | None = None,
    replace: bool = False,
) -> CommandGroup:
    """Declare a group of commands (``"jobs"``, ``"jobs queues"``), its
    help, and optionally the options every command under it accepts (a
    dataclass) and the handler its commands' exceptions reach (see
    :class:`CommandGroup`). Commands join a group by their name's prefix; a
    group needs no declaration to exist, only to have help, options or a
    handler.

    A platform group's help is its :data:`PLATFORM_COMMAND_GROUPS` entry's,
    the one ``hyper --help`` shows: declared without help, it takes that one,
    and a second, different help is refused naming the entry."""
    platform = PLATFORM_COMMAND_GROUPS.get(name)
    if platform is not None:
        if help and help != platform.help:
            raise ValueError(
                f"command group {name!r} is a platform group: its help is "
                f"PLATFORM_COMMAND_GROUPS[{name!r}].help, the one `hyper --help` "
                "shows; declare it without help"
            )
        help = platform.help
    path = _check_path(name, "command group")
    option_args = _options_args(options, path) if options is not None else ()
    group = CommandGroup(path, help, options, option_args, on_error)
    _group_registry.register(name, group, replace=replace)
    return group


def _path_groups(name: str) -> list[CommandGroup]:
    """The declared groups whose path prefixes ``name``, outermost first."""
    words = name.split()
    found: list[CommandGroup] = []
    for size in range(1, len(words) + 1):
        group = _group_registry.get(" ".join(words[:size]))
        if group is not None:
            found.append(group)
    return found


def _all_args(cmd: CommandDefinition) -> list[ArgDefinition]:
    """Every argument ``cmd`` parses: the options of each group on its path,
    then its own. A spelling two of them share is refused, naming both."""
    owned: list[tuple[ArgDefinition, str]] = []
    for group in _path_groups(cmd.name):
        owned.extend(
            (a, f"group {group.name!r}'s option {a.name}") for a in group.option_args
        )
    owned.extend((a, f"its parameter {a.name}") for a in cmd.args)
    owned.extend((a, f"its configuration's {a.name}") for a in cmd.config_args)
    # One spelling naming two arguments -- a command parameter shadowing a
    # group option, a short alias used twice -- is a declaration error,
    # refused naming both.
    seen: dict[str, tuple[ArgDefinition, str]] = {}
    for arg, origin in owned:
        spellings = {arg.name, arg.name.replace("_", "-")}
        if arg.long:
            spellings.add(arg.long)
        spellings.update(arg.aliases)
        if arg.short:
            spellings.add("-" + arg.short)
        if arg.negatable:
            spellings.add("no-" + arg.option[2:])
        for spelling in spellings:
            other = seen.get(spelling)
            if other is not None and other[0] is not arg:
                raise TypeError(
                    f"command {cmd.name!r}: {spelling!r} spells both {other[1]} "
                    f"and {origin}"
                )
            seen[spelling] = (arg, origin)
    return [arg for arg, _ in owned]


def _admits_none(annotation: object) -> bool:
    """Whether ``annotation`` (Annotated unwrapped) is ``T | None``."""
    if get_origin(annotation) is Annotated:
        annotation = get_args(annotation)[0]
    return get_origin(annotation) in (Union, types.UnionType) and type(
        None
    ) in get_args(annotation)


def _configured(annotation: object) -> tuple[type, Configured] | None:
    """``(Config, Configured)`` for ``Annotated[Config, Configured(...)]``."""
    if get_origin(annotation) is not Annotated:
        return None
    base, *extras = get_args(annotation)
    how = next((e for e in extras if isinstance(e, Configured)), None)
    if how is None:
        return None
    if not (isinstance(base, type) and dataclasses.is_dataclass(base)):
        raise TypeError(f"Configured annotates a dataclass, not {base!r}")
    return base, how


def _config_args(
    cmd_name: str, func_name: str, cls: type, how: Configured
) -> tuple[list[ArgDefinition], bool]:
    """The flags a configured parameter adds -- one per leaf field, optional
    (an unsaid flag overrides nothing) -- and whether its file option is a
    group's (else it is added here)."""
    built: list[ArgDefinition] = []
    for leaf in leaf_fields(cls):
        annotation = leaf.annotation
        extras: tuple[object, ...] = ()
        if get_origin(annotation) is Annotated:
            annotation, *rest = get_args(annotation)
            extras = tuple(rest)
        repeated = get_origin(annotation) in (list, tuple, frozenset)
        optional = annotation if repeated else annotation | None
        if get_origin(optional) is frozenset:
            optional = tuple[get_args(optional)[0], ...]
        if extras:
            optional = Annotated[optional, *extras]
        arg = _build_arg(leaf.path, optional, None, not repeated, f"{func_name} config")
        # Every leaf's flag may be unsaid; only a field that itself admits
        # None takes the literal ``none``.
        nullable = arg.nullable and _admits_none(annotation)
        built.append(dataclasses.replace(arg, nullable=nullable))
    from_group = any(
        a.name == how.file_option for g in _path_groups(cmd_name) for a in g.option_args
    )
    if not from_group:
        built.append(
            ArgDefinition(
                name=how.file_option,
                type=str,
                default=None,
                help=f"TOML file of this command's configuration ({cls.__name__})",
            )
        )
    return built, from_group


#: ``-y/--yes``: a destructive verb's answer to its confirmation -- every
#: ``destructive=True`` command takes it, and asks through
#: :func:`hyperdjango.cliflags.confirm_destructive`.
YesFlag = Annotated[bool, Option(YES_HELP, name=YES_OPTION, short="y")]

#: ``--json``: the command writes its answer through :func:`echo_json` --
#: declared on the verb that answers, never on a group (gate:
#: tests/test_cli_json_through_the_platform.py).
JsonFlag = Annotated[
    bool, Option("Write the answer as JSON (the HTTP API's writer)", name="json")
]

#: ``--database``: the application's database for a command that opens one
#: itself; unsaid, ``DATABASE_URL`` (:func:`hyperdjango.conf.resolve_database_url`).
DatabaseOption = Annotated[
    str | None, Option("Database URL (or set DATABASE_URL)", name="database")
]


def command(
    name: str | None = None,
    help: str = "",
    *,
    replace: bool = False,
    print_config: PrintConfig | None = None,
    destructive: bool = False,
) -> Callable[..., object]:
    """Decorator to register a function as a management command.

    ``destructive=True`` declares a verb that deletes or takes something out
    of service: it must take :data:`YesFlag` (``-y/--yes``) and ask through
    :func:`hyperdjango.cliflags.confirm_destructive`; a command that is not
    destructive may not take it (a ``--yes`` nothing asks is a flag accepted
    and ignored). Both are refused at registration.

    Inspects the function signature to build ArgDefinitions from
    type annotations and default values. ``help`` defaults to the function's
    docstring. A parameter annotated with a group's options dataclass receives
    those options.

    Works on both sync and async functions.

    Duplicate policy: decorating a second function with a name another command
    already holds raises unless ``replace=True``. It used to take the name over
    silently, so two modules both defining ``cleanup`` left whichever imported
    last as the only one the CLI could reach.

    Usage:
        @command(name="seed", help="Seed the database")
        async def seed_command(count: int = 100, verbose: bool = False):
            ...

        @command(help="Clear sessions")
        def cleanup():
            ...
    """

    def decorator(func: Callable[..., object]) -> Callable[..., object]:
        cmd_name = _check_path(name if name is not None else func.__name__, "command")
        sig = inspect.signature(func)
        hints = get_type_hints(func, include_extras=True)
        args: list[ArgDefinition] = []
        group_params: dict[str, type] = {}

        config_params: dict[str, ConfigParam] = {}
        config_args: list[ArgDefinition] = []

        for param_name, param in sig.parameters.items():
            annotation = hints.get(param_name, inspect.Parameter.empty)
            if isinstance(annotation, type) and dataclasses.is_dataclass(annotation):
                group_params[param_name] = annotation
                continue
            configured = _configured(annotation)
            if configured is not None:
                cls, how = configured
                built, from_group = _config_args(cmd_name, func.__name__, cls, how)
                config_params[param_name] = ConfigParam(
                    cls=cls,
                    how=how,
                    leaves=tuple(a.name for a in built if a.name != how.file_option),
                    file_from_group=from_group,
                )
                config_args.extend(built)
                continue
            has_default = param.default is not inspect.Parameter.empty
            args.append(
                _build_arg(
                    param_name,
                    annotation,
                    param.default if has_default else None,
                    has_default,
                    func.__name__,
                )
            )
        variadic = [a for a in args if a.positional_only and a.repeated]
        if len(variadic) > 1:
            raise TypeError(
                f"command {cmd_name!r}: only one Argument may collect the rest"
            )

        takes_yes = any(a.long == YES_OPTION for a in args)
        if destructive and not takes_yes:
            raise TypeError(
                f"command {cmd_name!r} is destructive and takes no YesFlag: "
                f"a destructive verb asks first, and --yes answers for a script"
            )
        if takes_yes and not destructive:
            raise TypeError(
                f"command {cmd_name!r} takes YesFlag but is not destructive=True: "
                f"nothing would ask the question --yes answers"
            )
        cmd = CommandDefinition(
            name=cmd_name,
            help=help or inspect.getdoc(func) or "",
            func=func,
            args=args,
            group_params=group_params,
            config_params=config_params,
            config_args=config_args,
            print_config=print_config,
            destructive=destructive,
        )
        _all_args(cmd)  # a spelling clash with a declared group is refused now
        _command_registry.register(cmd_name, cmd, replace=replace)
        return func

    return decorator


def get_command(name: str) -> CommandDefinition | None:
    """Look up a command by name. Returns None if not found."""
    return _command_registry.get(name)


def accepted_options(cmd: CommandDefinition) -> frozenset[str]:
    """Every long option spelling ``cmd`` accepts, without the dashes: its own
    and its path's group options, each as ``--name``, ``--na-me``, its
    :class:`Option` ``name`` and a negatable flag's ``--no-`` form, plus
    ``help``. What a docs gate checks a documented ``hyper <words> --flag``
    against."""
    names: set[str] = {"help"}
    for arg in _all_args(cmd):
        if arg.positional_only:
            continue
        names.update({arg.name, arg.name.replace("_", "-")})
        if arg.long:
            names.add(arg.long)
        names.update(arg.aliases)
        if arg.negatable:
            names.add("no-" + arg.option[2:])
    return frozenset(names)


def list_commands() -> list[CommandDefinition]:
    """Return all registered commands."""
    return list(_command_registry.snapshot().values())


def _option_line(arg: ArgDefinition) -> str:
    spelling = arg.option if not arg.short else f"-{arg.short}, {arg.option}"
    spelling += "".join(f", --{alias}" for alias in arg.aliases)
    if arg.negatable:
        spelling += f" / --no-{arg.option[2:]}"
    if arg.is_flag:
        opt = f"  {spelling}"
    elif arg.choices:
        opt = f"  {spelling} {{{'|'.join(arg.choices)}}}"
    elif arg.nullable:
        opt = f"  {spelling} <{arg.type.__name__}|{NONE_LITERAL}>"
    else:
        opt = f"  {spelling} <{arg.type.__name__}>"
    if arg.repeated:
        opt += "  (repeatable)"
    elif not arg.required and not arg.is_flag and arg.default is not None:
        opt += f"  (default: {arg.default!r})"
    elif arg.required:
        opt += "  (required)"
    if arg.ceiling is not None:
        opt += f"  ({arg.ceiling.lo} <= x <= {arg.ceiling.setting})"
    elif arg.ge is not None or arg.le is not None:
        low = "" if arg.ge is None else f"{arg.ge} <= "
        high = "" if arg.le is None else f" <= {arg.le}"
        opt += f"  ({low}x{high})"
    if arg.help:
        opt += f"  {arg.help}"
    return opt


def format_help(cmd: CommandDefinition) -> str:
    """Generate help text for a command."""
    positionals = [a for a in cmd.args if a.positional_only]
    usage = f"Usage: hyper {cmd.name} [OPTIONS]"
    for arg in positionals:
        optional = not arg.required
        usage += f" [{arg.metavar}]" if optional else f" {arg.metavar}"
    lines: list[str] = [usage, ""]
    if cmd.help:
        lines.extend(f"  {line}".rstrip() for line in cmd.help.splitlines())
        lines.append("")

    if positionals:
        lines.append("Arguments:")
        for arg in positionals:
            line = f"  {arg.metavar} <{arg.type.__name__}>"
            if arg.help:
                line += f"  {arg.help}"
            lines.append(line)
    options = [a for a in cmd.args if not a.positional_only]
    if options:
        lines.append("Options:")
        lines.extend(_option_line(arg) for arg in options)
    for group in _path_groups(cmd.name):
        if group.option_args:
            lines.append(f"Options of {group.name}:")
            lines.extend(_option_line(arg) for arg in group.option_args)
    for param, cp in cmd.config_params.items():
        lines.append(
            f"Configuration ({cp.cls.__name__}: defaults < --{cp.how.file_option} "
            f"file{f' [{cp.how.table}]' if cp.how.table else ''}"
            f"{f' < {cp.how.env_prefix.upper()}_*' if cp.how.env_prefix else ''} "
            f"< these flags; {PRINT_CONFIG_FLAG} prints it):"
        )
        lines.extend(
            _option_line(arg)
            for arg in cmd.config_args
            if arg.name in cp.leaves or arg.name == cp.how.file_option
        )
    if cmd.config_params:
        lines.append(
            f"  {PRINT_CONFIG_FLAG}  Print the configuration this run would use "
            "(TOML, secrets masked, each key's source after it) and exit"
        )

    return "\n".join(lines)


def group_help(prefix: str) -> str | None:
    """``hyper <prefix>``'s help: the group's own help and options, then every
    command under it with its first help line; None when no command is under
    it."""
    words = prefix.split()
    under = [
        c
        for c in list_commands()
        if c.name.split()[: len(words)] == words and len(c.name.split()) > len(words)
    ]
    if not under:
        return None
    group = _group_registry.get(prefix)
    lines = [f"Usage: hyper {prefix} <command> [OPTIONS]", ""]
    if group is not None and group.help:
        lines += [f"  {line}".rstrip() for line in group.help.splitlines()]
        lines.append("")
    for outer in _path_groups(prefix):
        if outer.option_args:
            lines.append(f"Options of {outer.name}:")
            lines.extend(_option_line(arg) for arg in outer.option_args)
            lines.append("")
    lines.append("Commands:")
    width = max(len(c.name) - len(prefix) - 1 for c in under)
    for c in sorted(under, key=lambda c: c.name):
        rest = c.name[len(prefix) + 1 :]
        first = c.help.splitlines()[0] if c.help else ""
        lines.append(f"  {rest.ljust(width)}  {first}".rstrip())
    return "\n".join(lines)


def resolve_command(argv: list[str]) -> tuple[CommandDefinition, list[str]] | None:
    """The command the leading words of ``argv`` name (the longest
    registered path that prefixes them) and the arguments after it.

    Options of a group may stand between its words and the command's
    (``jobs --config f queues list``); they are moved after the command's
    words, where its parser reads them."""
    words, group_tokens, rest = _split_leading(argv)
    for size in range(len(words), 0, -1):
        cmd = get_command(" ".join(words[:size]))
        if cmd is not None:
            return cmd, [*words[size:], *group_tokens, *rest]
    return None


def _group_option(words: list[str], token: str) -> ArgDefinition | None:
    """The option of a group the ``words`` so far name that ``token``
    spells, or None."""
    for group in _path_groups(" ".join(words)) if words else ():
        for arg in group.option_args:
            if _spells(arg, token):
                return arg
    return None


def _spells(arg: ArgDefinition, token: str) -> bool:
    """Whether ``token`` (``--name``, ``--name=v``, ``-x``) names ``arg``."""
    if token.startswith("--"):
        key = token[2:].partition("=")[0]
        spellings = {arg.name, arg.name.replace("_", "-"), arg.long, *arg.aliases}
        if arg.negatable:
            spellings.add("no-" + arg.option[2:])
        return bool(key) and key in spellings
    return bool(arg.short) and token == "-" + arg.short


def _split_leading(argv: list[str]) -> tuple[list[str], list[str], list[str]]:
    """``argv``'s leading words, the group options among them, and the rest
    from the first token that is neither."""
    words: list[str] = []
    group_tokens: list[str] = []
    i = 0
    while i < len(argv):
        token = argv[i]
        if token == "--":
            break
        if token.startswith("-"):
            arg = _group_option(words, token)
            if arg is None:
                break
            group_tokens.append(token)
            i += 1
            takes_value = not arg.is_flag and not (
                token.startswith("--") and "=" in token
            )
            if takes_value and i < len(argv):
                group_tokens.append(argv[i])
                i += 1
            continue
        words.append(token)
        i += 1
    return words, group_tokens, argv[i:]


@dataclass(frozen=True, slots=True)
class _Converted:
    """A command-line value as its option's type, or why it is not one."""

    value: object = None
    error: str = ""


def _convert(arg: ArgDefinition, value: str) -> _Converted:
    """``value`` as ``arg``'s type, or the error naming the option. The
    literal ``none`` is None for an option that admits it (``nullable``)."""
    if arg.nullable and value == NONE_LITERAL:
        return _Converted(value=None)
    if arg.choices and value not in arg.choices:
        return _Converted(
            error=f"Invalid value for {arg.option}: {value!r} is not one of "
            f"{', '.join(arg.choices)}"
        )
    try:
        converted = arg.type(value)
    except ValueError, TypeError:
        return _Converted(
            error=f"Invalid value for {arg.option}: expected "
            f"{arg.type.__name__}, got {value!r}"
        )
    if arg.ge is not None and converted < arg.ge:
        return _Converted(
            error=f"Invalid value for {arg.option}: {value} is below the minimum {arg.ge}"
        )
    if arg.le is not None and converted > arg.le:
        return _Converted(
            error=f"Invalid value for {arg.option}: {value} is above the maximum {arg.le}"
        )
    if arg.ceiling is not None:
        refused = arg.ceiling.refusal(converted)
        if refused is not None:
            return _Converted(error=f"Invalid value for {arg.option}: {refused}")
    return _Converted(value=converted)


def _positional_args(cmd: CommandDefinition) -> list[ArgDefinition]:
    """The parameters positional values fill, in declaration order.

    Every :class:`Argument` and every parameter with no default; and, when no
    ``Argument`` collects the rest, every other non-flag, non-repeated
    parameter too -- ``fetch(url, timeout=30)`` takes ``hyper fetch U 60`` as
    well as ``--timeout 60``. A variadic ``Argument`` owns every value past
    the required ones, so beside one a defaulted parameter is an option only.
    """
    has_variadic = any(a.positional_only and a.repeated for a in cmd.args)
    return [
        arg
        for arg in cmd.args
        if arg.positional or (not has_variadic and not arg.is_flag and not arg.repeated)
    ]


def _parse_args(
    cmd: CommandDefinition,
    raw_args: list[str],
    sources: dict[str, dict[str, str]] | None = None,
) -> dict[str, object] | str:
    """Parse raw CLI args against a CommandDefinition.

    Returns a dict of parsed kwargs on success, or an error string on failure.
    An option is spelled with dashes (``--max-depth``), as the parameter is
    (``--max_depth``), as its :class:`Option` names it, or by its short alias;
    a repeated option collects every value; ``--`` ends the options. The
    options of the groups on the command's path are parsed too and handed
    over as their dataclass, to each parameter annotated with it.

    ``sources``, when given, is filled with where each configured parameter's
    keys came from (``command_config.config_sources``): ``--print-config``
    writes it beside the values.
    """
    every = _all_args(cmd)
    by_option: dict[str, ArgDefinition] = {}
    by_short: dict[str, ArgDefinition] = {}
    by_negation: dict[str, ArgDefinition] = {}
    for arg in every:
        if arg.positional_only:
            continue
        by_option[arg.name] = arg
        by_option[arg.name.replace("_", "-")] = arg
        if arg.long:
            by_option[arg.long] = arg
        for alias in arg.aliases:
            by_option[alias] = arg
        if arg.short:
            by_short[arg.short] = arg
        if arg.negatable:
            by_negation["no-" + arg.option[2:]] = arg
    values: dict[str, object] = {}
    repeated: dict[str, list[object]] = {}
    positional_args = _positional_args(cmd)
    positional_values: list[str] = []

    i = 0
    options_done = False
    while i < len(raw_args):
        token = raw_args[i]
        if (
            options_done
            or not token.startswith("-")
            or token == "-"
            or _NEGATIVE_NUMBER.match(token) is not None
        ):
            positional_values.append(token)
            i += 1
            continue
        if token == "--":
            options_done = True
            i += 1
            continue
        if token.startswith("--"):
            key, sep, value = token[2:].partition("=")
            matched = by_option.get(key)
            negated = by_negation.get(key) if matched is None else None
            if negated is not None:
                if sep:
                    return f"--{key} is a flag and takes no value"
                values[negated.name] = False
                i += 1
                continue
            if matched is None:
                return f"Unknown argument: --{key}"
        else:
            matched = by_short.get(token[1:])
            sep, value = "", ""
            if matched is None:
                return f"Unknown argument: {token}"
        if matched.is_flag:
            if sep:
                return f"{matched.option} is a flag and takes no value"
            values[matched.name] = True
            i += 1
            continue
        if not sep:
            i += 1
            if i >= len(raw_args):
                return f"Missing value for {matched.option}"
            value = raw_args[i]
        converted = _convert(matched, value)
        if converted.error:
            return converted.error
        if matched.repeated:
            repeated.setdefault(matched.name, []).append(converted.value)
        else:
            values[matched.name] = converted.value
        i += 1

    variadic = next((a for a in positional_args if a.repeated), None)
    scalars = [a for a in positional_args if not a.repeated]
    for idx, value in enumerate(positional_values):
        if idx < len(scalars):
            arg = scalars[idx]
            if arg.name in values:
                return f"{arg.option} is given both by position and as an option"
        elif variadic is not None:
            arg = variadic
        else:
            return "Too many positional arguments"
        converted = _convert(arg, value)
        if converted.error:
            return converted.error
        if arg.repeated:
            repeated.setdefault(arg.name, []).append(converted.value)
        else:
            values[arg.name] = converted.value

    # What the command line said, before defaults fill the rest: a
    # configured leaf overrides its file only when given -- and given as
    # ``none`` it overrides it with None.
    given = set(values) | set(repeated)
    for name, collected in repeated.items():
        owner = next(a for a in every if a.name == name)
        values[name] = owner.container(collected)
    for arg in every:
        if arg.name not in values:
            if arg.is_flag:
                # A tri-state flag not given is its default (None: "not
                # said"); a plain flag not given is off unless declared on.
                values[arg.name] = arg.default if arg.negatable else arg.default is True
            elif arg.required:
                if arg.positional_only:
                    return f"Missing argument {arg.metavar}"
                return f"Missing required argument: {arg.option}"
            else:
                # A repeated default is copied: a command that appends to its
                # list must not change the next invocation's default.
                values[arg.name] = (
                    arg.container(arg.default) if arg.repeated else arg.default
                )

    kwargs: dict[str, object] = {a.name: values[a.name] for a in cmd.args}
    by_class = {g.options: g for g in _path_groups(cmd.name) if g.options is not None}
    for param, options_class in cmd.group_params.items():
        group = by_class.get(options_class)
        if group is None:
            raise TypeError(
                f"command {cmd.name!r}: parameter {param} takes "
                f"{options_class.__name__}, which no group on its path declares "
                "as its options"
            )
        kwargs[param] = options_class(
            **{a.name: values[a.name] for a in group.option_args}
        )
    for param, cp in cmd.config_params.items():
        path = values[cp.how.file_option]
        overrides = {leaf: values[leaf] for leaf in cp.leaves if leaf in given}
        try:
            kwargs[param] = build_config(
                cp.cls, cp.how, str(path) if path else None, overrides
            )
        except CommandConfigError as exc:
            return str(exc)
        if sources is not None:
            sources[param] = config_sources(
                cp.cls, cp.how, str(path) if path else None, frozenset(overrides)
            )
    return kwargs


def _exit_code(exc: SystemExit) -> int:
    """The status a ``SystemExit`` asks for: its int, 0 for None, and 1 for a
    message (which is written to stderr, as the interpreter would)."""
    if exc.code is None:
        return 0
    if isinstance(exc.code, int):
        return exc.code
    sys.stderr.write(f"{exc.code}\n")
    return 1


@dataclass(frozen=True, slots=True)
class _Prepared:
    """A command and the arguments it is called with, parsed."""

    cmd: CommandDefinition
    kwargs: dict[str, object]
    #: Print the traceback of an unexpected failure (``--traceback``).
    traceback: bool = False


#: The framework's own flag: a command's unexpected failure is reported with
#: its traceback. Consumed before the command's arguments are parsed, as
#: ``--help`` is, so no command declares it.
TRACEBACK_FLAG = "--traceback"

#: The framework's flag on a command with a configured parameter: print the
#: configuration the run would use, as TOML (secrets masked), and exit 0.
PRINT_CONFIG_FLAG = "--print-config"


def _prepare(name: str, args: list[str]) -> _Prepared | CommandOutcome:
    """``args`` parsed for command ``name``, or how the run already ended:
    ``--help`` (0), or a usage error (2, the error on stderr)."""
    cmd = get_command(name)
    if cmd is None:
        sys.stderr.write(f"Error: Unknown command: {name}\n")
        return CommandOutcome(USAGE_ERROR)

    if "--help" in args:
        sys.stdout.write(format_help(cmd) + "\n")
        return CommandOutcome(0)

    end = args.index("--") if "--" in args else len(args)
    wants_traceback = TRACEBACK_FLAG in args[:end]
    if wants_traceback:
        args = [a for i, a in enumerate(args) if i >= end or a != TRACEBACK_FLAG]
    end = args.index("--") if "--" in args else len(args)
    print_config = bool(cmd.config_params) and PRINT_CONFIG_FLAG in args[:end]
    if print_config:
        args = [a for i, a in enumerate(args) if i >= end or a != PRINT_CONFIG_FLAG]
    sources: dict[str, dict[str, str]] = {}
    parsed = _parse_args(cmd, args, sources if print_config else None)
    if isinstance(parsed, str):
        sys.stderr.write(f"Error: {parsed}\n")
        sys.stderr.write(f"Run 'hyper {cmd.name} --help' for its options.\n")
        return CommandOutcome(USAGE_ERROR)
    if print_config:
        if cmd.print_config is not None:
            try:
                sys.stdout.write(cmd.print_config(parsed, sources))
            except CommandConfigError as exc:
                sys.stderr.write(f"Error: {exc}\n")
                return CommandOutcome(USAGE_ERROR)
            return CommandOutcome(0)
        for param, cp in cmd.config_params.items():
            sys.stdout.write(
                render_toml(parsed[param], table=cp.how.table, sources=sources[param])
            )
        return CommandOutcome(0)
    return _Prepared(
        cmd,
        parsed,
        traceback=wants_traceback
        or bool(get_setting("COMMAND_TRACEBACK"))
        or bool(get_setting("DEBUG")),
    )


def _returned(result: object) -> CommandOutcome:
    """A command that returns an int exits with it; anything else is 0."""
    if isinstance(result, int) and not isinstance(result, bool):
        return CommandOutcome(result)
    return CommandOutcome(0)


def _raised(
    cmd: CommandDefinition, exc: Exception, *, show_traceback: bool = False
) -> CommandOutcome:
    """A command that raised: the groups' ``on_error`` handlers first
    (innermost first), then the default report, exit 1 — with the traceback
    when the run asked for it (``--traceback``, ``COMMAND_TRACEBACK``, or
    ``DEBUG``)."""
    for group in reversed(_path_groups(cmd.name)):
        if group.on_error is None:
            continue
        try:
            group.on_error(exc)
        except SystemExit as handled:
            return CommandOutcome(_exit_code(handled), handled)
    sys.stderr.write(f"Command {cmd.name!r} failed: {exc}\n")
    if show_traceback:
        sys.stderr.write("".join(traceback.format_exception(exc)))
    else:
        sys.stderr.write(f"(run it again with {TRACEBACK_FLAG} for the traceback)\n")
    return CommandOutcome(1, exc)


async def _awaited(awaitable: Awaitable[object]) -> object:
    return await awaitable


def invoke(name: str, args: list[str]) -> CommandOutcome:
    """Parse ``args`` against command ``name``, call it, and say how it ended,
    from a thread with no running event loop -- what ``hyper`` does.

    An ``async def`` command runs on an event loop of its own
    (``asyncio.run``); a plain function is called as it is, with no loop
    running, so it may run one itself (``asyncio.run``) or install signal
    handlers on the main thread. A parse error is a usage error (exit 2, the
    error on stderr). A command that returns an int exits with it; one that
    raises ``SystemExit`` exits with its status; any other exception goes to
    the groups' ``on_error`` handlers, else is reported on stderr and exits 1.
    """
    prepared = _prepare(name, args)
    if isinstance(prepared, CommandOutcome):
        return prepared
    try:
        result = prepared.cmd.func(**prepared.kwargs)
        if inspect.isawaitable(result):
            result = asyncio.run(_awaited(result))
    except SystemExit as exc:
        return CommandOutcome(_exit_code(exc), exc)
    # blind-except: CLI command boundary — a failing command reports to stderr and returns exit code 1 rather than dumping a raw traceback
    except Exception as exc:
        return _raised(prepared.cmd, exc, show_traceback=prepared.traceback)
    return _returned(result)


async def execute_command(name: str, args: list[str]) -> CommandOutcome:
    """:func:`invoke` for a caller already on an event loop: an ``async def``
    command is awaited on that loop, and a plain function is called on it (so
    one that runs a loop of its own belongs to :func:`invoke`)."""
    prepared = _prepare(name, args)
    if isinstance(prepared, CommandOutcome):
        return prepared
    try:
        result = prepared.cmd.func(**prepared.kwargs)
        if inspect.isawaitable(result):
            result = await result
    except SystemExit as exc:
        return CommandOutcome(_exit_code(exc), exc)
    # blind-except: CLI command boundary — a failing command reports to stderr and returns exit code 1 rather than dumping a raw traceback
    except Exception as exc:
        return _raised(prepared.cmd, exc, show_traceback=prepared.traceback)
    return _returned(result)


async def run_command(name: str, args: list[str]) -> int:
    """Parse args, call the command function, and return an exit code.

    Returns 0 on success, 1 on error, 2 for a usage error; a command that
    returns an int (or raises ``SystemExit``) returns that exit code.
    """
    return (await execute_command(name, args)).exit_code


def dispatch(argv: list[str]) -> CommandOutcome:
    """Run ``hyper <argv>`` against the registry (with :func:`invoke`, so
    from a thread with no running event loop): the command the leading words
    name, or the listing of the group they name, or a usage error naming the
    words."""
    resolved = resolve_command(argv)
    if resolved is not None:
        cmd, args = resolved
        return invoke(cmd.name, args)
    words, _, rest = _split_leading(argv)
    listing = group_help(" ".join(words))
    if listing is not None and rest and rest[0] not in ("-h", "--help"):
        # An option before the command's words: options follow the verb
        # that reads them (a group declaring options aside), so this is a
        # usage error, never the group's listing with the option dropped.
        sys.stderr.write(
            f"Error: {rest[0]} is not an option of `hyper {' '.join(words)}`: "
            f"options follow the command (hyper {' '.join(words)} <command> "
            f"[OPTIONS]).\n"
        )
        sys.stderr.write(f"Run 'hyper {' '.join(words)}' for its commands.\n")
        return CommandOutcome(USAGE_ERROR)
    if listing is not None:
        sys.stdout.write(listing + "\n")
        return CommandOutcome(0)
    sys.stderr.write(f"Error: Unknown command: {' '.join(words)}\n")
    for size in range(len(words) - 1, 0, -1):
        prefix = " ".join(words[:size])
        if group_help(prefix) is not None:
            sys.stderr.write(f"Run 'hyper {prefix}' for its commands.\n")
            return CommandOutcome(USAGE_ERROR)
    for failure in _FAILED_MODULES:
        sys.stderr.write(
            f"command module {failure.module} failed to import: {failure.reason}\n"
        )
    available = sorted({c.name.split()[0] for c in list_commands()})
    if available:
        sys.stderr.write(f"Custom commands: {', '.join(available)}\n")
    else:
        sys.stderr.write(
            "No custom commands found. Register with @hyperdjango.commands.command "
            "and set HYPER_COMMANDS, add a top-level 'commands' module, or install "
            f"a package naming one in the {ENTRY_POINT_GROUP!r} entry points.\n"
        )
    sys.stderr.write("Run 'hyper --help' for the built-in commands.\n")
    return CommandOutcome(USAGE_ERROR)


def echo(message: str = "", *, err: bool = False) -> None:
    """Write ``message`` and a newline to stdout (``err=True``: stderr), with
    its ANSI colour codes removed unless the stream is a terminal, so a pipe,
    a file or a test capture reads plain text."""
    stream: TextIO = sys.stderr if err else sys.stdout
    text = message if stream.isatty() else _ANSI_SGR.sub("", message)
    stream.write(text + "\n")


def json_text(value: JSONValue) -> str:
    """``value`` as JSON text, written by the platform's one JSON writer.

    The writer the HTTP API answers with (``Response.json``), so a command's
    ``--json`` and the route reading the same row spell every value the same
    way: an instant as ISO 8601 (RFC 9557 with its zone), a Decimal, UUID or
    enum as its value, a non-finite float as a bare token. A value with no
    JSON form is refused by name (``TypeError``), never written as its
    ``str()`` -- the platform's round-trip rule, on an operator's
    machine-readable output as on the wire."""
    return fast_json_dumps(value).decode()


def echo_json(value: JSONValue) -> None:
    """Write ``value`` as one line of JSON to stdout: every command's ``--json``
    goes through here (:func:`json_text`). Gate:
    tests/test_cli_json_through_the_platform.py."""
    sys.stdout.write(json_text(value) + "\n")


@dataclass(frozen=True, slots=True)
class CommandModuleFailure:
    """A command module that was present but did not import: its path and
    why, which an unknown-command answer and ``hyper --help`` say instead of
    "no such command" (a module whose commands never registered)."""

    module: str
    reason: str


#: The command modules of this process that failed to import, in order.
#: Appended by the discovery functions only (one CLI process runs them once).
_FAILED_MODULES: list[CommandModuleFailure] = []


def command_module_failures() -> tuple[CommandModuleFailure, ...]:
    """Every command module discovery found present but could not import."""
    return tuple(_FAILED_MODULES)


def _note_failure(module: str, reason: str) -> None:
    """Record command module ``module``'s import failure, once per module."""
    if any(f.module == module for f in _FAILED_MODULES):
        return
    _FAILED_MODULES.append(CommandModuleFailure(module, reason))


def note_command_module_failure(
    module: str, exc: BaseException, *, hint: str = ""
) -> None:
    """Record that command module ``module`` failed to import with ``exc``
    (once per module), so a later "unknown command" names the cause
    (:func:`hyperdjango.entrypoints.import_failure_reason`); ``hint`` is said
    after it (where the module's settings were looked for)."""
    reason = import_failure_reason(module, exc)
    _note_failure(module, f"{reason} ({hint})" if hint else reason)


def import_command_module(
    module: str, *, absent_is_quiet: bool = False, hint: str = ""
) -> bool:
    """Import command module ``module``, registering its commands; whether it
    imported. A failure is recorded (:func:`command_module_failures`), never
    raised: one broken plugin must not stop ``hyper`` from running the rest.
    ``absent_is_quiet``: a module that is not there at all (the convention
    path ``commands`` in a project that has none) is not a failure -- one that
    IS there but whose own import is missing is. ``hint`` goes into a
    failure's reason."""
    try:
        importlib.import_module(module)
    except ModuleNotFoundError as exc:
        if absent_is_quiet and module_is_absent(module, exc):
            return False
        note_command_module_failure(module, exc, hint=hint)
        return False
    # blind-except: a command module's import runs arbitrary package code; whatever it raises is that module's failure, recorded and named, and the other commands still run
    except Exception as exc:
        note_command_module_failure(module, exc, hint=hint)
        return False
    return True


def discover_entry_point_commands(group: str | None = None) -> list[str]:
    """Import the platform's command group ``group`` names
    (:data:`PLATFORM_COMMAND_GROUPS`; every one when None, none when "") and
    every module the ``hyperdjango.commands`` entry-point group names
    (:func:`hyperdjango.entrypoints.discover_entry_points`), registering their
    commands. Returns the names newly registered; a module that fails to
    import is recorded (:func:`command_module_failures`)."""
    before = set(_command_registry.names())
    imported: set[str] = set()
    for word, platform_group in PLATFORM_COMMAND_GROUPS.items():
        if (group is None or group == word) and platform_group.module not in imported:
            imported.add(platform_group.module)
            import_command_module(platform_group.module)
    for failure in discover_entry_points(ENTRY_POINT_GROUP):
        _note_failure(failure.module or failure.entry_point, failure.error)
    return sorted(set(_command_registry.names()) - before)


def discover_commands(module_paths: list[str]) -> list[str]:
    """Import each module path, triggering @command decorators.

    Returns list of command names that were discovered (newly registered).
    """
    before = set(_command_registry.names())
    for path in module_paths:
        importlib.import_module(path)
    after = set(_command_registry.names())
    return sorted(after - before)
