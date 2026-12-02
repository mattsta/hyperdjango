"""The one checker of a shipped Prometheus rule file against the code.

A rule that names a series nobody exports, or filters on a label the series
does not have, never fires -- and nothing says so until the outage it was
for. ``check_rule_file`` holds a rule file to the code it alerts on:

- the file is Prometheus rule-group YAML: groups with names, each rule an
  ``alert`` with an ``expr``, ``labels.severity`` and -- but for the alerts
  named in ``unlinked`` -- a ``runbook`` pointing at an anchor ``runbooks``
  has;
- every ``hyperpager_*`` / ``hyperdjango_*`` series a rule names (a
  histogram's ``_bucket`` / ``_count`` / ``_sum`` included) is registered in
  ``sources``, and every label a rule filters or groups it on is one of its
  declared labels. A ``hyperdjango_jobs_*`` series is either an in-process
  counter (declared like the others, labels checked) or one of the job
  engine's scrape-time families (``hyperdjango/jobs/metrics.py``, named as a
  literal there; its labels are built per sample, so only its name is held).

Used by ``test_hyperpager_alert_rules.py`` and ``test_jobs_alert_rules.py``.
"""

# hyper-test-scans: hyperdjango/*.py services/hyperpager/*.py

from __future__ import annotations

import re
from collections.abc import Sequence
from pathlib import Path

import yaml
from _treescan import shipped

from hyperdjango.testkit import check

ROOT = Path(__file__).resolve().parent.parent

_SERIES = re.compile(r"\b((?:hyperpager|hyperdjango)_[a-z0-9_]+)(\{[^}]*\})?")
_LABEL = re.compile(r"([a-z_]+)\s*(?:=~|!=|!~|=)")
_REGISTERED = re.compile(
    r'"((?:hyperpager|hyperdjango)_[a-z0-9_]+)",\s*\n?\s*(?:"[^"]*"\s*\n?\s*)+'
    r"(?:,\s*label_names=\(([^)]*)\))?",
)
#: The job engine's scrape-time families: a ``hyperdjango_jobs_*`` name as a
#: string literal in the module that builds them.
JOB_FAMILIES = ROOT / "hyperdjango" / "jobs" / "metrics.py"
_FAMILY_NAME = re.compile(r'"(hyperdjango_jobs_[a-z0-9_]+)"')
_SUFFIXES = ("_bucket", "_count", "_sum")


def registered_series(sources: Sequence[Path]) -> dict[str, frozenset[str]]:
    """Every metric the code under ``sources`` registers, with its labels."""
    found: dict[str, frozenset[str]] = {}
    for root in sources:
        for path in shipped(root, "*.py"):
            text = path.read_text(encoding="utf-8")
            for match in _REGISTERED.finditer(text):
                labels = frozenset(re.findall(r'"([a-z_]+)"', match.group(2) or ""))
                found[match.group(1)] = found.get(match.group(1), frozenset()) | labels
    return found


def markdown_anchors(page: Path) -> set[str]:
    """The heading anchors of ``page`` as a renderer spells them."""
    anchors: set[str] = set()
    for line in page.read_text(encoding="utf-8").splitlines():
        if line.startswith("#"):
            heading = line.lstrip("#").strip().lower()
            anchors.add(re.sub(r"[^a-z0-9_ -]", "", heading).replace(" ", "-"))
    return anchors


def check_rule_file(
    rules_path: Path,
    runbooks: Path,
    sources: Sequence[Path],
    *,
    unlinked: frozenset[str] = frozenset(),
) -> None:
    """Hold ``rules_path`` to the code under ``sources`` and its runbooks to
    the anchors of ``runbooks`` (see the module docstring)."""
    doc = yaml.safe_load(rules_path.read_text(encoding="utf-8"))
    groups = doc["groups"]
    rules = [rule for group in groups for rule in group["rules"]]
    check(
        f"{rules_path.name} is rule-group YAML: named groups of alerts with an "
        "expr and a severity",
        all(group.get("name") for group in groups)
        and rules
        and all(
            r.get("alert") and r.get("expr") and r["labels"]["severity"] for r in rules
        ),
        f"{len(groups)} groups, {len(rules)} rules",
    )
    anchors = markdown_anchors(runbooks)
    missing = [
        r["alert"]
        for r in rules
        if r["alert"] not in unlinked
        and r["annotations"].get("runbook", "").split("#", 1)[-1] not in anchors
    ]
    check(
        f"every alert{' but ' + ', '.join(sorted(unlinked)) if unlinked else ''} "
        f"names a runbook anchor {runbooks.name} has",
        not missing,
        f"{missing} (anchors: {sorted(anchors)})",
    )
    registered = registered_series(sources)
    families = (
        set(_FAMILY_NAME.findall(JOB_FAMILIES.read_text(encoding="utf-8")))
        - registered.keys()
    )
    unknown: list[str] = []
    bad_labels: list[str] = []
    for rule in rules:
        for series, selector in _SERIES.findall(rule["expr"]):
            name = series
            for suffix in _SUFFIXES:
                if name.endswith(suffix) and name[: -len(suffix)] in registered:
                    name = name[: -len(suffix)]
            if name in families:
                continue
            if name not in registered:
                unknown.append(f"{rule['alert']}: {series}")
                continue
            for label in _LABEL.findall(selector or ""):
                if label != "le" and label not in registered[name]:
                    bad_labels.append(f"{rule['alert']}: {name}{{{label}}}")
        for label in re.findall(r"by \(([a-z_, ]+)\)", rule["expr"]):
            for part in (p.strip() for p in label.split(",")):
                if part == "le":
                    continue
                named = [s for s, _sel in _SERIES.findall(rule["expr"])]
                if not any(
                    part in registered.get(n.removesuffix("_bucket"), frozenset())
                    for n in named
                ):
                    bad_labels.append(f"{rule['alert']}: by ({part})")
    check(
        f"every series a rule of {rules_path.name} names is registered in the code",
        not unknown,
        str(unknown),
    )
    check(
        f"every label a rule of {rules_path.name} filters or groups on is one its "
        "series declares",
        not bad_labels,
        str(bad_labels),
    )
