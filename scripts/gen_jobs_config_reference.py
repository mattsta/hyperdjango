"""Render the job engine's configuration reference from its declarations.

The engine's knobs are declared in four kinds of place: the platform settings
it registers (``JOB_ENGINE_*`` in ``hyperdjango.conf.SETTING_DEFINITIONS``,
environment ``HYPER_JOB_ENGINE_*``), the top-level keys of ``jobs.toml``
(:class:`hyperdjango.jobs.config.JobsConfig`, environment ``JOBS_<KEY>``), a
daemon's table -- ``[worker]``, ``[monitor]``, ``[scheduler]``
(:data:`~hyperdjango.jobs.config.COMMAND_TABLES`; environment
``JOBS_<TABLE>_<FIELD>`` and a flag of the same name, one
``hyperdjango.command_config.Configured`` declaration each) -- and an
application's :class:`~hyperdjango.jobs.queue.JobQueue`. A hand-kept table of them drifted
(one omitted ``JOBS_WORKERS``, another gave ``--priority-ceiling`` a default it
does not have), so the reference is generated between HTML comment markers in
``docs/jobs-configuration.md`` and
``tests/test_jobs_config_reference_is_generated.py`` fails when the page and
the code disagree.

Descriptions come from the declarations: a setting's ``description``, a
flag's ``Option(help=...)``, and a dataclass field's ``#:`` comment. A field
with neither is refused here, so a new knob cannot ship undocumented.

Usage:
    uv run python scripts/gen_jobs_config_reference.py            # print the reference
    uv run python scripts/gen_jobs_config_reference.py --write    # rewrite the page
    uv run python scripts/gen_jobs_config_reference.py --check    # exit 1 if stale
"""

from __future__ import annotations

import argparse
import ast
import inspect
import re
import sys
import textwrap
import types
import typing
from collections.abc import Callable
from dataclasses import MISSING, Field, dataclass, fields
from pathlib import Path
from typing import Literal, Union, get_args, get_origin

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from hyperdjango import conf  # noqa: E402
from hyperdjango.commands import Option  # noqa: E402
from hyperdjango.jobs.config import (  # noqa: E402
    COMMAND_TABLES,
    ENV_PREFIX,
    KNOWN_TOP_LEVEL_KEYS,
    JobsConfig,
    MonitorSettings,
)
from hyperdjango.jobs.db import JOB_ENGINE_SETTING_PREFIX  # noqa: E402
from hyperdjango.jobs.monitor import MonitorPolicy  # noqa: E402
from hyperdjango.jobs.queue import JobQueue  # noqa: E402

DOC_PATH = REPO_ROOT / "docs" / "jobs-configuration.md"
BEGIN = "<!-- BEGIN generated jobs configuration reference -->"
END = "<!-- END generated jobs configuration reference -->"

#: The prefix of the engine's platform settings in the registry.
SETTING_PREFIX = JOB_ENGINE_SETTING_PREFIX
#: JobQueue fields that are not configuration (built in ``__post_init__``).
_NOT_CONFIGURATION = frozenset({"client"})
#: JobsConfig fields that are tables of jobs.toml, documented on their own.
_TABLES = frozenset({"db_params", *COMMAND_TABLES})


class Undocumented(SystemExit):
    """A knob with no description: its declaration owes one."""


@dataclass(frozen=True, slots=True)
class Knob:
    """One configurable value, as a row."""

    cells: tuple[str, ...]

    def render(self) -> str:
        return "| " + " | ".join(self.cells) + " |"


def _cell(text: str) -> str:
    """Table-safe text: one line, pipes escaped."""
    return " ".join(text.split()).replace("|", "\\|")


def _literal(value: object) -> str:
    if value is None:
        return "`none`"
    if isinstance(value, bool):
        return f"`{str(value).lower()}`"
    if isinstance(value, str):
        return '`""`' if value == "" else f"`{value}`"
    if isinstance(value, tuple):
        return "`[]`" if not value else f"`{list(value)!r}`".replace("'", '"')
    if isinstance(value, float) and value.is_integer():
        return f"`{value:g}`"
    return f"`{value!r}`"


