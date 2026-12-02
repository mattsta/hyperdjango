"""Gate: the wall clock is read through ``hyperdjango.clock``.

``hyperdjango.clock.utc_now`` is the platform's one wall clock: the native
clock ``testkit.clock.shifted_wall_clock`` moves. A module that read
``datetime.now(UTC)`` instead kept real time while the rest of the platform
moved on -- an organization invitation expired on real time while the trial it
granted ended on shifted time, a key's expiry and the request that checked it
disagreed. 98 shipped sites read ``datetime.now(UTC)``, the job engine wrapped
the same call in a second helper (``jobs.db.utcnow``), and some fifty more
read ``time.time()`` for an instant (a session's age, an OAuth token's
expiry, a presence stamp).

Refused, by syntax tree, in every Python file shipped under ``hyperdjango/``
and ``services/``:

* ``datetime.now(...)`` with any argument (``datetime``, ``_datetime``,
  ``datetime.datetime``, ``_dt.datetime`` ...) -- read ``utc_now()``, or
  ``local_now()`` for a reading on the host's local wall clock;
* ``datetime.utcnow()`` / ``datetime.today()``;
* ``time.time()`` / ``time.time_ns()`` (``time`` under any alias) -- an
  instant is ``unix_time()`` / ``utc_now()``, a duration is
  ``time.monotonic()``;
* any of those NAMED rather than called -- ``clock=time.time``, a dataclass
  field defaulting to ``datetime.now`` -- and ``from time import time``: a
  reader handed on is read later, outside the platform's clock
  (``LocMemCache(clock=time.time)`` and ``FileSink.clock = time.time`` kept
  real time under a moved clock); hand on ``unix_time`` instead;
* a function named ``utcnow`` -- a second name for the clock.

An exemption names the module and the enclosing function and says why that
read is not the platform's clock (the bootstrap tools import before the native
extension exists); an exemption whose read has gone fails the second test.
"""

from __future__ import annotations

import ast
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, repo_files  # noqa: E402
from _under_conversion import exempt  # noqa: E402

GATE = "test_wall_clock_through_the_platform"
SCANNED_ROOTS: tuple[str, ...] = ("hyperdjango", "services")

#: ``(module, enclosing function)`` -> why that read is not the platform clock.
_ALLOWED: dict[tuple[str, str], str] = {
    ("hyperdjango/logging/_native_compat.py", "utc_now"): (
        "the source mirror of the native clock, bound only when the extension "
        "is absent: the build front-end and the source gates import logging "
        "before there is a native clock to read"
    ),
    ("hyperdjango/test_runner.py", "_open_session_log"): (
        "the test runner is a bootstrap tool that runs without the native "
        "extension; its session log is named on the host's real local clock"
    ),
    ("hyperdjango/test_runner.py", "main"): (
        "the test runner is a bootstrap tool that runs without the native "
        "extension; the run's start is the host's real local clock"
    ),
    ("hyperdjango/test_runner.py", "_exec_subprocess"): (
        "the test runner is a bootstrap tool that runs without the native "
        "extension; lane hold times are the host's real clock, read across "
        "processes"
    ),
    ("hyperdjango/testkit/hostlanes.py", "_holder_record"): (
        "the host lane ledger is read by every runner on the host, across "
        "processes, before any native extension is built; it records real "
        "host time, which no test's shifted clock may move"
    ),
}


@dataclass(frozen=True, slots=True)
class ClockRead:
    """One refused read: where it is and which spelling it is."""

    line: int
    scope: str
    what: str


@dataclass(slots=True)
class _Bindings:
    """The names a module binds to the ``time`` module and to the datetime
    class (``from datetime import datetime as dt``)."""

    time_modules: set[str]
    datetime_classes: set[str]


def _bindings(tree: ast.Module) -> _Bindings:
    found = _Bindings(time_modules=set(), datetime_classes=set())
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "time":
                    found.time_modules.add(alias.asname or alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module == "datetime":
            for alias in node.names:
                if alias.name == "datetime":
                    found.datetime_classes.add(alias.asname or alias.name)
    return found


def _names_datetime_class(node: ast.expr) -> bool:
    """The receiver spells the datetime class (``datetime``, ``_datetime``,
    ``datetime.datetime``, ``_dt.datetime``)."""
    if isinstance(node, ast.Name):
        return node.id.endswith("datetime")
    return isinstance(node, ast.Attribute) and node.attr == "datetime"


#: Names a module may not define: a second name for the platform's clock.
_SECOND_CLOCK_NAMES: frozenset[str] = frozenset({"utcnow", "_utcnow", "utc_now"})


def _refusal(call: ast.Call, names: _Bindings) -> str | None:
    func = call.func
    if isinstance(func, ast.Name) and func.id in ("utcnow", "_utcnow"):
        return f"{func.id}()"
    if not isinstance(func, ast.Attribute):
        return None
    if func.attr in ("now", "utcnow", "today") and (
        _names_datetime_class(func.value)
        or (
            isinstance(func.value, ast.Name) and func.value.id in names.datetime_classes
        )
    ):
        return f"datetime.{func.attr}()"
    if func.attr == "utcnow":
        return ".utcnow()"
    if (
        func.attr in ("time", "time_ns")
        and isinstance(func.value, ast.Name)
        and func.value.id in names.time_modules
    ):
        return f"time.{func.attr}()"
    return None


def _reference(node: ast.Attribute, names: _Bindings) -> str | None:
    """``node`` names a wall-clock reader without calling it -- handed on as a
    clock (``clock=time.time``), it is read later, outside the platform's."""
    if (
        node.attr in ("time", "time_ns")
        and isinstance(node.value, ast.Name)
        and node.value.id in names.time_modules
    ):
        return f"time.{node.attr} (a reference)"
    if node.attr in ("now", "utcnow", "today") and (
        _names_datetime_class(node.value)
        or (
            isinstance(node.value, ast.Name) and node.value.id in names.datetime_classes
        )
    ):
        return f"datetime.{node.attr} (a reference)"
    return None


def clock_reads(source: str) -> list[ClockRead]:
    """Every read of the wall clock in ``source`` that bypasses the platform's:
    a call, a reference handed on to be called later, or ``from time import
    time``."""
    tree = ast.parse(source)
    names = _bindings(tree)
    called = {id(node.func) for node in ast.walk(tree) if isinstance(node, ast.Call)}
    found: list[ClockRead] = []

    def walk(node: ast.AST, scope: str) -> None:
        for child in ast.iter_child_nodes(node):
            inner = scope
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                inner = child.name
                if child.name in _SECOND_CLOCK_NAMES:
                    found.append(ClockRead(child.lineno, inner, f"def {child.name}"))
            if isinstance(child, ast.Call):
                what = _refusal(child, names)
                if what is not None:
                    found.append(ClockRead(child.lineno, inner, what))
            elif isinstance(child, ast.Attribute) and id(child) not in called:
                what = _reference(child, names)
                if what is not None:
                    found.append(ClockRead(child.lineno, inner, what))
            elif isinstance(child, ast.ImportFrom) and child.module == "time":
                for alias in child.names:
                    if alias.name in ("time", "time_ns"):
                        found.append(
                            ClockRead(
                                child.lineno, inner, f"from time import {alias.name}"
                            )
                        )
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
        and path.relative_to(REPO_ROOT).as_posix() != "hyperdjango/clock.py"
        and not exempt(path, GATE)
    )


