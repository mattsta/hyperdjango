"""Gate: a DAG run has one shape, read in one place.

A run was answered four ways: ``JobClient.get_dag_run`` -> a ``DagRun`` with
its id as ``id``; ``AdminAPI.get_dag_run`` -> the raw row (``dag_id``) plus
``spec``/``jobs``/``child_runs``; ``get_dag_status`` -> the row or
``{"error": "DAG not found"}`` (a caller testing ``is None`` read the error as
a run); ``trigger_dag`` -> an ``int`` on the client, ``{"name", "dag_id",
"created"}`` on the admin API -- and the run's id was ``id``, ``dag_id`` or
``run_id`` depending on who answered. ``GET /api/dag-runs/{id}`` paged the
jobs for ``format=html`` and returned every one in JSON.

Now: ``hyperdjango.jobs.dags`` owns the reads -- ``dag_run`` (the row),
``get_dag_run`` (``DagRunDetail``: the run, its spec, ONE PAGE of its jobs,
its child runs), ``list_dag_runs`` -- and every trigger answers
``DagRunCreated``; the id is ``dag_id`` everywhere.

Refused:

* the run view (``jorb_dag_status`` / ``DAG_RUN_SQL``) read outside
  ``jobs/dags.py`` (the view's definition in ``jobs/models.py`` and the
  monitor's retention note excepted);
* an error returned as a value: a ``return {"error": ...}`` dict anywhere in
  ``hyperdjango/``;
* a ``run_id`` name in the job engine's code, docs or tests.
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

#: Files that may name the run view, and why.
VIEW_ALLOWED: frozenset[str] = frozenset(
    {
        "hyperdjango/jobs/dags.py",  # the owner: every run read is here
        "hyperdjango/jobs/models.py",  # the view's definition
        "hyperdjango/jobs/monitor.py",  # prose: retention leaves the view a LEFT JOIN
    }
)
RUN_VIEW = re.compile(r"jorb_dag_status|\bDAG_RUN_SQL\b")
RUN_ID = re.compile(r"(?<![A-Za-z0-9_])run_id(?![A-Za-z0-9_])")


def _files(tree: str, pattern: str) -> list[Path]:
    return shipped(ROOT / tree, pattern)


def test_the_run_view_is_read_in_dags_only() -> None:
    offenders: list[str] = []
    for path in _files("hyperdjango", "*.py"):
        rel = path.relative_to(ROOT).as_posix()
        text = read_source(path)
        if text is None or rel in VIEW_ALLOWED:
            continue
        for match in RUN_VIEW.finditer(text):
            offenders.append(f"{rel}:{text.count(chr(10), 0, match.start()) + 1}")
    assert not offenders, (
        "a run is read through hyperdjango.jobs.dags (dag_run / get_dag_run / "
        "list_dag_runs), never from the view directly: " + ", ".join(offenders)
    )


def test_no_error_returned_as_a_value() -> None:
    offenders: list[str] = []
    for path in _files("hyperdjango", "*.py"):
        text = read_source(path)
        if text is None:
            continue
        for node in ast.walk(ast.parse(text)):
            if (
                isinstance(node, ast.Return)
                and isinstance(node.value, ast.Dict)
                and len(node.value.keys) == 1
                and any(
                    isinstance(k, ast.Constant) and k.value == "error"
                    for k in node.value.keys
                )
            ):
                offenders.append(f"{path.relative_to(ROOT).as_posix()}:{node.lineno}")
    assert not offenders, (
        "a missing thing is None or a named exception, never an "
        '{"error": ...} value a caller can mistake for the thing: '
        + ", ".join(offenders)
    )


def test_a_run_is_dag_id_everywhere() -> None:
    offenders: list[str] = []
    trees = (
        ("hyperdjango/jobs", "*.py"),
        ("hyperdjango/jobs", "*.html"),
        ("services/pyjobby", "*.py"),
        ("services/pyjobby", "*.md"),
    )
    for tree, pattern in trees:
        for path in _files(tree, pattern):
            text = read_source(path)
            if text is None:
                continue
            for match in RUN_ID.finditer(text):
                line = text.count("\n", 0, match.start()) + 1
                offenders.append(f"{path.relative_to(ROOT).as_posix()}:{line}")
    assert not offenders, "a DAG run's id is dag_id: " + ", ".join(offenders)


#: A template reading a run by the retired key: ``run["id"]`` / ``run.id``.
TEMPLATE_RUN_ID = re.compile(r"\brun\s*(?:\[\s*[\"']id[\"']\s*\]|\.id\b)")


def test_a_template_reads_a_run_by_dag_id() -> None:
    """The DAG grid (``AdminAPI.dag_grid`` and ``fragments/dag_grid.html``)
    kept ``id`` after every other run shape became ``dag_id``; a template
    reading a run's ``id`` is refused, and the grid answers ``dag_id``."""
    offenders: list[str] = []
    for path in _files("hyperdjango/jobs/templates", "*.html"):
        text = read_source(path)
        if text is None:
            continue
        for match in TEMPLATE_RUN_ID.finditer(text):
            line = text.count("\n", 0, match.start()) + 1
            offenders.append(f"{path.relative_to(ROOT).as_posix()}:{line}")
    assert not offenders, "a run is read by dag_id: " + ", ".join(offenders)
    admin = read_source(ROOT / "hyperdjango" / "jobs" / "admin_api.py")
    assert admin is not None
    grid_sql = admin.split("DAG_GRID_RUNS_SQL: Final = ", 1)[1].split('"""', 2)[1]
    assert "id AS dag_id" in grid_sql, "the grid's runs answer their id as dag_id"
