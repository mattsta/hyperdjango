"""Gate: the database never reaches into a JSON value to decide something.

The owner's rule: every fact the database filters, joins, orders by or
updates — or code reads to decide what to do — is its own typed column (or
rows of its own table), never a field inside a JSON column. JSON is for opaque
payloads stored and returned whole: a job's kwargs and result, an event's
detail shown as it is, a session's free-form data. A field inside a document
is not indexable as a column is, has no type the database checks, and a
read-modify-write into it races (the flash-message list merged into
``hyper_sessions.data``, a job marked not idempotent through ``jsonb_set``).

This gate reads the SQL the platform (``hyperdjango/``) and the bundled
services (``services/``) ship — every string literal in their Python (an
f-string's placeholders read as ``{}``; docstrings and bare string statements
are prose, not SQL) and every ``.sql``/``.plpgsql`` file (``--`` comments
stripped) — and refuses SQL that reaches into a JSON value:

* the path operators ``->``, ``->>``, ``#>``, ``#>>`` and key deletion
  ``#-``, followed by a key (a quoted literal, a ``$N`` bind, an index, a
  placeholder);
* containment and key-existence on a JSON value (``@>``/``<@`` against a
  jsonb literal or bind, ``?``/``?|``/``?&`` with a quoted key or an array);
* a merge into a document (``jsonb ||``) and key removal (``- 'key'``);
* the functions that rewrite or unpack a document: ``jsonb_set``,
  ``jsonb_insert``, ``jsonb_array_elements``, ``jsonb_each``,
  ``jsonb_object_keys``, ``jsonb_extract_path``, ``jsonb_path_*``,
  ``jsonb_array_length``, ``jsonb_typeof`` (and their ``json_`` spellings).

A site that must stay — a JSON response document assembled in SQL, an opaque
payload projected for display, PostgreSQL's own catalog JSON — says why on
the line, or the line before it (or before the literal it sits in):
``# json-field: <why it is not a fact the database decides on>`` (``--
json-field:`` in a SQL file). An annotation with no reason fails, and so does
one that marks nothing.
"""

import ast
import re
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

ROOTS = ("hyperdjango", "services")
SQL_PATTERNS = ("*.sql", "*.plpgsql")

#: The annotation, in a Python comment or a SQL one, and the reason after it.
_ANNOTATION = re.compile(r"(?:#|--)\s*json-field:(?P<why>.*)")

#: A key after a path operator: a quoted literal, a bind, an index, an
#: f-string placeholder, a path array literal.
_KEY = r"""\s*(?:'|\$\d|\d|\{)"""

#: What makes a Python string literal SQL rather than prose, markup or a
#: script: an upper-case SQL keyword, a ``$N`` bind, a ``::type`` cast or a
#: ``where_raw`` placeholder. An operator shape in a literal with none of these
#: (``f"welcome -> {user}"``, a JavaScript ternary ``x?'a':'b'``, a field's
#: description naming the column a fact used to live in) is not SQL. The
#: document functions below are judged without it: their names are SQL alone.
_SQL_CONTEXT = re.compile(
    r"\b(?:SELECT|UPDATE|INSERT|DELETE|WHERE|FROM|RETURNING|JOIN|SET|AND|OR"
    r"|CASE|WHEN|COALESCE)\b|\$\d|::\s*[a-z]|\{\d+\}"
)

#: What reaching into a JSON value looks like in SQL text, by name; the
#: operator shapes, which only SQL context tells from prose.
_OPERATOR_SHAPES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("path operator ->>/->", re.compile(r"""[\w)\]"']\s*->>?""" + _KEY)),
    ("path operator #>/#>>", re.compile(r"#>>?" + _KEY)),
    ("key deletion #-", re.compile(r"#-" + _KEY)),
    (
        "containment @>/<@ on a json value",
        re.compile(
            r"(?:@>|<@)\s*(?:\$\d+\s*::\s*jsonb?\b|'[\[{]|jsonb?_build_|to_jsonb?\()"
        ),
    ),
    (
        "key existence ?/?|/?&",
        re.compile(
            r"\w\s+\?[|&]?\s+(?:'|\$\d|ARRAY\b|[A-Za-z_]\w*(?:\.\w+)?\b(?!\s*:))"
        ),
    ),
    (
        "jsonb || merge",
        re.compile(
            r"(?:::\s*jsonb?\s*\|\||\|\|\s*(?:\$\d+\s*::\s*jsonb?\b|jsonb?_build_object|'\{))"
        ),
    ),
    (
        "key removal - 'key'",
        re.compile(r"""(?:::\s*jsonb?|[\w)])\s+-\s+'(?:[A-Za-z_]\w*|\{\})'(?!\s*::)"""),
    ),
)

