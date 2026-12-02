"""Validation gate: every metric HyperPager registers is ``hyperdjango_pager_*``.

The platform names a subsystem's series ``hyperdjango_<subsystem>_<what>``
(``hyperdjango_jobs_*``, ``hyperdjango_marketplace_*``). HyperPager had two
prefixes -- ``hyperdjango_pager_*`` for half its series and ``hyperpager_*``
for the rest -- and two near-twin counters: ``hyperdjango_pager_ingest_
refused_total`` (events past a service's ingest ceiling) beside
``hyperpager_ingest_refused_total{route,status}`` (payloads refused for what
they said). A dashboard or alert had to know which half a series was in. Now
one prefix, and the ceiling counter is ``…_ingest_ceiling_refused_total``.

The rule, over every module git counts under ``services/hyperpager/``: the
name every ``Counter``/``Gauge``/``Histogram`` (and their ``…Vec``) is
registered with starts ``hyperdjango_pager_``.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, repo_files, shipped  # noqa: E402

SERVICE = REPO_ROOT / "services" / "hyperpager"
PREFIX = "hyperdjango_pager_"
_METRIC_KINDS = frozenset(
    {"Counter", "CounterVec", "Gauge", "GaugeVec", "Histogram", "HistogramVec"}
)


def metric_names(source: str) -> list[tuple[int, str]]:
    """``(line, name)`` of every metric ``source`` registers: a call to one of
    the metric kinds (``_tel_metrics.Counter("name", ...)``) whose first
    argument is a string literal."""
    found: list[tuple[int, str]] = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        callee = node.func
        kind = (
            callee.attr
            if isinstance(callee, ast.Attribute)
            else (callee.id if isinstance(callee, ast.Name) else "")
        )
        first = node.args[0]
        if (
            kind in _METRIC_KINDS
            and isinstance(first, ast.Constant)
            and isinstance(first.value, str)
        ):
            found.append((node.lineno, first.value))
    return found


def test_the_detector_reads_each_kind() -> None:
    source = (
        '_a = _tel_metrics.Counter("hyperdjango_pager_a_total", "x")\n'
        '_b = _tel_metrics.CounterVec("hyperpager_b_total", "x", ("r",))\n'
        '_c = Gauge("hyperdjango_pager_c", "x")\n'
        'Tracer("hyperpager")\n'
    )
    assert metric_names(source) == [
        (1, "hyperdjango_pager_a_total"),
        (2, "hyperpager_b_total"),
        (3, "hyperdjango_pager_c"),
    ]


def test_every_hyperpager_metric_has_the_one_prefix() -> None:
    tracked = repo_files(REPO_ROOT)
    names: list[str] = []
    offending: list[str] = []
    for path in shipped(SERVICE, "*.py"):
        if path not in tracked:
            continue
        source = read_source(path)
        if source is None:
            continue
        for line, name in metric_names(source):
            names.append(name)
            if not name.startswith(PREFIX):
                offending.append(f"{path.relative_to(REPO_ROOT)}:{line} {name}")
    assert names, "no HyperPager metric was found: the detector is reading nothing"
    assert not offending, (
        f"HyperPager series are named {PREFIX}<what> (the platform's "
        "hyperdjango_<subsystem>_ rule):\n  " + "\n  ".join(offending)
    )
    assert len(names) == len(set(names)), sorted(names)
    assert f"{PREFIX}ingest_ceiling_refused_total" in names
    assert f"{PREFIX}ingest_refused_total" in names
