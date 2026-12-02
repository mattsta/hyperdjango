"""Validation gate: an instant is read in a named zone through ``hyperdjango.civil``.

CPython's zoneinfo ``fromutc`` (C and Python alike) evaluates a zone's rule
footer for the UTC year of the instant only. Where the footer is tzdata's
"DST all year" idiom — Africa/Casablanca and Africa/El_Aaiun after their last
listed transition (2087): ``XXX-2<+01>-1,0/0,J365/23`` — every year's +01 opens
at Dec 31 22:00Z, so the last two UTC hours of every year read Jan 1 00:00-02:00
at an offset that names another instant. ``civil.local_reading`` checks the
reading against the instant and repairs it; every other route into ``fromutc``
repeats the bug. Those routes are:

``dt.astimezone(zone)``
    with a zone argument. ``astimezone()`` with none reads the system zone
    through libc's ``localtime``, not zoneinfo, and passes; so does a provably
    UTC argument.
``datetime.now(zone)`` / ``datetime.now(tz=zone)``
    ``datetime.now()`` (a naive local wall, through libc) and a UTC argument
    pass.
``datetime.fromtimestamp(ts, zone)`` / ``fromtimestamp(ts, tz=zone)``
    with no tz, or UTC, it passes.
``zone.fromutc(...)``
    always.

"Provably UTC" is syntax the module itself binds to UTC: ``UTC`` (or the alias
``from datetime import UTC as X`` gives it), ``<datetime module>.UTC``,
``timezone.utc`` / ``<datetime module>.timezone.utc``. Anything else — a
variable holding a zone, ``value.tzinfo`` — may be a ZoneInfo and is refused.
Read the wall clock through ``civil.local_reading(instant, zone)`` (the
platform's instant is ``hyperdjango.clock.utc_now()``), or compare instants in
UTC where no wall clock is wanted.

Scanned: every Python file git ships under ``hyperdjango/`` and ``services/``.
Detection is by syntax tree, so prose is not a use. An exemption names the
module and the enclosing function and says why that call is the repair itself;
an exemption whose call has gone fails the second test.
"""

import ast
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, repo_files  # noqa: E402
from _under_conversion import exempt  # noqa: E402

SCANNED_ROOTS: tuple[str, ...] = ("hyperdjango", "services")

#: ``(module, enclosing function)`` → why that call may read through fromutc.
_ALLOWED: dict[tuple[str, str], str] = {
    ("hyperdjango/civil.py", "local_reading"): (
        "the one reading helper: it takes astimezone's reading, checks that the "
        "wall minus its own offset names the instant, and rebuilds the wall at "
        "that offset when it does not"
    ),
}


@dataclass(frozen=True, slots=True)
class ZoneReading:
    """One refused call: where it is and which spelling it is."""

    line: int
    scope: str
    what: str


@dataclass(slots=True)
class _Bindings:
    """The names a module binds to UTC and to the datetime module."""

    utc_names: set[str]
    timezone_names: set[str]
    datetime_modules: set[str]


def _bindings(tree: ast.Module) -> _Bindings:
    found = _Bindings(utc_names={"UTC"}, timezone_names=set(), datetime_modules=set())
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "datetime":
            for alias in node.names:
                bound = alias.asname or alias.name
                if alias.name == "UTC":
                    found.utc_names.add(bound)
                elif alias.name == "timezone":
                    found.timezone_names.add(bound)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "datetime":
                    found.datetime_modules.add(alias.asname or alias.name)
    return found


def _is_datetime_module(node: ast.expr, names: _Bindings) -> bool:
    return isinstance(node, ast.Name) and node.id in names.datetime_modules


def _is_utc(node: ast.expr, names: _Bindings) -> bool:
    """``node`` is syntax this module binds to UTC."""
    if isinstance(node, ast.Name):
        return node.id in names.utc_names
    if not isinstance(node, ast.Attribute):
        return False
    if node.attr == "UTC":
        return _is_datetime_module(node.value, names)
    if node.attr == "utc":
        owner = node.value
        if isinstance(owner, ast.Name):
            return owner.id in names.timezone_names
        return (
            isinstance(owner, ast.Attribute)
            and owner.attr == "timezone"
            and _is_datetime_module(owner.value, names)
        )
    return False


def _names_datetime_class(node: ast.expr) -> bool:
    """The receiver of ``.now``/``.fromtimestamp`` spells the datetime class
    (``datetime``, ``_datetime``, ``datetime.datetime``, ``_dt.datetime``)."""
    if isinstance(node, ast.Name):
        return node.id.endswith("datetime")
    return isinstance(node, ast.Attribute) and node.attr == "datetime"


def _zone_argument(call: ast.Call, position: int) -> ast.expr | None:
    """The tz a call passes, positionally at ``position`` or as ``tz=``."""
    if len(call.args) > position:
        return call.args[position]
    for keyword in call.keywords:
        if keyword.arg == "tz":
            return keyword.value
    return None


def _refusal(call: ast.Call, names: _Bindings) -> str | None:
    func = call.func
    if not isinstance(func, ast.Attribute):
        return None
    if func.attr == "fromutc":
        return ".fromutc()"
    if func.attr == "astimezone":
        zone = _zone_argument(call, 0)
        if zone is not None and not _is_utc(zone, names):
            return ".astimezone(<zone>)"
        return None
    if func.attr in ("now", "fromtimestamp") and _names_datetime_class(func.value):
        zone = _zone_argument(call, 0 if func.attr == "now" else 1)
        if zone is not None and not _is_utc(zone, names):
            return f"datetime.{func.attr}(<zone>)"
    return None


