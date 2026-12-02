"""Gate: a "p50"/"p99" means one thing -- the nearest rank -- computed by
one function in ``hyperdjango/sketch.py``.

The pool heartbeat's ``_percentile`` and the job bench's ``percentile``
interpolated linearly between two samples; hyperpager's SLO check took
``ordered[int(len * 0.99)]`` (one past the nearest rank at a round count);
the database doctor took ``times[len // 2]``; and every histogram the
analytics dashboards publish (``ExpHistogram.quantile``) answers the nearest
rank. Four definitions printed under the same label.

The owner is :mod:`hyperdjango.sketch`: ``quantile_rank(q, count)`` (the
1-based nearest rank, ``ceil(q * count)``) and ``sample_quantile(values,
q)`` (that rank's value in a sample); ``q`` is an exact ``Fraction``.

Refused in ``hyperdjango/`` and ``services/`` (their test directories
aside): ``(len(x) - 1) * q`` interpolation, ``int(len(x) * 0.9...)`` and
``x[len(x) // 2]`` -- a quantile of its own.
"""

from __future__ import annotations

import re
import sys
from fractions import Fraction
from pathlib import Path

import pytest

from hyperdjango.sketch import (
    LATENCY_US,
    ExpHistogram,
    SketchValueError,
    quantile_rank,
    sample_quantile,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

_ROOTS = ("hyperdjango", "services")
_TEST_DIRS = frozenset({"pyjobby_tests", "tests"})
OWNER = "hyperdjango/sketch.py"

#: ``(len(x) - 1) * q``, ``int(len(x) * 0.99)``, ``x[len(x) // 2]``.
QUANTILE_ARITHMETIC = re.compile(
    r"\(len\(\w+\) - 1\) \*"
    r"|int\(len\(\w+\) \* 0?\.\d+\)"
    r"|(\w+)\[len\(\1\) // 2\]"
)


def arithmetic_in(source: str, label: str) -> list[str]:
    return [
        f"{label}:{number}: {line.strip()}"
        for number, line in enumerate(source.splitlines(), start=1)
        if QUANTILE_ARITHMETIC.search(line)
    ]


def _scan() -> list[str]:
    found: list[str] = []
    for root in _ROOTS:
        for path in shipped(REPO_ROOT / root, "*.py"):
            rel = path.relative_to(REPO_ROOT)
            label = str(rel)
            if label == OWNER or _TEST_DIRS & set(rel.parts):
                continue
            source = read_source(path)
            if source is not None:
                found += arithmetic_in(source, label)
    return found


def test_the_gate_finds_quantile_arithmetic() -> None:
    assert arithmetic_in("k = (len(ordered) - 1) * p\n", "a.py")
    assert arithmetic_in("p99 = s[min(len(s) - 1, int(len(s) * 0.99))]\n", "b.py")
    assert arithmetic_in("p50 = times[len(times) // 2]\n", "c.py")
    assert not arithmetic_in("half = items[: len(other) // 2]\n", "d.py")


def test_quantiles_live_only_in_the_sketch_module() -> None:
    found = _scan()
    assert not found, (
        "a quantile computed outside hyperdjango/sketch.py -- use "
        "sample_quantile / quantile_rank (nearest rank):\n" + "\n".join(found)
    )


def test_nearest_rank() -> None:
    sample = [float(n) for n in range(100, 0, -1)]  # 1..100, unsorted
    assert sample_quantile(sample, Fraction(1, 2)) == 50.0
    assert sample_quantile(sample, Fraction(99, 100)) == 99.0
    assert sample_quantile(sample, Fraction(1)) == 100.0
    assert sample_quantile(sample, 0) == 1.0
    assert sample_quantile([], Fraction(1, 2)) is None
    assert sample_quantile([7.5], Fraction(99, 100)) == 7.5
    assert [quantile_rank(Fraction(1, 2), n) for n in (1, 2, 3, 4, 5)] == [
        1,
        1,
        2,
        2,
        3,
    ]


def test_a_histogram_and_a_sample_agree_where_the_histogram_is_exact() -> None:
    values = [1, 2, 3, 4, 5, 6, 7]
    h = ExpHistogram(LATENCY_US)
    for value in values:
        h.add(value)
    for q in (Fraction(0), Fraction(1, 2), Fraction(1)):
        assert h.quantile(q) == sample_quantile(values, q)


def test_a_float_quantile_is_refused() -> None:
    with pytest.raises(SketchValueError):
        sample_quantile([1.0], 0.99)  # type: ignore[arg-type]  # the refusal is the point
