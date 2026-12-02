"""Gate: a listing's page size and skip are the platform's declared ceilings.

``limits.py`` declares every request ceiling as a setting an operator tunes
(``REQUEST_MAX_LIMIT``, ``REQUEST_MAX_OFFSET``). Ten readers copied the
limit as a literal 1000 instead -- the job admin's ``MAX_PAGE_LIMIT``, the
asset catalog's ``MAX_ASSET_PAGE``, the dead-letter CLI's ``le=1000``, the
organizations' ``MAX_LIST_PAGE`` / ``MAX_LIMIT`` -- so lowering the setting
for a public edge bounded rest and keyset but not them; the job admin took
``offset`` up to 2**63-1 (its key column's range) where every other listing
stops at ``REQUEST_MAX_OFFSET``; several ``hyper jobs`` listings had no
ceiling at all; and ``limit=0`` meant an empty page on five routes, the
default page on HyperManager and a refusal on rest.

One rule: ``hyperdjango.limits.PageLimit`` (1..REQUEST_MAX_LIMIT, read at the
check) and ``PageOffset`` (0..REQUEST_MAX_OFFSET), as a ``QueryParams`` field
type and as a command option type (``Annotated[PageLimit, Option(...)]``).

Refused in ``hyperdjango/`` and ``services/``:

* a ``limit`` / ``offset`` field of a ``QueryParams`` subclass, or parameter
  of a ``@command``, typed without ``PageLimit`` / ``PageOffset`` -- unless it
  carries a NAMED view ceiling (``le=MAX_GRID_RUNS``: one view's cost bound,
  smaller than the platform's), never a literal;
* a module constant ``MAX_..._PAGE...`` / ``MAX_..._LIMIT`` bound to a
  literal: a copy of the setting.
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

import hyperdjango.deadletter_commands  # noqa: F401  (registers the dead-letter commands)
from hyperdjango.body import QueryParams
from hyperdjango.commands import USAGE_ERROR, invoke
from hyperdjango.limits import PageLimit
from hyperdjango.testkit import override_setting
from hyperdjango.validation.core import ValidationErrors

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

TREES = ("hyperdjango", "services")
PAGE_NAMES = frozenset({"limit", "offset"})
PLATFORM_TYPES = ("PageLimit", "PageOffset")
COPY_NAME = re.compile(r"\AMAX_(\w+_)?(PAGE|LIMIT)(_\w+)?\Z")


def _modules() -> list[tuple[str, ast.Module, str]]:
    out: list[tuple[str, ast.Module, str]] = []
    for tree in TREES:
        for path in shipped(ROOT / tree, "*.py"):
            source = read_source(path)
            if source is None:
                continue
            rel = path.relative_to(ROOT).as_posix()
            if "/pyjobby_tests/" in rel or "/tests/" in rel:
                continue
            out.append((rel, ast.parse(source), source))
    return out


def _aliases(module: ast.Module, source: str) -> dict[str, str]:
    """Module-level ``Name = <annotation>`` aliases, by name, as source."""
    found: dict[str, str] = {}
    for node in module.body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
        ):
            found[node.targets[0].id] = ast.get_source_segment(source, node.value) or ""
    return found


def _bounded(
    annotation: ast.expr | None,
    default: ast.expr | None,
    aliases: dict[str, str],
    source: str,
) -> bool:
    text = ast.get_source_segment(source, annotation) if annotation is not None else ""
    text = text or ""
    if isinstance(annotation, ast.Name) and annotation.id in aliases:
        text += aliases[annotation.id]
    if any(kind in text for kind in PLATFORM_TYPES):
        return True
    # A named view ceiling: `le=MAX_GRID_RUNS`, in the Option or the Field.
    for node in (annotation, default):
        if node is None:
            continue
        for call in ast.walk(node):
            if isinstance(call, ast.Call):
                for kw in call.keywords:
                    if kw.arg == "le" and isinstance(kw.value, ast.Name):
                        return True
    return False


def _is_query_params(node: ast.ClassDef) -> bool:
    return any(
        (isinstance(b, ast.Name) and b.id == "QueryParams")
        or (isinstance(b, ast.Attribute) and b.attr == "QueryParams")
        for b in node.bases
    )


def _is_command(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for deco in node.decorator_list:
        target = deco.func if isinstance(deco, ast.Call) else deco
        if isinstance(target, ast.Name) and target.id == "command":
            return True
        if isinstance(target, ast.Attribute) and target.attr == "command":
            return True
    return False


def _unbounded() -> list[str]:
    offenders: list[str] = []
    for rel, module, source in _modules():
        aliases = _aliases(module, source)
        for node in ast.walk(module):
            if isinstance(node, ast.ClassDef) and _is_query_params(node):
                for item in node.body:
                    if (
                        isinstance(item, ast.AnnAssign)
                        and isinstance(item.target, ast.Name)
                        and item.target.id in PAGE_NAMES
                        and not _bounded(item.annotation, item.value, aliases, source)
                    ):
                        offenders.append(
                            f"{rel}:{item.lineno} {node.name}.{item.target.id}"
                        )
            elif isinstance(
                node, (ast.FunctionDef, ast.AsyncFunctionDef)
            ) and _is_command(node):
                args = node.args.args + node.args.kwonlyargs
                for arg in args:
                    if arg.arg in PAGE_NAMES and not _bounded(
                        arg.annotation, None, aliases, source
                    ):
                        offenders.append(f"{rel}:{arg.lineno} {node.name}({arg.arg})")
    return offenders


def _copies() -> list[str]:
    offenders: list[str] = []
    for rel, module, _source in _modules():
        for node in module.body:
            targets: list[ast.expr] = []
            value: ast.expr | None = None
            if isinstance(node, ast.Assign):
                targets, value = node.targets, node.value
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                targets, value = [node.target], node.value
            for target in targets:
                if (
                    isinstance(target, ast.Name)
                    and COPY_NAME.match(target.id)
                    and isinstance(value, ast.Constant)
                    and value.value == 1000
                ):
                    offenders.append(f"{rel}:{node.lineno} {target.id}")
    return offenders


def test_every_page_field_is_the_platforms() -> None:
    offenders = _unbounded()
    assert not offenders, (
        "a listing's limit/offset is hyperdjango.limits.PageLimit / PageOffset "
        "(or a named view ceiling, le=NAME): " + ", ".join(offenders)
    )


def test_no_literal_copy_of_the_page_ceiling() -> None:
    offenders = _copies()
    assert not offenders, (
        "REQUEST_MAX_LIMIT is read through hyperdjango.limits, never copied as "
        "a literal: " + ", ".join(offenders)
    )


class _Page(QueryParams):
    limit: PageLimit = 50
    trail: PageLimit | None = None


def test_a_query_string_reaches_the_bound_optional_or_not() -> None:
    """A query string is text: ``PageLimit`` and ``PageLimit | None`` are
    both read as an int and then bounded (the optional form used to stay a
    string and be refused as 'Expected int')."""
    page = _Page.model_validate_strings({"limit": "7", "trail": "5"})
    assert (page.limit, page.trail) == (7, 5)
    try:
        _Page.model_validate_strings({"trail": "0"})
    except ValidationErrors as refused:
        assert "at least 1" in str(refused)
    else:
        raise AssertionError("trail=0 was accepted")


def test_the_field_reads_the_setting_at_the_check() -> None:
    assert _Page(limit=7).limit == 7
    with override_setting("REQUEST_MAX_LIMIT", 5):
        try:
            _Page(limit=7)
        except ValidationErrors as refused:
            assert "REQUEST_MAX_LIMIT" in str(refused)
        else:
            raise AssertionError("a limit above the lowered ceiling was accepted")


def test_a_page_of_nothing_is_refused() -> None:
    try:
        _Page(limit=0)
    except ValidationErrors as refused:
        assert "at least 1" in str(refused)
    else:
        raise AssertionError("limit=0 was accepted")


def test_a_command_option_reads_the_setting_at_parse() -> None:
    """The dead-letter listings take ``--limit`` as ``PageLimit``: past the
    lowered ceiling the parser refuses it before the command runs."""
    with override_setting("REQUEST_MAX_LIMIT", 5):
        outcome = invoke("messaging dead-letters list", ["--limit", "6"])
    assert outcome.exit_code == USAGE_ERROR