#: The functions that rewrite or unpack a document.
_FUNCTION_SHAPE = (
    "document function",
    re.compile(
        r"\bjsonb?_(?:set(?:_lax)?|insert|array_elements(?:_text)?|each(?:_text)?"
        r"|object_keys|extract_path(?:_text)?|path_\w+|array_length|typeof)\s*\(",
        re.IGNORECASE,
    ),
)

_SHAPES = (*_OPERATOR_SHAPES, _FUNCTION_SHAPE)

#: An f-string placeholder as the source spells it (``{KEY}``), read as the
#: literal's text reads it (``{}``) when locating the line a shape is on.
_PLACEHOLDER = re.compile(r"\{[A-Za-z_][^{}]*\}")


@dataclass(frozen=True, slots=True)
class Finding:
    path: str
    line: int
    shape: str
    text: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.shape}: {self.text}"


@dataclass(frozen=True, slots=True)
class Annotation:
    path: str
    line: int
    why: str


#: The shape only a column's type tells apart: containment and key existence
#: (``@>``, ``<@``, ``?``) are array and range operators too, so against a
#: bind they are judged by the column on their left — a JSONB column some
#: shipped model declares.
_COLUMN_SHAPE = "containment/existence on a JSON column"


def column_pattern(json_columns: frozenset[str]) -> re.Pattern[str] | None:
    """``<json column> @>|<@|?|?||?& `` for the columns named."""
    if not json_columns:
        return None
    names = "|".join(sorted(re.escape(c) for c in json_columns))
    return re.compile(rf"\b(?:{names})\s*(?:@>|<@|\?[|&]?)\s")


def shapes_in(text: str, columns: re.Pattern[str] | None = None) -> list[str]:
    """The names of the JSON-reaching shapes ``text`` — known to be SQL —
    holds."""
    found = [name for name, pattern in _SHAPES if pattern.search(text)]
    if columns is not None and columns.search(text):
        found.append(_COLUMN_SHAPE)
    return found


def literal_shapes(text: str, columns: re.Pattern[str] | None = None) -> list[str]:
    """The JSON-reaching shapes a Python string literal holds: the operator
    shapes only when the literal reads as SQL."""
    if _SQL_CONTEXT.search(text):
        return shapes_in(text, columns)
    name, pattern = _FUNCTION_SHAPE
    return [name] if pattern.search(text) else []


def _is_json_annotation(node: ast.expr) -> bool:
    """``dict``/``list`` (bare or subscripted), optionally ``| None``."""
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return _is_json_annotation(node.left) or _is_json_annotation(node.right)
    if isinstance(node, ast.Subscript):
        node = node.value
    return isinstance(node, ast.Name) and node.id in ("dict", "list")


def _declares_its_own_type(value: ast.expr | None) -> bool:
    """Whether a field names a column type of its own (``db_type=``, e.g.
    ``BIGINT[]``) or is built by something other than ``Field``: not JSONB."""
    if not isinstance(value, ast.Call):
        return False
    if not (isinstance(value.func, ast.Name) and value.func.id == "Field"):
        return True
    return any(keyword.arg == "db_type" for keyword in value.keywords)


def _is_model(node: ast.ClassDef) -> bool:
    """A class whose nested ``Meta`` assigns ``table`` — a database model."""
    for item in node.body:
        if isinstance(item, ast.ClassDef) and item.name == "Meta":
            for stmt in item.body:
                if isinstance(stmt, ast.Assign) and any(
                    isinstance(t, ast.Name) and t.id == "table" for t in stmt.targets
                ):
                    return True
    return False


