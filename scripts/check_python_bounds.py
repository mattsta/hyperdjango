"""Scanner for THE bounds rule on the Python request path, ranked by EXPOSURE.

All input is user controlled and can be anything at any time anywhere. The
native scanner (``scripts/check_native_bounds.py``) asks every place an
external LENGTH meets a BUFFER to say why it cannot be written past. This is
the same question asked of the other half of the platform, where the resource
is not a buffer but a number:

``int_cast``
    ``int(...)`` / ``float(...)`` on a request-derived value. The integer that
    comes out becomes a ``LIMIT``, an ``OFFSET``, a page, a size, a count —
    and ``int()`` itself is quadratic in the digit count.
``sql_window``
    A request-derived value reaching ``.limit()`` / ``.offset()`` or a
    ``per_page`` / ``page_size`` / ``chunk_size`` / ``max_batch_size``
    keyword. This is the number that decides how much work the DATABASE does.
``unbounded_collection``
    ``.split()`` / ``list()`` / a comprehension over a request-derived value.
    The output length is the input length, and the input length is theirs.
``repeat``
    ``range(...)`` or a ``*`` repetition driven by a request-derived value —
    one number, N units of work or N bytes of memory.
``slice_bound``
    A slice whose bound is request-derived.
``regex_on_input``
    A regex matched, searched or substituted against request-derived text.
    Backtracking is superlinear in the input length even when the pattern is
    well behaved, and catastrophic when it is not.

A site is SATISFIED when the function can show a ceiling: a call to
``bounded_int`` or ``bounded_len`` from ``hyperdjango.limits``,
a ``min()``/``max()`` clamp, or a comparison against something that names a
maximum — anywhere at or before the site — or when it carries a justification
comment the scanner can read, on the line or in the comment block above it:

    # bounded: <why this value cannot exceed N>

Exposure
--------

Which of the unsatisfied sites matter first is COMPUTED, not asserted.
``HIGH_ENTRY_POINTS`` and ``MEDIUM_ENTRY_POINTS`` below name the functions that
receive something from outside this process, and ``exposure_by_function()``
walks the call graph forward from them.

``high``
    Reachable from a request. The app's own dispatch and every route handler
    registered against a router; middleware ``__call__`` and the other request
    hooks; REST viewset actions and the filter, pagination and serializer
    machinery they run; every accessor on ``Request``; form and serializer
    input; the view layer that builds a template context. Any function that
    takes a parameter named ``request``/``req`` is an entry too — it was handed
    the request itself, whoever called it.
``medium``
    Reachable from configuration, the CLI, or the database's own catalogue —
    settings, management commands, migrations, introspection, the doctor. An
    operator or a schema reaches these; a request does not. Files listed in
    ``CAPPED_FILES`` can be nothing higher, whatever their parameters are
    called: ``hyper orgs set-roles`` passes a *request* dataclass built from
    ``argv``.
``low``
    Internal only: values the process computed itself, and test scaffolding.

The call graph is function-level and name-based, exactly as the native one is:
a function's body is scanned for identifiers, and each identifier is resolved
to a function of that name in the same file, then in a module this one imports,
then in the same directory. That over-approximates — two unrelated functions
sharing a name pull each other's exposure up — and over-approximation is the
direction a security gate should err in.

The gate
--------

* Every ``high`` site must be SATISFIED: a ceiling the scanner can see, or a
  ``# bounded: <why>`` justification naming the constant that bounds it. A
  ``high`` site may NOT be allowlisted.
* ``medium`` and ``low`` sites may remain in
  ``scripts/python_bounds_allowlist.json``, which RATCHETS: an entry whose site
  is fixed must be REMOVED, and a site added to the tree without a bound fails
  the gate rather than quietly joining the list.

Run it:

    uv run python scripts/check_python_bounds.py
    uv run python scripts/check_python_bounds.py --report
    uv run python scripts/check_python_bounds.py --file=hyperdjango/rest.py
    uv run python scripts/check_python_bounds.py --write-allowlist
"""

from __future__ import annotations

import ast
import dataclasses
import json
import pathlib
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass, field

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import bounds_proofs  # noqa: E402
from _treescan import tree_files  # noqa: E402

_ROOT = pathlib.Path(__file__).resolve().parent.parent
PKG = _ROOT / "hyperdjango"
ALLOWLIST_PATH = _ROOT / "scripts" / "python_bounds_allowlist.json"

CATEGORIES: tuple[str, ...] = (
    "int_cast",
    "sql_window",
    "unbounded_collection",
    "repeat",
    "slice_bound",
    "regex_on_input",
)

#: Weakest first. Comparisons and "the worst of these" use this order.
EXPOSURES: tuple[str, ...] = ("low", "medium", "high")

#: Justification prefix accepted on the site line or the block above it.
JUSTIFICATION: str = "bounded:"

# ── the entry points, declared so they can be argued with ───────────────────

#: Functions that receive a request, as ``path relative to hyperdjango :: fn``.
#: A ``*`` function name means every function in that file; a trailing ``/*``
#: on the path means every file under that directory. These are the roots of
#: the exposure walk, and everything they reach is ``high`` too.
#:
#: The rule for adding one: can a value this function reads be chosen by a
#: client? A header, a cookie, a query string, a body, a path segment, an
#: uploaded file, a template context built from any of those. If yes it
#: belongs here.
HIGH_ENTRY_POINTS: tuple[str, ...] = (
    # Dispatch, both paths: the ASGI/TestClient one and the native one.
    "app.py::handle",
    "app.py::_dispatch",
    "app.py::_guarded_dispatch",
    "app.py::_finalize_native",
    "app.py::_build_native_scope",
    "app.py::_resolve_request_id",
    "app.py::_resolve_exception",
    "app.py::coerce_response",
    "app.py::_response_to_zig_tuple",
    "app.py::_response_to_zig_stream_tuple",
    "app.py::_parse_query_pairs",
    "app.py::_debug_post_parameters",
    "app.py::_render_param_rows",
    "cachecontrol.py::not_modified",
    "cachecontrol.py::_opaque_tags",
    # The request object itself, and the response that carries its bytes back.
    "request.py::*",
    "response.py::*",
    # Routing: the pattern is ours, the path matched against it is theirs.
    "router.py::*",
    "routing/*::*",
    # Middleware, both the pre-validation package and the shipped stack.
    "middleware/*::*",
    "standalone_middleware.py::*",
    # The REST framework: filters, pagination, serializers, viewset actions.
    "rest.py::*",
    "serializers.py::*",
    "openapi.py::*",
    # Forms and the validation engine's entry shapes.
    "forms.py::*",
    "validation/forms.py::*",
    # The view layer, and the template context a view builds from a request.
    "views.py::*",
    "shortcuts.py::*",
    "templating.py::*",
    # Guards: they read the request's own attributes to decide on it.
    "guard/*::*",
    # WebSocket frames and channel payloads.
    "websocket.py::*",
    "channels.py::*",
    "realtime.py::*",
    # Static files: the path, the range header and the conditional headers.
    "staticfiles.py::*",
    # Sitemaps, feeds, flatpages and redirects are all rendered per request.
    "sitemaps.py::*",
    "syndication.py::*",
    "flatpages.py::*",
    "redirects.py::*",
    "humanize.py::*",
    # The Django bridge: a WSGI request arrives the same way.
    "serving/handler.py::*",
    "serving/django_middleware.py::*",
    "serving/admin.py::*",
    "serving/template_backend.py::*",
)

