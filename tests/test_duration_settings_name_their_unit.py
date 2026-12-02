"""Gate: every duration setting names its unit, and "no limit" is None.

The platform rule (one name and one meaning per concept): a setting that holds
a length of time says which unit it is in, as the last word of its name --
``_SECONDS``, ``_MS`` or ``_DAYS`` -- so ``TASK_SHUTDOWN_TIMEOUT_SECONDS=5``
cannot be read as five milliseconds and ``QUERY_TIMEOUT_MS=30000`` cannot be
read as eight hours. A duration whose "no limit" exists spells it ``None``
(``nullable=True``, the literal ``none`` -- ``HYPER_<NAME>=none`` -- in the
environment: ``hyperdjango.conf.NONE_LITERAL``), never a magic ``0``.

A setting is a duration here when its name carries a word only durations
carry (TIMEOUT, INTERVAL, TTL, AGE, DELAY, GRACE, LEASE, LIFETIME, COOLDOWN,
RETENTION, HEARTBEAT, IDLE, WINDOW). The two settings whose name says
INTERVAL but whose value is a COUNT are listed with that reason; a new one
is a decision to write down here, not a silent pass. No setting ends in an
abbreviated unit (``SHUTDOWN_HOOK_BUDGET_S`` was one).

The rule holds on every other surface a duration is written on, each checked
below: a Job class's durations (``timeout_seconds``, ``step_timeout_seconds``,
``hook_timeout_seconds``), every ``hyper`` flag (``--rate-period-seconds``,
``--circuit-recovery-seconds``, ``--timeout-seconds``), every site-config
field (an environment variable like a setting: ``rate_limit_window_seconds``),
every typed JSON body field (``expires_in_seconds``), and every keyword-only
parameter and public dataclass field of every public module (``every_seconds=``,
``statement_timeout_seconds=``, ``window_seconds=``, ``ttl_seconds=``) --
positional stdlib-style ``timeout`` parameters excepted (``STDLIB_MIRRORS``).
"""

import ast
import pathlib
import re
import subprocess

from hyperdjango.commands import (
    _all_args,
    discover_entry_point_commands,
    list_commands,
)
from hyperdjango.conf import DEFAULTS, SETTING_DEFINITIONS
from hyperdjango.jobs.config import JobsConfig, WorkerSettings
from hyperdjango.jobs.pj import Job
from hyperdjango.models import TableMeta

#: Words a setting name carries only when its value is a length of time.
DURATION_WORD = re.compile(
    r"(?:^|_)(?:TIMEOUT|INTERVAL|TTL|AGE|DELAY|GRACE|LEASE|LIFETIME|COOLDOWN"
    r"|RETENTION|HEARTBEAT|IDLE|WINDOW)(?:_|$)"
)

#: The units a duration may name, as the last word.
UNIT_SUFFIX = re.compile(r"_(?:SECONDS|MS|DAYS)$")

#: Names with a duration word whose value is not a duration.
NOT_DURATIONS: frozendict[str, str] = frozendict(
    {
        "TASK_CLEANUP_INTERVAL": "a count: eviction is checked every N task completions",
        "TELEMETRY_DRAIN_STALE_INTERVALS": "a count of drain intervals, not a time",
    }
)


#: Nullable settings whose 0 is "auto" (a derived value), not "no limit": None
#: is their no limit, so the two spellings mean two different things.
ZERO_IS_AUTO: frozendict[str, str] = frozendict(
    {"HTTP_MAX_PENDING": "0 is auto (THREAD_POOL_SIZE x 8); None never sheds"}
)


def _names() -> list[str]:
    return sorted(set(DEFAULTS) | set(SETTING_DEFINITIONS))


def test_every_duration_setting_ends_in_its_unit() -> None:
    unnamed = [
        name
        for name in _names()
        if DURATION_WORD.search(name)
        and not UNIT_SUFFIX.search(name)
        and name not in NOT_DURATIONS
    ]
    assert not unnamed, (
        "duration settings that do not name their unit (end the name in "
        f"_SECONDS, _MS or _DAYS): {unnamed}"
    )


def test_the_waivers_are_still_settings() -> None:
    stale = [name for name in NOT_DURATIONS if name not in DEFAULTS]
    assert not stale, f"NOT_DURATIONS names settings that no longer exist: {stale}"


