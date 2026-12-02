"""A command's configuration as ONE declared dataclass: file, environment, flags.

A command parameter annotated ``Annotated[SomeConfig, Configured(...)]``
receives a ``SomeConfig`` built from four sources, lowest first::

    the dataclass defaults  <  the --config file  <  PREFIX_* variables  <  flags

so a deployment writes its whole configuration in one TOML file (or one
table of it), overrides a value per process with an environment variable,
and an operator overrides one for one run with a flag -- the same names in
all three, declared once::

    @dataclass(frozen=True, slots=True)
    class Pool:
        size: Annotated[int, "connections per worker"] = 4

    @dataclass(frozen=True, slots=True)
    class WorkerSettings:
        queue: Annotated[tuple[str, ...], "queues to staff"] = ("default",)
        poll_interval_seconds: Annotated[float, "seconds between polls"] = 5.0
        pool: Pool = field(default_factory=Pool)

    @command(name="app worker")
    def worker(settings: Annotated[WorkerSettings, Configured(env_prefix="APP_WORKER")]):
        ...

``hyper app worker --config app.toml --queue mail --pool.size 8`` reads the
file's top level (or its ``[worker]`` table with ``Configured(table=
"worker")``), then ``APP_WORKER_POLL_INTERVAL_SECONDS`` / ``APP_WORKER_POOL_SIZE``,
then the flags; ``--print-config`` prints the result as TOML (a
``SecretField`` masked), each key followed by where its value came from (the
flag, the variable, the file, the default), and exits, so the effective
configuration of any run is one command away. A command can print more than
its configuration -- what an unset key resolves to, the deployment around it
-- by declaring its own printer (``@command(print_config=...)``). Every leaf field is a flag spelled by its dotted path
(``--pool.size``), typed and bounded as a command parameter is.

A ``${NAME}`` in a string value of the file is the environment variable
``NAME``'s value (``password = "${APP_DB_PASSWORD}"``, or part of a value);
an unset variable is refused by name, never read as empty, and ``$${`` is a
literal ``${`` (:func:`hyperdjango.site_config.expand_env_references`).

The file is read by the platform's strict loader
(:mod:`hyperdjango.site_config`): an unknown key is refused naming the near
miss, a value of the wrong type naming the key, a nested table or an array of
tables read into the nested dataclass. A flag overrides only when it is
given: an unsaid flag leaves the file's or the environment's value standing.

The file comes from the option ``Configured.file_option`` names (``config``
by default): a group option of that name when the command's group declares
one (``hyper jobs -c jobs.toml worker``), else an option the framework
adds to the command.
"""

from __future__ import annotations

import dataclasses
import tomllib
import types
from collections.abc import Mapping
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Annotated, Union, get_args, get_origin, get_type_hints

from hyperdjango.site_config import (
    TomlValue,
    config_from_table,
    environment_variables,
    expand_env_references,
    secret_spec,
)

#: What ``--print-config`` writes in place of a secret's value.
MASKED = "********"


@dataclass(frozen=True, slots=True)
class Configured:
    """Marks a command parameter whose dataclass is the command's configuration.

    ``env_prefix`` names the variables (``PREFIX_FIELD``, a nested field
    ``PREFIX_SECTION_FIELD``); empty means none are read. ``table`` is the
    file's table holding it (empty: the file's top level).
    ``file_option`` is the option naming the file. ``default_file`` is read
    when the option is not given and the file exists (a deployment's
    ``./app.toml``); a file the option names must exist.
    """

    env_prefix: str = ""
    table: str = ""
    file_option: str = "config"
    default_file: str = ""


@dataclass(frozen=True, slots=True)
class ConfigParam:
    """A command's configured parameter: its class and how it is loaded.

    ``leaves`` are the dotted paths of the class's leaf fields, each a flag.
    ``file_from_group`` says whether ``how.file_option`` is a group option
    (else the command's own added option).
    """

    cls: type
    how: Configured
    leaves: tuple[str, ...]
    file_from_group: bool


class CommandConfigError(ValueError):
    """The configuration could not be built: a file that is not there or not
    TOML, an unknown key, a value of the wrong type. A usage error."""


@dataclass(frozen=True, slots=True)
class Leaf:
    """One field a flag sets: its dotted path and its annotation (extras
    kept, so ``Annotated[T, "help"]`` and an ``Option`` reach the flag)."""

    path: str
    annotation: object


