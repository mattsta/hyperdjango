# Custom Management Commands

Register and run custom CLI commands with the `@command` decorator. Replaces
Django's management command system.

---

## Overview

Define async or sync functions as management commands with automatic argument
parsing from type annotations. Commands are registered in a global registry
and can be invoked via the `hyper` CLI or programmatically.

```python
from hyperdjango.commands import command, run_command, discover_commands
```

---

## Defining Commands

Use the `@command` decorator on any function. Arguments are inferred from the
function signature's type annotations and default values.

```python
from hyperdjango.commands import command


@command(name="seed", help="Seed the database with test data")
async def seed_command(count: int = 100, verbose: bool = False):
    if verbose:
        print(f"Seeding {count} records...")
    # ... seed logic ...
    print(f"Created {count} records.")


@command(help="Clear expired sessions")
async def cleanup():
    # ... cleanup logic ...
    print("Done.")
```

### Decorator Parameters

| Parameter | Type          | Default       | Description                 |
| --------- | ------------- | ------------- | --------------------------- |
| `name`    | `str \| None` | function name | Command name for CLI        |
| `help`    | `str`         | `""`          | Help text shown in `--help` |

If `name` is not provided, the function name is used as the command name.

### Sync and Async

Both sync and async functions are supported. Async functions are awaited
automatically when invoked via `run_command()`.

```python
@command(name="sync-task", help="A synchronous command")
def my_sync_command(value: str = "default"):
    print(f"Value: {value}")
```

---

## Argument Types

Arguments are parsed from the function signature. Supported types:

| Type    | CLI Syntax                   | Example                                |
| ------- | ---------------------------- | -------------------------------------- |
| `int`   | `--count 50` or `--count=50` | `async def cmd(count: int = 10)`       |
| `str`   | `--name Alice`               | `async def cmd(name: str = "")`        |
| `float` | `--rate 0.5`                 | `async def cmd(rate: float = 1.0)`     |
| `bool`  | `--verbose` (flag)           | `async def cmd(verbose: bool = False)` |

### Boolean Flags

`bool` arguments are treated as flags. They default to `False` and are set to
`True` when the flag is present:

```python
@command(name="reindex", help="Rebuild the search index")
async def reindex(dry_run: bool = False, verbose: bool = False):
    if dry_run:
        print("Dry run mode")
```

```bash
hyper reindex --dry-run --verbose
```

### Required Arguments

Arguments without a default value are required:

```python
@command(name="greet", help="Greet a user")
async def greet(name: str):
    print(f"Hello, {name}!")
```

```bash
hyper greet --name Alice    # works
hyper greet                 # Error: Missing required argument: --name
```

### Positional Arguments

Non-flag arguments can also be passed positionally, in the order the
function declares them — the ones with no default first, then the defaulted
ones (see `Argument` below for positional-only and variadic arguments):

```bash
hyper greet Alice           # same as --name Alice
```

A flag (`bool`) and a repeated option (`list[T]`) are never positional. When
the command declares a variadic `Argument` (one that collects every
positional value left), a defaulted parameter is an option only: the
variadic owns every value past the required ones. A parameter given both by
position and as an option is refused by name (`--timeout is given both by
position and as an option`), and a value past every positional parameter is
`Too many positional arguments`; both are usage errors (exit 2).

### Default Values

```python
@command(name="fetch", help="Fetch data")
async def fetch(url: str, timeout: int = 30, retries: int = 3): ...
```

```bash
hyper fetch --url https://example.com              # timeout=30, retries=3
hyper fetch --url https://example.com --timeout 60  # timeout=60, retries=3
hyper fetch https://example.com 60                 # the same, by position
hyper fetch https://example.com 60 --timeout 5     # Error: --timeout is given both ... (exit 2)
```

---

## Running Commands

### Via CLI

Commands are available through the `hyper` CLI:

```bash
hyper seed --count 50 --verbose
hyper cleanup
hyper greet --name Alice
```

Built-in `--help` support:

```bash
hyper seed --help
# Usage: hyper seed [OPTIONS]
#
#   Seed the database with test data
#
# Options:
#   --count <int>  (default: 100)
#   --verbose
```

### Programmatically

```python
from hyperdjango.commands import run_command

exit_code = await run_command("seed", ["--count=50", "--verbose"])
# exit_code: 0 on success, 1 on error, 2 on a usage error (see Exit codes below)
```

---

## Command Registry

### Names the built-in CLI owns

