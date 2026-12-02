"""Gate: the service e2e files read response fields strictly.

A ``_json(r)`` helper that answers ``{}`` for a body it cannot parse, then
``.get("field", default)`` on the result, reads a renamed or removed field as
its default. Where the default equals the value a check expects, the check
cannot fail; elsewhere the failure surfaces far from its cause. The class was
found twice in one week, each time costing a full-suite run to trace.

Response bodies are read through ``hyperdjango.testkit.reads`` (``field``,
``nullable``, ``obj``, ``objs`` ...) and ``E2EResponse.expect``/``.field``,
which raise naming the missing or mistyped field. ``optional`` is the one
accessor for a field the contract lets be absent.

The same idiom then hid inside a response holder: three tours each carried a
``Res`` dataclass whose ``get(self, key, default=None)`` returned
``self.data.get(key, default)``, over a client that set ``data = None`` when a
body did not parse. ``res.get("usage", {}).get("tokens", 0)`` read a removed
field as zero, and the scan below could not see it — the receiver was a
client's response object, not a parsed body, and the default lived in a
method.

The scan covers every test that reads a service's or an app's responses:
each ``scripts/test_e2e_*.py``; every other ``scripts/test_*.py`` that imports
the e2e harness (``e2e_helper``, a running server) or an in-process response
client (``hyperdjango.testing`` — ``TestClient`` — and
``hyperdjango.testkit.e2e``); and every ``scripts/`` module those import,
transitively (``_marketplace_e2e`` and the other per-service support modules).
In those files it refuses:

1. a function that parses a response (``.json``, ``json.loads``) and returns
   an empty ``{}``/``[]`` — the lenient-parse helper;
2. ``.get(`` on a parsed response body. A body is what ``_json(...)``,
   ``r.json``, ``r.expect(...)``, ``r.expect_list(...)``, ``r.object()``,
   ``obj``/``nullable_obj``/``objs``/``arr`` or ``json.loads`` produce; a name
   bound from a body, an item iterated out of one, a subscript of one, and a
   parameter annotated ``JSONObject`` are bodies too (tracked per function);
3. a class method that returns ``self.<attr>.get(<one of its parameters>,
   ...)`` — the lenient accessor method, a ``.get(key, default)`` forwarded
   over whatever the object holds (``headers`` and ``cookies`` are transport
   metadata, not bodies, and are not counted); and
4. a ``try`` that parses a response and whose ``except`` assigns or returns
   ``None``/``{}``/``[]`` — the swallowed parse that turns a body that is not
   JSON into an empty one. A body that must be JSON fails at its read; a page
   is kept as text and never parsed.

A line carrying ``# lenient: <why>`` is the only opt-out: the reason says why
that read may default.
"""

from __future__ import annotations

import ast
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, repo_files  # noqa: E402

SCRIPTS = REPO_ROOT / "scripts"
MARKER = "# lenient:"

# Calls whose result is a parsed response body.
_BODY_CALLS = frozenset(
    {
        "_json",
        "expect",
        "expect_list",
        "object",
        "obj",
        "nullable_obj",
        "objs",
        "arr",
        "loads",
    }
)
# Parameter annotations that declare a parsed response body.
_BODY_ANNOTATIONS = frozenset({"JSONObject"})


@dataclass(frozen=True, slots=True)
class Finding:
    path: str
    line: int
    what: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.what}"


def local_imports(source: str) -> list[str]:
    """The top-level module names ``source`` imports (``from m import ...``
    and ``import m``, absolute only) — resolved against ``scripts/`` by the
    caller, so a shared e2e helper module is scanned with the files that
    use it."""
    names: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names.append(node.module.split(".")[0])
        elif isinstance(node, ast.Import):
            names.extend(alias.name.split(".")[0] for alias in node.names)
    return names


#: The modules whose import marks a test file as one that reads responses:
#: the e2e harness (a running server) and the in-process clients.
_RESPONSE_CLIENTS = frozenset(
    {"e2e_helper", "hyperdjango.testing", "hyperdjango.testkit.e2e"}
)


def _reads_responses(source: str) -> bool:
    """Whether a test file drives a service or an app and reads its answers:
    it imports the e2e harness or an in-process client."""
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            if node.module in _RESPONSE_CLIENTS:
                return True
        elif isinstance(node, ast.Import):
            if any(alias.name in _RESPONSE_CLIENTS for alias in node.names):
                return True
    return False