def _base(annotation: object) -> object:
    """The type under ``Annotated[...]`` and ``T | None``."""
    if get_origin(annotation) is Annotated:
        annotation = get_args(annotation)[0]
    if get_origin(annotation) in (Union, types.UnionType):
        inner = [a for a in get_args(annotation) if a is not type(None)]
        if len(inner) == 1:
            return inner[0]
    return annotation


def leaf_fields(cls: type, prefix: str = "") -> list[Leaf]:
    """Every leaf of ``cls`` -- nested dataclass fields walked, as the
    loader walks them -- with the annotation its flag is built from."""
    hints = get_type_hints(cls, include_extras=True)
    out: list[Leaf] = []
    for f in fields(cls):
        if f.name.startswith("_") or not f.init:
            continue
        path = f"{prefix}{f.name}"
        base = _base(hints[f.name])
        if isinstance(base, type) and dataclasses.is_dataclass(base):
            out.extend(leaf_fields(base, f"{path}."))
        else:
            out.append(Leaf(path, hints[f.name]))
    return out


def _with_overrides(
    instance: object, overrides: dict[str, object], prefix: str = ""
) -> object:
    """``instance`` with each dotted ``overrides`` path replaced."""
    changes: dict[str, object] = {}
    for f in fields(instance):
        path = f"{prefix}{f.name}"
        # dynamic-attr: a dataclass field read by the name its declaration gives
        current = getattr(instance, f.name)
        if dataclasses.is_dataclass(current) and not isinstance(current, type):
            nested = {k: v for k, v in overrides.items() if k.startswith(path + ".")}
            if nested:
                changes[f.name] = _with_overrides(current, nested, path + ".")
        elif path in overrides:
            given = overrides[path]
            # a repeated flag hands over a tuple; a frozenset field keeps its type
            changes[f.name] = (
                frozenset(given) if isinstance(current, frozenset) else given
            )
    return dataclasses.replace(instance, **changes) if changes else instance


def build_config[T](
    cls: type[T],
    how: Configured,
    path: str | None,
    overrides: dict[str, object],
) -> T:
    """``cls`` from its defaults, the file at ``path`` (its ``how.table``),
    the environment, then ``overrides`` (dotted path -> value, the flags that
    were given). Raises :class:`CommandConfigError` naming what is wrong."""
    document: dict[str, TomlValue] = {}
    where = "the defaults"
    if path is None and how.default_file and Path(how.default_file).is_file():
        path = how.default_file
    if path is not None:
        file = Path(path)
        where = str(file)
        try:
            with file.open("rb") as fh:
                document = tomllib.load(fh)
        except FileNotFoundError as exc:
            raise CommandConfigError(f"config file {path!r} does not exist") from exc
        except tomllib.TOMLDecodeError as exc:
            raise CommandConfigError(f"{path}: not TOML: {exc}") from exc
        except OSError as exc:
            raise CommandConfigError(f"{path}: cannot be read: {exc}") from exc
        try:
            document = expand_env_references(document, str(file))
        except ValueError as exc:
            raise CommandConfigError(str(exc)) from exc
    table: TomlValue = document
    if how.table:
        table = document.get(how.table, {})
        if not isinstance(table, dict):
            raise CommandConfigError(
                f"{where}: `{how.table}` is a table ([{how.table}]), got "
                f"{type(table).__name__}"
            )
        where = f"{where} [{how.table}]" if path is not None else where
    try:
        loaded = config_from_table(cls, how.env_prefix.upper() or None, table, where)
        return _with_overrides(loaded, overrides)
    except (TypeError, ValueError) as exc:
        raise CommandConfigError(str(exc)) from exc


#: An unset (None) key's effective value and why: ``(value, reason)``. The
#: value None means it stays unset (``# key is unset: <reason>``).
type Effective = tuple[TomlValue | tuple[TomlValue, ...] | None, str]


def config_sources(
    cls: type, how: Configured, path: str | None, given: frozenset[str]
) -> dict[str, str]:
    """Where each leaf of ``cls`` (its dotted path) takes its value from in a
    run: the flag when ``given`` holds it, else its ``PREFIX_*`` variable when
    set, else the file (``path``, or the default file that exists) when the
    file says it, else the default -- :func:`build_config`'s own order."""
    if path is None and how.default_file and Path(how.default_file).is_file():
        path = how.default_file
    table: TomlValue = {}
    if path is not None and Path(path).is_file():
        try:
            with Path(path).open("rb") as fh:
                table = tomllib.load(fh)
        except OSError, tomllib.TOMLDecodeError:
            table = {}
        if how.table and isinstance(table, dict):
            table = table.get(how.table, {})
    where = f"{path} [{how.table}]" if how.table else str(path)
    variables = (
        frozenset(environment_variables(how.env_prefix))
        if how.env_prefix
        else frozenset()
    )
    sources: dict[str, str] = {}
    for leaf in leaf_fields(cls):
        variable = f"{how.env_prefix.upper()}_{leaf.path.replace('.', '_').upper()}"
        if leaf.path in given:
            sources[leaf.path] = f"--{leaf.path.replace('_', '-')}"
        elif variable in variables:
            sources[leaf.path] = variable
        elif _says(table, leaf.path):
            sources[leaf.path] = where
        else:
            sources[leaf.path] = "default"
    return sources