`hyper` parses its built-in verbs (`migrate`, `setup`, `service`, …) with its
own parser and hands any other first word to this registry. A command or group
whose first word is a built-in could therefore never run, so registering one
is refused by name: `@command(name="migrate")` and
`command_group("migrate")` raise `ValueError` naming `hyper migrate`. The
built-in verbs are declared once, in `hyperdjango.cliflags.BUILTIN_COMMANDS`;
the built-in parser refuses to build when its verbs and that set differ.
`tests/test_cli_builtins_declared.py` holds both, and holds the built-in
parser's `add_parser` sites to an allowlist that only shrinks: a built-in
moves onto `@command` (`hyper orgs` and `hyper idempotency` did, as
`hyperdjango.orgs.commands` and `hyperdjango.idempotency.commands`), none is
added beside it.

A group's listing (`hyper orgs`) is printed for its words alone or with
`--help`; an option between the group's words and a command (`hyper orgs
--actor admin list`) is a usage error (exit 2) unless the group declares that
option, never the listing with the option dropped.

### Thread-Safe Registry

The command registry is protected by a `threading.Lock` for safe use under Python
3.15t free-threading (GIL disabled). Multiple threads can register and discover
commands concurrently without data races:

- `@command` decorator registration acquires the lock before writing to the registry.
- `list_commands()`, `get_command()`, and `discover_commands()` read from the
  registry safely.

This is relevant for applications that register commands from multiple threads
at startup, or that use `discover_commands()` concurrently with command execution.

### Listing commands

```python
from hyperdjango.commands import list_commands

for cmd in list_commands():
    print(f"{cmd.name}: {cmd.help}")
```

### Looking up a command

```python
from hyperdjango.commands import get_command

cmd = get_command("seed")
if cmd is not None:
    print(cmd.name, cmd.help)
    for arg in cmd.args:
        print(f"  --{arg.name} ({arg.type.__name__})")
```

### Help text generation

```python
from hyperdjango.commands import format_help, get_command

cmd = get_command("seed")
print(format_help(cmd))
```

---

## Command Discovery

Import modules to trigger `@command` decorator registration:

```python
from hyperdjango.commands import discover_commands

new_commands = discover_commands(["myapp.commands", "myapp.tasks"])
print(new_commands)  # ["seed", "cleanup"]
```

This imports each module path with `importlib.import_module()`, which causes
any `@command`-decorated functions in those modules to be registered.

Returns a sorted list of newly discovered command names.

### Plugin commands (entry points)

An installed package names its command modules in the `hyperdjango.commands`
entry-point group. `hyper` imports each one, registering its commands, the same
way `hyper doctor` discovers plugin checks:

```toml
[project.entry-points."hyperdjango.commands"]
myplugin = "myplugin.commands"
```

The platform's own command groups outside the built-in CLI (`hyper --help`
lists them, and [the command reference](cli.md#command-groups) every
command of each) are imported by the same discovery but named in
`hyperdjango.commands.PLATFORM_COMMAND_GROUPS` -- each a
`PlatformCommandGroup(module, help)`, whose help line `hyper --help` prints
without importing the module --
never looked up through distribution metadata (a stale `*.egg-info` earlier on
the path once hid them), and only for a command line that names the group (or
when every command is listed). The job engine is the working example:
`hyperdjango.jobs.commands` registers the whole `hyper jobs …` tree — the
worker fleet, the scheduler, the monitor, the operator verbs and the
benchmarks — under one group whose options (`-c/--config`, `--database`)
every command takes and whose `on_error` answers a missing schema for all of
them; `uv run hyper jobs` lists the tree. The doctor's equivalent is
`hyperdjango.doctor.PLATFORM_CHECK_MODULES` (`hyperdjango.jobs.doctor`, the
`jobs` category), imported when a run names the category or when the
process already uses the engine (its models are loaded) — so `hyper doctor`
of an application without jobs runs no job checks and judges no job schema.

---

## Command Groups

A command's name may be a path of words. `hyper` runs the longest registered
path that the leading words name, and passes the rest as its arguments:

```python
from typing import Annotated, Literal

from hyperdjango.commands import command, command_group

command_group("batch", help="Inspect and operate on batch jobs.")


@command(name="batch list", help="List batch jobs.")
def batch_list(
    state: Literal["queued", "running", "finished"] = "queued",
    queue: Annotated[list[str], "a queue to include (repeatable)"] = [],
    max_depth: int = 100,
    limit: int | None = None,
) -> int:
    ...
    return 0  # the exit code