def e2e_files() -> list[Path]:
    """Every test file that reads a service's or an app's responses — each
    ``scripts/test_e2e_*.py``, and any other ``scripts/test_*.py`` that
    imports the e2e harness (``e2e_helper``) or an in-process client
    (``hyperdjango.testing``'s ``TestClient``, ``hyperdjango.testkit.e2e``)
    — the service-driving tests named otherwise (``test_hyperticket_app``,
    ``test_websocket_stress``, ``test_service_hardening`` …) and the tests
    that drive an app in process (``test_error_surfaces``,
    ``test_exception_status_contract`` …) — and every ``scripts/`` module
    those import,
    transitively: a lenient read moved into a shared helper, or a helper's
    helper, is still a lenient read."""
    tracked = repo_files(REPO_ROOT)
    files: list[Path] = []
    for path in sorted(SCRIPTS.glob("test_*.py")):
        if path not in tracked:
            continue
        source = read_source(path)
        if source is None:
            continue
        if path.name.startswith("test_e2e_") or _reads_responses(source):
            files.append(path)
    seen = set(files)
    pending = list(files)
    helpers: list[Path] = []
    while pending:
        source = read_source(pending.pop())
        if source is None:
            continue
        for name in local_imports(source):
            module = SCRIPTS / f"{name}.py"
            if module in seen or module not in tracked:
                continue
            seen.add(module)
            helpers.append(module)
            pending.append(module)
    return files + sorted(helpers)


def _call_name(node: ast.AST) -> str:
    if isinstance(node, ast.Call):
        func = node.func
        if isinstance(func, ast.Name):
            return func.id
        if isinstance(func, ast.Attribute):
            return func.attr
    return ""


def _is_body(node: ast.AST, bodies: set[str], calls: frozenset[str]) -> bool:
    """Whether ``node`` evaluates to a parsed response body. ``calls`` names
    the functions whose result is one (the readers, and this file's helpers
    that return a body)."""
    if isinstance(node, ast.Name):
        return node.id in bodies
    if isinstance(node, ast.Attribute) and node.attr == "json":
        return True
    if isinstance(node, ast.Subscript):
        return _is_body(node.value, bodies, calls)
    if isinstance(node, ast.Call):
        if _call_name(node) in calls:
            return True
        # ``body.get(...)`` is itself a body read: the chain is a body.
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr == "get":
            return _is_body(func.value, bodies, calls)
    if isinstance(node, ast.BoolOp):
        return any(_is_body(v, bodies, calls) for v in node.values)
    if isinstance(node, ast.IfExp):
        return _is_body(node.body, bodies, calls) or _is_body(
            node.orelse, bodies, calls
        )
    if isinstance(node, ast.Tuple):
        return any(_is_body(v, bodies, calls) for v in node.elts)
    return False


def _targets(target: ast.AST) -> list[str]:
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, ast.Tuple | ast.List):
        return [n for t in target.elts for n in _targets(t)]
    return []


def _annotation_name(node: ast.expr | None) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.BinOp):  # ``JSONObject | None``
        return _annotation_name(node.left) or _annotation_name(node.right)
    return ""


def _bodies_of(fn: ast.AST, calls: frozenset[str]) -> set[str]:
    """Every name in ``fn`` bound to a body, to a fixpoint (``b = a`` after
    ``a = _json(r)`` makes ``b`` a body)."""
    bodies: set[str] = set()
    if isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
        args = fn.args
        for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs):
            if _annotation_name(arg.annotation) in _BODY_ANNOTATIONS:
                bodies.add(arg.arg)
    while True:
        before = len(bodies)
        for node in ast.walk(fn):
            if isinstance(node, ast.Assign) and _is_body(node.value, bodies, calls):
                for target in node.targets:
                    bodies.update(_targets(target))
            elif (
                isinstance(node, ast.AnnAssign | ast.AugAssign | ast.NamedExpr)
                and node.value is not None
                and _is_body(node.value, bodies, calls)
            ):
                bodies.update(_targets(node.target))
            elif isinstance(node, ast.For | ast.AsyncFor | ast.comprehension):
                if _is_body(node.iter, bodies, calls):
                    bodies.update(_targets(node.target))
        if len(bodies) == before:
            return bodies


def _body_returning(
    functions: list[ast.FunctionDef | ast.AsyncFunctionDef],
) -> frozenset[str]:
    """The reader calls plus every function of the file that returns a body
    (``def _view(...): return _json(...)``), to a fixpoint."""
    calls = set(_BODY_CALLS)
    while True:
        before = len(calls)
        frozen = frozenset(calls)
        for fn in functions:
            if fn.name in calls:
                continue
            bodies = _bodies_of(fn, frozen)
            for node in ast.walk(fn):
                if (
                    isinstance(node, ast.Return)
                    and node.value is not None
                    and _is_body(node.value, bodies, frozen)
                ):
                    calls.add(fn.name)
                    break
        if len(calls) == before:
            return frozenset(calls)