def zone_readings(source: str) -> list[ZoneReading]:
    """Every call in ``source`` that reads an instant through zoneinfo's fromutc."""
    tree = ast.parse(source)
    names = _bindings(tree)
    found: list[ZoneReading] = []

    def walk(node: ast.AST, scope: str) -> None:
        for child in ast.iter_child_nodes(node):
            inner = scope
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                inner = child.name
            if isinstance(child, ast.Call):
                what = _refusal(child, names)
                if what is not None:
                    found.append(ZoneReading(child.lineno, inner, what))
            walk(child, inner)

    walk(tree, "<module>")
    return found


def _scanned() -> list[str]:
    shipped = repo_files(REPO_ROOT)
    return sorted(
        path.relative_to(REPO_ROOT).as_posix()
        for path in shipped
        if path.suffix == ".py"
        and path.relative_to(REPO_ROOT).parts[0] in SCANNED_ROOTS
        and not exempt(path, "test_zone_readings_through_civil")
    )


def _module_readings(rel: str) -> list[ZoneReading]:
    text = read_source(REPO_ROOT / rel)
    if text is None:
        return []  # a file another test removed mid-scan
    return zone_readings(text)


def test_no_zone_reading_bypasses_civil():
    offenders = [
        f"{rel}:{reading.line} in {reading.scope}: {reading.what}"
        for rel in _scanned()
        for reading in _module_readings(rel)
        if (rel, reading.scope) not in _ALLOWED
    ]
    assert not offenders, (
        "zoneinfo's fromutc misreads Casablanca/El Aaiun's footer years at every "
        "Dec 31 22:00-24:00Z. Read a wall clock through "
        "hyperdjango.civil.local_reading(instant, zone), or compare instants in "
        "UTC:\n\n" + "\n".join(offenders)
    )


def test_the_allowlist_only_shrinks():
    stale = [
        f"{rel} {scope}"
        for rel, scope in _ALLOWED
        if not any(r.scope == scope for r in _module_readings(rel))
    ]
    assert not stale, f"no longer make the call — drop them from _ALLOWED: {stale}"


def test_every_allowlist_entry_carries_a_reason():
    thin = [key for key, why in _ALLOWED.items() if len(why.split()) < 12]
    assert not thin, f"an exemption needs a reason: {thin}"


def test_the_detector_refuses_every_zone_spelling():
    source = (
        '"""dt.astimezone(zone) in a docstring is prose."""\n'
        "import datetime as _dt\n"
        "from datetime import datetime, timezone\n"
        "def a(dt, zone, value, ts):\n"
        "    dt.astimezone(zone)\n"
        "    dt.astimezone(tz=zone)\n"
        "    datetime.now(value.tzinfo)\n"
        "    datetime.now(tz=zone)\n"
        "    _dt.datetime.now(zone)\n"
        "    datetime.fromtimestamp(ts, zone)\n"
        "    datetime.fromtimestamp(ts, tz=zone)\n"
        "    zone.fromutc(dt)\n"
    )
    whats = [(r.scope, r.what) for r in zone_readings(source)]
    assert whats == [
        ("a", ".astimezone(<zone>)"),
        ("a", ".astimezone(<zone>)"),
        ("a", "datetime.now(<zone>)"),
        ("a", "datetime.now(<zone>)"),
        ("a", "datetime.now(<zone>)"),
        ("a", "datetime.fromtimestamp(<zone>)"),
        ("a", "datetime.fromtimestamp(<zone>)"),
        ("a", ".fromutc()"),
    ], whats


def test_the_detector_passes_utc_and_libc_readings():
    source = (
        "import datetime\n"
        "import datetime as _dt\n"
        "from datetime import UTC, timezone\n"
        "from datetime import UTC as _UTC\n"
        "from datetime import timezone as _tz\n"
        "def b(dt, ts, clock):\n"
        "    dt.astimezone()\n"
        "    dt.astimezone(UTC)\n"
        "    dt.astimezone(_UTC)\n"
        "    dt.astimezone(timezone.utc)\n"
        "    dt.astimezone(_tz.utc)\n"
        "    dt.astimezone(datetime.UTC)\n"
        "    dt.astimezone(tz=_dt.timezone.utc)\n"
        "    datetime.datetime.now()\n"
        "    datetime.datetime.now(datetime.UTC)\n"
        "    _dt.datetime.now(tz=UTC)\n"
        "    _dt.datetime.fromtimestamp(ts)\n"
        "    _dt.datetime.fromtimestamp(ts, UTC)\n"
        "    _dt.datetime.fromtimestamp(ts, tz=_dt.UTC)\n"
        "    clock.now(dt)\n"
    )
    assert zone_readings(source) == []


def test_a_name_is_utc_only_where_the_module_binds_it():
    """``timezone.utc`` with ``timezone`` never imported from datetime, and
    ``x.UTC`` on something that is not the datetime module, prove nothing."""
    source = (
        "def c(dt, timezone, x):\n"
        "    dt.astimezone(timezone.utc)\n"
        "    dt.astimezone(x.UTC)\n"
    )
    assert [r.what for r in zone_readings(source)] == [
        ".astimezone(<zone>)",
        ".astimezone(<zone>)",
    ]


def test_the_gate_reads_the_tree():
    scanned = _scanned()
    assert "hyperdjango/civil.py" in scanned
    assert "hyperdjango/humanize.py" in scanned
    assert any(rel.startswith("services/") for rel in scanned)
