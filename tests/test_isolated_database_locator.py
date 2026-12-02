"""Validation gate: an isolated test reads its database from the one authority.

A ``# hyper-test: db_isolated`` or ``# hyper-test: e2e`` file declares that it
needs a database of its own — it creates tables, drops them, inserts rows at
known primary keys and counts what it finds. The runner honours that by minting
one database per run and a schema per file, and passing the locator that names
both in ``DATABASE_URL``.

What most of those files wrote was::

    DB_URL = os.environ.get("DATABASE_URL", "postgres://localhost/hyperdjango_test")

Under the runner the default never fires, so the line looks harmless. Run the
file directly, or in a shell whose ``DATABASE_URL`` still points at the shared
development database, and it fires every time: the file declares isolation, gets
none, and nothing says so. Two such runs at once drop each other's tables
mid-test and collide on each other's fixture primary keys, and the failure lands
in whichever run happens to be reading at the time — never the one that caused
it, and reading as a code regression because the code is the only thing that
looks different from a passing run.

``hyperdjango.testkit.isolated_database_url()`` is that declaration enforced: it
returns the locator the runner provided and REFUSES both "no locator" and "a
locator naming a shared database", with a message saying how to get one. This
gate is the ratchet that keeps files on it.

The first version of this gate refused two spellings — an environment read of a
locator variable through ``os.environ`` itself, and a string constant naming a
shared database — and a dozen files went on choosing their own database in
spellings it did not look for::

    return f"postgresql://{user}:{password}@{host}:{port}/{dbname}"
    db_url = env.get("DATABASE_URL", "")            # env is os.environ.copy()
    DB_URL = f"postgres://{os.environ.get('USER')}@localhost/{DB_NAME}"
    database=os.environ.get("DATABASE_URL", "postgres://localhost/…")   # inside
                                              # the source of a generated app

Every one of those reassembles a locator out of parts, and the parts are never
the whole. The runner's locator carries the schema this file's tables belong in
(``?options=-csearch_path%3D…``); a URL rebuilt from ``PGHOST``/``PGPORT``/the
OS user carries none, so a file that looked isolated created its tables in
``public`` next to every other file that did the same, and the isolation the
marker promised existed only in the database name. So the shapes refused here
are now:

* an environment read of a locator variable through ANY receiver — ``os.environ``
  directly, a copy of it, ``os.getenv``, ``setdefault``;
* a URL assembled at runtime — an f-string, ``%``, ``+`` or ``.format()`` whose
  literal part carries a ``postgres://`` / ``postgresql://`` scheme;
* a ``postgres://`` URL written out as a string constant, wherever it appears,
  including inside the source of an app a test generates and runs.

A URL that is a FIXTURE rather than a locator — a DSN fed to a parser, a
redaction vector, an address chosen because nothing answers there — says so with
``# db-url-fixture: <why>``, the marker the sibling connection-URL check already
uses, attached to its statement or to the ``def`` of a function whose whole
subject is parsing them. The reason then sits next to the code and the
file-level carve-out list stays empty, because there is no file this cannot be
said about statement by statement.
"""

import ast
import re
import sys
from dataclasses import dataclass
from pathlib import Path

from hyperdjango.testkit import SHARED_DATABASES, database_name

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = REPO_ROOT / "scripts"

sys.path.insert(0, str(SCRIPTS))

from _slop_markers import has_marker  # noqa: E402

#: The resource kinds that are given a database of their own, and must
#: therefore not choose one.
_ISOLATED_KINDS = frozenset({"db_isolated", "e2e"})

_MARKER = re.compile(r"#\s*hyper-test:\s*(\w+)")

#: Environment variables that name the database a test will act on.
_LOCATOR_VARS = frozenset({"DATABASE_URL", "HYPER_DATABASE_URL", "PGDATABASE"})

#: A PostgreSQL URL anywhere inside a string — including inside the source of a
#: program a test writes out and runs, which is where one of them was hiding.
_URL_IN_TEXT = re.compile(r"postgres(?:ql)?://[^\s\"'`)\\]*")

#: The escape hatch, shared with ``scripts/check_no_hardcoded_db_user.py``: this
#: URL is a fixture, and the reason is required.
MARKER_NAME = "db-url-fixture"