def _returns_empty(node: ast.expr | None) -> bool:
    if isinstance(node, ast.Dict) and not node.keys:
        return True
    if isinstance(node, ast.List) and not node.elts:
        return True
    if isinstance(node, ast.IfExp):
        return _returns_empty(node.body) or _returns_empty(node.orelse)
    return False


def _parses(fn: ast.AST) -> bool:
    for node in ast.walk(fn):
        if isinstance(node, ast.Attribute) and node.attr == "json":
            return True
        if _call_name(node) == "loads":
            return True
    return False


def _empty_or_none(node: ast.expr | None) -> bool:
    """``None``, ``{}`` or ``[]`` — what a swallowed parse substitutes."""
    if node is None:  # a bare ``return``
        return True
    if isinstance(node, ast.Constant) and node.value is None:
        return True
    return _returns_empty(node)


# What an HTTP response exposes its body as, to a client parsing it.
_RESPONSE_BODY_ATTRS = frozenset({"body", "text", "content"})


def _parses_response(stmt: ast.AST) -> bool:
    """Whether ``stmt`` parses an HTTP response: reads ``.json`` (the
    property or the method), or ``loads`` a response's ``.body``/``.text``/
    ``.content``. A WebSocket frame's payload is a message, not a response,
    and is not counted."""
    for node in ast.walk(stmt):
        if isinstance(node, ast.Attribute) and node.attr == "json":
            return True
        if _call_name(node) != "loads" or not isinstance(node, ast.Call):
            continue
        for arg in ast.walk(node):
            if isinstance(arg, ast.Attribute) and arg.attr in _RESPONSE_BODY_ATTRS:
                return True
    return False


def _swallowed_parses(tree: ast.AST) -> list[int]:
    """The lines of every ``except`` that answers a failed response parse
    with ``None``/``{}``/``[]``: the ``try`` body parses a response and a
    handler assigns or returns an empty stand-in."""
    lines: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Try | ast.TryStar):
            continue
        if not any(_parses_response(stmt) for stmt in node.body):
            continue
        for handler in node.handlers:
            for inner in ast.walk(handler):
                if (
                    isinstance(inner, ast.Assign | ast.AnnAssign)
                    and _empty_or_none(inner.value)
                ) or (isinstance(inner, ast.Return) and _empty_or_none(inner.value)):
                    lines.append(inner.lineno)
    return lines


# A client's transport maps: a header or cookie lookup is not a body read.
_TRANSPORT_ATTRS = frozenset({"headers", "cookies", "set_cookies"})


def _self_attr(node: ast.expr, receiver: str) -> str:
    """The first attribute below ``receiver`` that ``node`` reads
    (``self.data.get`` → ``data``; ``self.data["k"].get`` → ``data``), or
    "" when ``node`` is not rooted in ``receiver``."""
    attr = ""
    while isinstance(node, ast.Attribute | ast.Subscript):
        if isinstance(node, ast.Attribute):
            attr = node.attr
        node = node.value
    if isinstance(node, ast.Name) and node.id == receiver:
        return attr
    return ""


def _lenient_accessors(tree: ast.AST) -> list[tuple[int, str]]:
    """``(line, Class.method)`` for every method that returns
    ``self.<attr>.get(<one of its parameters>, ...)``: a ``.get(key,
    default)`` forwarded over the object's state, which reads a renamed or
    removed field of whatever it holds as the default."""
    found: list[tuple[int, str]] = []
    for cls in ast.walk(tree):
        if not isinstance(cls, ast.ClassDef):
            continue
        for fn in cls.body:
            if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            positional = [*fn.args.posonlyargs, *fn.args.args]
            if not positional:
                continue
            receiver = positional[0].arg
            params = {a.arg for a in (*positional[1:], *fn.args.kwonlyargs)}
            for ret in ast.walk(fn):
                if not isinstance(ret, ast.Return) or ret.value is None:
                    continue
                for call in ast.walk(ret.value):
                    if not (
                        isinstance(call, ast.Call)
                        and isinstance(call.func, ast.Attribute)
                        and call.func.attr == "get"
                        and call.args
                        and isinstance(call.args[0], ast.Name)
                        and call.args[0].id in params
                    ):
                        continue
                    attr = _self_attr(call.func.value, receiver)
                    if attr and attr not in _TRANSPORT_ATTRS:
                        found.append((call.lineno, f"{cls.name}.{fn.name}"))
    return found