```

```bash
hyper batch list --state running --queue a --queue b --max-depth 50
hyper batch           # lists the group's commands under its help
```

| Annotation                 | On the command line                                                    |
| -------------------------- | ---------------------------------------------------------------------- |
| `max_depth: int = 100`     | `--max-depth 50` or `--max_depth=50`                                   |
| `queue: list[str] = []`    | repeatable: `--queue a --queue b` gives `["a", "b"]`                   |
| `state: Literal["a", "b"]` | one of the choices; any other value is refused, naming them            |
| `limit: int \| None = None` | optional; absent is `None`                                            |
| `Annotated[T, "help"]`     | `T`, with the text shown in `--help`                                   |
| `verbose: bool = False`    | a flag: `--verbose` (a flag given a value is refused)                  |

A command that returns an `int` exits with it. A name that is not words
separated by single spaces is refused. `scripts/test_command_groups.py` holds
all of this.

### Help, exit codes and positional arguments

`help=` defaults to the function's docstring; the group listing shows its first
line, `--help` all of it.

| Exit | When                                                                                      |
| ---- | ----------------------------------------------------------------------------------------- |
| 0    | the command returned (or returned 0)                                                      |
| `n`  | the command returned the int `n`, or raised `SystemExit(n)` (`sys.exit(n)` inside it)     |
| 1    | the command raised any other exception (reported on stderr)                               |
| 2    | a usage error: unknown command or option, a value not its type or range, a missing value  |

An unexpected exception is reported as one line, `Command '…' failed: <error>`,
with a hint to run it again with `--traceback`. `--traceback` (anywhere before
`--`, consumed by the framework as `--help` is, so no command declares it)
prints the exception's traceback after that line; so does every run with the
`COMMAND_TRACEBACK` setting (`HYPER_COMMAND_TRACEBACK=1`) or `DEBUG` on.

A non-flag parameter is positional (and may also be given as `--name`) —
with a default too, unless the command has a variadic `Argument`; one marked
`Argument` is positional only:

```python
from typing import Annotated

from hyperdjango.commands import Argument, Option, command


@command(name="batch retry")
def batch_retry(
    job_ids: Annotated[list[int], Argument("the jobs to retry")],
    verbose: Annotated[bool, Option("say each one", short="v")] = False,
) -> int:
    """Retry crashed jobs."""
    ...
```

```bash
hyper batch retry 7 8 9 -v
hyper batch retry           # Error: Missing argument JOB_IDS...   (exit 2)
```

| Annotation                                   | On the command line                                                          |
| -------------------------------------------- | ---------------------------------------------------------------------------- |
| `Annotated[list[int], Argument()]`           | every positional value left; at least one unless it has a default            |
| `Annotated[str \| None, Argument()] = None`   | an optional positional value                                                 |
| `Annotated[int, Option(short="l")]`          | `-l 5` as well as `--limit 5`                                                |
| `Annotated[str, Option(aliases=("colour",))]` | `--colour red` as well as `--color red` (help lists both)                |
| `Annotated[bool, Option(name="json")]`       | the parameter `output_json` spelled `--json`                                 |
| `Annotated[int, Option(ge=1, le=100)]`       | a value outside the range is a usage error naming the bound                  |
| `queue: tuple[str, ...] = ("default",)`      | repeatable; given no times it is the default, as the annotated container     |
| `lanes: bool \| None = None`                  | tri-state: `--lanes` True, `--no-lanes` False, neither None ("not said")     |
| `warmup: bool = True`                        | on unless `--no-warmup` turns it off                                         |
A negative number (`-3`) is a value, never an option; `--` ends the options.
A spelling that two arguments share — a parameter named like a group option,
a short alias used twice — is refused when the command is declared.

### Group options

A group may declare options every command under it accepts — a deployment's
config file, a database URL. They are a dataclass; each field is an option,
annotated as a parameter is, and each needs a default. They are accepted
between the group's words and the command's, or after the command's. A command
receives them as one instance through a parameter annotated with the class:

```python
from dataclasses import dataclass
from typing import Annotated

from hyperdjango.commands import Option, command, command_group


@dataclass(frozen=True, slots=True)
class BatchOptions:
    config: Annotated[str | None, Option("config file path", short="c")] = None
    database_url: Annotated[str | None, "PostgreSQL URL"] = None


