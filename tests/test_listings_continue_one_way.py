"""Gate: a listing continues one way, a ledger is read from a position one way.

"Give me the next page" was spelled five ways (``?cursor=``, ``?after=`` with
a raw id or slug, ``?before=``, ``?before_id=``, ``?after_seq=``) and answered
four ways (``next_cursor``, ``next_after``, ``next_before``, a response
``cursor`` that was really a ledger position), the rows under ``results``,
``keys``, ``invites``, ``entries``, ``events``, ``ads``, ``items`` or a bare
list. There are two different things behind those spellings, and each has
ONE spelling:

* **Continuing a listing** -- rows in some order, the next page of them. In:
  ``?cursor=<opaque>`` (``cursor=`` in Python, ``--cursor`` on a CLI), the
  previous page's ``next_cursor``. Out: the rows under ``results`` and
  ``next_cursor`` (null on the last page). The cursor is
  :mod:`hyperdjango.keyset`'s: signed, bound to the listing, and to its
  owner through ``keyset_page(scope=)`` -- the reader never builds or
  compares one.
* **Reading an append-only ledger from a position** -- a gapless or
  monotonic sequence the reader compares, persists and never moves
  backwards (a change hub's ids, an IRX feed's seqs, an attempt log's seqs).
  In: ``?after=<position>``, a number. Out: the entries under ``entries`` and
  ``next_after``, the position to ask from next; a hub's latest position is
  its ``head``.

Refused in ``hyperdjango/`` and ``services/`` (their test directories
aside), with no allowlist:

* a request parameter, ``QueryParams`` field, CLI flag, function parameter
  or class field named ``before``/``before_id``/``after_id``/``after_seq``/
  ``next_before`` (``before`` only as a request parameter or flag: a
  purge's ``before=`` cut-off is a datetime, not a continuation);
* an ``after`` read from a request that is not parsed as a number
  (``bounded_int``), or a ``QueryParams`` ``after`` that is not an ``int``,
  and a ``QueryParams`` ``cursor`` that is not a string;
* a CLI flag ``--after`` (no CLI reads a ledger by position; a listing
  continues by ``--cursor``);
* a dict literal (a response, a frame, a signed document) with a ``cursor``
  key -- a listing answers ``next_cursor``, a ledger ``next_after`` or
  ``head``; the one ``cursor`` key a program writes is the query parameter
  it builds with ``urlencode`` -- or with a retired key;
* a dict literal or ``Serializer`` pairing ``next_cursor`` with anything but
  ``results``, or ``next_after`` with anything but ``entries``;
* a template or script building ``?before=``/``?before_id=``/``?after_id=``/
  ``?after_seq=``;
* an ``except`` that catches ``CursorRefused``: a present cursor that is not
  the listing's (malformed, tampered, another owner's) is a 400 naming why,
  never caught and read as the first page -- only an absent one is;
* a model named ``…Cursor``: what a program stores is how far it read a
  ledger (``IrxImportPosition``, a ``Watermark``), and a listing's cursor is
  never stored.

Page-numbered views (``offset`` with a total and page numbers: the job
list, a DAG run's jobs, an asset's partition grid, REST's PageNumber and
LimitOffset styles) are neither concept and are not matched.
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

_ROOTS = ("hyperdjango", "services")
#: Directories of tests inside the scanned roots: they speak to the routes,
#: they do not declare them.
_TEST_DIRS = frozenset({"pyjobby_tests", "tests"})

#: Spellings of a continuation that are gone, wherever a name is declared.
RETIRED_NAMES = frozenset({"before_id", "after_id", "after_seq", "next_before"})
#: Request parameters that are gone (``before`` too: no listing pages back by
#: a raw id any more).
RETIRED_PARAMS = RETIRED_NAMES | {"before"}
#: CLI flags that are gone.
RETIRED_FLAGS = frozenset(
    {"--after", "--before", "--before-id", "--after-id", "--after-seq"}
)
#: The one key each continuation's rows sit under.
ROWS_OF = {"next_cursor": "results", "next_after": "entries"}

_PARAM_RECEIVERS = frozenset({"request", "GET", "query_params", "params"})
_TEMPLATE_PARAM = re.compile(r"[?&](?:before|before_id|after_id|after_seq)=")


def _receiver_name(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _param_read(node: ast.AST) -> str | None:
    """The literal name a ``request.query("x")`` / ``request.GET.get("x")``
    reads, or None."""
    if not (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in ("query", "get")
        and _receiver_name(node.func.value) in _PARAM_RECEIVERS
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and isinstance(node.args[0].value, str)
    ):
        return None
    return node.args[0].value


def _called(node: ast.AST, name: str) -> bool:
    return isinstance(node, ast.Call) and _receiver_name(node.func) == name


def _base_names(node: ast.ClassDef) -> set[str]:
    return {_receiver_name(base) for base in node.bases}


def _annotation_text(node: ast.expr | None) -> str:
    return "" if node is None else ast.unparse(node)


def _class_fields(node: ast.ClassDef) -> dict[str, ast.AnnAssign]:
    return {
        stmt.target.id: stmt
        for stmt in node.body
        if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name)
    }


def _string_keys(node: ast.Dict) -> set[str]:
    return {
        key.value
        for key in node.keys
        if isinstance(key, ast.Constant) and isinstance(key.value, str)
    }


def _flag_strings(node: ast.Call) -> list[str]:
    return [
        arg.value
        for arg in node.args
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str)
    ]


def violations_in(source: str, label: str) -> list[str]:
    """Every retired or mixed continuation spelling in one Python source."""
    tree = ast.parse(source, filename=label)
    parents: dict[ast.AST, ast.AST] = {
        child: parent
        for parent in ast.walk(tree)
        for child in ast.iter_child_nodes(parent)
    }

    def inside_call(node: ast.AST, name: str) -> bool:
        current = parents.get(node)
        while current is not None and not isinstance(current, ast.stmt):
            if _called(current, name):
                return True
            current = parents.get(current)
        return False

    found: list[str] = []
    for node in ast.walk(tree):
        where = f"{label}:{getattr(node, 'lineno', 0)}"
        read = _param_read(node)
        if read in RETIRED_PARAMS:
            found.append(f"{where}: a request parameter {read!r}")
        elif read == "after" and not inside_call(node, "bounded_int"):
            found.append(
                f"{where}: ?after= read without bounded_int -- a ledger "
                f"position is a number; a listing continues by ?cursor="
            )
        if isinstance(node, ast.Call) and _receiver_name(node.func) in (
            "add_argument",
            "Option",
        ):
            for flag in _flag_strings(node):
                if flag in RETIRED_FLAGS:
                    found.append(f"{where}: a CLI flag {flag!r} (--cursor continues)")
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            arguments = node.args
            for arg in (*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs):
                if arg.arg in RETIRED_NAMES:
                    found.append(f"{where}: a parameter {arg.arg!r} of {node.name}()")
        if (
            isinstance(node, ast.ClassDef)
            and node.name.endswith("Cursor")
            and "Model" in _base_names(node)
        ):
            found.append(
                f"{where}: a model {node.name} -- a stored reading position is a "
                f"ledger's (a position, a watermark); a listing's cursor is "
                f"never stored"
            )
        if isinstance(node, ast.ClassDef):
            fields = _class_fields(node)
            for name in fields.keys() & RETIRED_NAMES:
                found.append(f"{where}: a field {name!r} of {node.name}")
            if "QueryParams" in _base_names(node):
                after = fields.get("after")
                if after is not None and _annotation_text(after.annotation) != "int":
                    found.append(
                        f"{where}: {node.name}.after is "
                        f"{_annotation_text(after.annotation)!r}, not a position "
                        f"(int); a listing continues by cursor"
                    )
                cursor = fields.get("cursor")
                if cursor is not None and "str" not in _annotation_text(
                    cursor.annotation
                ):
                    found.append(f"{where}: {node.name}.cursor is not an opaque str")
            if "Serializer" in _base_names(node):
                for continuation, rows in ROWS_OF.items():
                    if continuation in fields and rows not in fields:
                        found.append(
                            f"{where}: {node.name} has {continuation} without "
                            f"its rows under {rows!r}"
                        )
        if (
            isinstance(node, ast.ExceptHandler)
            and node.type is not None
            and "CursorRefused" in ast.unparse(node.type)
        ):
            found.append(
                f"{where}: catches CursorRefused -- a present cursor that is "
                f"not the listing's is a 400, never read as the first page"
            )
        if isinstance(node, ast.Dict):
            keys = _string_keys(node)
            for key in sorted(keys & RETIRED_NAMES):
                found.append(f"{where}: a key {key!r}")
            if "cursor" in keys and not inside_call(node, "urlencode"):
                found.append(
                    f"{where}: a key 'cursor' -- a listing answers next_cursor, "
                    f"a ledger next_after (and its head)"
                )
            for continuation, rows in ROWS_OF.items():
                if continuation in keys and rows not in keys:
                    found.append(
                        f"{where}: {continuation} without its rows under {rows!r} "
                        f"(beside {sorted(keys - {continuation})})"
                    )
    return found


def template_violations_in(source: str, label: str) -> list[str]:
    """A retired continuation parameter built into a template or script."""
    return [
        f"{label}:{number}: builds {match.group(0)!r}"
        for number, line in enumerate(source.splitlines(), start=1)
        for match in _TEMPLATE_PARAM.finditer(line)
    ]


def _is_test_path(path: Path) -> bool:
    return bool(_TEST_DIRS & set(path.relative_to(REPO_ROOT).parts))


def _scan() -> list[str]:
    out: list[str] = []
    for root in _ROOTS:
        for pattern, judge in (
            ("*.py", violations_in),
            ("*.html", template_violations_in),
            ("*.js", template_violations_in),
        ):
            for path in shipped(REPO_ROOT / root, pattern):
                if _is_test_path(path):
                    continue
                source = read_source(path)
                if source is None:
                    continue
                out += judge(source, str(path.relative_to(REPO_ROOT)))
    return out


def test_the_gate_refuses_every_retired_spelling() -> None:
    assert violations_in('before = _page_query(request.query("before"))\n', "a.py")
    assert violations_in('x = request.GET.get("before_id")\n', "b.py")
    assert violations_in('x = request.query("after_seq")\n', "c.py")
    assert violations_in('x = request.query("after") or ""\n', "d.py"), (
        "an after read as an opaque string"
    )
    assert not violations_in(
        'x = bounded_int(request.query("after", "0") or "0", name="after")\n', "e.py"
    ), "a ledger position"
    assert violations_in(
        "class Q(QueryParams):\n    before_id: int | None = None\n", "f.py"
    )
    assert violations_in("class Q(QueryParams):\n    after: str = ''\n", "g.py")
    assert not violations_in("class Q(QueryParams):\n    after: int = 0\n", "h.py")
    assert violations_in("class Q(QueryParams):\n    cursor: int = 0\n", "i.py")
    assert not violations_in(
        "class Q(QueryParams):\n    cursor: str | None = None\n", "j.py"
    )
    assert violations_in('p.add_argument("--after", default="")\n', "k.py")
    assert violations_in("def f(db, *, before_id: int | None = None): ...\n", "l.py")
    assert not violations_in("def purge(model, *, before): ...\n", "m.py"), (
        "a purge cut-off"
    )
    assert violations_in('x = {"events": e, "cursor": 3, "reset": False}\n', "n.py")
    assert violations_in('x = {"type": "wake", "cursor": 3}\n', "o.py")
    assert not violations_in('q = urlencode({"cursor": c, "org": s})\n', "p.py")
    assert violations_in('x = {"keys": k, "next_cursor": c}\n', "q.py")
    assert violations_in('x = {"results": r, "next_after": 3}\n', "r.py")
    assert violations_in('x = {"invites": i, "next_before": 3}\n', "s.py")
    assert not violations_in('x = {"results": r, "next_cursor": c}\n', "t.py")
    assert not violations_in('x = {"entries": e, "next_after": 3}\n', "u.py")
    assert violations_in(
        "class P(Serializer):\n    keys: list = 1\n    next_cursor: str = 1\n", "v.py"
    )
    assert violations_in(
        "try:\n    p = decode_cursor(c, s)\nexcept CursorRefused:\n    p = None\n",
        "v2.py",
    ), "a refused cursor read as the first page"
    assert violations_in(
        "try:\n    f()\nexcept (ValueError, keyset.CursorRefused):\n    pass\n", "v3.py"
    )
    assert violations_in(
        "class FeedCursor(TimestampMixin, Model):\n    seen: int = 0\n", "v4.py"
    ), "a stored ledger position named cursor"
    assert not violations_in(
        "class FeedPosition(TimestampMixin, Model):\n    seen: int = 0\n", "v5.py"
    )
    assert template_violations_in('<a href="?after_seq={{ n }}">', "w.html")
    assert template_violations_in("fetch(`/x?a=1&before=${b}`)", "x.js")
    assert not template_violations_in('<a href="?cursor={{ c }}">', "y.html")


def test_the_scan_reads_the_emitters_of_both_spellings() -> None:
    """Not vacuous: the scanned tree holds the listings and ledgers this gate
    judges, and each of them states its continuation the one way."""
    scanned = {
        str(path.relative_to(REPO_ROOT))
        for root in _ROOTS
        for path in shipped(REPO_ROOT / root, "*.py")
        if not _is_test_path(path)
    }
    for emitter in (
        "hyperdjango/orgs/routes.py",
        "hyperdjango/jobs/attempt_logs.py",
        "services/hypermanager/app.py",
        "services/marketplace/federation/api.py",
    ):
        assert emitter in scanned, emitter
        source = read_source(REPO_ROOT / emitter)
        assert source is not None
        assert '"next_cursor"' in source or '"next_after"' in source, emitter


def test_listings_continue_by_cursor_and_ledgers_read_from_after() -> None:
    found = _scan()
    assert not found, (
        f"{len(found)} continuation spelling(s) outside the two the platform "
        "owns. A listing takes ?cursor= (keyset_page) and answers results + "
        "next_cursor; a ledger takes ?after=<int> and answers entries + "
        "next_after:\n" + "\n".join(found)
    )
