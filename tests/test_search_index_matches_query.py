"""Gate: a full-text index and the query that should use it come from one place.

PostgreSQL uses an expression index only for a query stating the identical
expression. Written twice — a ``to_tsvector(...)`` string in
``Meta.indexes`` and another in a handler — the two drift, and a search that
cannot use its index still returns the right rows, so nothing says so:
hypernews indexed ``title || COALESCE(text, '')`` and queried ``title || text``;
hyperticket indexes ``title || ' ' || description`` and queries the per-column
``SearchVector`` form. ``Meta.search = SearchSpec(...)`` is the one
declaration: ``hyper setup`` renders the GIN index from its vector and
``QuerySet.search()`` renders the match from the same vector
(``scripts/test_search_spec.py`` EXPLAINs the two together).

The fuzzy (trigram) half has the same shape of drift, worse: pg_trgm indexes
serve its operators (``%``, ``%>``), never the ``similarity()`` function, so
hyperticket's ``similarity("title", q) > 0.15`` beside a ``gin_trgm_ops``
index read every row. ``SearchSpec(trigram=(...))`` declares the fuzzy
columns; their indexes and the ``%>`` match come from it
(``scripts/test_search_spec.py`` EXPLAINs the trigram index into the plan).

This gate holds the code to that. Refused: an ``Index(expressions=...)`` whose
expression is a ``to_tsvector(...)`` anywhere in ``hyperdjango/`` or
``services/`` (declare ``Meta.search``); under ``services/``, a string literal
stating ``to_tsvector(`` or a ``*to_tsquery(`` function (call ``.search()``),
a hand-built ``SearchVector(...)`` (the spec builds it), an ``Index`` with a
trigram operator class (declare ``trigram=``), a string literal stating a
trigram similarity function, and a hand-built ``Trigram*(...)`` expression.
The allowlist names sites that predate the rule; it only shrinks — an entry
whose site is gone fails here.
"""

import ast
import re
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, repo_files, shipped  # noqa: E402

#: (kind, path from the repo root) → why it is still here. Only shrinks.
_ALLOWED: dict[tuple[str, str], str] = {}

_FTS_SQL = re.compile(r"\bto_tsvector\s*\(|\b\w*to_tsquery\s*\(")
_TRIGRAM_SQL = re.compile(r"\b(?:strict_)?(?:word_)?similarity\s*\(")
_TRIGRAM_EXPRESSIONS = frozenset(
    {
        "TrigramSimilarity",
        "TrigramDistance",
        "TrigramWordSimilarity",
        "TrigramWordDistance",
    }
)


@dataclass(frozen=True, slots=True)
class Site:
    """One hand-written full-text expression."""

    kind: str
    path: str
    line: int


def _called(node: ast.Call) -> str | None:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _docstrings(tree: ast.Module) -> set[int]:
    """The ids of the docstring constants (text about SQL, not SQL)."""
    found: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(
            node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
        ):
            body = node.body
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
            ):
                found.add(id(body[0].value))
    return found


def sites_in(source: str, path: str, *, service: bool) -> list[Site]:
    """Every hand-written full-text index or query ``source`` holds."""
    tree = ast.parse(source)
    # Text about SQL, and an index's own expression (reported as an index).
    skipped = _docstrings(tree)
    found: list[Site] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            called = _called(node)
            if called == "Index":
                for keyword in node.keywords:
                    if keyword.arg == "opclasses" and service:
                        for text in ast.walk(keyword.value):
                            if (
                                isinstance(text, ast.Constant)
                                and isinstance(text.value, str)
                                and "trgm" in text.value
                            ):
                                skipped.add(id(text))
                                found.append(Site("trigram_index", path, node.lineno))
                    if keyword.arg != "expressions":
                        continue
                    for text in ast.walk(keyword.value):
                        if (
                            isinstance(text, ast.Constant)
                            and isinstance(text.value, str)
                            and "to_tsvector" in text.value
                        ):
                            skipped.add(id(text))
                            found.append(Site("tsvector_index", path, node.lineno))
            elif called == "SearchVector" and service:
                found.append(Site("search_vector", path, node.lineno))
            elif called in _TRIGRAM_EXPRESSIONS and service:
                found.append(Site("trigram_expression", path, node.lineno))
        elif (
            service
            and isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in skipped
        ):
            if _FTS_SQL.search(node.value):
                found.append(Site("fts_sql", path, node.lineno))
            if _TRIGRAM_SQL.search(node.value):
                found.append(Site("trigram_sql", path, node.lineno))
    return found


def _tree_sites() -> list[Site]:
    tracked = repo_files(REPO_ROOT)
    found: list[Site] = []
    for top in ("hyperdjango", "services"):
        for path in sorted(shipped((REPO_ROOT / top), "*.py")):
            if path not in tracked:
                continue
            source = read_source(path)
            if source is None:
                continue
            found.extend(
                sites_in(
                    source,
                    str(path.relative_to(REPO_ROOT)),
                    service=top == "services",
                )
            )
    return found


def test_the_detector_finds_each_shape() -> None:
    source = (
        '"""to_tsvector( in a docstring is prose."""\n'
        "class Meta:\n"
        "    indexes = [Index(expressions=(\"to_tsvector('english', title)\",))]\n"
        "sql = \"WHERE body @@ plainto_tsquery('english', $1)\"\n"
        'vector = SearchVector(["title"])\n'
        'trgm = Index(fields=("title",), using="gin", opclasses=("gin_trgm_ops",))\n'
        "fuzzy = 'OR similarity(\"title\", {idx}) > 0.15'\n"
        'sim = TrigramSimilarity("title", q)\n'
    )
    kinds = sorted(s.kind for s in sites_in(source, "x.py", service=True))
    assert kinds == [
        "fts_sql",
        "search_vector",
        "trigram_expression",
        "trigram_index",
        "trigram_sql",
        "tsvector_index",
    ], kinds


def test_every_full_text_index_comes_from_a_search_spec() -> None:
    offending = [
        f"{s.path}:{s.line}: {s.kind}"
        for s in _tree_sites()
        if (s.kind, s.path) not in _ALLOWED
    ]
    assert not offending, (
        "a full-text index or query is hand-written; declare the document once "
        "with Meta.search = SearchSpec(...) and query it with .search():\n  "
        + "\n  ".join(offending)
    )


def test_the_allowlist_only_names_live_sites() -> None:
    live = {(s.kind, s.path) for s in _tree_sites()}
    stale = sorted(
        f"{kind}: {path}" for kind, path in _ALLOWED if (kind, path) not in live
    )
    assert not stale, (
        "these allowlist entries name a site that is gone; delete them:\n  "
        + "\n  ".join(stale)
    )