# Files that build their locator some other way, with the reason. A new entry
# needs a reason of the same kind — a file whose locator CANNOT be
# isolated_database_url(), not one that has simply not been converted.
_ALLOWED: dict[str, str] = {}


@dataclass(frozen=True, slots=True)
class LocatorHit:
    """One place a file decided for itself which database it may destroy."""

    path: Path
    lineno: int
    line: str
    why: str

    def __str__(self) -> str:
        return f"{self.path.name}:{self.lineno}: {self.line}  — {self.why}"


def _sources(root: Path) -> list[Path]:
    return sorted(root.glob("test_*.py"))


def _kind(text: str) -> str:
    match = _MARKER.search(text)
    return match.group(1) if match else ""


def _is_locator_read(node: ast.expr) -> bool:
    """A locator variable read out of the environment, through any receiver.

    ``os.environ["DATABASE_URL"]``, ``os.environ.get(...)``, ``os.getenv(...)``,
    ``env.get(...)`` where ``env`` is a copy of the environment, and
    ``setdefault``, which reads and writes in one call. The receiver is not
    checked, because the receiver is the part that varied: the files that evaded
    the first version of this gate read through a local copy.

    ``pop`` is not on the list — removing an inherited locator so a subprocess
    starts clean is the opposite of choosing a database — and neither is a
    STORE, which is how a test passes the locator it was given downwards.
    """
    if isinstance(node, ast.Subscript):
        return bool(
            isinstance(node.ctx, ast.Load)
            and isinstance(node.slice, ast.Constant)
            and node.slice.value in _LOCATOR_VARS
        )
    if not isinstance(node, ast.Call) or not node.args:
        return False
    first = node.args[0]
    if not isinstance(first, ast.Constant) or first.value not in _LOCATOR_VARS:
        return False
    func = node.func
    return isinstance(func, ast.Attribute) and func.attr in {
        "get",
        "getenv",
        "setdefault",
    }


def _has_scheme(value: str) -> bool:
    return "postgres://" in value or "postgresql://" in value


def _writes_a_url(node: ast.expr) -> bool:
    """A PostgreSQL URL written out as a constant, wherever it sits.

    The whole string is searched rather than parsed, so a URL inside the source
    of a generated app — a multi-line string the test writes to disk and runs —
    counts exactly as much as one on its own line. It is the same locator.
    """
    return (
        isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and bool(_URL_IN_TEXT.search(node.value))
    )


def _builds_a_url(node: ast.expr) -> bool:
    """A locator assembled at runtime out of pieces.

    An f-string, a ``%`` or ``+`` on a literal carrying the scheme, or
    ``"postgres://{}/{}".format(...)``. Assembling is the defect whatever comes
    out of it: the pieces a file can reach do not include the schema the runner
    put on the locator, so the result names the right database and the wrong
    tables.
    """
    if isinstance(node, ast.JoinedStr):
        return any(
            isinstance(part, ast.Constant)
            and isinstance(part.value, str)
            and _has_scheme(part.value)
            for part in node.values
        )
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Mod, ast.Add)):
        left = node.left
        return (
            isinstance(left, ast.Constant)
            and isinstance(left.value, str)
            and _has_scheme(left.value)
        )
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "format"
    ):
        target = node.func.value
        return (
            isinstance(target, ast.Constant)
            and isinstance(target.value, str)
            and _has_scheme(target.value)
        )
    return False


def _shared_database_named(node: ast.expr) -> str:
    """The shared database a constant names, or "" — worth saying on its own."""
    if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
        return ""
    for found in _URL_IN_TEXT.findall(node.value):
        name = database_name(found)
        if name in SHARED_DATABASES:
            return name
    return ""


def _docstring_lines(tree: ast.Module) -> frozenset[int]:
    """Lines held by a docstring, which is prose and connects to nothing."""
    held: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(
            node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
        ):
            continue
        body = node.body
        if not body or not isinstance(body[0], ast.Expr):
            continue
        first = body[0].value
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            held.update(
                range(body[0].lineno, (body[0].end_lineno or body[0].lineno) + 1)
            )
    return frozenset(held)


def _statement_spans(tree: ast.Module) -> list[tuple[int, int]]:
    """Every statement's line span, innermost first."""
    spans = [
        (node.lineno, node.end_lineno or node.lineno)
        for node in ast.walk(tree)
        if isinstance(node, ast.stmt)
    ]
    spans.sort(key=lambda span: span[1] - span[0])
    return spans