def json_columns_in(tree: ast.Module) -> frozenset[str]:
    """The JSONB columns the models in ``tree`` declare: fields annotated
    ``dict``/``list`` with no column type of their own."""
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and _is_model(node):
            for item in node.body:
                if (
                    isinstance(item, ast.AnnAssign)
                    and isinstance(item.target, ast.Name)
                    and _is_json_annotation(item.annotation)
                    and not _declares_its_own_type(item.value)
                ):
                    found.add(item.target.id)
    return frozenset(found)


def _literal_text(node: ast.expr) -> str | None:
    """The SQL a string literal spells, an f-string's values as ``{}``."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for value in node.values:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                parts.append(value.value)
            else:
                parts.append("{}")
        return "".join(parts)
    return None


def _prose_ids(tree: ast.Module) -> frozenset[int]:
    """The ids of string nodes that are statements on their own: docstrings
    and bare strings, prose rather than SQL anything executes."""
    return frozenset(
        id(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Expr)
        and isinstance(node.value, (ast.Constant, ast.JoinedStr))
    )


def _literals(tree: ast.Module) -> list[tuple[ast.expr, str]]:
    """Every string literal in ``tree`` that is not prose, outermost only (an
    f-string's constant parts are read as the f-string)."""
    prose = _prose_ids(tree)
    inner: set[int] = set()
    found: list[tuple[ast.expr, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            inner.update(id(v) for v in node.values)
    for node in ast.walk(tree):
        if id(node) in prose or id(node) in inner:
            continue
        if isinstance(node, (ast.Constant, ast.JoinedStr)):
            text = _literal_text(node)
            if text is not None:
                found.append((node, text))
    return found


def _annotated(lines: list[str], *candidates: int) -> bool:
    """Whether a json-field annotation sits on any of the 1-based
    ``candidates`` lines or the line before each."""
    for line in candidates:
        for index in (line - 1, line - 2):
            if 0 <= index < len(lines) and _ANNOTATION.search(lines[index]):
                return True
    return False


def python_findings(
    source: str, path: str, columns: re.Pattern[str] | None = None
) -> list[Finding]:
    """The unannotated JSON-reaching SQL in one Python source."""
    lines = source.splitlines()
    tree = ast.parse(source)
    found: list[Finding] = []
    for node, text in _literals(tree):
        names = literal_shapes(text, columns)
        if not names:
            continue
        start = node.lineno
        end = node.end_lineno if node.end_lineno is not None else start
        # The physical line the shape is on; a shape split across the pieces
        # of an implicit concatenation is reported at the literal's start.
        hit_lines = [
            n
            for n in range(start, end + 1)
            if shapes_in(_PLACEHOLDER.sub("{}", lines[n - 1]), columns)
        ]
        line = hit_lines[0] if hit_lines else start
        if _annotated(lines, line, start):
            continue
        found.append(Finding(path, line, ", ".join(names), lines[line - 1].strip()))
    return found


def _strip_sql_comment(line: str) -> str:
    """``line`` without a trailing ``--`` comment outside a quoted literal."""
    quoted = False
    for index, char in enumerate(line):
        if char == "'":
            quoted = not quoted
        elif not quoted and line.startswith("--", index):
            return line[:index]
    return line


def sql_findings(
    source: str, path: str, columns: re.Pattern[str] | None = None
) -> list[Finding]:
    """The unannotated JSON-reaching SQL in one SQL file."""
    lines = source.splitlines()
    found: list[Finding] = []
    for number, raw in enumerate(lines, start=1):
        names = shapes_in(_strip_sql_comment(raw), columns)
        if names and not _annotated(lines, number):
            found.append(Finding(path, number, ", ".join(names), raw.strip()))
    return found


def annotations_in(source: str, path: str) -> list[Annotation]:
    return [
        Annotation(path, number, match.group("why").strip())
        for number, line in enumerate(source.splitlines(), start=1)
        if (match := _ANNOTATION.search(line)) is not None
    ]


def _is_test_path(relative: str) -> bool:
    parts = relative.split("/")
    name = parts[-1]
    return (
        any(p == "tests" or p.endswith("_tests") for p in parts[:-1])
        or name.startswith("test_")
        or name == "conftest.py"
    )


def shipped_sources() -> list[tuple[str, str]]:
    """(path relative to the repo, text) for every shipped Python and SQL
    file under the roots, tests excluded."""
    out: list[tuple[str, str]] = []
    for root in ROOTS:
        files = list(shipped(REPO_ROOT / root, "*.py"))
        for pattern in SQL_PATTERNS:
            files.extend(shipped(REPO_ROOT / root, pattern))
        for file in sorted(files):
            relative = file.relative_to(REPO_ROOT).as_posix()
            if _is_test_path(relative):
                continue
            text = read_source(file)
            if text is not None:
                out.append((relative, text))
    return out


def shipped_json_columns(sources: list[tuple[str, str]]) -> frozenset[str]:
    """Every JSONB column a shipped model declares."""
    found: set[str] = set()
    for path, text in sources:
        if path.endswith(".py"):
            found.update(json_columns_in(ast.parse(text)))
    return frozenset(found)


@dataclass(frozen=True, slots=True)
class Shipped:
    """The shipped sources and the JSON-column shape their models give."""

    sources: list[tuple[str, str]]
    columns: re.Pattern[str] | None


#: Read once per run: every test below judges the same tree.
_SHIPPED: list[Shipped] = []


def shipped_tree() -> Shipped:
    if not _SHIPPED:
        sources = shipped_sources()
        _SHIPPED.append(Shipped(sources, column_pattern(shipped_json_columns(sources))))
    return _SHIPPED[0]


def findings_of(
    path: str, text: str, columns: re.Pattern[str] | None = None
) -> list[Finding]:
    if path.endswith(".py"):
        return python_findings(text, path, columns)
    return sql_findings(text, path, columns)


def test_no_shipped_sql_reaches_into_a_json_value() -> None:
    tree = shipped_tree()
    offenders = [
        str(finding)
        for path, text in tree.sources
        for finding in findings_of(path, text, tree.columns)
    ]
    assert offenders == [], (
        "SQL reaches into a JSON value: a fact the database filters, joins, "
        "orders by or updates is a typed column (or rows of its own table). "
        "Move it there; a genuinely opaque site says why with "
        "`# json-field: <why>` on the line or the line before:\n  "
        + "\n  ".join(offenders)
    )


def test_every_annotation_gives_its_reason() -> None:
    empty = [
        f"{a.path}:{a.line}"
        for path, text in shipped_tree().sources
        for a in annotations_in(text, path)
        if not a.why
    ]
    assert empty == [], (
        "a `json-field:` annotation names why the site is opaque; these say "
        "nothing:\n  " + "\n  ".join(empty)
    )


def _marks_something(
    path: str, text: str, annotation: Annotation, columns: re.Pattern[str] | None
) -> bool:
    """Whether removing ``annotation`` makes a finding appear: it marks a
    real site rather than standing beside nothing."""
    lines = text.splitlines()
    bare = _ANNOTATION.sub("", lines[annotation.line - 1])
    lines[annotation.line - 1] = bare if bare.strip() else "#"
    before = {(f.line, f.text) for f in findings_of(path, text, columns)}
    after = {(f.line, f.text) for f in findings_of(path, "\n".join(lines), columns)}
    return after != before


def test_every_annotation_marks_a_site() -> None:
    tree = shipped_tree()
    stale = [
        f"{a.path}:{a.line}"
        for path, text in tree.sources
        for a in annotations_in(text, path)
        if not _marks_something(path, text, a, tree.columns)
    ]
    assert stale == [], (
        "`json-field:` annotations beside no JSON-reaching SQL (the site moved "
        "or was fixed; remove the annotation):\n  " + "\n  ".join(stale)
    )


# ── The detector, on planted sources ────────────────────────────────────────


def test_the_detector_flags_a_planted_json_filter() -> None:
    source = "SQL = \"SELECT id FROM t WHERE data->>'x' = $1\"\n"
    found = python_findings(source, "planted.py")
    assert [f.line for f in found] == [1]
    assert "path operator" in found[0].shape


def test_the_detector_accepts_an_annotated_site() -> None:
    same_line = (
        "SQL = \"SELECT data->>'x' FROM t\"  "
        "# json-field: an opaque payload projected for display\n"
    )
    line_before = (
        "# json-field: PostgreSQL's catalog JSON, not a column of ours\n"
        "SQL = \"SELECT data->>'x' FROM t\"\n"
    )
    assert python_findings(same_line, "planted.py") == []
    assert python_findings(line_before, "planted.py") == []


def test_the_detector_finds_every_shape_it_names() -> None:
    planted = {
        "path operator ->>/->": "WHERE data -> 'k' IS NOT NULL",
        "path operator #>/#>>": "WHERE data #>> '{a,b}' = $1",
        "key deletion #-": "SET data = data #- '{a}'",
        "containment @>/<@ on a json value": "WHERE tags @> $1::jsonb",
        "key existence ?/?|/?&": "WHERE data ? 'k' OR types ? $3 OR t ? e.kind",
        "jsonb || merge": "SET data = data || $2::jsonb",
        "key removal - 'key'": "SET data = data::jsonb - 'fork'",
        "document function": "SET data = jsonb_set(data, '{a}', $2)",
    }
    for name, sql in planted.items():
        assert name in shapes_in(sql), (name, sql)


def test_the_detector_reads_json_columns_from_the_models() -> None:
    models = (
        "class Job(Model):\n"
        "    class Meta:\n"
        "        table = 'jobs'\n"
        "    tags: dict[str, str] = Field(default_factory=dict)\n"
        "    kinds: list[str] = Field(default_factory=list)\n"
        "    path: list[int] = Field(default_factory=list, db_type='BIGINT[]')\n"
        "    secret: str = create_field(EncryptedField())\n"
        "class Form:\n"
        "    extra: dict[str, str] = {}\n"
    )
    columns = json_columns_in(ast.parse(models))
    assert columns == frozenset({"tags", "kinds"})
    pattern = column_pattern(columns)
    source = (
        'A = f"SELECT id FROM jobs WHERE tags @> ${n}"\n'
        'B = "SELECT id FROM jobs WHERE kinds ? $1"\n'
        'C = "SELECT id FROM jobs WHERE path @> $1::bigint[]"\n'
    )
    assert [f.line for f in python_findings(source, "planted.py", pattern)] == [1, 2]


def test_the_detector_leaves_python_and_plain_sql_alone() -> None:
    source = (
        '"""A docstring that shows data->>\'x\' as prose."""\n'
        "def f(a: int) -> str:\n"
        "    d = {'k': 1}\n"
        "    d['k'] -= 1\n"
        '    return f"{a} -> {d}"\n'
        "Q = \"SELECT 1 FROM t WHERE at < NOW() - '5 minutes'::interval\"\n"
        'R = "SELECT id FROM t WHERE hierarchy @> ARRAY[$1]::bigint[]"\n'
        "S = \"SELECT a - b FROM t WHERE x = $1 AND y <> 'k'\"\n"
        'T = "see the arrow -> here"\n'
        "U = \"b.textContent = (t === 'dark') ? 'sun' : 'moon'; x?'a':'b'\"\n"
        "V = Field(description=\"it used to live in admin_data->>'k', unindexed\")\n"
    )
    assert python_findings(source, "planted.py") == []


def test_the_detector_reads_f_strings_and_sql_files() -> None:
    source = (
        "KEY = '_m'\n"
        "SQL = (\n"
        "    'UPDATE s SET '\n"
        "    f\"data = ($2::jsonb - '{KEY}') \"\n"
        "    'WHERE id = $1'\n"
        ")\n"
    )
    found = python_findings(source, "planted.py")
    assert [f.line for f in found] == [4]
    sql = (
        "-- a comment naming data->>'x' is not SQL\n"
        "SELECT id FROM t WHERE data->>'x' = 'y';\n"
        "-- json-field: a catalog document, shown as-is\n"
        "SELECT p->>'name' FROM pg_catalog_json;\n"
    )
    assert [f.line for f in sql_findings(sql, "planted.sql")] == [2]


def test_a_reasonless_annotation_is_seen() -> None:
    source = "x = 1  # json-field:\ny = 2  # json-field: a payload shown as-is\n"
    reasons = [a.why for a in annotations_in(source, "planted.py")]
    assert reasons == ["", "a payload shown as-is"]