command_group("batch", help="Inspect and operate on batch jobs.", options=BatchOptions)


@command(name="batch inspect")
async def batch_inspect(options: BatchOptions, job_id: int) -> int:
    """Show a job."""
    ...
```

```bash
hyper batch -c prod.toml --database "$URL" inspect 42
hyper batch inspect 42 -c prod.toml           # the same
```

`--help` lists them under `Options of batch:`, and so does `hyper batch`.
A field left `None` reads "not given", which is how a command tells a default
from a value the operator typed.

### Group error handler

`command_group(name, on_error=handler)` hands every exception a command under
the group raises to `handler(exc)` (innermost group first). The handler ends
the command by raising `SystemExit(status)` after writing what the operator
should read, or returns to leave the default report (`Command '…' failed: …`,
exit 1). It is one place a group turns its domain's errors into answers — a
missing table into "run `hyper setup`" — that a command added later cannot
forget to opt into.

### Configuration: one dataclass for the file, the environment and the flags

A command whose options are a deployment's configuration declares them ONCE,
as a dataclass, and takes it through a parameter annotated
`Annotated[Config, Configured(...)]` (`hyperdjango.command_config`). The
framework builds that parameter from four sources, lowest first:

```
the dataclass defaults  <  the --config file  <  PREFIX_* variables  <  flags
```

```python
from dataclasses import dataclass, field
from typing import Annotated

from hyperdjango.command_config import Configured
from hyperdjango.commands import command


@dataclass(frozen=True, slots=True)
class Pool:
    size: Annotated[int, "connections per worker"] = 4


@dataclass(frozen=True, slots=True)
class WorkerSettings:
    queue: Annotated[tuple[str, ...], "queues to staff"] = ("default",)
    poll_interval_seconds: Annotated[float, "seconds between polls"] = 5.0
    pool: Pool = field(default_factory=Pool)


@command(name="app worker")
def worker(
    settings: Annotated[WorkerSettings, Configured(env_prefix="APP_WORKER")],
): ...
```

```console
$ hyper app worker --config app.toml --queue mail --pool.size 8
$ APP_WORKER_POLL_INTERVAL_SECONDS=1 hyper app worker --config app.toml
$ hyper app worker --config app.toml --print-config
queue = ["mail"]  # app.toml [worker]
poll_interval_seconds = 5.0  # default