def scan_source(source: str, name: str) -> list[Finding]:
    tree = ast.parse(source)
    lines = source.splitlines()

    def marked(line: int) -> bool:
        return MARKER in lines[line - 1]

    found: list[Finding] = []
    seen: set[tuple[int, int]] = set()
    functions = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
    ]
    for fn in functions:
        if _parses(fn):
            for node in ast.walk(fn):
                if (
                    isinstance(node, ast.Return)
                    and _returns_empty(node.value)
                    and not marked(node.lineno)
                ):
                    found.append(
                        Finding(
                            name,
                            node.lineno,
                            f"{fn.name}() parses a response and returns an empty "
                            "default: read it with E2EResponse.expect/.object",
                        )
                    )
    flagged_returns = {f.line for f in found}
    for line in _swallowed_parses(tree):
        if line in flagged_returns or marked(line):
            continue
        found.append(
            Finding(
                name,
                line,
                "a failed response parse becomes None/{}/[]: let a body that "
                "must be JSON fail at its read (E2EResponse.expect/.object); "
                "keep a page as text and do not parse it",
            )
        )
    for line, method in _lenient_accessors(tree):
        if marked(line):
            continue
        found.append(
            Finding(
                name,
                line,
                f"{method}() forwards .get(key, default) over what it holds: a "
                "lenient accessor; read the body with E2EResponse.expect/"
                ".object and hyperdjango.testkit.reads",
            )
        )
    calls = _body_returning(functions)
    for scope in [tree, *functions]:
        bodies = _bodies_of(scope, calls) if scope is not tree else set()
        for node in ast.walk(scope):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "get"
                and _is_body(node.func.value, bodies, calls)
            ):
                continue
            key = (node.lineno, node.col_offset)
            if key in seen or marked(node.lineno):
                continue
            seen.add(key)
            found.append(
                Finding(
                    name,
                    node.lineno,
                    ".get() on a response body: read the field with "
                    "hyperdjango.testkit.reads (field/nullable/obj/objs), or "
                    "optional() with a '# lenient: <why>' marker",
                )
            )
    return sorted(found, key=lambda f: (f.path, f.line))


def scan(paths: list[Path]) -> list[Finding]:
    found: list[Finding] = []
    for path in paths:
        source = read_source(path)
        if source is None:
            continue
        found.extend(scan_source(source, str(path.relative_to(REPO_ROOT))))
    return found


def test_e2e_reads_are_strict() -> None:
    files = e2e_files()
    assert files, "no e2e files found — the glob is stale"
    found = scan(files)
    assert not found, (
        f"{len(found)} lenient response read(s) in the service e2e files:\n"
        + "\n".join(str(f) for f in found[:80])
    )


def test_scope_covers_every_service_and_its_shared_helpers() -> None:
    """The scope is every service's e2e file and the helper modules they
    import — not one service's (the gate once covered only marketplace)."""
    names = {path.name for path in e2e_files()}
    assert "e2e_helper.py" in names, sorted(names)
    assert "_marketplace_e2e.py" in names, sorted(names)
    for service in ("multi_tenant", "bookstore_api", "content_hub", "task_queue"):
        assert f"test_e2e_{service}.py" in names, sorted(names)


def test_local_imports_names_both_import_forms() -> None:
    source = (
        "import json\n"
        "from e2e_helper import AppRunner\n"
        "from hyperdjango.testkit.reads import field\n"
        "from . import sibling\n"
    )
    assert local_imports(source) == ["json", "e2e_helper", "hyperdjango"]


def test_detector_flags_the_lenient_helper() -> None:
    source = (
        "def _json(r):\n"
        "    try:\n"
        "        data = r.json\n"
        "    except ValueError:\n"
        "        return {}\n"
        "    return data if isinstance(data, dict) else {}\n"
    )
    found = scan_source(source, "x.py")
    assert [f.line for f in found] == [5, 6], found