def _module_reads(rel: str) -> list[ClockRead]:
    text = read_source(REPO_ROOT / rel)
    if text is None:
        return []  # a file another test removed mid-scan
    return clock_reads(text)


def test_no_wall_clock_read_bypasses_the_platform_clock():
    offenders = [
        f"{rel}:{read.line} in {read.scope}: {read.what}"
        for rel in _scanned()
        for read in _module_reads(rel)
        if (rel, read.scope) not in _ALLOWED
    ]
    assert not offenders, (
        "the wall clock is hyperdjango.clock (utc_now / unix_time / local_now), "
        "the clock a test moves; a duration is time.monotonic():\n\n"
        + "\n".join(offenders)
    )


def test_the_allowlist_only_shrinks():
    stale = [
        f"{rel} {scope}"
        for rel, scope in _ALLOWED
        if not any(r.scope == scope for r in _module_reads(rel))
    ]
    assert not stale, f"no longer read the clock -- drop them from _ALLOWED: {stale}"


def test_every_allowlist_entry_carries_a_reason():
    thin = [key for key, why in _ALLOWED.items() if len(why.split()) < 12]
    assert not thin, f"an exemption needs a reason: {thin}"


def test_the_detector_refuses_every_spelling():
    source = (
        '"""datetime.now(UTC) in a docstring is prose."""\n'
        "import datetime as _dt\n"
        "import time\n"
        "import time as _time\n"
        "from datetime import UTC, datetime\n"
        "from datetime import datetime as dt\n"
        "from hyperdjango.jobs import db\n"
        "def a():\n"
        "    datetime.now(UTC)\n"
        "    datetime.now()\n"
        "    _dt.datetime.now(tz=_dt.UTC)\n"
        "    datetime.utcnow()\n"
        "    datetime.today()\n"
        "    time.time()\n"
        "    _time.time_ns()\n"
        "    db.utcnow()\n"
        "    dt.now()\n"
        "    _utcnow()\n"
        "def utcnow():\n"
        "    return 0\n"
        "def _utcnow():\n"
        "    return 0\n"
    )
    whats = [(r.scope, r.what) for r in clock_reads(source)]
    assert whats == [
        ("a", "datetime.now()"),
        ("a", "datetime.now()"),
        ("a", "datetime.now()"),
        ("a", "datetime.utcnow()"),
        ("a", "datetime.today()"),
        ("a", "time.time()"),
        ("a", "time.time_ns()"),
        ("a", ".utcnow()"),
        ("a", "datetime.now()"),
        ("a", "_utcnow()"),
        ("utcnow", "def utcnow"),
        ("_utcnow", "def _utcnow"),
    ], whats


def test_the_detector_refuses_a_reader_handed_on():
    source = (
        "import time\n"
        "import time as _time\n"
        "from dataclasses import dataclass\n"
        "from datetime import datetime\n"
        "from time import time as now_s\n"
        "class Cache:\n"
        "    def __init__(self, clock=time.time):\n"
        "        self.clock = clock\n"
        "@dataclass\n"
        "class Sink:\n"
        "    clock: object = _time.time_ns\n"
        "def a():\n"
        "    return Cache(clock=datetime.now)\n"
    )
    whats = [(r.scope, r.what) for r in clock_reads(source)]
    assert whats == [
        ("<module>", "from time import time"),
        ("__init__", "time.time (a reference)"),
        ("<module>", "time.time_ns (a reference)"),
        ("a", "datetime.now (a reference)"),
    ], whats


def test_the_detector_passes_the_platform_clock_and_durations():
    source = (
        "import time\n"
        "from hyperdjango.clock import local_now, unix_time, utc_now\n"
        "def b(value):\n"
        "    utc_now()\n"
        "    unix_time()\n"
        "    local_now()\n"
        "    time.monotonic()\n"
        "    time.perf_counter_ns()\n"
        "    value.time()\n"
        "def c(clock=unix_time, tick=time.monotonic):\n"
        "    return value.time\n"
    )
    assert clock_reads(source) == []