def _type_name(annotation: object) -> str:
    """How a reader writes a value of ``annotation``."""
    origin = get_origin(annotation)
    if origin is Literal:
        return " · ".join(f"`{choice}`" for choice in get_args(annotation))
    if origin in (Union, types.UnionType):
        members = [a for a in get_args(annotation) if a is not type(None)]
        names = " or ".join(_type_name(member) for member in members)
        return f"{names} or `none`" if type(None) in get_args(annotation) else names
    if origin is tuple:
        return f"list of {_type_name(get_args(annotation)[0])}"
    return {
        int: "integer",
        float: "number",
        str: "string",
        bool: "boolean",
    }.get(
        annotation,
        f"`{annotation.__name__ if isinstance(annotation, type) else annotation}`",
    )


def field_values(instance: object) -> dict[str, object]:
    """Each dataclass field of ``instance`` -> its value. getattr because the
    names come from ``dataclasses.fields`` at run time: this walks every
    field of three classes, so no field can be named in the source here."""
    return {f.name: getattr(instance, f.name) for f in fields(instance)}


def attribute_comments(cls: type) -> dict[str, str]:
    """Each field of ``cls`` -> the ``#:`` comment written above it."""
    lines, _ = inspect.getsourcelines(cls)
    source = textwrap.dedent("".join(lines))
    body_lines = source.splitlines()
    tree = ast.parse(source)
    class_node = tree.body[0]
    assert isinstance(class_node, ast.ClassDef)
    comments: dict[str, str] = {}
    for node in class_node.body:
        if not (isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name)):
            continue
        collected: list[str] = []
        index = node.lineno - 2
        while index >= 0 and body_lines[index].strip().startswith("#:"):
            collected.insert(0, body_lines[index].strip()[2:].strip())
            index -= 1
        if collected:
            comments[node.target.id] = " ".join(collected)
    return comments


#: A Sphinx role in a ``#:`` comment: ``:class:`~a.b.C``` or ``:meth:`x```.
_ROLE = re.compile(r":(?:class|meth|func|mod|attr):`~?([^`]+)`")


def _rst_role(match: re.Match[str]) -> str:
    target = match.group(1)
    short = target.rsplit(".", 1)[-1] if match.group(0).count("~") else target
    return f"`{short}()`" if match.group(0).startswith(":meth:") else f"`{short}`"


def _rst_to_md(text: str) -> str:
    """Docstring markup as Markdown: ````x```` as ```x```, a role as its name."""
    return _ROLE.sub(_rst_role, text.replace("``", "`"))


def option_help(command: Callable[..., object]) -> dict[str, tuple[Option, object]]:
    """Each flag parameter of ``command`` -> its Option and its default."""
    hints = typing.get_type_hints(command, include_extras=True)
    signature = inspect.signature(command)
    found: dict[str, tuple[Option, object]] = {}
    for name, parameter in signature.parameters.items():
        hint = hints.get(name)
        if get_origin(hint) is not typing.Annotated:
            continue
        for meta in hint.__metadata__:
            if isinstance(meta, Option):
                found[name] = (meta, parameter.default)
    return found


def _flag(name: str, annotation: object) -> str:
    spelled = name.replace("_", "-")
    return (
        f"`--{spelled}` / `--no-{spelled}`" if annotation is bool else f"`--{spelled}`"
    )


def _described(where: str, name: str, text: str) -> str:
    if not text:
        raise Undocumented(
            f"{where}.{name} has no description: give it a #: comment (a field) "
            "or Option(help=...) (a flag)"
        )
    return _cell(_rst_to_md(text))


def setting_rows() -> list[Knob]:
    rows: list[Knob] = []
    for name in sorted(conf.SETTING_DEFINITIONS):
        if not name.startswith(SETTING_PREFIX):
            continue
        defn = conf.SETTING_DEFINITIONS[name]
        bounds = (
            f"{defn.min_value:g} – {defn.max_value:g}"
            if defn.min_value is not None and defn.max_value is not None
            else "—"
        )
        rows.append(
            Knob(
                (
                    f"`{name}`",
                    f"`HYPER_{name}`",
                    _type_name(defn.type),
                    "unset (the platform's database)"
                    if name == "JOB_ENGINE_DATABASE_URL"
                    else _literal(defn.default),
                    bounds,
                    _described("SETTING_DEFINITIONS", name, defn.description),
                )
            )
        )
    return rows