[pool]
size = 8  # app.toml [worker]
```

- Every leaf field is a flag spelled by its dotted path (`--pool.size`),
  typed, bounded and documented as a command parameter is (`Annotated[T,
  "help"]`, `Option(...)`); a tuple field is a repeated flag, a bool field
  `--x` / `--no-x`. An unsaid flag overrides nothing.
- A variable spells a value as the file does: a scalar plainly, a tuple or
  frozenset field as one TOML array (`APP_WORKER_QUEUE='["mail", "sms"]'`).
- The file is TOML, read by the platform's strict loader
  (`hyperdjango.site_config.config_from_table`): an unknown key is refused
  naming the near miss, a value of the wrong type naming the key, a nested
  dataclass is a table, a tuple of them an array of tables. Every refusal is
  a usage error (exit 2).
- `Configured(table="worker")` reads one table of a shared file, so one
  `app.toml` carries every command's settings.
- The variables are the prefix, an underscore and the field's name in
  capitals (APP_WORKER_POLL_INTERVAL_SECONDS, as above), and for a nested field the section
  between them (APP_WORKER_POOL_SIZE); scalars only, read by the strict
  number and bool parsers.
- A `${NAME}` in a string value of the file is the environment variable
  `NAME`'s value (`token = "${APP_TOKEN}"`, or part of a value); a variable
  that is not set is a usage error naming it — never an empty string — and
  `$${` is a literal `${` (the same rule as every config file the platform
  loads; see [site-config.md](site-config.md#environment-references-in-the-file)).
- `--print-config` prints the configuration the run would use, as TOML that
  reads back as the same values (a `SecretField` masked), each key followed by
  its source as a comment — the flag, the variable, the file or `default` —
  and exits 0. A command that has more to say (what an unset key resolves to,
  the deployment around it) declares its own printer:
  `@command(name=..., print_config=fn)`, `fn(parsed_arguments, sources)`
  returning the text. `--help` lists `--print-config` with the flags.
- The file comes from the option `Configured.file_option` names (`config`):
  the group's option of that name when the group declares one, else an option
  added to the command.

`--help` lists the configuration's flags under their own heading, with the
precedence.

### Output and prompts

`echo(message, err=False)` writes a line to stdout (or stderr) and removes ANSI
colour codes unless the stream is a terminal, so a pipe, a file or a test reads
plain text. `confirm(question, default=False)` asks on stdout and reads stdin:
`y`/`yes`, `n`/`no`, blank is the default, anything else asks again, and at end
of input the answer is the default — a run with no one to answer never takes
the destructive branch.

### Testing commands

`hyperdjango.testkit.invoke_command(argv, input=None)` runs `hyper <argv>`
in-process — the dispatcher on exactly those words — and returns a
`CommandRun`: `exit_code`, `stdout`, `stderr`, `output` (both interleaved, as a
terminal shows them) and `exception` (what ended the command, `SystemExit`
included). `input` is what stdin reads. Call it from a thread with no running
event loop (`await asyncio.to_thread(invoke_command, argv)` in an async test).
A test about the real process — signals, children, the installed script — runs
the `hyper` script instead.

```python
from hyperdjango.testkit import invoke_command

run = invoke_command(["batch", "retry", "7"], input="n\n")
assert run.exit_code == 0 and "Cancelled" in run.output
```

`accepted_options(cmd)` is every long spelling a command accepts (its own, its
groups', `Option(name=)` and `--no-` forms, `help`); the docs gate
(`scripts/test_docs_examples_execute.py`) grades a documented
`hyper <plugin words> --flag` against it.

`dispatch(argv)` (returns a `CommandOutcome(exit_code, exception)`) is what
`hyper` and `invoke_command` both run, from a thread with no running event
loop: an `async def` command runs on a loop of its own (`asyncio.run`), and a
plain function is called with none running, so it may run one itself or
install signal handlers (a worker launcher, a doctor whose checks call
`asyncio.run`). `invoke(name, args)` is that for one command by its full name.
`await execute_command(name, args)` and `await run_command(name, args)` (the
exit code only) are the same for a caller already on a loop.

---

## Data Structures

### ArgDefinition

```python
from hyperdjango.commands import ArgDefinition

arg = ArgDefinition(
    name="count",
    type=int,
    default=100,
    help="Number of records to create",
    required=False,
    is_flag=False,
)
```

### CommandDefinition

```python
from hyperdjango.commands import CommandDefinition

cmd = CommandDefinition(
    name="seed",
    help="Seed the database",
    func=seed_command,
    args=[...],
)
```

---

## Django Migration Guide

| Django                             | HyperDjango                        |
| ---------------------------------- | ---------------------------------- |
| `BaseCommand` subclass             | `@command` decorator               |
| `add_arguments(parser)`            | Type annotations + defaults        |
| `handle(self, **options)`          | Function body                      |
| `management/commands/mycommand.py` | Any module + `discover_commands()` |
| `manage.py mycommand`              | `hyper mycommand`                  |
| `call_command("name", **kwargs)`   | `await run_command("name", args)`  |

## Destructive verbs ask one way

A verb that deletes, or takes something out of service, is declared
`@command(..., destructive=True)`, takes `yes: YesFlag = False` (`-y/--yes`)
and asks through `hyperdjango.cliflags.confirm_destructive(question, yes=yes)`
before it changes anything. A verb with a preview takes `--dry-run`, which
changes nothing and needs no answer.

```python
from hyperdjango.cliflags import confirm_destructive
from hyperdjango.commands import YesFlag, command, echo


@command(name="reports purge", destructive=True)
def reports_purge(yes: YesFlag = False) -> None:
    """Delete every stored report."""
    if not confirm_destructive("Delete every stored report?", yes=yes):
        echo("Cancelled")
        return
    ...
```

On a terminal it asks (`y` goes ahead; an empty answer or `n` does not, and
nothing changes). With no terminal and no `--yes` there is nobody to answer:
the verb is refused by name, exit 2 -- a script that meant it passes `--yes`,
one that did not learns it did nothing. The registry refuses a destructive
command without `YesFlag`, and a `YesFlag` on a command that is not
destructive. `hyper idempotency purge` and the `hyper orgs` verbs that delete
or take an organization out of service (`purge-*`, `deactivate`, `suspend`,
`schedule-deletion`, `members remove`) are such commands. The argparse verbs
(`hyper setup --drop`, `hyper service uninstall`) declare the flag with
`cliflags.add_yes_flag` and ask the same way;
`tests/test_destructive_verbs_confirm_one_way.py` holds both.
