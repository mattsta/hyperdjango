"""Gate: every declared query refuses a parameter it does not declare.

Seventeen ``QueryParams`` models refused an unknown query parameter (each
setting ``model_config = {"extra": "forbid"}`` itself) and twenty-one dropped
it, because the validation engine's default is ``extra="ignore"`` and
``QueryParams`` did not change it. A dropped FILTER is not a no-op:
``/api/dead-letters?queue=emails`` answered every queue's dead letters and
``?statuss=open`` listed every incident, each reading exactly like a filter
that matched everything.

The rule lives once, on ``hyperdjango.body.QueryParams``: ``extra`` is
``forbid``, and the query reader (``refuse_unknown_query``) answers an
unknown parameter with a 400 naming it (bounded) and the parameters the
route does read. Every parameter a route reads -- ``format``, ``cursor``,
``limit`` included -- is a declared field; nothing passes by name.

Refused in ``hyperdjango/`` and ``services/`` (their test directories aside),
with no allowlist: a ``QueryParams`` subclass -- directly or through another
one -- that sets ``model_config`` (overriding the base's, it would lose the
refusal). At runtime: the base forbids extras, a sample declared query
refuses an unknown key, and the reader's 400 names it and what the route
reads, bounded.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

from hyperdjango.body import (
    MAX_REPORTED_UNKNOWN_PARAMS,
    QueryParams,
    form_shape,
    read_query,
)
from hyperdjango.request import Request
from hyperdjango.validation.core import ValidationErrors

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

_ROOTS = ("hyperdjango", "services")
_TEST_DIRS = frozenset({"pyjobby_tests", "tests"})


def _base_name(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _sets_model_config(node: ast.ClassDef) -> bool:
    for stmt in node.body:
        targets: list[ast.expr] = []
        if isinstance(stmt, ast.Assign):
            targets = list(stmt.targets)
        elif isinstance(stmt, ast.AnnAssign):
            targets = [stmt.target]
        if any(isinstance(t, ast.Name) and t.id == "model_config" for t in targets):
            return True
    return False


def query_classes_setting_config(sources: dict[str, str]) -> list[str]:
    """Every ``QueryParams`` subclass (direct, or through another one in
    ``sources``) that sets ``model_config``, as ``label:line: Name``."""
    classes: list[tuple[str, ast.ClassDef]] = []
    for label, source in sources.items():
        tree = ast.parse(source, filename=label)
        classes += [
            (label, node) for node in ast.walk(tree) if isinstance(node, ast.ClassDef)
        ]
    query_names = {"QueryParams"}
    grew = True
    while grew:
        grew = False
        for _, node in classes:
            if node.name not in query_names and any(
                _base_name(base) in query_names for base in node.bases
            ):
                query_names.add(node.name)
                grew = True
    return [
        f"{label}:{node.lineno}: {node.name}"
        for label, node in classes
        if node.name in query_names
        and node.name != "QueryParams"
        and _sets_model_config(node)
    ]


def _is_test_path(path: Path) -> bool:
    return bool(_TEST_DIRS & set(path.relative_to(REPO_ROOT).parts))


def _tree() -> dict[str, str]:
    out: dict[str, str] = {}
    for root in _ROOTS:
        for path in shipped(REPO_ROOT / root, "*.py"):
            if _is_test_path(path):
                continue
            source = read_source(path)
            if source is not None and "QueryParams" in source:
                out[str(path.relative_to(REPO_ROOT))] = source
    return out


class _Sample(QueryParams):
    status: str | None = None
    limit: int = 50


def _request(query: str) -> Request:
    return Request(
        method="GET",
        path="/sample",
        query_string=query,
        body=b"",
        headers={},
        path_params={},
    )


def _refusal(query: str) -> ValidationErrors | None:
    try:
        read_query(_request(query), _Sample)
    except ValidationErrors as exc:
        return exc
    return None


def test_the_gate_refuses_a_query_model_that_sets_its_own_config() -> None:
    sources = {
        "a.py": "class A(QueryParams):\n    model_config = {'extra': 'ignore'}\n",
        "b.py": "class B(A):\n    model_config: dict = {}\n",
        "c.py": "class C(QueryParams):\n    x: int = 0\n",
        "d.py": "class D(BaseModel):\n    model_config = {'extra': 'ignore'}\n",
    }
    found = query_classes_setting_config(sources)
    assert found == ["a.py:1: A", "b.py:1: B"], found


def test_the_scan_reads_the_declared_queries() -> None:
    """Not vacuous: the scanned tree holds the query models this judges."""
    sources = _tree()
    for owner in (
        "hyperdjango/jobs/web_admin.py",
        "hyperdjango/jobs/asset_pages.py",
        "services/hyperpager/incidents_api.py",
        "services/hyperticket/app.py",
    ):
        assert owner in sources, owner
        assert "(QueryParams)" in sources[owner], owner


def test_no_query_model_sets_its_own_config() -> None:
    found = query_classes_setting_config(_tree())
    assert not found, (
        "a QueryParams model sets model_config, overriding the base's "
        "extra='forbid' -- an unknown parameter must be a 400 for every "
        "declared query, so the rule lives once on QueryParams:\n" + "\n".join(found)
    )


def test_the_base_forbids_extras() -> None:
    assert QueryParams.model_config == {"extra": "forbid"}
    assert _Sample.__dhi_extra_mode_int__ == 1
    with pytest.raises(ValidationErrors):
        _Sample.model_validate_strings({"status": "open", "statuss": "open"})


def test_the_reader_names_an_unknown_parameter_and_what_the_route_reads() -> None:
    assert _refusal("status=open&limit=5") is None
    refused = _refusal("statuss=open")
    assert refused is not None
    assert [e.field for e in refused.errors] == ["statuss"]
    assert "it reads: limit, status" in refused.errors[0].message


def test_the_refusal_is_bounded() -> None:
    junk = "&".join(f"junk{i:02d}=1" for i in range(40))
    refused = _refusal(junk + "&" + "x" * 500 + "=1")
    assert refused is not None
    named = [e.field for e in refused.errors if e.field != "query"]
    assert len(named) == MAX_REPORTED_UNKNOWN_PARAMS
    assert all(len(name) <= 64 for name in named)
    assert refused.errors[-1].field == "query"
    assert "36 more unknown" in refused.errors[-1].message
    assert "status" in form_shape(_Sample).declared