def _is_exempt(
    lineno: int,
    lines: list[str],
    statements: list[tuple[int, int]],
    enclosing_defs: dict[int, list[int]],
) -> bool:
    """Whether a justified marker is attached to this line's statement or function.

    A marker attached to a statement covers that statement; a marker attached to
    a ``def`` covers the function, because a URL parser's vectors arrive as a
    table and one reason above the table says more than the same reason copied
    onto every row.
    """
    for start in enclosing_defs.get(lineno, ()):
        if has_marker(lines, start, start, MARKER_NAME):
            return True
    for start, end in statements:
        if start <= lineno <= end and has_marker(lines, start, end, MARKER_NAME):
            return True
    return False


def _enclosing_defs(tree: ast.Module) -> dict[int, list[int]]:
    """For every line, the ``def`` lines of the functions that contain it."""
    found: dict[int, list[int]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for line in range(node.lineno, (node.end_lineno or node.lineno) + 1):
            found.setdefault(line, []).append(node.lineno)
    return found


def check_file(path: Path) -> list[LocatorHit]:
    """Every place ``path`` chooses a database instead of reading the one it got.

    An empty list for a file that is not an isolated test: a unit file connects
    to nothing, and an e2e file that runs against a service's own database is
    told so by the runner.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        # Another test file created and deleted this script mid-scan (the
        # schema-isolation and extra-database detectors do); it has no locator
        # to judge.
        return []
    if _kind(text) not in _ISOLATED_KINDS:
        return []
    try:
        tree = ast.parse(text)
    except SyntaxError:  # pragma: no cover - a broken file fails elsewhere
        return []
    lines = text.splitlines()
    prose = _docstring_lines(tree)
    statements = _statement_spans(tree)
    enclosing = _enclosing_defs(tree)
    hits: dict[int, LocatorHit] = {}
    for node in ast.walk(tree):
        # Every shape judged below is an expression, and every expression
        # carries the line it starts on.
        if not isinstance(node, ast.expr):
            continue
        lineno = node.lineno
        if lineno in prose or lineno in hits:
            continue
        shared = _shared_database_named(node)
        if shared:
            why = f"names the shared database {shared!r}"
        elif _is_locator_read(node):
            why = "reads the locator out of the environment"
        elif _builds_a_url(node):
            why = "assembles a database URL out of parts"
        elif _writes_a_url(node):
            why = "writes a database URL of its own"
        else:
            continue
        if _is_exempt(lineno, lines, statements, enclosing):
            continue
        hits[lineno] = LocatorHit(
            path=path, lineno=lineno, line=lines[lineno - 1].strip(), why=why
        )
    return [hits[line] for line in sorted(hits)]


def _offenders(root: Path) -> dict[str, list[str]]:
    """Files whose locator is built locally, mapped to the offending lines."""
    found: dict[str, list[str]] = {}
    for path in _sources(root):
        hits = check_file(path)
        if hits:
            found[path.name] = [str(hit) for hit in hits]
    return found


def test_an_isolated_file_does_not_choose_its_own_database():
    offenders = _offenders(SCRIPTS)
    unexpected = [
        line
        for name, hits in sorted(offenders.items())
        if name not in _ALLOWED
        for line in hits
    ]
    assert not unexpected, (
        "a db_isolated or e2e file is given a database of its own and must not "
        "pick one — read it from `hyperdjango.testkit.isolated_database_url()` "
        "(or `isolated_native_pool()` for a raw pg.zig pool), which refuses a "
        "missing locator and a shared one and carries the schema the runner "
        "gave this file. A URL that is a fixture rather than a locator says so "
        "with `# db-url-fixture: <why>`:\n\n" + "\n".join(unexpected)
    )


def test_every_carve_out_is_still_needed():
    """A converted file must leave the list, or the list stops meaning anything."""
    stale = sorted(set(_ALLOWED) - set(_offenders(SCRIPTS)))
    assert not stale, (
        "these files no longer build their own database locator — drop them "
        f"from _ALLOWED: {stale}"
    )


def _fixture(tmp_path: Path, name: str, body: str) -> Path:
    path = tmp_path / f"test_{name}.py"
    path.write_text("# hyper-test: db_isolated\n" + body, encoding="utf-8")
    return path


#: Every spelling a real file got a database with, in the words it used. Each
#: is checked on its own so a gate that stops seeing one says which one.
_EVADING_SPELLINGS: tuple[tuple[str, str], ...] = (
    (
        "an f-string rebuilt from PG*",
        "import os\n"
        'host = os.environ.get("PGHOST", "localhost")\n'
        'URL = f"postgresql://u:p@{host}:5432/hd_run_1"\n',
    ),
    ("a .format() locator", 'URL = "postgres://localhost/{}".format("hd_run_1")\n'),
    ("a %-formatted locator", 'URL = "postgres://localhost/%s" % name\n'),
    ("a concatenated locator", 'URL = "postgres://localhost/" + name\n'),
    (
        "a read through a copy of the environment",
        "import os\nenv = os.environ.copy()\nURL = env.get('DATABASE_URL', '')\n",
    ),
    ("os.getenv", "import os\nURL = os.getenv('HYPER_DATABASE_URL')\n"),
    (
        "a setdefault locator",
        "import os\nos.environ.setdefault('DATABASE_URL', 'postgres://h/d')\n",
    ),
    ("a constant locator", 'URL = "postgresql://localhost/hd_x"\n'),
    (
        "a locator read out of a subscript",
        'import os\nURL = os.environ["DATABASE_URL"]\n',
    ),
)


def test_the_gate_catches_every_spelling_that_evaded_it(tmp_path):
    """Each line here is one a real file used to get a database with."""
    missed = [
        why
        for index, (why, body) in enumerate(_EVADING_SPELLINGS)
        if not check_file(_fixture(tmp_path, f"spelling_{index}", body))
    ]
    assert not missed, "these locator spellings slipped past the gate: " + ", ".join(
        missed
    )


def test_the_gate_catches_a_locator_hidden_in_generated_source(tmp_path):
    """One file's locator lived inside the app source it wrote out and ran."""
    generated = _fixture(
        tmp_path,
        "generated",
        'APP = """\nimport os\n'
        'app = HyperApp(database=os.environ.get("DATABASE_URL", '
        '"postgres://localhost/hyperdjango_test"))\n"""\n',
    )
    hits = check_file(generated)
    assert hits, "a locator inside generated source slipped past"
    assert "shared database" in hits[0].why, hits[0].why


def test_the_gate_leaves_the_correct_shapes_alone(tmp_path):
    """Precision matters: a gate that flags the fix gets blanket-suppressed."""
    authority = _fixture(
        tmp_path,
        "authority",
        "from hyperdjango.testkit import isolated_database_url\n"
        "URL = isolated_database_url()\n",
    )
    assert not check_file(authority), "the authority itself must be accepted"

    passing_down = _fixture(
        tmp_path,
        "passing_down",
        "import os\n"
        "from hyperdjango.testkit import isolated_database_url\n"
        'os.environ["DATABASE_URL"] = isolated_database_url()\n'
        'os.environ.pop("HYPER_DATABASE_URL", None)\n',
    )
    assert not check_file(passing_down), "passing the locator down must be accepted"

    marked_statement = _fixture(
        tmp_path,
        "marked_statement",
        "# db-url-fixture: parser input, never dialed\n"
        'parsed = urlparse("postgres://u:p@h:5433/d")\n',
    )
    assert not check_file(marked_statement), "a marked statement must be accepted"

    marked_function = _fixture(
        tmp_path,
        "marked_function",
        "# db-url-fixture: this whole function parses locators\n"
        "def check_split():\n"
        '    a = split("postgres://u@h/db")\n'
        '    b = split("postgres://u@h/db?search_path=t1")\n',
    )
    assert not check_file(marked_function), "a marked function must be accepted"

    bare_marker = _fixture(
        tmp_path,
        "bare_marker",
        "# db-url-fixture\nparsed = urlparse('postgres://u@h/d')\n",
    )
    assert check_file(bare_marker), "a marker with no reason must exempt nothing"

    not_isolated = tmp_path / "test_unit.py"
    not_isolated.write_text(
        '# hyper-test: unit\nURL = "postgres://localhost/hyperdjango_test"\n',
        encoding="utf-8",
    )
    assert not check_file(not_isolated), "a unit file has no database to choose"