def top_level_rows() -> list[Knob]:
    comments = attribute_comments(JobsConfig)
    hints = typing.get_type_hints(JobsConfig)
    defaults = field_values(JobsConfig())
    rows: list[Knob] = []
    for f in fields(JobsConfig):
        # The two tables have sections of their own; a SiteConfig branding
        # field is refused in a jobs.toml, so it is no key.
        if f.name not in KNOWN_TOP_LEVEL_KEYS or f.name in _TABLES:
            continue
        rows.append(
            Knob(
                (
                    f"`{f.name}`",
                    f"`{ENV_PREFIX}_{f.name.upper()}`",
                    _type_name(hints[f.name]),
                    _literal(defaults[f.name]),
                    _described("JobsConfig", f.name, comments.get(f.name, "")),
                )
            )
        )
    return rows


def table_rows(table: str) -> list[Knob]:
    """The rows of one daemon's ``[table]``: each field is a key, a
    ``JOBS_<TABLE>_<FIELD>`` variable and a flag (``Configured``)."""
    cls = COMMAND_TABLES[table]
    hints = typing.get_type_hints(cls, include_extras=True)
    plain = typing.get_type_hints(cls)
    settings = cls()
    defaults = field_values(settings)
    # dynamic-attr: a command table may say what an unset key resolves to
    # (WorkerSettings, SchedulerSettings); MonitorSettings has no unset key.
    explain = getattr(settings, "unset_effective", None)
    unset = explain(JobsConfig()) if explain is not None else {}
    rows: list[Knob] = []
    for f in fields(cls):
        option = next(m for m in hints[f.name].__metadata__ if isinstance(m, Option))
        default = (
            f"unset: {unset[f.name][1]}"
            if f.name in unset
            else _literal(defaults[f.name])
        )
        rows.append(
            Knob(
                (
                    f"`{f.name}`",
                    f"`{ENV_PREFIX}_{table.upper()}_{f.name.upper()}`",
                    _flag(f.name, plain[f.name]),
                    _type_name(plain[f.name]),
                    _cell(default),
                    _described(cls.__name__, f.name, option.help),
                )
            )
        )
    return rows


def disagreements() -> list[str]:
    """Where an embedded queue's default monitor policy and the ``[monitor]``
    table's defaults differ (they are derived from it; this holds that)."""
    table = field_values(MonitorSettings())
    policy = field_values(MonitorPolicy())
    return [
        f"MonitorPolicy.{name} defaults to {policy[name]!r} but [monitor] "
        f"{name} to {table[name]!r}: an embedded monitor and a dedicated one "
        "would sweep differently"
        for name in policy
        if name in table and policy[name] != table[name]
    ]


def _field_default(f: Field[object]) -> str:
    if f.default is not MISSING:
        return _literal(f.default)
    if f.default_factory is not MISSING:
        return f"`{f.default_factory.__name__}()`"
    return "required"


def queue_rows() -> list[Knob]:
    comments = attribute_comments(JobQueue)
    hints = typing.get_type_hints(JobQueue)
    rows: list[Knob] = []
    for f in fields(JobQueue):
        if not f.init or f.name in _NOT_CONFIGURATION:
            continue
        rows.append(
            Knob(
                (
                    f"`{f.name}`",
                    _type_name(hints[f.name]),
                    _field_default(f),
                    _described("JobQueue", f.name, comments.get(f.name, "")),
                )
            )
        )
    return rows


def _table(header: tuple[str, ...], rows: list[Knob]) -> list[str]:
    return [
        "| " + " | ".join(header) + " |",
        "| " + " | ".join("-" * len(h) for h in header) + " |",
        *(row.render() for row in rows),
    ]


