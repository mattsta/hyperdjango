"""Gate: durations are parsed and printed by ``hyperdjango.timedeltas``, and a
relative time ("X ago") by ``hyperdjango.humanize``.

Before: the log sink carried two unit tables in one file (``rotation="10
mins"`` refused while ``retention="10 mins"`` was accepted); REST's
``_parse_rate`` turned an unknown period (``100/fortnight``) into an hour; the
pager's rule language kept a fourth table. Seven seconds-to-text formatters
disagreed -- the job CLI printed a week-old backlog as ``168.0h`` where the
job admin API printed ``7.0d`` -- and hypernews and hyperticket each had a
``time_ago`` reading the real clock and calling a naive value UTC where
``humanize.naturaltime`` calls it local.

Now ``timedeltas.parse_duration`` (one unit table, ``DURATION_UNITS``, unknown
units refused by name), ``timedeltas.naturaldelta`` (``DeltaStyle`` COMPACT /
EXACT / PRECISE) and ``humanize.naturaltime`` / ``naturaltime_compact`` own
them.

Refused, by syntax tree, in every Python file shipped under ``hyperdjango/``
and ``services/`` but the owners:

* a dict literal mapping a minute word to 60 or an hour word to 3600 (a unit
  table);
* an f-string field dividing by 60, 3600 or 86400 (seconds turned into text
  by hand) -- a ``02d`` clock reading (``HH:MM``) is a time of day, not a
  duration, and passes;
* an f-string writing a formatted number followed by ``s ago`` (an age in
  seconds by hand -- ``naturaldelta(age)`` + `` ago``);
* a function named ``time_ago``, ``timeago``, ``_fmt_age``, ``_fmt_duration``
  or ``_fmt_ns`` (the names the hand formatters went by).
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, repo_files  # noqa: E402
from _under_conversion import exempt  # noqa: E402

GATE = "test_durations_through_the_platform"
SCANNED_ROOTS: tuple[str, ...] = ("hyperdjango", "services")
_OWNERS = frozenset({"hyperdjango/timedeltas.py", "hyperdjango/humanize.py"})

_MINUTE_WORDS = frozenset({"m", "min", "mins", "minute", "minutes"})
_HOUR_WORDS = frozenset({"h", "hr", "hrs", "hour", "hours"})
_UNIT_DIVISORS = frozenset({60, 3600, 86400})
_HAND_FORMATTERS = frozenset(
    {"time_ago", "timeago", "_fmt_age", "_fmt_duration", "_fmt_ns"}
)


def _number(node: ast.expr | None) -> int | float | None:
    if isinstance(node, ast.Constant) and type(node.value) in (int, float):
        return node.value
    return None


def _unit_table(node: ast.Dict) -> bool:
    for key, value in zip(node.keys, node.values, strict=True):
        if not (isinstance(key, ast.Constant) and isinstance(key.value, str)):
            continue
        number = _number(value)
        if (key.value in _MINUTE_WORDS and number == 60) or (
            key.value in _HOUR_WORDS and number == 3600
        ):
            return True
    return False


def _divides_into_units(node: ast.FormattedValue) -> bool:
    spec = node.format_spec
    if isinstance(spec, ast.JoinedStr) and any(
        isinstance(part, ast.Constant) and part.value == "02d" for part in spec.values
    ):
        return False
    for inner in ast.walk(node.value):
        if (
            isinstance(inner, ast.BinOp)
            and isinstance(inner.op, (ast.Div, ast.FloorDiv))
            and _number(inner.right) in _UNIT_DIVISORS
        ):
            return True
    return False


def _seconds_ago(node: ast.JoinedStr) -> bool:
    """A formatted number read as seconds before now: ``f"{age:.1f}s ago"``."""
    parts = node.values
    return any(
        isinstance(value, ast.FormattedValue)
        and value.format_spec is not None
        and isinstance(after, ast.Constant)
        and isinstance(after.value, str)
        and after.value.startswith("s ago")
        for value, after in zip(parts, parts[1:], strict=False)
    )


def violations_in(source: str, label: str) -> list[str]:
    found: list[tuple[int, str]] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Dict) and _unit_table(node):
            found.append((node.lineno, "a duration unit table"))
        elif isinstance(node, ast.FormattedValue) and _divides_into_units(node):
            found.append((node.lineno, "seconds turned into text by hand"))
        elif isinstance(node, ast.JoinedStr) and _seconds_ago(node):
            found.append((node.lineno, "an age in seconds written by hand"))
        elif (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name in _HAND_FORMATTERS
        ):
            found.append((node.lineno, f"def {node.name}"))
    return [f"{label}:{line}: {what}" for line, what in sorted(found)]


def _scan() -> list[str]:
    out: list[str] = []
    for path in sorted(repo_files(REPO_ROOT)):
        rel = path.relative_to(REPO_ROOT).as_posix()
        if (
            path.suffix != ".py"
            or path.relative_to(REPO_ROOT).parts[0] not in SCANNED_ROOTS
            or rel in _OWNERS
            or exempt(path, GATE)
        ):
            continue
        text = read_source(path)
        if text is None:
            continue  # a file another test removed mid-scan
        out += violations_in(text, rel)
    return out


def test_durations_go_through_the_platform():
    offenders = _scan()
    assert not offenders, (
        "a duration is parsed by timedeltas.parse_duration and printed by "
        "timedeltas.naturaldelta; a relative time is humanize.naturaltime:\n\n"
        + "\n".join(offenders)
    )


def test_the_detector_refuses_every_spelling():
    source = (
        "UNITS = {'s': 1, 'm': 60, 'h': 3600}\n"
        "RATES = {'second': 1, 'hour': 3600}\n"
        "def f(seconds, minute):\n"
        "    a = f'{seconds / 3600:.1f}h'\n"
        "    b = f'{int(seconds // 60)} minutes'\n"
        "    c = f'{minute // 60:02d}:{minute % 60:02d}'\n"
        "    d = f'last seen {seconds:.1f}s ago'\n"
        "    return a, b, c, d\n"
        "def time_ago(ts):\n"
        "    return ts\n"
    )
    assert violations_in(source, "x.py") == [
        "x.py:1: a duration unit table",
        "x.py:2: a duration unit table",
        "x.py:4: seconds turned into text by hand",
        "x.py:5: seconds turned into text by hand",
        "x.py:7: an age in seconds written by hand",
        "x.py:9: def time_ago",
    ]