def test_detector_flags_get_on_bodies() -> None:
    source = (
        "def f(r, s, body: JSONObject):\n"
        "    a = _json(r).get('id', '')\n"  # 2: direct
        "    v = r.expect(201)\n"
        "    w = v\n"
        "    x = w.get('net')\n"  # 5: through two bindings
        "    for line in objs(v, 'lines'):\n"
        "        line.get('side')\n"  # 7: an item of a body
        "    [y.get('p') for y in v['items']]\n"  # 8: a subscript's items
        "    body.get('k')\n"  # 9: an annotated parameter
        "    r.json.get('k')\n"  # 10: the property
        "    s.get('/api/me')\n"  # 11: a Session, not a body
        "    r.headers.get('etag')\n"  # 12: headers, not a body
        "    body.get('opt')  # lenient: absent before the first run\n"  # 13
        "    _view(r).get('net')\n"  # 14: a helper that returns a body
        "def _view(r):\n"
        "    return r.expect(200)\n"
    )
    found = scan_source(source, "x.py")
    assert [f.line for f in found] == [2, 5, 7, 8, 9, 10, 14], found


def test_detector_ignores_strict_reads() -> None:
    source = (
        "def f(r):\n"
        "    body = r.expect(200)\n"
        "    uid = field(body, 'id', str)\n"
        "    app = nullable(body, 'client_app', str)\n"
        "    return uid, app\n"
    )
    assert scan_source(source, "x.py") == []


def test_detector_flags_a_lenient_accessor_method() -> None:
    """The response holder that answered a default for any field: the
    receiver is the holder, not a parsed body, so rule 2 cannot see it."""
    source = (
        "class Res:\n"
        "    data: object\n"
        "    def get(self, key, default=None):\n"
        "        return self.data.get(key, default) if isinstance(self.data, dict) else default\n"  # 4
        "    def read(self, name):\n"
        "        return self.data['body'].get(name)\n"  # 6: through a subscript
        "    def header(self, name):\n"
        "        return self.headers.get(name, '')\n"  # 8: transport map
        "    def cookie(self, name):\n"
        "        return self.cookies.get(name)\n"  # 9-10: transport map
        "    def fixed(self):\n"
        "        return self.data.get('status')\n"  # 12: a constant key — rule 2's to judge
        "    def kept(self, key):\n"
        "        return self.data.get(key)  # lenient: a fixture holder\n"  # 14
    )
    found = scan_source(source, "x.py")
    assert [f.line for f in found] == [4, 6], found
    assert "Res.get()" in found[0].what, found


def test_detector_ignores_a_strict_holder() -> None:
    source = (
        "class Client:\n"
        "    def request(self, method, path, headers=None):\n"
        "        headers = dict(headers or {})\n"
        "        headers.setdefault('x-csrftoken', self.cookies.get('csrftoken', ''))\n"
        "        return _http_request(method, path, headers=headers)\n"
        "    def field(self, path, kind):\n"
        "        return field(self.response.expect(200), path, kind)\n"
    )
    assert scan_source(source, "x.py") == []


def test_detector_flags_a_swallowed_parse() -> None:
    """A body that did not parse must not become an empty one."""
    source = (
        "def native(resp):\n"
        "    try:\n"
        "        data = json.loads(resp.body)\n"
        "    except ValueError:\n"
        "        data = None\n"  # 5
        "    return data\n"
        "def in_process(resp):\n"
        "    try:\n"
        "        return resp.json()\n"
        "    except ValueError, RuntimeError:\n"
        "        return None\n"  # 11
        "def bare(resp):\n"
        "    try:\n"
        "        body: dict = resp.json()\n"
        "    except ValueError:\n"
        "        body: dict = {}\n"  # 16
        "    try:\n"
        "        return json.loads(resp.body)\n"
        "    except ValueError:\n"
        "        return\n"  # 20
        "def kept(resp):\n"
        "    try:\n"
        "        return resp.json()\n"
        "    except ValueError:\n"
        "        return None  # lenient: a probe that may answer HTML\n"  # 25
    )
    found = scan_source(source, "x.py")
    assert [f.line for f in found] == [5, 11, 16, 20], found


def test_detector_ignores_a_parse_that_fails_loudly() -> None:
    source = (
        "def strict(resp):\n"
        "    try:\n"
        "        return json.loads(resp.body)\n"
        "    except ValueError as exc:\n"
        "        raise AssertionError(resp.body[:200]) from exc\n"
        "def unrelated(text):\n"
        "    try:\n"
        "        n = int(text)\n"
        "    except ValueError:\n"
        "        n = None\n"
        "    return n\n"
        # A WebSocket frame is a message, not a response: no frame by the
        # deadline is None by design.
        "def recv_json(ws, payload):\n"
        "    try:\n"
        "        return json.loads(payload)\n"
        "    except TimeoutError:\n"
        "        return None\n"
    )
    assert scan_source(source, "x.py") == []