def test_a_nullable_duration_defaults_to_a_value_or_none_never_zero() -> None:
    """A nullable duration's "no limit" is None; a default of 0 beside it
    would be a second spelling of the same thing."""
    zeroes = [
        name
        for name, definition in SETTING_DEFINITIONS.items()
        if definition.nullable and definition.default == 0 and name not in ZERO_IS_AUTO
    ]
    assert not zeroes, f"nullable settings defaulting to 0 instead of None: {zeroes}"


# ── Beyond settings: every surface a duration is written on ─────────────────
#
# The same rule holds wherever a deployment or a developer writes a length of
# time: a Job class's durations, every `hyper` flag, every site-config field
# (an environment variable like a setting), a typed JSON body's fields, and the
# public keyword parameters of the verbs below. A name is a duration when its
# last word is one only durations carry; it must then end in its unit.

_REPO = pathlib.Path(__file__).resolve().parent.parent

#: The last word of a lower-case name (a field, a parameter, a flag's words)
#: that only a length of time carries.
_DURATION_NAME = re.compile(
    r"(?:^|[_\-.])(?:timeout|interval|ttl|delay|grace|lease|lifetime|cooldown"
    r"|heartbeat|window|every|period|recovery|expires[_-]in|idle)$"
)
#: The units a lower-case duration name may end in.
_UNIT_NAME = re.compile(r"[_\-.](?:seconds|ms|days)$")
#: Abbreviations of a unit a setting name must not end in (``_S`` was
#: SHUTDOWN_HOOK_BUDGET_S): the unit is spelled out.
_ABBREVIATED_UNIT = re.compile(r"_(?:S|SEC|SECS|MSEC|MILLIS|MIN|MINS|HRS)$")

#: Keyword-only parameters and public dataclass fields are checked in EVERY
#: public module of the platform and the services (a module whose path has
#: no ``_``-prefixed part; tests are not shipped API). Positional parameters
#: are not: a positional ``timeout`` (``result(timeout)``, ``stop(timeout)``,
#: ``wait(timeout)``) mirrors the standard library's own signatures
#: (``Future.result``, ``Thread.join``, ``Event.wait``), which name no unit
#: and are read positionally. A keyword-only parameter that must mirror a
#: stdlib keyword of the same call shape is waived here, with why -- a new
#: one is a decision written down, never a silent pass.
STDLIB_MIRRORS: frozendict[str, str] = frozendict({})


def _public_modules() -> list[pathlib.Path]:
    return [
        p
        for p in _shipped_python("hyperdjango", "services")
        if not any(
            part.startswith("_") and part != "__init__.py"
            for part in p.relative_to(_REPO).parts
        )
        and "pyjobby_tests" not in p.parts
        and not p.name.startswith("test_")
    ]


def _numeric(annotation: ast.expr | None) -> bool:
    """An int/float annotation (a ``T | None`` and a ``ClassVar`` of one
    included): a bare number of some unit, the only kind a name must date."""
    if annotation is None:
        return False
    names = {n.id for n in ast.walk(annotation) if isinstance(n, ast.Name)}
    return bool(names & {"int", "float"})


def _unnamed(name: str) -> bool:
    return bool(_DURATION_NAME.search(name)) and not _UNIT_NAME.search(name)


def _shipped_python(*roots: str) -> list[pathlib.Path]:
    listed = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", *roots],
        capture_output=True,
        text=True,
        cwd=_REPO,
        check=True,
    ).stdout.split()
    return [_REPO / f for f in listed if f.endswith(".py") and (_REPO / f).is_file()]


def _classes(paths: list[pathlib.Path], base: str) -> list[tuple[str, ast.ClassDef]]:
    found: list[tuple[str, ast.ClassDef]] = []
    for path in paths:
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and any(
                (isinstance(b, ast.Name) and b.id == base)
                or (isinstance(b, ast.Attribute) and b.attr == base)
                for b in node.bases
            ):
                found.append((str(path.relative_to(_REPO)), node))
    return found


def _numeric_fields(node: ast.ClassDef) -> list[str]:
    return [
        st.target.id
        for st in node.body
        if isinstance(st, ast.AnnAssign)
        and isinstance(st.target, ast.Name)
        and not st.target.id.startswith("_")
        and _numeric(st.annotation)
    ]


def test_no_setting_abbreviates_its_unit() -> None:
    abbreviated = [name for name in _names() if _ABBREVIATED_UNIT.search(name)]
    assert not abbreviated, (
        f"settings ending in an abbreviated unit (spell it: _SECONDS, _MS): {abbreviated}"
    )