#: Functions reachable from configuration, the CLI, a management command, a
#: migration or the database's own catalogue. An operator or a schema can
#: reach these; a request cannot.
MEDIUM_ENTRY_POINTS: tuple[str, ...] = (
    "conf.py::*",
    "cli.py::*",
    "commands.py::*",
    "checks.py::*",
    "doctor/*::*",
    "migrations.py::*",
    "fixtures.py::*",
    "benchmark.py::*",
    "systemd.py::*",
    "services_runner.py::*",
    "services_registry.py::*",
    "orgs/cli.py::*",
    "orgs/commands.py::*",
    "idempotency/commands.py::*",
    "serving/management/*::*",
)

#: Files whose exposure can be no higher than the level given, whatever the
#: walk finds. A CLI command's ``request`` is a dataclass built from ``argv``:
#: it is named like the web one and is nothing like it, and letting the name
#: alone promote a management command to the request path buries the sites a
#: client can really reach.
CAPPED_FILES: tuple[tuple[str, str], ...] = (
    ("cli.py", "medium"),
    ("orgs/cli.py", "medium"),
    ("orgs/commands.py", "medium"),
    ("idempotency/commands.py", "medium"),
    ("commands.py", "medium"),
    ("conf.py", "medium"),
    ("doctor/*", "medium"),
    ("migrations.py", "medium"),
    ("benchmark.py", "medium"),
    ("systemd.py", "medium"),
    ("services_runner.py", "medium"),
    ("serving/management/*", "medium"),
)

#: Scaffolding: the test runner and the harness tests are written on. Nothing
#: outside the process reaches them, and they are not shipped behaviour.
SKIP_FILES: tuple[str, ...] = (
    "test_runner.py",
    "testkit/*",
)

#: Attribute names that register a request handler when called on something
#: named like an app or a router: ``@router.get("/x")``, ``app.router.add(...)``.
ROUTE_REGISTRAR_ATTRS: frozenset[str] = frozenset(
    {
        "get",
        "post",
        "put",
        "patch",
        "delete",
        "head",
        "options",
        "route",
        "add",
        "add_route",
        "add_db_route",
        "websocket",
        "api_route",
    }
)

#: The receiver a registrar is called on. ``self.app.get`` and ``router.add``
#: register routes; ``payload.get`` and ``seen.add`` do not.
ROUTE_RECEIVER_HINTS: tuple[str, ...] = ("app", "router")

#: Decorators that mark a function as a request handler by name alone.
ROUTE_DECORATOR_NAMES: frozenset[str] = frozenset({"action", "api_view"})

#: Methods a middleware exposes to the request path.
MIDDLEWARE_HOOKS: frozenset[str] = frozenset(
    {
        "__call__",
        "process_request",
        "process_response",
        "process_view",
        "process_exception",
    }
)

#: Parameter names that ARE the request.
REQUEST_PARAMS: frozenset[str] = frozenset({"request", "req"})

#: Attributes that ARE the request, wherever they are read from.
REQUEST_ATTRS: frozenset[str] = frozenset(
    {
        "query_params",
        "GET",
        "POST",
        "path_params",
        "query_string",
        "cleaned_data",
        "validated_data",
        "initial_data",
        "input_data",
    }
)

#: Methods that RETURN request-controlled data.
REQUEST_METHODS: frozenset[str] = frozenset(
    {"json", "form", "files", "text", "bytes", "query", "get_request_data"}
)

#: Keyword arguments whose value decides how much work something else does.
WINDOW_KEYWORDS: frozenset[str] = frozenset(
    {
        "per_page",
        "page_size",
        "chunk_size",
        "max_batch_size",
        "limit",
        "offset",
        "page_size_query_param",
        "batch_size",
    }
)

#: Method names that put a number straight into a query window.
WINDOW_METHODS: frozenset[str] = frozenset({"limit", "offset"})

#: Regex entry points.
REGEX_METHODS: frozenset[str] = frozenset(
    {"match", "search", "sub", "subn", "findall", "finditer", "fullmatch", "split"}
)
REGEX_MODULE_FUNCS: frozenset[str] = frozenset(
    {"match", "search", "sub", "subn", "findall", "finditer", "fullmatch", "split"}
)

#: Collection builders whose output is as long as their input.
COLLECTION_BUILTINS: frozenset[str] = frozenset({"list", "tuple", "set", "sorted"})

#: Calls that ARE a ceiling.
CEILING_CALLS: frozenset[str] = frozenset({"min", "max", "bounded_int", "bounded_len"})

#: Source text that names a maximum, so a comparison against it is a ceiling.
_RE_NAMES_A_MAX = re.compile(
    r"MAX_[A-Z0-9_]+|[A-Z0-9_]+_MAX\b|\bmax_[a-z0-9_]+|\.max_|maximum|_cap\b|\bcap\b"
)


@dataclass(frozen=True, slots=True)
class Site:
    """One place where a request-controlled number or size drives work."""

    path: str
    lineno: int
    category: str
    snippet: str
    function: str
    satisfied: bool
    reason: str
    exposure: str = "low"

    @property
    def key(self) -> str:
        """Allowlist key: stable across line moves, unique per distinct code."""
        return f"{self.path}::{self.category}::{self.function}::{self.snippet}"

    def render(self) -> str:
        return (
            f"{self.path}:{self.lineno}: [{self.exposure}/{self.category}] "
            f"{self.function}(): {self.snippet}"
        )


@dataclass(frozen=True, slots=True)
class AllowEntry:
    """One allowlisted key, and everything a reader needs to judge it."""

    count: int
    exposure: str
    category: str
    file: str
    function: str
    reason: str

    def as_json(self) -> dict[str, str | int]:
        return {
            "count": self.count,
            "exposure": self.exposure,
            "category": self.category,
            "file": self.file,
            "function": self.function,
            "reason": self.reason,
        }


#: Names that carry no identity — an intersection on one of these says nothing
#: about whether a ceiling applies to a particular value.
_ANONYMOUS_NAMES: frozenset[str] = frozenset(
    {
        "int",
        "float",
        "str",
        "len",
        "list",
        "tuple",
        "set",
        "dict",
        "sorted",
        "range",
        "self",
        "cls",
        "min",
        "max",
        "bool",
        "abs",
        "sum",
        "get",
        "strip",
        "split",
        "items",
        "keys",
        "values",
        "append",
        "lower",
        "upper",
        # The request is not an identity either: a ceiling on one number read
        # out of it says nothing about a different number read out of it.
        "request",
        "req",
        "query_params",
        "GET",
        "POST",
        "path_params",
        "cleaned_data",
        "validated_data",
        "initial_data",
        "data",
        "params",
    }
)

#: Comparison operators that can express an upper bound.
_BOUND_OPS: tuple[type, ...] = (ast.Gt, ast.GtE, ast.Lt, ast.LtE)

#: The smallest integer literal a comparison may use and still be read as a
#: ceiling. ``x > 0`` and ``x > 1`` are emptiness checks, not limits.
_MIN_CEILING_LITERAL: int = 2


@dataclass(frozen=True, slots=True)
class _Ceiling:
    """A line that bounds something, and the identifiers it bounds."""

    lineno: int
    names: frozenset[str]


@dataclass(slots=True)
class _Scope:
    """What the scanner knows about the function it is walking."""

    name: str
    tainted: set[str] = field(default_factory=set)
    ceilings: list[_Ceiling] = field(default_factory=list)


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip())[:160]