def _says(table: TomlValue, dotted: str) -> bool:
    """Whether the TOML ``table`` holds the key at ``dotted``."""
    node = table
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            return False
        node = node[part]
    return True


def render_toml(
    instance: object,
    *,
    table: str = "",
    sources: Mapping[str, str] | None = None,
    effective: Mapping[str, Effective] | None = None,
) -> str:
    """``instance`` as TOML (a table per nested dataclass), each secret field
    masked; under ``[table]`` when given. ``sources`` (dotted path -> where
    the value came from) is written as a comment after each key. A ``None``
    value -- TOML has none -- is written as a comment, so the key is still
    visible, or, when ``effective`` says what it resolves to, as that value
    with the reason after it."""
    lines: list[str] = []
    _render(instance, table, "", lines, sources or {}, effective or {})
    return "\n".join(lines).strip() + "\n"


def _render(
    instance: object,
    section: str,
    prefix: str,
    lines: list[str],
    sources: Mapping[str, str],
    effective: Mapping[str, Effective],
) -> None:
    scalars: list[str] = []
    nested: list[tuple[str, object]] = []
    for f in fields(instance):
        if f.name.startswith("_"):
            continue
        # dynamic-attr: a dataclass field read by the name its declaration gives
        value = getattr(instance, f.name)
        if dataclasses.is_dataclass(value) and not isinstance(value, type):
            nested.append((f.name, value))
            continue
        key = f"{prefix}{f.name}"
        source = sources.get(key)
        said = f"  # {source}" if source else ""
        if secret_spec(f) is not None and value:
            scalars.append(f"{f.name} = {toml_value(MASKED)}{said}")
        elif value is None and key in effective:
            resolved, reason = effective[key]
            if resolved is None:
                scalars.append(f"# {f.name} is unset: {reason}")
            else:
                scalars.append(f"{f.name} = {toml_value(resolved)}  # unset: {reason}")
        elif value is None:
            scalars.append(f"# {f.name} is unset{said}")
        else:
            scalars.append(f"{f.name} = {toml_value(value)}{said}")
    if section and (scalars or not nested):
        lines.append(f"[{section}]")
    lines.extend(scalars)
    if scalars:
        lines.append("")
    for name, value in nested:
        _render(
            value,
            f"{section}.{name}" if section else name,
            f"{prefix}{name}.",
            lines,
            sources,
            effective,
        )


#: TOML basic-string escapes with a short form (the TOML 1.0 spec).
_SHORT_ESCAPES: frozendict[str, str] = frozendict(
    {
        "\\": "\\\\",
        '"': '\\"',
        "\b": "\\b",
        "\t": "\\t",
        "\n": "\\n",
        "\f": "\\f",
        "\r": "\\r",
    }
)


def _toml_string(text: str) -> str:
    """``text`` as a TOML basic string: the short escapes, every other
    control character (and DEL) as ``\\uXXXX``, everything else as itself."""
    out = []
    for ch in text:
        short = _SHORT_ESCAPES.get(ch)
        if short is not None:
            out.append(short)
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            out.append(f"\\u{ord(ch):04x}")
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


def toml_value(value: object) -> str:
    """One TOML value: a bool, a number, a string, or an array of them."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return _toml_string(value)
    if isinstance(value, frozenset):
        return "[" + ", ".join(toml_value(v) for v in sorted(value, key=repr)) + "]"
    if isinstance(value, (tuple, list)):
        return "[" + ", ".join(toml_value(v) for v in value) + "]"
    raise TypeError(f"cannot write {type(value).__name__} {value!r} as TOML")


__all__ = [
    "MASKED",
    "CommandConfigError",
    "ConfigParam",
    "Configured",
    "Effective",
    "Leaf",
    "build_config",
    "config_sources",
    "leaf_fields",
    "render_toml",
    "toml_value",
]
