"""Gate: a job has one read shape and one ordering rule.

There were two classes named ``JobInfo`` -- the client's (six fields,
``datetime``) and the admin API's (every column, ISO text) -- so ``from
hyperdjango.jobs import JobInfo`` decided which job you got, and the
client's ``get_job_full`` / ``get_jobs`` answered a third shape (raw rows).
The two listings disagreed on an unknown ``order_by``: the client refused
it, the admin API silently ordered by ``created_at`` (and read any
``order_dir`` but "DESC" as ascending).

Now ``hyperdjango.jobs.views.JobView`` is every job read's answer and
``views.job_ordering`` the one ordering rule (refused by name).

Refused in ``hyperdjango/jobs``: a class named ``JobInfo``, a second class
named ``JobView``, and an ``order_by`` membership test outside ``views.py``.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

from hyperdjango.jobs.views import JOB_ORDER_COLUMNS, job_ordering

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

OWNER = "hyperdjango/jobs/views.py"


def _modules() -> list[tuple[str, ast.Module]]:
    out: list[tuple[str, ast.Module]] = []
    for path in shipped(ROOT / "hyperdjango" / "jobs", "*.py"):
        text = read_source(path)
        if text is not None:
            out.append((path.relative_to(ROOT).as_posix(), ast.parse(text)))
    return out


def test_one_job_class() -> None:
    found = [
        f"{rel}:{node.lineno} {node.name}"
        for rel, tree in _modules()
        for node in ast.walk(tree)
        if isinstance(node, ast.ClassDef) and node.name in {"JobInfo", "JobView"}
    ]
    assert found == [f"{OWNER}:{_lineno()} JobView"], found


def _lineno() -> int:
    tree = ast.parse((ROOT / OWNER).read_text(encoding="utf-8"))
    return next(
        n.lineno
        for n in ast.walk(tree)
        if isinstance(n, ast.ClassDef) and n.name == "JobView"
    )


def test_one_ordering_rule() -> None:
    offenders: list[str] = []
    for rel, tree in _modules():
        if rel == OWNER:
            continue
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Compare)
                and isinstance(node.left, ast.Name)
                and node.left.id == "order_by"
                and any(isinstance(op, (ast.In, ast.NotIn)) for op in node.ops)
            ):
                offenders.append(f"{rel}:{node.lineno}")
    assert not offenders, (
        "a job listing's ordering goes through views.job_ordering (refused by "
        "name), never its own allowed list: " + ", ".join(offenders)
    )


def test_an_unknown_column_is_refused_by_name() -> None:
    assert job_ordering("priority", True) == "priority ASC, id ASC"
    assert "created_at" in JOB_ORDER_COLUMNS
    with pytest.raises(ValueError, match="'bogus'"):
        job_ordering("bogus", False)