def _justified(lines: list[str], lineno: int) -> str:
    """Return the ``# bounded:`` justification for a 1-based line, or ""."""
    idx = lineno - 1
    if idx < 0 or idx >= len(lines):
        return ""
    candidates: list[str] = []
    trailing = lines[idx].split("#", 1)
    if len(trailing) == 2:
        candidates.append(trailing[1].strip())
    back = idx - 1
    while back >= 0 and back > idx - 16:
        prev = lines[back].strip()
        if not prev.startswith("#"):
            break
        candidates.append(prev.lstrip("#").strip())
        back -= 1
    for cand in candidates:
        if cand.startswith(JUSTIFICATION) and len(cand) > len(JUSTIFICATION) + 3:
            return cand
    return ""


# ── the call graph, and the exposure walk over it ───────────────────────────


@dataclass(frozen=True, slots=True)
class PyFunction:
    """One function body, reduced to what the call-graph walk needs."""

    path: str
    name: str
    class_name: str
    callees: frozenset[str]
    takes_request: bool
    decorators: frozenset[str]
    #: Positional parameter names in declaration order, ``self``/``cls``
    #: included, so an argument's position in a CALL can be turned back into
    #: the name the body reads that value through.
    params: tuple[str, ...] = ()


#: Receivers that make a call a bound-method call, whose first positional
#: argument therefore lands in the SECOND declared parameter.
BOUND_RECEIVERS: frozenset[str] = frozenset({"self", "cls"})

#: How many call hops a request-derived argument is followed. One: a handler
#: hands a client's value to a helper, and the helper's parameter is where the
#: bound has to be. Following a second hop would need the first hop's
#: conclusions to be re-run over the whole package, and every site found at one
#: hop is a site whose helper is itself scanned — so the second hop's value is
#: mostly already collected by the exposure walk, which reaches every callee.
TAINT_HOPS = 1


@dataclass(frozen=True, slots=True)
class TaintFlow:
    """One request-derived value handed to another function.

    ``position`` indexes the argument in the CALL, before any bound-method
    correction; ``keyword`` names it instead when it was passed by keyword.
    """

    callee: str
    position: int
    keyword: str
    method_call: bool
    #: The class the CALL is written inside, so a `self.f(...)` in a file with
    #: several classes defining `f` resolves to this class's `f` and does not
    #: taint every sibling of that name.
    caller_class: str


def _pkg_rel(path: pathlib.Path) -> str:
    """A path relative to ``hyperdjango/``, the spelling the entry lists use."""
    return str(path.relative_to(PKG)).replace("\\", "/")


def _matches(pattern: str, rel: str, name: str = "*") -> bool:
    """Does ``file::fn`` (with ``*`` wildcards) select this function?"""
    pat_file, _, pat_fn = pattern.partition("::")
    if pat_fn and pat_fn not in ("*", name):
        return False
    if pat_file == rel:
        return True
    if pat_file.endswith("/*"):
        return rel.startswith(pat_file[:-1])
    return False


def _is_skipped(rel: str) -> bool:
    return any(_matches(p, rel) for p in SKIP_FILES)


def _cap_for(rel: str) -> str:
    """The highest exposure a function in this file may be given."""
    for pattern, level in CAPPED_FILES:
        if _matches(pattern, rel):
            return level
    return "high"


def _identifier_names(node: ast.AST) -> set[str]:
    out: set[str] = set()
    for child in ast.walk(node):
        if isinstance(child, ast.Name):
            out.add(child.id)
        elif isinstance(child, ast.Attribute):
            out.add(child.attr)
    return out


def _receiver_is_route_host(node: ast.expr) -> bool:
    """``router`` / ``app`` / ``self.app.router`` — something routes hang off."""
    for name in _identifier_names(node):
        lowered = name.lower()
        if any(hint in lowered for hint in ROUTE_RECEIVER_HINTS):
            return True
    return False


def _is_route_decorator(node: ast.expr) -> bool:
    """``@router.get("/x")``, ``@app.websocket("/ws")``, ``@action(...)``."""
    func = node.func if isinstance(node, ast.Call) else node
    if isinstance(func, ast.Name):
        return func.id in ROUTE_DECORATOR_NAMES
    if isinstance(func, ast.Attribute):
        return func.attr in ROUTE_REGISTRAR_ATTRS and _receiver_is_route_host(
            func.value
        )
    return False


def _registered_handler_names(tree: ast.AST) -> set[str]:
    """Identifiers handed to a route registrar as the thing that serves it.

    ``app.router.add("POST", path, aw(self._make_add_handler(config)))`` names
    a handler built three calls deep, so every identifier in the argument
    counts. The handler's own nested function is then reached by the walk.
    """
    out: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not isinstance(func, ast.Attribute):
            continue
        if func.attr not in ROUTE_REGISTRAR_ATTRS:
            continue
        if not _receiver_is_route_host(func.value):
            continue
        for arg in node.args:
            if isinstance(arg, ast.Constant):
                continue
            out |= _identifier_names(arg)
    return out