def render_reference() -> str:
    lines = [
        BEGIN,
        "<!-- regenerate: uv run python scripts/gen_jobs_config_reference.py --write -->",
        "",
        "### Platform settings",
        "",
        "Read by every process on the jobs database -- an application's queues,",
        "`hyper jobs` commands, the front -- through the platform's settings tiers:",
        "the environment variable `HYPER_<NAME>`, a Django setting, `.env`, the",
        "default. Never from `jobs.toml`: the settings are `JOB_ENGINE_*` and the",
        "file's variables `JOBS_*`, so no name is in both.",
        "",
        *_table(
            ("Setting", "Environment", "Type", "Default", "Range", "What it decides"),
            setting_rows(),
        ),
        "",
        "### `jobs.toml` top-level keys",
        "",
        "Every top-level key comes before the first `[table]` header. The",
        "variable `JOBS_<KEY>` overrides the file; an explicit flag overrides both.",
        "",
        *_table(
            ("Key", "Environment", "Type", "Default", "What it decides"),
            top_level_rows(),
        ),
        "",
        "`[db_params]` is a table of libpq connection parameters merged into the",
        "jobs database's URL (see [PostgreSQL: connection URL",
        "parameters](connecting.md#the-connection-url)); it has no variable.",
        "",
        "### `[worker]`: what `hyper jobs worker` runs",
        "",
        "Flags over `JOBS_WORKER_<FIELD>` over the file over the default; a list",
        'is a TOML array in the variable (`JOBS_WORKER_QUEUE=\'["a", "b"]\'`).',
        "`hyper jobs worker --print-config` prints what a run would use and where",
        "each value came from. An embedded queue builds its own settings from",
        "`JobQueue` (below) and reads one key of this table: `workers`, its",
        "count when it is given none.",
        "",
        *_table(
            ("Key", "Environment", "Flag", "Type", "Default", "What it decides"),
            table_rows("worker"),
        ),
        "",
        "### `[monitor]`: what `hyper jobs monitor` sweeps by",
        "",
        "Flags over `JOBS_MONITOR_<FIELD>` over the file over the default, as",
        "`[worker]`. An application's queue sweeps by the same table",
        "(`JobQueue(monitor=...)` defaults to it, with the deployment's",
        "`liveness_grace_seconds`), so a dedicated monitor and an embedded one",
        "never sweep differently. The liveness threshold is the top-level",
        "`liveness_grace_seconds`, never a monitor key: the doctor, `/metrics`,",
        "the dashboard and the workers page judge by it too.",
        "",
        *_table(
            ("Key", "Environment", "Flag", "Type", "Default", "What it decides"),
            table_rows("monitor"),
        ),
        "",
        "### `[scheduler]`: what `hyper jobs scheduler` runs",
        "",
        "Flags over `JOBS_SCHEDULER_<FIELD>` over the file over the default.",
        "",
        *_table(
            ("Key", "Environment", "Flag", "Type", "Default", "What it decides"),
            table_rows("scheduler"),
        ),
        "",
        "### An application's queue: `JobQueue(...)`",
        "",
        "`hyperdjango.jobs.queue.JobQueue` fields, set in code. The queue's",
        "controls (`max_pending_per_owner`, `circuit_*`) are written to its",
        "`jorb_queue` row when it starts, so every process reads one value.",
        "",
        *_table(("Field", "Type", "Default", "What it decides"), queue_rows()),
        "",
        END,
    ]
    return "\n".join(lines)


def splice(doc: str, reference: str) -> str:
    start = doc.find(BEGIN)
    end = doc.find(END)
    if start == -1 or end == -1:
        raise SystemExit(
            f"markers not found in {DOC_PATH} — expected {BEGIN} ... {END}"
        )
    return doc[:start] + reference + doc[end + len(END) :]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--write", action="store_true", help="rewrite the page in place"
    )
    parser.add_argument(
        "--check", action="store_true", help="fail if the page is stale"
    )
    args = parser.parse_args()

    problems = disagreements()
    if problems:
        print("\n".join(problems), file=sys.stderr)
        return 1
    reference = render_reference()
    if not (args.write or args.check):
        print(reference)
        return 0
    doc = DOC_PATH.read_text(encoding="utf-8")
    updated = splice(doc, reference)
    if args.check:
        if updated != doc:
            print(
                f"{DOC_PATH} is out of date with the job engine's declarations — "
                "run: uv run python scripts/gen_jobs_config_reference.py --write",
                file=sys.stderr,
            )
            return 1
        print(f"{DOC_PATH}: jobs configuration reference matches the code")
        return 0
    DOC_PATH.write_text(updated, encoding="utf-8")
    print(f"{DOC_PATH}: jobs configuration reference regenerated")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