def test_job_class_durations_name_their_unit() -> None:
    unnamed = [
        name
        for name in vars(Job).get("__annotations__", {})
        if not name.startswith("_") and _unnamed(name)
    ]
    assert not unnamed, f"Job ClassVars naming a duration without its unit: {unnamed}"
    assert "timeout_seconds" in Job.__annotations__
    assert {"step_timeout_seconds", "hook_timeout_seconds"} <= set(Job.__annotations__)


def test_every_hyper_flag_names_its_unit() -> None:
    discover_entry_point_commands()
    unnamed = [
        f"hyper {cmd.name} --{(arg.long or arg.name).lstrip('-')}"
        for cmd in list_commands()
        for arg in _all_args(cmd)
        if not arg.positional and _unnamed((arg.long or arg.name).lstrip("-"))
    ]
    # the argparse-built commands of hyperdjango/cli.py, read from the source
    tree = ast.parse((_REPO / "hyperdjango" / "cli.py").read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "add_argument"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
            and node.args[0].value.startswith("--")
            and _unnamed(node.args[0].value[2:])
        ):
            unnamed.append(f"hyper (cli.py:{node.lineno}) {node.args[0].value}")
    assert not unnamed, f"flags naming a duration without its unit: {unnamed}"


def test_every_site_config_duration_names_its_unit() -> None:
    unnamed = [
        f"{path}: {node.name}.{name}"
        for path, node in _classes(
            _shipped_python("hyperdjango", "services"), "SiteConfig"
        )
        for name in _numeric_fields(node)
        if _unnamed(name)
    ]
    for cls in (JobsConfig, WorkerSettings):
        unnamed.extend(
            f"{cls.__name__}.{name}"
            for name in cls.__dataclass_fields__
            if _unnamed(name)
        )
    assert not unnamed, (
        f"site-config fields naming a duration without its unit: {unnamed}"
    )


def test_every_json_body_duration_names_its_unit() -> None:
    unnamed = [
        f"{path}: {node.name}.{name}"
        for path, node in _classes(
            _shipped_python("hyperdjango", "services"), "BaseModel"
        )
        for name in _numeric_fields(node)
        if _unnamed(name)
    ]
    assert not unnamed, (
        f"typed body fields naming a duration without its unit: {unnamed}"
    )


def test_the_verbs_keyword_durations_name_their_unit() -> None:
    """Every public module's keyword-only duration parameters and public
    dataclass fields name their unit (``every_seconds=``,
    ``statement_timeout_seconds=``, ``window_seconds=``, ``Meta``'s
    ``cache_ttl_seconds``)."""
    unnamed: list[str] = []
    for path in _public_modules():
        module = str(path.relative_to(_REPO))
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        private_methods: set[int] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and node.name.startswith("_"):
                private_methods.update(id(n) for n in ast.walk(node))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if id(node) in private_methods:
                    continue
                if node.name.startswith("_") and node.name != "__init__":
                    continue
                for a in node.args.kwonlyargs:
                    key = f"{module}:{node.name}({a.arg}=)"
                    if (
                        _numeric(a.annotation)
                        and _unnamed(a.arg)
                        and key not in STDLIB_MIRRORS
                    ):
                        unnamed.append(f"{module}:{node.lineno} {node.name}({a.arg}=)")
            elif isinstance(node, ast.ClassDef) and not node.name.startswith("_"):
                is_dataclass = any(
                    "dataclass" in ast.unparse(d) for d in node.decorator_list
                )
                if is_dataclass and id(node) not in private_methods:
                    unnamed.extend(
                        f"{module}: {node.name}({name}=)"
                        for name in _numeric_fields(node)
                        if _unnamed(name) and node.name != "Job"
                    )
    assert not unnamed, f"keyword durations without their unit: {unnamed}"


def test_the_stdlib_mirror_waivers_still_exist() -> None:
    """A waiver names a parameter that is still there."""
    stale = []
    for key in STDLIB_MIRRORS:
        module, _, rest = key.partition(":")
        if rest.split("(")[1].rstrip("=)") not in (_REPO / module).read_text(
            encoding="utf-8"
        ):
            stale.append(key)
    assert not stale, f"STDLIB_MIRRORS waives parameters that no longer exist: {stale}"


def test_meta_cache_ttl_names_its_unit() -> None:
    """The query cache's Meta option is ``cache_ttl_seconds``: a model
    declaring the unit-less spelling would be ignored silently."""
    fields = set(TableMeta.__dataclass_fields__)
    assert "cache_ttl_seconds" in fields and "cache_ttl" not in fields