class _GraphBuilder(ast.NodeVisitor):
    """Every function in one module, with the identifiers its body mentions."""

    def __init__(self, rel: str) -> None:
        self.rel = rel
        self.functions: list[PyFunction] = []
        self._classes: list[str] = []

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._classes.append(node.name)
        self.generic_visit(node)
        self._classes.pop()

    def _record(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        args = node.args
        takes_request = any(
            a.arg in REQUEST_PARAMS
            for a in [*args.posonlyargs, *args.args, *args.kwonlyargs]
        )
        self.functions.append(
            PyFunction(
                path=self.rel,
                name=node.name,
                class_name=self._classes[-1] if self._classes else "",
                callees=frozenset(_identifier_names(node)),
                takes_request=takes_request,
                decorators=frozenset(ast.unparse(d)[:120] for d in node.decorator_list),
                params=tuple(a.arg for a in [*args.posonlyargs, *args.args]),
            )
        )
        self.generic_visit(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._record(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._record(node)


@dataclass(frozen=True, slots=True)
class CallGraph:
    """Every function under ``hyperdjango/``, plus what each file imports."""

    functions: dict[str, list[PyFunction]]
    imports: dict[str, frozenset[str]]
    registered: frozenset[str]
    route_decorated: frozenset[tuple[str, str]]


def _module_to_rel(module: str) -> tuple[str, str]:
    """``hyperdjango.orgs.routes`` → the two spellings of its file."""
    tail = module.removeprefix("hyperdjango.").removeprefix("hyperdjango")
    parts = [p for p in tail.split(".") if p]
    if not parts:
        return ("__init__.py", "__init__.py")
    return ("/".join(parts) + ".py", "/".join(parts) + "/__init__.py")


def _imports_of(rel: str, tree: ast.AST) -> frozenset[str]:
    """The package modules this file can call into directly."""
    here = pathlib.PurePosixPath(rel).parent
    out: set[str] = set()

    def add(module: str) -> None:
        out.update(_module_to_rel(module))

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("hyperdjango"):
                    add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = here
                for _ in range(node.level - 1):
                    base = base.parent
                prefix = str(base) if str(base) != "." else ""
                target = f"{prefix}/{node.module}" if node.module else prefix
                target = target.strip("/").replace("/", ".")
                add(f"hyperdjango.{target}" if target else "hyperdjango")
                for alias in node.names:
                    leaf = f"{target}.{alias.name}" if target else alias.name
                    add(f"hyperdjango.{leaf}")
            elif node.module and node.module.startswith("hyperdjango"):
                add(node.module)
                for alias in node.names:
                    add(f"{node.module}.{alias.name}")
    return frozenset(out)


def build_call_graph(root: pathlib.Path = PKG) -> CallGraph:
    """Parse the package once: functions, imports, and route registrations."""
    functions: dict[str, list[PyFunction]] = {}
    imports: dict[str, frozenset[str]] = {}
    registered: set[str] = set()
    decorated: set[tuple[str, str]] = set()
    for path in sorted(tree_files(root, "*.py")):
        rel = _pkg_rel(path)
        text = path.read_text(encoding="utf-8", errors="replace")
        try:
            tree = ast.parse(text, filename=str(path))
        except SyntaxError:
            functions[rel] = []
            imports[rel] = frozenset()
            continue
        builder = _GraphBuilder(rel)
        builder.visit(tree)
        functions[rel] = builder.functions
        imports[rel] = _imports_of(rel, tree)
        if not _is_skipped(rel):
            registered |= _registered_handler_names(tree)
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(
                _is_route_decorator(d) for d in node.decorator_list
            ):
                decorated.add((rel, node.name))
    return CallGraph(
        functions=functions,
        imports=imports,
        registered=frozenset(registered),
        route_decorated=frozenset(decorated),
    )


def _entry_functions(graph: CallGraph, level: str) -> list[tuple[str, str]]:
    """The roots of one walk: declared patterns plus the structural rules."""
    patterns = HIGH_ENTRY_POINTS if level == "high" else MEDIUM_ENTRY_POINTS
    out: list[tuple[str, str]] = []
    for rel, fns in graph.functions.items():
        if _is_skipped(rel):
            continue
        for fn in fns:
            node = (rel, fn.name)
            if any(_matches(p, rel, fn.name) for p in patterns):
                out.append(node)
                continue
            if level != "high":
                continue
            # A function handed the request is on the request path, whoever
            # called it; a middleware hook is called with one by the chain; a
            # route-decorated or route-registered function IS the handler.
            if (
                fn.takes_request
                or (fn.name in MIDDLEWARE_HOOKS and fn.takes_request)
                or node in graph.route_decorated
                or fn.name in graph.registered
            ):
                out.append(node)
    return out


def exposure_by_function(graph: CallGraph | None = None) -> dict[tuple[str, str], str]:
    """``(file, function)`` → exposure, by walking forward from the entries.

    Resolution of a callee name is deliberately narrow-then-wide: the same
    file, then a module this one imports, then the same directory. A name that
    matches nothing anywhere is not a call at all.
    """
    graph = graph if graph is not None else build_call_graph()
    by_name: dict[str, set[tuple[str, str]]] = {}
    callees_of: dict[tuple[str, str], set[str]] = {}
    for rel, fns in graph.functions.items():
        for fn in fns:
            by_name.setdefault(fn.name, set()).add((rel, fn.name))
            callees_of.setdefault((rel, fn.name), set()).update(fn.callees)

    def resolve(caller: tuple[str, str], name: str) -> list[tuple[str, str]]:
        rel = caller[0]
        candidates = by_name.get(name, set())
        if not candidates:
            return []
        same_file = [c for c in candidates if c[0] == rel]
        if same_file:
            return same_file
        imported = [c for c in candidates if c[0] in graph.imports[rel]]
        if imported:
            return imported
        here = pathlib.PurePosixPath(rel).parent
        return [c for c in candidates if pathlib.PurePosixPath(c[0]).parent == here]

    result: dict[tuple[str, str], str] = {}
    # Weakest level first, so a function both walks reach keeps the stronger one.
    for level in ("medium", "high"):
        frontier: list[tuple[tuple[str, str], str]] = [
            (node, level) for node in _entry_functions(graph, level)
        ]
        best: dict[tuple[str, str], str] = {}
        while frontier:
            node, incoming = frontier.pop()
            if _is_skipped(node[0]):
                continue
            cap = _cap_for(node[0])
            here = (
                incoming if EXPOSURES.index(incoming) <= EXPOSURES.index(cap) else cap
            )
            seen = best.get(node)
            if seen is not None and EXPOSURES.index(seen) >= EXPOSURES.index(here):
                continue
            best[node] = here
            if EXPOSURES.index(here) > EXPOSURES.index(result.get(node, "low")):
                result[node] = here
            for name in callees_of.get(node, set()):
                for target in resolve(node, name):
                    frontier.append((target, here))
    return result


def file_exposure(expo: dict[tuple[str, str], str]) -> dict[str, str]:
    """A file's exposure: the worst of any function in it.

    Module-scope sites — a constant built at import, a comprehension in a class
    body — belong to no function, so they take the reach of the file.
    """
    out: dict[str, str] = {}
    for (rel, _fn), level in expo.items():
        if EXPOSURES.index(level) > EXPOSURES.index(out.get(rel, "low")):
            out[rel] = level
    return out


# ── the scan ────────────────────────────────────────────────────────────────


class _Walker(ast.NodeVisitor):
    """Collects sites for one module, one function scope at a time."""

    def __init__(
        self,
        rel: str,
        lines: list[str],
        level: Callable[[str], str],
        inherited: dict[str, frozenset[str]] | None = None,
    ) -> None:
        self.rel = rel
        self.lines = lines
        self.level = level
        self.sites: list[Site] = []
        self.scopes: list[_Scope] = [_Scope(name="<module>")]
        self._statement: ast.stmt | None = None
        #: Function name -> parameters a caller hands request-derived values.
        #: Empty on the first pass, which is what computes it.
        self.inherited = inherited or {}
        #: Every request-derived argument this file hands to another function,
        #: as `caller function name -> flows`.
        self.flows: dict[str, set[TaintFlow]] = {}
        #: The class nesting at the point being walked.
        self.classes: list[str] = []

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self.classes.append(node.name)
        self.generic_visit(node)
        self.classes.pop()

    def visit(self, node: ast.AST) -> None:
        """Track the statement a site sits in, so a ceiling can be matched to
        the value the statement is about rather than to the whole function."""
        if isinstance(node, ast.stmt):
            previous = self._statement
            self._statement = node
            try:
                super().visit(node)
            finally:
                self._statement = previous
            return
        super().visit(node)

    # ── scope handling ──────────────────────────────────────────────────────

    def _enter(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        scope = _Scope(name=node.name)
        args = node.args
        for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs]:
            if arg.arg in REQUEST_PARAMS:
                scope.tainted.add(arg.arg)
        # A parameter some caller fills with a request-derived value is request
        # data under a different name. Without this, a helper that takes the
        # ids a handler parsed out of a form looks like it is handling numbers
        # this process chose, and every bound missing inside it is invisible —
        # the shape that hid an unbounded row id behind one hop of refactoring.
        scope.tainted |= self.inherited.get(node.name, frozenset())
        self.scopes.append(scope)

    def _record_flows(self, node: ast.Call) -> None:
        """Note every request-derived argument this call hands onward."""
        func = node.func
        if isinstance(func, ast.Name):
            callee, method_call = func.id, False
        elif isinstance(func, ast.Attribute):
            callee = func.attr
            method_call = (
                isinstance(func.value, ast.Name) and func.value.id in BOUND_RECEIVERS
            )
        else:
            return
        caller = self.scopes[-1].name
        cls = self.classes[-1] if self.classes else ""
        for index, arg in enumerate(node.args):
            if isinstance(arg, ast.Starred) or not self._tainted(arg):
                continue
            self.flows.setdefault(caller, set()).add(
                TaintFlow(
                    callee=callee,
                    position=index,
                    keyword="",
                    method_call=method_call,
                    caller_class=cls,
                )
            )
        for kw in node.keywords:
            if kw.arg is None or not self._tainted(kw.value):
                continue
            self.flows.setdefault(caller, set()).add(
                TaintFlow(
                    callee=callee,
                    position=-1,
                    keyword=kw.arg,
                    method_call=method_call,
                    caller_class=cls,
                )
            )

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._enter(node)
        self._collect_ceilings(node)
        for child in node.body:
            self.visit(child)
        self.scopes.pop()

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._enter(node)
        self._collect_ceilings(node)
        for child in node.body:
            self.visit(child)
        self.scopes.pop()

    def _collect_ceilings(self, node: ast.AST) -> None:
        """Record every line in this function that shows a ceiling, and what
        it bounds.

        A ceiling applies to the VALUES IT MENTIONS, not to everything that
        follows it in the function. One ``min()`` clamp near the top of a
        function is not a bound on a different number parsed ten lines down —
        reading it as one is exactly how an unbounded value hides behind a
        bounded neighbour.
        """
        scope = self.scopes[-1]
        for child in ast.walk(node):
            bounded = False
            if isinstance(child, ast.Call):
                func = child.func
                bounded = (isinstance(func, ast.Name) and func.id in CEILING_CALLS) or (
                    isinstance(func, ast.Attribute) and func.attr in CEILING_CALLS
                )
            elif isinstance(child, ast.Compare):
                bounded = bool(
                    _RE_NAMES_A_MAX.search(self._segment(child))
                ) or self._compares_against_a_literal_ceiling(child)
            elif isinstance(child, ast.Subscript):
                bounded = self._slices_to_a_constant(child)
            if bounded:
                scope.ceilings.append(
                    _Ceiling(lineno=child.lineno, names=self._identifiers(child))
                )
        scope.ceilings.sort(key=lambda c: c.lineno)

    @staticmethod
    def _compares_against_a_literal_ceiling(node: ast.Compare) -> bool:
        """``if depth > 20`` is a ceiling; ``if n > 0`` is an emptiness check."""
        for op, comparator in zip(node.ops, node.comparators, strict=True):
            if not isinstance(op, _BOUND_OPS):
                continue
            for side in (node.left, comparator):
                if (
                    isinstance(side, ast.Constant)
                    and isinstance(side.value, int)
                    and not isinstance(side.value, bool)
                    and side.value >= _MIN_CEILING_LITERAL
                ):
                    return True
        return False

    @staticmethod
    def _slices_to_a_constant(node: ast.Subscript) -> bool:
        """``term[:200]`` truncates, so it bounds what it produces."""
        sl = node.slice
        if not isinstance(sl, ast.Slice) or sl.upper is None:
            return False
        upper = sl.upper
        if isinstance(upper, ast.Constant) and isinstance(upper.value, int):
            return True
        return bool(_RE_NAMES_A_MAX.search(ast.unparse(upper)))

    @staticmethod
    def _identifiers(node: ast.AST) -> frozenset[str]:
        """The named values an expression is about."""
        return frozenset(_identifier_names(node) - _ANONYMOUS_NAMES)

    def _segment(self, node: ast.AST) -> str:
        lo = node.lineno if isinstance(node, (ast.expr, ast.stmt)) else 0
        hi = node.end_lineno or lo if isinstance(node, (ast.expr, ast.stmt)) else 0
        if not lo:
            return ""
        return " ".join(self.lines[lo - 1 : hi])

    # ── taint ───────────────────────────────────────────────────────────────

    def _tainted(self, node: ast.AST | None) -> bool:
        if node is None:
            return False
        scope = self.scopes[-1]
        for child in ast.walk(node):
            if isinstance(child, ast.Name) and child.id in scope.tainted:
                return True
            if isinstance(child, ast.Attribute) and child.attr in REQUEST_ATTRS:
                return True
            if isinstance(child, ast.Call):
                func = child.func
                if isinstance(func, ast.Attribute) and func.attr in REQUEST_METHODS:
                    if self._receiver_is_request(func.value):
                        return True
        return False

    def _receiver_is_request(self, node: ast.AST) -> bool:
        scope = self.scopes[-1]
        if isinstance(node, ast.Name):
            return node.id in scope.tainted or node.id in REQUEST_PARAMS
        if isinstance(node, ast.Attribute):
            return node.attr in REQUEST_ATTRS or self._receiver_is_request(node.value)
        return False

    def _spread(self, targets: list[ast.expr], value: ast.expr | None) -> None:
        if not self._tainted(value):
            return
        scope = self.scopes[-1]
        for target in targets:
            for child in ast.walk(target):
                if isinstance(child, ast.Name):
                    scope.tainted.add(child.id)

    def visit_Assign(self, node: ast.Assign) -> None:
        self._spread(node.targets, node.value)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self._spread([node.target], node.value)
        self.generic_visit(node)

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        self._spread([node.target], node.value)
        self.generic_visit(node)

    def visit_For(self, node: ast.For) -> None:
        self._spread([node.target], node.iter)
        self.generic_visit(node)

    def visit_AsyncFor(self, node: ast.AsyncFor) -> None:
        self._spread([node.target], node.iter)
        self.generic_visit(node)

    def visit_withitem(self, node: ast.withitem) -> None:
        if node.optional_vars is not None:
            self._spread([node.optional_vars], node.context_expr)
        self.generic_visit(node)

    # ── hazards ─────────────────────────────────────────────────────────────

    def _record(self, node: ast.expr, category: str) -> None:
        lineno = node.lineno
        if not lineno:
            return
        scope = self.scopes[-1]
        just = _justified(self.lines, lineno)
        # A ceiling anywhere in the function counts — a value is often parsed
        # first and refused on the next line — but only for the value it
        # actually names. Subject = the identifiers of the whole statement the
        # site sits in, so `limit = int(...)` is bounded by a later
        # `if limit > max_limit()` and by nothing else.
        subject = self._identifiers(self._statement or node)
        checked = any(c.names & subject for c in scope.ceilings) if subject else False
        snippet = _normalize(self.lines[lineno - 1])
        self.sites.append(
            Site(
                self.rel,
                lineno,
                category,
                snippet,
                scope.name,
                bool(just) or checked,
                just or ("visible ceiling" if checked else ""),
                self.level(scope.name),
            )
        )

    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        args = list(node.args)
        self._record_flows(node)

        if isinstance(func, ast.Name):
            if func.id in ("int", "float") and any(self._tainted(a) for a in args):
                self._record(node, "int_cast")
            elif func.id == "range" and any(self._tainted(a) for a in args):
                self._record(node, "repeat")
            elif func.id in COLLECTION_BUILTINS and any(self._tainted(a) for a in args):
                self._record(node, "unbounded_collection")
        elif isinstance(func, ast.Attribute):
            if func.attr in WINDOW_METHODS and any(self._tainted(a) for a in args):
                self._record(node, "sql_window")
            elif func.attr in ("split", "rsplit", "splitlines") and self._tainted(
                func.value
            ):
                self._record(node, "unbounded_collection")
            if func.attr in REGEX_METHODS and any(self._tainted(a) for a in args):
                if self._looks_like_regex(func.value):
                    self._record(node, "regex_on_input")
            if (
                isinstance(func.value, ast.Name)
                and func.value.id == "re"
                and func.attr in REGEX_MODULE_FUNCS
                and any(self._tainted(a) for a in args)
            ):
                self._record(node, "regex_on_input")

        if not self._is_logging_call(func):
            for kw in node.keywords:
                if kw.arg in WINDOW_KEYWORDS and self._tainted(kw.value):
                    self._record(node, "sql_window")
                    break

        self.generic_visit(node)

    @staticmethod
    def _is_logging_call(func: ast.expr) -> bool:
        """A structured log line takes ``limit=`` as a FIELD, not as a window.

        ``_logger.info("refused", limit=n)`` records the number; it does not
        hand it to a database. Reading those as query windows buries the sites
        that are one under a pile that never mattered.
        """
        if not isinstance(func, ast.Attribute):
            return False
        receiver = func.value
        if isinstance(receiver, ast.Name):
            return "logger" in receiver.id.lower()
        if isinstance(receiver, ast.Attribute):
            return "logger" in receiver.attr.lower()
        return False

    @staticmethod
    def _looks_like_regex(node: ast.AST) -> bool:
        """A compiled-pattern receiver is named like one: ``_SLUG_RE.match``."""
        if isinstance(node, ast.Name):
            return "_RE" in node.id or node.id.endswith("regex") or "PATTERN" in node.id
        if isinstance(node, ast.Attribute):
            return (
                "_RE" in node.attr
                or node.attr.endswith("regex")
                or "PATTERN" in node.attr
            )
        return False

    def _visit_comp(self, node: ast.AST, generators: list[ast.comprehension]) -> None:
        if any(self._tainted(gen.iter) for gen in generators):
            self._record(node, "unbounded_collection")
        self.generic_visit(node)

    def visit_ListComp(self, node: ast.ListComp) -> None:
        self._visit_comp(node, node.generators)

    def visit_SetComp(self, node: ast.SetComp) -> None:
        self._visit_comp(node, node.generators)

    def visit_DictComp(self, node: ast.DictComp) -> None:
        self._visit_comp(node, node.generators)

    def visit_GeneratorExp(self, node: ast.GeneratorExp) -> None:
        self._visit_comp(node, node.generators)

    def visit_BinOp(self, node: ast.BinOp) -> None:
        if isinstance(node.op, ast.Mult) and (
            self._tainted(node.left) or self._tainted(node.right)
        ):
            self._record(node, "repeat")
        self.generic_visit(node)

    def visit_Subscript(self, node: ast.Subscript) -> None:
        if isinstance(node.slice, ast.Slice) and (
            self._tainted(node.slice.lower) or self._tainted(node.slice.upper)
        ):
            self._record(node, "slice_bound")
        self.generic_visit(node)


def _walk_file(
    path: pathlib.Path,
    expo: dict[tuple[str, str], str] | None,
    file_expo: dict[str, str] | None,
    inherited: dict[str, dict[str, frozenset[str]]] | None,
) -> _Walker | None:
    """Run the site walker over one file, or None when it does not parse."""
    # A path outside the repository keeps its own spelling rather than failing:
    # the walker is usable on one file anywhere, which is what lets its
    # behaviour be driven on a fixture instead of only on this tree.
    rel = str(path.relative_to(_ROOT)) if path.is_relative_to(_ROOT) else path.name
    pkg_rel = _pkg_rel(path) if path.is_relative_to(PKG) else rel
    text = path.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    try:
        tree = ast.parse(text, filename=str(path))
    except SyntaxError:
        # A file the interpreter itself cannot read is not this gate's problem.
        return None

    def level(fn_name: str) -> str:
        if expo is None or _is_skipped(pkg_rel):
            return "low"
        if fn_name == "<module>":
            return (file_expo or {}).get(pkg_rel, "low")
        return expo.get((pkg_rel, fn_name), "low")

    walker = _Walker(rel, lines, level, (inherited or {}).get(pkg_rel))
    walker.visit(tree)
    return walker


def scan_file(
    path: pathlib.Path,
    expo: dict[tuple[str, str], str] | None = None,
    file_expo: dict[str, str] | None = None,
    inherited: dict[str, dict[str, frozenset[str]]] | None = None,
) -> list[Site]:
    """Enumerate every bounds-relevant site in one Python source file."""
    walker = _walk_file(path, expo, file_expo, inherited)
    return walker.sites if walker is not None else []


def inherited_taint(
    graph: CallGraph,
    expo: dict[tuple[str, str], str],
    root: pathlib.Path = PKG,
) -> dict[str, dict[str, frozenset[str]]]:
    """``file -> function -> parameters a caller fills with request data``.

    The exposure walk already marks a helper called from the request path as
    high, but exposure is about REACH; this is about the VALUE. A helper's
    parameter holding ids a client chose reads, inside that helper, like a
    number this process picked — so a missing ceiling there is invisible, and
    one hop of ordinary refactoring is all it takes to put it out of sight.

    Computed from a first pass of the same walker: every call whose argument is
    request-derived in the caller's scope is resolved to the function it names,
    and the argument's position becomes the parameter's NAME. A call through a
    receiver of ``self`` or ``cls`` is shifted by one, because the declaration
    counts the receiver and the call does not.

    Depth is `TAINT_HOPS` = 1. The seeds it produces are not fed back in for a
    second round: that would need the whole package re-walked per round for a
    diminishing set, and the callee of a callee is already reached — as a
    function — by the exposure walk.
    """
    by_name: dict[str, set[tuple[str, str]]] = {}
    fn_at: dict[tuple[str, str], PyFunction] = {}
    for rel, fns in graph.functions.items():
        for fn in fns:
            by_name.setdefault(fn.name, set()).add((rel, fn.name))
            fn_at[(rel, fn.name)] = fn

    def resolve(caller_rel: str, flow: TaintFlow) -> list[tuple[str, str]]:
        """The functions one call can be naming, narrowest first.

        Narrower than the exposure walk's resolver on purpose. Exposure is
        about reach, where over-approximating costs a function being audited it
        did not need; taint is about a VALUE, and over-approximating there
        renames every unrelated parameter in a file after the one a client
        filled. So `self.f(...)` inside a class prefers that class's `f`, and a
        bare `f(...)` prefers a module-level function — which in a file holding
        thirty classes is the difference between one parameter and thirty.
        """
        candidates = by_name.get(flow.callee, set())
        if not candidates:
            return []
        same_file = [c for c in candidates if c[0] == caller_rel]
        if same_file:
            wanted = flow.caller_class if flow.method_call else ""
            in_class = [c for c in same_file if fn_at[c].class_name == wanted]
            return in_class or same_file
        imported = [c for c in candidates if c[0] in graph.imports.get(caller_rel, ())]
        if imported:
            return imported
        here = pathlib.PurePosixPath(caller_rel).parent
        return [c for c in candidates if pathlib.PurePosixPath(c[0]).parent == here]

    out: dict[str, dict[str, set[str]]] = {}
    for path in sorted(tree_files(root, "*.py")):
        pkg_rel = _pkg_rel(path) if path.is_relative_to(PKG) else str(path)
        if _is_skipped(pkg_rel):
            continue
        walker = _walk_file(path, None, None, None)
        if walker is None:
            continue
        for caller_fn, flows in walker.flows.items():
            # Only a caller the walk already reaches can be holding a value a
            # client chose. A flow out of a function nothing outside the process
            # reaches carries process data, and treating it as request-derived
            # would spread taint through the whole package by argument name.
            if expo.get((pkg_rel, caller_fn), "low") == "low":
                continue
            for flow in flows:
                for target_rel, target_fn in resolve(pkg_rel, flow):
                    param = _parameter_for(fn_at[(target_rel, target_fn)], flow)
                    if param:
                        out.setdefault(target_rel, {}).setdefault(target_fn, set()).add(
                            param
                        )
    return {
        rel: {fn: frozenset(params) for fn, params in fns.items()}
        for rel, fns in out.items()
    }


def _parameter_for(fn: PyFunction, flow: TaintFlow) -> str:
    """The parameter name one flow lands in, or "" when it cannot be placed."""
    if flow.keyword:
        return flow.keyword if flow.keyword in fn.params else ""
    index = flow.position
    if flow.method_call and fn.params and fn.params[0] in BOUND_RECEIVERS:
        index += 1
    if 0 <= index < len(fn.params):
        name = fn.params[index]
        return "" if name in BOUND_RECEIVERS else name
    return ""


def scan_tree(root: pathlib.Path = PKG, one_hop: bool = False) -> list[Site]:
    """Every site under ``hyperdjango/``, ranked by exposure.

    With ``one_hop``, two passes over the sources: the first learns which
    parameters callers fill with request-derived values, the second scans with
    those parameters already tainted, so a helper's bound is judged on what it
    is HANDED rather than on what it happens to be named.
    """
    graph = build_call_graph(root)
    expo = exposure_by_function(graph)
    fexpo = file_exposure(expo)
    inherited = inherited_taint(graph, expo, root) if one_hop else None
    out: list[Site] = []
    for path in sorted(tree_files(root, "*.py")):
        out.extend(scan_file(path, expo, fexpo, inherited))
    return out


def one_hop_extra(root: pathlib.Path = PKG) -> list[Site]:
    """Unsatisfied sites only the one-hop taint finds, worst exposure first.

    The measurement the gate does not yet enforce, reported as a count so it
    cannot pass silently. Turning it into a refusal means every site here
    carrying a bound or a proof first; until then a number that shrinks is the
    honest form of the claim, and a hidden allowance would be the dishonest one.
    """
    direct = {(s.path, s.lineno, s.category) for s in unsatisfied(scan_tree(root))}
    return sorted(
        (
            s
            for s in unsatisfied(scan_tree(root, one_hop=True))
            if (s.path, s.lineno, s.category) not in direct
        ),
        key=lambda s: (-EXPOSURES.index(s.exposure), s.path, s.lineno),
    )


def unsatisfied(sites: list[Site]) -> list[Site]:
    return [s for s in sites if not s.satisfied]


def current_entries(sites: list[Site]) -> dict[str, AllowEntry]:
    """Key -> the allowlist entry that describes its unsatisfied sites."""
    entries: dict[str, AllowEntry] = {}
    for site in unsatisfied(sites):
        prior = entries.get(site.key)
        entries[site.key] = AllowEntry(
            count=(prior.count if prior else 0) + 1,
            exposure=site.exposure,
            category=site.category,
            file=site.path,
            function=site.function,
            reason=site.reason,
        )
    return entries


def load_allowlist() -> dict[str, AllowEntry]:
    if not ALLOWLIST_PATH.exists():
        return {}
    raw = json.loads(ALLOWLIST_PATH.read_text(encoding="utf-8"))
    out: dict[str, AllowEntry] = {}
    for key, value in raw["entries"].items():
        out[key] = AllowEntry(
            count=int(value["count"]),
            exposure=str(value["exposure"]),
            category=str(value["category"]),
            file=str(value["file"]),
            function=str(value["function"]),
            reason=str(value.get("reason", "")),
        )
    return out


def unreasoned_entries() -> list[str]:
    """Allowlisted sites whose `reason` field is empty.

    Every entry here is a site the gate lets stand. The ratchet guarantees the
    list only shrinks; it guarantees nothing about whether anyone has JUDGED
    what is on it, and for a long time every entry carried an empty `reason` —
    the same failure the `// bounded:` proofs exist to prevent, one level up.
    An entry now says why it is allowed to stay, or it is a gate failure.
    """
    return [
        key
        for key, allow in sorted(load_allowlist().items())
        if not allow.reason.strip()
    ]


def write_allowlist(sites: list[Site]) -> int:
    # A high entry is written down like any other: this file is the audit
    # record the doctor reports from, and a high count that never appears in it
    # is a count nobody sees. The GATE is what refuses one — being listed here
    # excuses nothing above medium.
    entries = current_entries(sites)
    # Carry the judgements forward: `current_entries` rebuilds every entry
    # from the scan, so rewriting the file would otherwise erase the reason
    # each site was allowed to stay for, which is the whole content of the
    # list. A site that is genuinely new has none, and the writer says so
    # rather than recording a blank.
    previous = load_allowlist()
    unreasoned: list[str] = []
    for key, entry in list(entries.items()):
        prior = previous.get(key)
        if prior is not None and prior.reason.strip():
            entries[key] = dataclasses.replace(entry, reason=prior.reason)
        elif not entry.reason.strip():
            unreasoned.append(key)
    payload = {
        "_doc": (
            "Ratcheting allowlist for scripts/check_python_bounds.py. Every entry is a "
            "place where a request-derived number or size drives an allocation, a "
            "loop, a regex or a query plan with no ceiling the scanner can see and no "
            "`# bounded: <why>` justification. `exposure` is computed by a call-graph "
            "walk from the entry points declared in that scanner: high = reachable "
            "from a request, medium = from configuration, the CLI or the database's "
            "catalogue, low = internal only. A HIGH site may NOT be listed here - the "
            "gate requires it fixed or justified. Entries only ever come OUT of this "
            "file. Every entry must carry a `reason` saying what bounds it in fact; "
            "the gate refuses an empty one, because the ratchet guarantees the list "
            "only shrinks and guarantees nothing about whether anyone has judged what "
            "is on it."
        ),
        "entries": {k: v.as_json() for k, v in sorted(entries.items())},
        "proofs": bounds_proofs.record(
            bounds_proofs.python_proofs(), bounds_proofs.driven_constants()
        ),
        # The one-hop measurement, recorded so it is READ. Running the scan
        # costs seconds and the doctor has milliseconds, so the count lives
        # here beside the allowlist it belongs with — and the gate re-derives
        # it from the sources every run, because a recorded number nothing
        # recomputes drifts into fiction.
        "one_hop": one_hop_record(),
    }
    ALLOWLIST_PATH.write_text(
        json.dumps(payload, indent=2, sort_keys=False) + "\n", encoding="utf-8"
    )
    for key in unreasoned:
        print(f"  NO REASON — fill it in before committing: {key}")
    return sum(e.count for e in entries.values())


def one_hop_record(extra: list[Site] | None = None) -> dict[str, object]:
    """The one-hop count and its per-file breakdown, as the allowlist holds it."""
    sites = one_hop_extra() if extra is None else extra
    by_file: dict[str, int] = {}
    for site in sites:
        by_file[site.path] = by_file.get(site.path, 0) + 1
    return {
        "_doc": (
            "Unsatisfied sites found only by following a request-derived value "
            "one call hop into a parameter. Reported, not yet refused: turning "
            "these into a gate failure means each one carrying a bound or a "
            "`# bounded:` proof first. The number shrinks; it never silently "
            "goes away."
        ),
        "unsatisfied": len(sites),
        "by_file": dict(sorted(by_file.items(), key=lambda kv: (-kv[1], kv[0]))),
    }


def load_one_hop_record() -> dict[str, object]:
    """The one-hop record the allowlist holds, or an empty one."""
    if not ALLOWLIST_PATH.exists():
        return {"unsatisfied": 0, "by_file": {}}
    raw = json.loads(ALLOWLIST_PATH.read_text(encoding="utf-8"))
    record = raw.get("one_hop")
    if not isinstance(record, dict):
        return {"unsatisfied": 0, "by_file": {}}
    return {
        "unsatisfied": int(record.get("unsatisfied", 0)),
        "by_file": dict(record.get("by_file", {})),
    }


def load_proof_record() -> dict[str, int]:
    """The proof counts the allowlist holds, or zeroes."""
    empty = {"total": 0, "naming_a_constant": 0, "exercised": 0, "unverified": 0}
    if not ALLOWLIST_PATH.exists():
        return empty
    raw = json.loads(ALLOWLIST_PATH.read_text(encoding="utf-8"))
    record = raw.get("proofs")
    if not isinstance(record, dict):
        return empty
    return {key: int(record.get(key, 0)) for key in empty}


def violations() -> tuple[list[str], list[str], list[str]]:
    """(unjustified HIGH sites, new medium/low sites, stale allowlist entries)."""
    sites = scan_tree()
    entries = current_entries(sites)
    allowed = load_allowlist()
    by_key: dict[str, list[Site]] = {}
    for site in unsatisfied(sites):
        by_key.setdefault(site.key, []).append(site)

    high: list[str] = []
    new: list[str] = []
    for key, entry in sorted(entries.items()):
        if entry.exposure == "high":
            high.extend(s.render() for s in by_key[key])
            continue
        budget = allowed[key].count if key in allowed else 0
        if entry.count > budget:
            new.extend(s.render() for s in by_key[key][budget:])

    stale: list[str] = []
    for key, allow in sorted(allowed.items()):
        have = entries[key].count if key in entries else 0
        if have < allow.count:
            stale.append(f"{key} (allowed {allow.count}, present {have})")
    return high, new, stale


def histogram(sites: list[Site]) -> dict[tuple[str, str, str], int]:
    """(file, category, exposure) → count of UNSATISFIED sites."""
    out: dict[tuple[str, str, str], int] = {}
    for site in unsatisfied(sites):
        key = (site.path, site.category, site.exposure)
        out[key] = out.get(key, 0) + 1
    return out


def exposure_totals(sites: list[Site]) -> dict[str, int]:
    """How many unsatisfied sites sit at each exposure."""
    totals = dict.fromkeys(EXPOSURES, 0)
    for site in unsatisfied(sites):
        totals[site.exposure] += 1
    return totals


def render_report(sites: list[Site]) -> str:
    """The audit artefact: what is left, where it is, and how exposed it is."""
    hist = histogram(sites)
    totals = exposure_totals(sites)
    per_file: dict[str, dict[str, int]] = {}
    for (path, _cat, expo), n in hist.items():
        per_file.setdefault(path, dict.fromkeys(EXPOSURES, 0))[expo] += n

    lines = [
        "python bounds — unsatisfied sites by exposure",
        "",
        f"  high   {totals['high']:>5}   reachable from a request",
        f"  medium {totals['medium']:>5}   reachable from configuration, the CLI or the catalogue",
        f"  low    {totals['low']:>5}   internal only",
        f"  total  {sum(totals.values()):>5}",
        "",
        f"{'file':<52}{'high':>6}{'medium':>8}{'low':>6}",
    ]
    for path in sorted(
        per_file, key=lambda p: (-per_file[p]["high"], -sum(per_file[p].values()), p)
    ):
        row = per_file[path]
        lines.append(f"{path:<52}{row['high']:>6}{row['medium']:>8}{row['low']:>6}")
    lines.append("")
    lines.append("by category")
    for cat in CATEGORIES:
        by_expo = {
            e: sum(n for (_p, c, x), n in hist.items() if c == cat and x == e)
            for e in EXPOSURES
        }
        lines.append(
            f"  {cat:<22} high {by_expo['high']:>5}  "
            f"medium {by_expo['medium']:>5}  low {by_expo['low']:>5}"
        )
    return "\n".join(lines)


def render_one_hop(extra: list[Site]) -> str:
    """The one-hop measurement, printed whether or not it is enforced."""
    if not extra:
        return (
            "\none-hop taint (a parameter a caller fills with request data):\n"
            "  0 additional unsatisfied site(s)"
        )
    by_file: dict[str, int] = {}
    for site in extra:
        by_file[site.path] = by_file.get(site.path, 0) + 1
    lines = [
        "",
        "one-hop taint (a parameter a caller fills with request data):",
        f"  {len(extra)} additional unsatisfied site(s), NOT yet refused by the gate",
    ]
    for path in sorted(by_file, key=lambda p: (-by_file[p], p)):
        lines.append(f"    {path:<50}{by_file[path]:>5}")
    return "\n".join(lines)


def main() -> int:
    for arg in sys.argv[1:]:
        if arg.startswith("--file="):
            target = _ROOT / arg.removeprefix("--file=")
            graph = build_call_graph()
            expo = exposure_by_function(graph)
            # The same two passes as a whole-tree scan: a single file's sites
            # depend on what the rest of the package hands its functions, so a
            # per-file view built without that would disagree with the gate.
            inherited = inherited_taint(graph, expo)
            for site in unsatisfied(
                scan_file(target, expo, file_exposure(expo), inherited)
            ):
                print(site.render())
            return 0
    sites = scan_tree()
    if "--write-allowlist" in sys.argv:
        total = write_allowlist(sites)
        print(f"wrote {ALLOWLIST_PATH.relative_to(_ROOT)}: {total} allowlisted site(s)")
        return 0
    if "--report" in sys.argv:
        print(render_report(sites))
        print(render_one_hop(one_hop_extra()))
        # The proofs this report's zero rests on. A `# bounded:` is a claim the
        # gate accepted on sight, so how many there are — and how many name a
        # constant anything exercises — belongs beside the count they satisfied.
        print()
        print(
            bounds_proofs.render(
                bounds_proofs.python_proofs(), bounds_proofs.driven_constants()
            )
        )
        return 0
    if "--proofs" in sys.argv:
        proofs = bounds_proofs.python_proofs()
        print(bounds_proofs.render(proofs, bounds_proofs.driven_constants()))
        for proof in proofs:
            if proof.names_a_constant:
                print("  " + proof.render())
        return 0
    if "--one-hop" in sys.argv:
        extra = one_hop_extra()
        print(render_one_hop(extra))
        for site in extra:
            print("  " + site.render())
        return 0
    print(f"{len(sites)} site(s) total, {len(unsatisfied(sites))} unsatisfied")
    for cat in CATEGORIES:
        total = sum(1 for s in sites if s.category == cat)
        bad = sum(1 for s in sites if s.category == cat and not s.satisfied)
        print(f"  {cat:<22} {total:>5} total  {bad:>5} unsatisfied")
    high, new, stale = violations()
    print(f"\nHIGH exposure, unjustified: {len(high)}")
    for line in high:
        print("  " + line)
    print(f"new medium/low (not allowlisted): {len(new)}")
    for line in new:
        print("  " + line)
    print(f"stale allowlist entries: {len(stale)}")
    for line in stale:
        print("  " + line)
    unreasoned = unreasoned_entries()
    print(f"allowlist entries with no reason: {len(unreasoned)}")
    for line in unreasoned:
        print("  " + line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
