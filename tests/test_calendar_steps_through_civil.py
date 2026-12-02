"""Gate: calendar steps, UTC buckets and the naive refusal are ``hyperdjango.civil``'s.

Month stepping by ``year * 12 + month`` was written four times (accrual,
the job engine's time-window partitions, metering, civil) and the copies
disagreed at the calendar's edge: accrual refused a month past 9999 by name,
the partitions let ``date()`` raise a bare error from deep inside
``window_at``. UTC truncation (``.replace(hour=0, minute=0, second=0,
microsecond=0)`` and its minute/hour forms) was hand-written in metering and a
dozen marketplace and pager sites, two of them the same ``day_start`` in two
modules. And a naive datetime was refused as ``ValueError`` by
``civil.utc_instant`` but ``TypeError`` by ``civil.local_reading``, so a caller
catching one missed the other.

Owners: ``civil.add_months`` (the month step, ``CalendarRangeError`` past the
calendar), ``civil.utc_truncate`` / ``TruncUnit`` (``date_trunc(unit, at,
'UTC')``), ``ZoneClock.midnight`` (local midnight), and ``civil.utc_instant``
(the one naive check: ``ValueError``).

Refused, by syntax tree, in every Python file shipped under ``hyperdjango/``
and ``services/`` but ``hyperdjango/civil.py``:

* ``<x>.year * 12`` / ``year * 12`` (month-index arithmetic);
* a ``.replace(...)`` call setting ``second=0`` and ``microsecond=0`` (a
  bucket truncation);

and anywhere: ``raise TypeError(...)`` whose message says ``naive`` (a naive
datetime is the right type with a value the domain refuses: ``ValueError``).
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, repo_files  # noqa: E402
from _under_conversion import exempt  # noqa: E402

GATE = "test_calendar_steps_through_civil"
SCANNED_ROOTS: tuple[str, ...] = ("hyperdjango", "services")
_OWNER = "hyperdjango/civil.py"

#: Modules whose hand truncations predate the rule -> why they stay for now.
#: The list only shrinks (empty: hyperticket's SLA walk steps its
#: organization's local days through ZoneClock).
_ALLOWED: dict[str, str] = {}


def _is_zero(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and node.value == 0


def _month_index(node: ast.BinOp) -> bool:
    if not isinstance(node.op, ast.Mult):
        return False
    pairs = ((node.left, node.right), (node.right, node.left))
    for year, twelve in pairs:
        named_year = (isinstance(year, ast.Attribute) and year.attr == "year") or (
            isinstance(year, ast.Name) and year.id == "year"
        )
        if named_year and isinstance(twelve, ast.Constant) and twelve.value == 12:
            return True
    return False


def _truncation(node: ast.Call) -> bool:
    if not (isinstance(node.func, ast.Attribute) and node.func.attr == "replace"):
        return False
    # A truncation zeroes fields and does nothing else: a call that also sets
    # an hour, or drops the zone, composes a wall clock instead.
    if any(kw.arg is None or not _is_zero(kw.value) for kw in node.keywords):
        return False
    return {"second", "microsecond"} <= {kw.arg for kw in node.keywords}


def _naive_type_error(node: ast.Raise) -> bool:
    exc = node.exc
    if not (
        isinstance(exc, ast.Call)
        and isinstance(exc.func, ast.Name)
        and exc.func.id == "TypeError"
    ):
        return False
    return any(
        isinstance(part, ast.Constant)
        and isinstance(part.value, str)
        and "naive" in part.value
        for arg in exc.args
        for part in ast.walk(arg)
    )


def violations_in(source: str, label: str) -> list[str]:
    found: list[tuple[int, str]] = []
    owner = label == _OWNER
    for node in ast.walk(ast.parse(source)):
        if not owner and isinstance(node, ast.BinOp) and _month_index(node):
            found.append((node.lineno, "month-index arithmetic (civil.add_months)"))
        elif not owner and isinstance(node, ast.Call) and _truncation(node):
            found.append((node.lineno, "a hand truncation (civil.utc_truncate)"))
        elif isinstance(node, ast.Raise) and _naive_type_error(node):
            found.append((node.lineno, "a naive datetime refused as TypeError"))
    return [f"{label}:{line}: {what}" for line, what in sorted(found)]


def _scan() -> list[str]:
    out: list[str] = []
    for path in sorted(repo_files(REPO_ROOT)):
        rel = path.relative_to(REPO_ROOT).as_posix()
        if (
            path.suffix != ".py"
            or path.relative_to(REPO_ROOT).parts[0] not in SCANNED_ROOTS
            or exempt(path, GATE)
            or rel in _ALLOWED
        ):
            continue
        text = read_source(path)
        if text is None:
            continue  # a file another test removed mid-scan
        out += violations_in(text, rel)
    return out


def test_calendar_steps_and_buckets_go_through_civil():
    offenders = _scan()
    assert not offenders, (
        "month steps, UTC buckets and the naive refusal are hyperdjango.civil's "
        "(add_months, utc_truncate, utc_instant):\n\n" + "\n".join(offenders)
    )


def test_the_allowlist_only_shrinks():
    stale = [
        rel
        for rel in _ALLOWED
        if not violations_in(read_source(REPO_ROOT / rel) or "", rel)
    ]
    assert not stale, f"no longer hand-truncate -- drop them from _ALLOWED: {stale}"


def test_every_allowlist_entry_carries_a_reason():
    thin = [rel for rel, why in _ALLOWED.items() if len(why.split()) < 12]
    assert not thin, f"an exemption needs a reason: {thin}"


def test_the_detector_refuses_every_spelling():
    source = (
        "def f(day, at, t, year, month):\n"
        "    a = day.year * 12 + day.month - 1\n"
        "    b = year * 12 + (month - 1)\n"
        "    c = at.replace(hour=0, minute=0, second=0, microsecond=0)\n"
        "    d = at.replace(second=0, microsecond=0)\n"
        "    e = t.replace(tzinfo=None)\n"
        "    if t.tzinfo is None:\n"
        "        raise TypeError(f'needs an instant, got naive {t}')\n"
        "    return a, b, c, d, e\n"
    )
    assert violations_in(source, "x.py") == [
        "x.py:2: month-index arithmetic (civil.add_months)",
        "x.py:3: month-index arithmetic (civil.add_months)",
        "x.py:4: a hand truncation (civil.utc_truncate)",
        "x.py:5: a hand truncation (civil.utc_truncate)",
        "x.py:8: a naive datetime refused as TypeError",
    ]
    assert violations_in("x = day.year * 12\n", _OWNER) == []
