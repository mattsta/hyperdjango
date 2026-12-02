"""Which test files a change can affect: the repository's dependency graph.

``hyper-test --affected`` runs only the files a change reaches. This module
answers "reaches" from the repository's sources alone, statically, with no
import executed:

* **Imports.** Every ``.py`` file git counts (tracked, or new and not ignored)
  is parsed with :mod:`ast`; its module-top imports AND its PEP 810
  ``lazy import`` / ``lazy from`` statements are edges. A lazy binding is
  followed where it is used: from the module itself when the module's own code
  names it, otherwise only from an importer that asks for that name — so
  ``from hyperdjango import HyperApp`` reaches ``hyperdjango.app`` and nothing
  else of what ``hyperdjango/__init__.py`` lazily exports. Importing a module
  executes its packages' ``__init__`` files, so those are edges too, as is
  every ``conftest.py`` pytest loads for a file.
* **Named modules and files.** Test infrastructure (``scripts/``, ``tests/``,
  ``hyperdjango/testkit/``, a service's ``*_tests/``) also depends on the
  modules it names in strings — ``"services.hypernews.app:app"``,
  ``["-m", "hyperdjango.test_runner"]`` — and on the services it starts by
  name (``service_app("hyperpager")`` resolves through the registry). Every
  file depends on the repository files its path expressions name
  (``REPO_ROOT / "docs" / "settings.md"``, ``"scripts/check_x.py"``).
* **Native.** A change under ``zig/`` reaches every file that imports the
  native extension, which is nearly every test: said plainly, that is what a
  native change affects.
* **Tree scans.** A file that walks the tree (``shipped(...)``,
  ``tree_files(...)``, ``repo_files(...)``, ``.rglob``/``.glob``/
  ``.iterdir``, ``os.walk``, ``git ls-files``/``git grep``) depends on every
  file its walks cover. Each walk's root is evaluated from the path expression
  it is given (``Path(__file__).resolve().parent.parent / root`` with ``root``
  bound by ``for root in ("hyperdjango", "services")``); a walk whose root the
  evaluator cannot place must be covered by a declaration on its own line::

      # hyper-test-scans: hyperdjango/ services/*.py docs/*.md

  The two keywords: ``scratch`` (the unplaced walks are of scratch trees —
  ``tmp_path``, a stub directory — and cover nothing of the repository) and
  ``library`` (a walking library whose roots are its callers': only the
  modules in :data:`WALK_LIBRARIES`). ``tests/test_tree_walks_declare_scope.py``
  refuses an unplaced walk without a declaration.
* **Data files.** A changed file that is not Python reaches the tests of its
  owning package (the nearest directory with an ``__init__.py``), and the
  tests that name it or scan it. ``pyproject.toml``/``uv.lock``/
  ``.python-version`` at the root reach every test; a nested
  ``pyproject.toml`` every test under its directory.

Parsing is cached by content hash under ``.hyper/test-affected/``, so a
re-run parses only the files that changed since.

``uv run python -m hyperdjango.testkit.affected select [BASE]`` prints the
selection; ``closure <test>`` one file's inputs; ``scans`` every scanning
module's scope.
"""

# hyper-test-scans: library

from __future__ import annotations

import ast
import contextlib
import fnmatch
import io
import json
import os
import posixpath
import re
import subprocess
import sys
import time
import tokenize
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from hyperdjango.immortal_compat import immortal
from hyperdjango.threadstart import ContextIsolatingExecutor
lazy from hyperdjango.native._crypto import sha256_hex

#: Bumped whenever the facts extracted from a file change shape, so a cache
#: written by an older parser is never read as current.
FACTS_VERSION = 8

#: Where the parse cache and the stat→hash memo live (gitignored).
CACHE_DIRNAME = ".hyper/test-affected"

#: The branch a feature branch's changes are measured against by default.
TRUNK_BRANCH = "next"

#: Environment override for :data:`TRUNK_BRANCH`.
TRUNK_ENV = "HYPER_TEST_AFFECTED_TRUNK"

#: Root files whose change reaches every test: the interpreter, the
#: dependencies, the pytest configuration.
GLOBAL_INPUTS = frozenset({"pyproject.toml", "uv.lock", ".python-version"})

#: Prefix under which every change is a change to the native extension.
NATIVE_PREFIX = "zig/"

#: The module name every caller imports the native extension under.
NATIVE_MODULE = "hyperdjango._hyperdjango_native"

#: The graph node standing for the native extension.
NATIVE_NODE = "<native>"

#: Modules whose walks are their callers' (they implement the walk functions
#: the scope evaluator recognises, or the selection itself).
WALK_LIBRARIES = frozenset({"scripts/_treescan.py", "hyperdjango/testkit/affected.py"})

#: Calls whose first argument is the root of a recursive walk.
_ROOT_WALKERS = frozenset({"shipped", "tree_files", "repo_files"})

#: Methods on a path that walk it.
_PATH_WALK_METHODS = frozenset({"rglob", "glob", "iterdir", "walk"})

#: Calls that name a bundled service and so start (or seed) it.
_SERVICE_CALLS = frozenset(
    {"service_app", "service_seed", "app_path", "seed_path", "get_service"}
)

_SCAN_DECL_RE = immortal(re.compile(r"#[ \t]*hyper-test-scans:[ \t]*(.*)\Z"))
_DOTTED_RE = immortal(
    re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+(?::[A-Za-z_]\w*)?\Z")
)
_PATHISH_RE = immortal(re.compile(r"[\w.\-/]+\Z"))
_GLOB_CHARS = frozenset("*?[")
_MAX_VALUES = 64

#: Root directories of test infrastructure; plus any service ``*_tests/``.
_INFRA_PREFIXES = ("scripts/", "tests/", "hyperdjango/testkit/")


def is_infra(path: str) -> bool:
    """Whether ``path`` is test infrastructure (strings and walks count)."""
    if path.startswith(_INFRA_PREFIXES):
        return True
    parts = path.split("/")
    return (
        len(parts) >= 3
        and parts[0] == "services"
        and any(p.endswith("_tests") for p in parts[2:-1])
    )


def _norm(path: str) -> str:
    """A repo-relative posix path, normalised; the root is ``""``."""
    if not path:
        return ""
    normal = posixpath.normpath(path)
    return "" if normal == "." else normal


def _outside(path: str) -> bool:
    return path == ".." or path.startswith("../")


# ── The cache's JSON shape ──────────────────────────────────────────────────

type Json = None | bool | int | float | str | list[Json] | dict[str, Json]


class CacheShapeError(ValueError):
    """A cache file whose content is not the shape this version writes."""


def _as_list(value: Json) -> list[Json]:
    if not isinstance(value, list):
        raise CacheShapeError(f"expected a list, found {type(value).__name__}")
    return value


def _as_dict(value: Json) -> dict[str, Json]:
    if not isinstance(value, dict):
        raise CacheShapeError(f"expected an object, found {type(value).__name__}")
    return value


def _as_str(value: Json) -> str:
    if not isinstance(value, str):
        raise CacheShapeError(f"expected a string, found {type(value).__name__}")
    return value


def _as_bool(value: Json) -> bool:
    if not isinstance(value, bool):
        raise CacheShapeError(f"expected a bool, found {type(value).__name__}")
    return value


def _as_int(value: Json) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise CacheShapeError(f"expected an int, found {type(value).__name__}")
    return value


def _as_strs(value: Json) -> tuple[str, ...]:
    return tuple(_as_str(v) for v in _as_list(value))


# ── Scopes ──────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Scope:
    """A region of the tree a walk covers: files under ``root`` named like
    ``pattern``, at any depth when ``recursive`` else directly in ``root``."""

    root: str
    pattern: str = "*"
    recursive: bool = True

    def matches(self, path: str) -> bool:
        if self.root:
            if path == self.root:
                return True
            if not path.startswith(self.root + "/"):
                return False
        if not self.recursive and posixpath.dirname(path) != self.root:
            return False
        return fnmatch.fnmatchcase(posixpath.basename(path), self.pattern)

    def label(self) -> str:
        base = f"{self.root}/" if self.root else "./"
        if self.pattern == "*" and self.recursive:
            return base
        return f"{base}{'' if self.recursive else '(top) '}{self.pattern}"

    def to_json(self) -> Json:
        return [self.root, self.pattern, self.recursive]

    @staticmethod
    def from_json(raw: Json) -> Scope:
        row = _as_list(raw)
        return Scope(_as_str(row[0]), _as_str(row[1]), _as_bool(row[2]))


def parse_scope_token(token: str) -> Scope:
    """``hyperdjango/`` → everything under it; ``docs/*.md`` → its markdown;
    ``.`` → the whole repository."""
    token = token.strip()
    head, _, tail = token.rstrip("/").rpartition("/")
    if tail and any(c in _GLOB_CHARS for c in tail):
        return Scope(_norm(head), tail, True)
    return Scope(_norm(token.rstrip("/")), "*", True)


@dataclass(frozen=True, slots=True)
class ScanDeclaration:
    """A file's ``# hyper-test-scans:`` line."""

    line: int
    scopes: tuple[Scope, ...]
    scratch: bool
    library: bool
    raw: str

    def to_json(self) -> Json:
        return {
            "line": self.line,
            "scopes": [s.to_json() for s in self.scopes],
            "scratch": self.scratch,
            "library": self.library,
            "raw": self.raw,
        }


def _declaration_from_json(raw: Json) -> ScanDeclaration:
    doc = _as_dict(raw)
    return ScanDeclaration(
        line=_as_int(doc["line"]),
        scopes=tuple(Scope.from_json(s) for s in _as_list(doc["scopes"])),
        scratch=_as_bool(doc["scratch"]),
        library=_as_bool(doc["library"]),
        raw=_as_str(doc["raw"]),
    )


def parse_scan_declaration(source: str) -> ScanDeclaration | None:
    """The file's scan declaration, or None when it has none.

    Read from the file's comments only (a docstring quoting the syntax is not
    a declaration); several declaration lines add up, so a long scope list
    can be split.
    """
    if "hyper-test-scans:" not in source:
        return None
    tokens: list[str] = []
    first_line = 0
    raws: list[str] = []
    try:
        for tok in tokenize.generate_tokens(io.StringIO(source).readline):
            if tok.type != tokenize.COMMENT:
                continue
            m = _SCAN_DECL_RE.match(tok.string)
            if m is None:
                continue
            first_line = first_line or tok.start[0]
            raws.append(m.group(1).strip())
            tokens.extend(t for t in re.split(r"[\s,]+", m.group(1)) if t)
    except tokenize.TokenError, SyntaxError:
        return None
    if not first_line:
        return None
    scopes = tuple(
        parse_scope_token(t) for t in tokens if t not in ("scratch", "library")
    )
    return ScanDeclaration(
        line=first_line,
        scopes=scopes,
        scratch="scratch" in tokens,
        library="library" in tokens,
        raw=" ".join(raws),
    )


# ── Facts extracted from one file ───────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class ImportRef:
    """One imported module and what the importer binds or asks of it.

    ``names`` are a from-import's names (``("*",)`` for a star import), empty
    for a plain import; ``bound`` is the name a plain import binds (``a`` for
    ``import a.b``, the alias for ``import a.b as x``) or, for a from-import,
    the names it binds joined by commas.
    """

    module: str
    names: tuple[str, ...]
    bound: tuple[str, ...]
    lazy: bool
    line: int
    aliased: bool = False

    def to_json(self) -> Json:
        return [
            self.module,
            list(self.names),
            list(self.bound),
            self.lazy,
            self.line,
            self.aliased,
        ]

    @staticmethod
    def from_json(raw: Json) -> ImportRef:
        row = _as_list(raw)
        return ImportRef(
            module=_as_str(row[0]),
            names=_as_strs(row[1]),
            bound=_as_strs(row[2]),
            lazy=_as_bool(row[3]),
            line=_as_int(row[4]),
            aliased=_as_bool(row[5]),
        )


@dataclass(frozen=True, slots=True)
class WalkSite:
    """One call that walks a directory, with the scope it was placed at.

    ``placed`` is False when the evaluator could not tell what the root is;
    a placed walk outside the repository has no scopes.
    """

    line: int
    call: str
    placed: bool
    scopes: tuple[Scope, ...]

    def to_json(self) -> Json:
        return [self.line, self.call, self.placed, [s.to_json() for s in self.scopes]]

    @staticmethod
    def from_json(raw: Json) -> WalkSite:
        row = _as_list(raw)
        return WalkSite(
            line=_as_int(row[0]),
            call=_as_str(row[1]),
            placed=_as_bool(row[2]),
            scopes=tuple(Scope.from_json(s) for s in _as_list(row[3])),
        )


@dataclass(frozen=True, slots=True)
class FileFacts:
    """Everything the graph needs from one Python file, cached by content."""

    path: str
    sha: str
    imports: tuple[ImportRef, ...] = ()
    used_names: frozenset[str] = frozenset()
    attr_chains: frozenset[str] = frozenset()
    module_strings: tuple[str, ...] = ()
    path_refs: tuple[str, ...] = ()
    services: tuple[str, ...] = ()
    walks: tuple[WalkSite, ...] = ()
    declaration: ScanDeclaration | None = None
    error: str = ""

    def to_json(self) -> Json:
        return {
            "path": self.path,
            "sha": self.sha,
            "imports": [i.to_json() for i in self.imports],
            "used_names": sorted(self.used_names),
            "attr_chains": sorted(self.attr_chains),
            "module_strings": list(self.module_strings),
            "path_refs": list(self.path_refs),
            "services": list(self.services),
            "walks": [w.to_json() for w in self.walks],
            "declaration": None
            if self.declaration is None
            else self.declaration.to_json(),
            "error": self.error,
        }

    @staticmethod
    def from_json(raw: Json) -> FileFacts:
        doc = _as_dict(raw)
        decl = doc["declaration"]
        return FileFacts(
            path=_as_str(doc["path"]),
            sha=_as_str(doc["sha"]),
            imports=tuple(ImportRef.from_json(i) for i in _as_list(doc["imports"])),
            used_names=frozenset(_as_strs(doc["used_names"])),
            attr_chains=frozenset(_as_strs(doc["attr_chains"])),
            module_strings=_as_strs(doc["module_strings"]),
            path_refs=_as_strs(doc["path_refs"]),
            services=_as_strs(doc["services"]),
            walks=tuple(WalkSite.from_json(w) for w in _as_list(doc["walks"])),
            declaration=None if decl is None else _declaration_from_json(decl),
            error=_as_str(doc["error"]),
        )


# ── Static evaluation of path expressions ───────────────────────────────────


@dataclass(frozen=True, slots=True)
class _PathValue:
    """A path an expression may denote: anchored at the repository root (the
    file's own location made it so) or a bare relative fragment."""

    anchored: bool
    path: str


@dataclass(frozen=True, slots=True)
class _Eval:
    values: frozenset[_PathValue]
    complete: bool


_UNKNOWN = _Eval(frozenset(), False)


@dataclass(eq=False, slots=True)
class _Frame:
    """One lexical scope — the module, or a function's body — and the ways
    each name is bound in it."""

    parent: _Frame | None
    bindings: dict[str, list[_Binding]] = field(default_factory=dict)

    def add(self, name: str, binding: _Binding) -> None:
        self.bindings.setdefault(name, []).append(binding)

    def owner_of(self, name: str) -> _Frame | None:
        """The innermost frame binding ``name`` (Python's lookup, closures
        and globals included; class bodies are folded into their frame)."""
        frame: _Frame | None = self
        while frame is not None:
            if name in frame.bindings:
                return frame
            frame = frame.parent
        return None


@dataclass(frozen=True, eq=False, slots=True)
class _Binding:
    """One way a name is bound: to an expression's value (evaluated in
    ``frame``), or to an element of an iterable's value — the whole element,
    or its ``index``-th item when the target unpacks it."""

    expr: ast.expr | None
    frame: _Frame | None
    element: bool = False
    index: int = -1


_UNBOUND = _Binding(None, None)

#: A call site that leaves a parameter to its default: it adds no value of its
#: own (the default is bound once, separately) and hides nothing.
_DEFAULTED = _Binding(None, None, element=True)


@dataclass(frozen=True, eq=False, slots=True)
class _Function:
    """A function's frame and parameters, for binding them at its call sites."""

    frame: _Frame
    positional: tuple[str, ...]
    keyword_only: tuple[str, ...]
    defaults: tuple[tuple[str, ast.expr], ...]
    defaults_frame: _Frame
    is_method: bool
    vararg: str = ""


def _call_name(func: ast.expr) -> str:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


def _call_owner(func: ast.expr) -> str:
    """``os`` for ``os.walk``; "" for a bare name or a computed owner."""
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        return func.value.id
    return ""


def _parent(path: str, steps: int = 1) -> str:
    for _ in range(steps):
        path = _norm(posixpath.join(path, ".."))
    return path


def _union(results: Sequence[_Eval]) -> _Eval:
    if not results:
        return _UNKNOWN
    values: set[_PathValue] = set()
    complete = True
    for r in results:
        values |= r.values
        complete = complete and r.complete
    if len(values) > _MAX_VALUES:
        return _UNKNOWN
    return _Eval(frozenset(values), complete)


def _map(result: _Eval, fn: Callable[[str], str]) -> _Eval:
    return _Eval(
        frozenset(_PathValue(v.anchored, fn(v.path)) for v in result.values),
        result.complete,
    )


def _join(left: _Eval, right: _Eval) -> _Eval:
    values: set[_PathValue] = set()
    for lv in left.values:
        for rv in right.values:
            if rv.anchored:
                values.add(rv)
            else:
                values.add(
                    _PathValue(lv.anchored, _norm(posixpath.join(lv.path, rv.path)))
                )
    if len(values) > _MAX_VALUES:
        return _UNKNOWN
    return _Eval(frozenset(values), left.complete and right.complete and bool(values))


#: Calls whose result is an iterable of the paths under their first argument
#: (or under the path they are a method of).
_LISTING_CALLS = frozenset({"shipped", "tree_files", "repo_files"})
_LISTING_METHODS = frozenset({"iterdir", "glob", "rglob"})
_PASSTHROUGH_CALLS = frozenset({"sorted", "list", "tuple", "reversed", "set"})


@dataclass(slots=True)
class _Module:
    """One file's frames, functions and call sites, and the evaluator over
    them. Evaluation over-approximates: a name bound several ways denotes
    every value any binding gives it, and a value is ``complete`` only when
    every binding was understood."""

    file_path: str
    root: _Frame = field(default_factory=lambda: _Frame(None))
    functions: dict[str, list[_Function]] = field(default_factory=dict)
    calls: dict[str, list[tuple[ast.Call, _Frame]]] = field(default_factory=dict)
    sites: list[tuple[ast.Call, _Frame]] = field(default_factory=list)
    path_exprs: list[tuple[ast.expr, _Frame]] = field(default_factory=list)
    _div_operands: set[int] = field(default_factory=set)
    _visiting: set[tuple[int, str]] = field(default_factory=set)
    #: Calls whose result is iterated (a loop's or comprehension's iterable).
    _iterated_calls: set[int] = field(default_factory=set)
    #: Names iterated, with the frame they were iterated in.
    _iterated_names: list[tuple[_Frame, str]] = field(default_factory=list)
    #: A call assigned to a plain name: call id → (frame, name).
    _assigned_to: dict[int, tuple[_Frame, str]] = field(default_factory=dict)

    # -- binding -------------------------------------------------------------

    def collect(self, tree: ast.Module) -> None:
        for stmt in tree.body:
            self._visit(stmt, self.root)
        self._bind_call_sites()

    def _visit(self, node: ast.AST, frame: _Frame) -> None:
        match node:
            case ast.FunctionDef() | ast.AsyncFunctionDef():
                child = self._function(node, node.args, node.name, frame)
                for stmt in node.body:
                    self._visit(stmt, child)
                return
            case ast.Lambda(args=args, body=body):
                child = self._function(node, args, "", frame)
                self._visit(body, child)
                return
            case ast.Assign(targets=targets, value=value):
                for target in targets:
                    self._bind_target(frame, target, value)
                if isinstance(value, ast.Call) and isinstance(targets[0], ast.Name):
                    self._assigned_to[id(value)] = (frame, targets[0].id)
            case ast.AnnAssign(target=target, value=value) if value is not None:
                self._bind_target(frame, target, value)
            case ast.AugAssign(target=ast.Name(id=name)):
                frame.add(name, _UNBOUND)
            case ast.NamedExpr(target=ast.Name(id=name), value=value):
                frame.add(name, _Binding(value, frame))
            case ast.For(target=target, iter=it) | ast.AsyncFor(target=target, iter=it):
                self._bind_element(frame, target, it)
                self._note_iterated(it, frame)
            case ast.comprehension(target=target, iter=it):
                self._bind_element(frame, target, it)
                self._note_iterated(it, frame)
            case ast.withitem(optional_vars=ast.Name(id=name)):
                frame.add(name, _UNBOUND)
            case ast.ExceptHandler(name=str() as name):
                frame.add(name, _UNBOUND)
            case ast.Import(names=aliases) | ast.ImportFrom(names=aliases):
                for alias in aliases:
                    frame.add(alias.asname or alias.name.split(".")[0], _UNBOUND)
            case ast.Call(func=func):
                self.sites.append((node, frame))
                name = _call_name(func)
                if name:
                    self.calls.setdefault(name, []).append((node, frame))
            case ast.BinOp(op=ast.Div(), left=left, right=right):
                self._div_operands.add(id(left))
                self._div_operands.add(id(right))
                if id(node) not in self._div_operands:
                    self.path_exprs.append((node, frame))
            case _:
                pass
        if isinstance(node, ast.Call) and _call_name(node.func) in (
            "Path",
            "joinpath",
            "join",
        ):
            self.path_exprs.append((node, frame))
        for child in ast.iter_child_nodes(node):
            self._visit(child, frame)

    def _note_iterated(self, it: ast.expr, frame: _Frame) -> None:
        while (
            isinstance(it, ast.Call)
            and _call_name(it.func) in _PASSTHROUGH_CALLS
            and it.args
        ):
            it = it.args[0]
        if isinstance(it, ast.Call):
            self._iterated_calls.add(id(it))
        elif isinstance(it, ast.Name):
            self._iterated_names.append((frame, it.id))

    def _is_iterated(self, call: ast.Call) -> bool:
        """Whether a listing's result is walked, not only asked about."""
        if id(call) in self._iterated_calls:
            return True
        assigned = self._assigned_to.get(id(call))
        if assigned is None:
            return False
        owner_frame, name = assigned
        return any(
            used == name and frame.owner_of(name) is owner_frame
            for frame, used in self._iterated_names
        )

    def _function(
        self,
        node: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda,
        args: ast.arguments,
        name: str,
        frame: _Frame,
    ) -> _Frame:
        for default in [*args.defaults, *(d for d in args.kw_defaults if d)]:
            self._visit(default, frame)
        if not isinstance(node, ast.Lambda):
            for decorator in node.decorator_list:
                self._visit(decorator, frame)
            frame.add(name, _UNBOUND)
        child = _Frame(frame)
        positional = tuple(a.arg for a in [*args.posonlyargs, *args.args])
        keyword_only = tuple(a.arg for a in args.kwonlyargs)
        defaults: list[tuple[str, ast.expr]] = list(
            zip(positional[len(positional) - len(args.defaults) :], args.defaults)
        )
        defaults.extend(
            (a.arg, d)
            for a, d in zip(args.kwonlyargs, args.kw_defaults, strict=True)
            if d is not None
        )
        if args.kwarg is not None:
            child.add(args.kwarg.arg, _UNBOUND)
        if args.vararg is not None and not name:
            child.add(args.vararg.arg, _UNBOUND)
        if name:
            self.functions.setdefault(name, []).append(
                _Function(
                    frame=child,
                    positional=positional,
                    keyword_only=keyword_only,
                    defaults=tuple(defaults),
                    defaults_frame=frame,
                    is_method=bool(positional) and positional[0] in ("self", "cls"),
                    vararg=args.vararg.arg if args.vararg is not None else "",
                )
            )
        else:
            for param in (*positional, *keyword_only):
                child.add(param, _UNBOUND)
        return child

    def _bind_call_sites(self) -> None:
        """Each parameter is bound to what its function's call sites in this
        file pass it, and to its default; with no call site, its default
        alone, or nothing it can be known by."""
        for name, defs in self.functions.items():
            sites = self.calls.get(name, [])
            for fn in defs:
                defaults = dict(fn.defaults)
                offset = 1 if fn.is_method else 0
                for i, param in enumerate((*fn.positional, *fn.keyword_only)):
                    if fn.is_method and i == 0:
                        fn.frame.add(param, _UNBOUND)
                        continue
                    if param in defaults:
                        fn.frame.add(
                            param, _Binding(defaults[param], fn.defaults_frame)
                        )
                    for call, caller in sites:
                        fn.frame.add(
                            param,
                            self._argument(
                                call,
                                caller,
                                param,
                                i - offset,
                                i < len(fn.positional),
                                defaults,
                            ),
                        )
                    if param not in fn.frame.bindings:
                        fn.frame.add(param, _UNBOUND)
                if fn.vararg:
                    self._bind_vararg(fn, sites, offset)

    @staticmethod
    def _bind_vararg(
        fn: _Function, sites: list[tuple[ast.Call, _Frame]], offset: int
    ) -> None:
        """``*roots`` holds every positional argument past the named ones; a
        ``*name`` passed through is that name's elements."""
        start = len(fn.positional) - offset
        for call, caller in sites:
            extra = call.args[start:] if start >= 0 else []
            if len(extra) == 1 and isinstance(extra[0], ast.Starred):
                fn.frame.add(fn.vararg, _Binding(extra[0].value, caller))
            elif any(isinstance(a, ast.Starred) for a in extra):
                fn.frame.add(fn.vararg, _UNBOUND)
            else:
                fn.frame.add(fn.vararg, _Binding(ast.Tuple(elts=list(extra)), caller))
        if fn.vararg not in fn.frame.bindings:
            fn.frame.add(fn.vararg, _UNBOUND)

    @staticmethod
    def _argument(
        call: ast.Call,
        caller: _Frame,
        param: str,
        index: int,
        positional: bool,
        defaults: dict[str, ast.expr],
    ) -> _Binding:
        if any(isinstance(a, ast.Starred) for a in call.args) or any(
            k.arg is None for k in call.keywords
        ):
            return _UNBOUND
        if positional and 0 <= index < len(call.args):
            return _Binding(call.args[index], caller)
        for kw in call.keywords:
            if kw.arg == param:
                return _Binding(kw.value, caller)
        if param in defaults:
            # Not passed here: the default, bound on its own, is what it gets.
            return _DEFAULTED
        return _UNBOUND

    def _bind_target(self, frame: _Frame, target: ast.expr, value: ast.expr) -> None:
        if isinstance(target, ast.Name):
            frame.add(target.id, _Binding(value, frame))
        elif isinstance(target, ast.Tuple | ast.List):
            for i, elt in enumerate(target.elts):
                if isinstance(elt, ast.Name):
                    if isinstance(value, ast.Tuple | ast.List) and len(
                        value.elts
                    ) == len(target.elts):
                        frame.add(elt.id, _Binding(value.elts[i], frame))
                    else:
                        frame.add(elt.id, _UNBOUND)

    def _bind_element(self, frame: _Frame, target: ast.expr, it: ast.expr) -> None:
        if isinstance(target, ast.Name):
            frame.add(target.id, _Binding(it, frame, element=True))
        elif isinstance(target, ast.Tuple | ast.List):
            for i, elt in enumerate(target.elts):
                if isinstance(elt, ast.Name):
                    frame.add(elt.id, _Binding(it, frame, element=True, index=i))

    # -- evaluation ----------------------------------------------------------

    def eval(self, node: ast.expr, frame: _Frame) -> _Eval:
        match node:
            case ast.Constant(value=str() as text):
                return _Eval(frozenset({_PathValue(False, _norm(text))}), True)
            case ast.Name(id="__file__"):
                return _Eval(frozenset({_PathValue(True, self.file_path)}), True)
            case ast.Name(id=name):
                return self._eval_name(name, frame)
            case ast.Tuple(elts=elts) | ast.List(elts=elts) | ast.Set(elts=elts):
                return _union([self.eval(e, frame) for e in elts])
            case ast.BoolOp(op=ast.Or(), values=values):
                return _union([self.eval(v, frame) for v in values])
            case ast.IfExp(body=body, orelse=orelse):
                return _union([self.eval(body, frame), self.eval(orelse, frame)])
            case (
                ast.ListComp(elt=elt) | ast.GeneratorExp(elt=elt) | ast.SetComp(elt=elt)
            ):
                return self.eval(elt, frame)
            case ast.Starred(value=value):
                return self.eval(value, frame)
            case ast.BinOp(left=left, op=ast.Div(), right=right):
                return _join(self.eval(left, frame), self.eval(right, frame))
            case ast.Attribute(value=value, attr="parent"):
                return _map(self.eval(value, frame), _parent)
            case ast.Subscript(
                value=ast.Attribute(value=value, attr="parents"),
                slice=ast.Constant(value=int() as n),
            ):
                steps = n + 1
                return _map(self.eval(value, frame), lambda p: _parent(p, steps))
            case ast.Call():
                return self._eval_call(node, frame)
            case _:
                return _UNKNOWN

    def _eval_name(self, name: str, frame: _Frame) -> _Eval:
        owner = frame.owner_of(name)
        key = (id(owner), name)
        if owner is None or key in self._visiting:
            return _UNKNOWN
        self._visiting.add(key)
        try:
            return _union([self._eval_binding(b) for b in owner.bindings[name]])
        finally:
            self._visiting.discard(key)

    def _eval_binding(self, binding: _Binding) -> _Eval:
        if binding is _DEFAULTED:
            return _Eval(frozenset(), True)
        if binding.expr is None or binding.frame is None:
            return _UNKNOWN
        if binding.element:
            return self._eval_element(binding.expr, binding.frame, binding.index)
        return self.eval(binding.expr, binding.frame)

    def _eval_element(self, it: ast.expr, frame: _Frame, index: int) -> _Eval:
        """What an element of ``it`` may be (its ``index``-th item when the
        loop target unpacks it): a literal collection's elements, a name
        bound to one, a comprehension's element, or — for a listing of a
        directory — that directory, which is where its elements live."""
        match it:
            case ast.Tuple(elts=elts) | ast.List(elts=elts) | ast.Set(elts=elts):
                if index < 0:
                    return _union([self.eval(e, frame) for e in elts])
                picked: list[_Eval] = []
                for e in elts:
                    if isinstance(e, ast.Tuple | ast.List) and index < len(e.elts):
                        picked.append(self.eval(e.elts[index], frame))
                    else:
                        picked.append(_UNKNOWN)
                return _union(picked)
            case ast.Name(id=name):
                owner = frame.owner_of(name)
                key = (id(owner), "[]" + name)
                if owner is None or key in self._visiting:
                    return _UNKNOWN
                self._visiting.add(key)
                try:
                    results: list[_Eval] = []
                    for b in owner.bindings[name]:
                        if b.expr is None or b.frame is None or b.element:
                            results.append(_UNKNOWN)
                        else:
                            results.append(self._eval_element(b.expr, b.frame, index))
                    return _union(results)
                finally:
                    self._visiting.discard(key)
            case (
                ast.GeneratorExp(elt=elt) | ast.ListComp(elt=elt) | ast.SetComp(elt=elt)
            ):
                if index < 0:
                    return self.eval(elt, frame)
                if isinstance(elt, ast.Tuple) and index < len(elt.elts):
                    return self.eval(elt.elts[index], frame)
                return _UNKNOWN
            case ast.Call(func=func, args=args):
                name = _call_name(func)
                if name in _PASSTHROUGH_CALLS and args:
                    return self._eval_element(args[0], frame, index)
                if index >= 0:
                    return _UNKNOWN
                if name in _LISTING_CALLS and args and _call_owner(func) != "os":
                    return self.eval(args[0], frame)
                if name in _LISTING_METHODS and isinstance(func, ast.Attribute):
                    return self.eval(func.value, frame)
                return _UNKNOWN
            case _:
                return _UNKNOWN

    def _eval_call(self, node: ast.Call, frame: _Frame) -> _Eval:
        name = _call_name(node.func)
        owner = _call_owner(node.func)
        if name in ("Path", "PurePath", "PosixPath", "PurePosixPath"):
            if not node.args:
                return _Eval(frozenset({_PathValue(True, "")}), True)
            result = self.eval(node.args[0], frame)
            for arg in node.args[1:]:
                result = _join(result, self.eval(arg, frame))
            return result
        if name == "cwd" or (name == "getcwd" and owner == "os"):
            return _Eval(frozenset({_PathValue(True, "")}), True)
        if name in ("str", "fspath") and node.args:
            return self.eval(node.args[0], frame)
        if isinstance(node.func, ast.Attribute):
            target = node.func.value
            if name in ("resolve", "absolute", "expanduser") and not node.args:
                return self.eval(target, frame)
            if name == "joinpath":
                result = self.eval(target, frame)
                for arg in node.args:
                    result = _join(result, self.eval(arg, frame))
                return result
            if owner == "path" or (
                isinstance(target, ast.Attribute) and target.attr == "path"
            ):
                if name == "join" and node.args:
                    result = self.eval(node.args[0], frame)
                    for arg in node.args[1:]:
                        result = _join(result, self.eval(arg, frame))
                    return result
                if name == "dirname" and node.args:
                    return _map(self.eval(node.args[0], frame), _parent)
                if name in ("abspath", "realpath", "normpath") and node.args:
                    return self.eval(node.args[0], frame)
        return _UNKNOWN

    # -- walks ---------------------------------------------------------------

    def _place(
        self, root: ast.expr | None, frame: _Frame, pattern: str, recursive: bool
    ) -> tuple[bool, tuple[Scope, ...]]:
        """Place one walk: (placed, the in-repo scopes it covers)."""
        result = (
            _Eval(frozenset({_PathValue(False, "")}), True)
            if root is None
            else self.eval(root, frame)
        )
        if not result.complete or not result.values:
            return False, ()
        if "/" in pattern or "**" in pattern:
            pattern = pattern.rsplit("/", 1)[-1] or "*"
            recursive = True
            if pattern == "**":
                pattern = "*"
        scopes = {
            Scope(v.path, pattern or "*", recursive)
            for v in result.values
            if not _outside(v.path) and not v.path.startswith("/")
        }
        return True, tuple(sorted(scopes, key=lambda s: (s.root, s.pattern)))

    def walk_site(self, node: ast.Call, frame: _Frame) -> WalkSite | None:
        """The walk this call performs, or None when it walks nothing."""
        name = _call_name(node.func)
        owner = _call_owner(node.func)
        line = node.lineno
        if name == "repo_files" and not self._is_iterated(node):
            # Consulted for membership only ("is this path shipped?"): the
            # listing decides nothing about any file's content.
            return WalkSite(line, name, True, ())
        if name in _ROOT_WALKERS and owner in ("", "_treescan"):
            root = node.args[0] if node.args else None
            pattern = _const_str(node.args[1]) if len(node.args) > 1 else "*"
            placed, scopes = self._place(root, frame, pattern or "*", True)
            return WalkSite(line, name, placed, scopes)
        if owner == "os" and name in ("walk", "scandir", "listdir"):
            root = node.args[0] if node.args else None
            placed, scopes = self._place(root, frame, "*", name == "walk")
            return WalkSite(line, f"os.{name}", placed, scopes)
        if owner == "glob" and name in ("glob", "iglob"):
            text = _const_str(node.args[0]) if node.args else None
            if text is None:
                return WalkSite(line, f"glob.{name}", False, ())
            head = text.split("*", 1)[0].rsplit("/", 1)[0] if "/" in text else ""
            placed, scopes = self._place(
                ast.Constant(head), frame, text.rsplit("/", 1)[-1], "**" in text
            )
            return WalkSite(line, f"glob.{name}", placed, scopes)
        if isinstance(node.func, ast.Attribute) and name in _PATH_WALK_METHODS:
            if owner in ("os", "glob", "ast"):
                return None
            if name == "walk" and node.args:
                # Path.walk takes keywords only; `x.walk("VEVENT")` walks a
                # document, not a directory.
                return None
            pattern = _const_str(node.args[0]) if node.args else "*"
            recursive = name in ("rglob", "walk") or (
                pattern is not None and "**" in pattern
            )
            placed, scopes = self._place(
                node.func.value, frame, pattern or "*", recursive
            )
            return WalkSite(line, f".{name}", placed, scopes)
        return self._git_tree_site(node, frame)

    def _git_tree_site(self, node: ast.Call, frame: _Frame) -> WalkSite | None:
        """A ``git ls-files`` / ``git grep`` subprocess: the tree under its cwd."""
        for arg in node.args:
            if not isinstance(arg, ast.List | ast.Tuple):
                continue
            words = [_const_str(e) for e in arg.elts]
            if "git" in words and ("ls-files" in words or "grep" in words):
                cwd: ast.expr | None = None
                for kw in node.keywords:
                    if kw.arg == "cwd":
                        cwd = kw.value
                placed, scopes = self._place(cwd, frame, "*", True)
                return WalkSite(node.lineno, "git", placed, scopes)
        return None


def _const_str(node: ast.expr | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


# ── Extraction ──────────────────────────────────────────────────────────────


def _package_of(path: str) -> str:
    """The dotted package a file's relative imports resolve against."""
    parts = path[:-3].split("/") if path.endswith(".py") else path.split("/")
    return ".".join(parts[:-1])


def _absolute(module: str | None, level: int, path: str) -> str:
    if level == 0:
        return module or ""
    package = _package_of(path)
    base = package.split(".") if package else []
    if level > 1:
        base = base[: len(base) - (level - 1)]
    tail = [module] if module else []
    return ".".join([*base, *tail])


def _chain(node: ast.expr) -> str:
    """``a.b.c`` for an attribute chain rooted at a name, else ""."""
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return ""
    parts.append(node.id)
    return ".".join(reversed(parts))


def extract_facts(path: str, source: str, sha: str) -> FileFacts:
    """Parse one file into its :class:`FileFacts` (never raises)."""
    try:
        tree = ast.parse(source, filename=path)
    except SyntaxError, ValueError:
        return FileFacts(path=path, sha=sha, error="does not parse")
    imports: list[ImportRef] = []
    used: set[str] = set()
    chains: set[str] = set()
    strings: list[str] = []
    services: list[str] = []
    path_refs: set[str] = set()
    for node in ast.walk(tree):
        match node:
            case ast.Import(names=aliases):
                for alias in aliases:
                    imports.append(
                        ImportRef(
                            module=alias.name,
                            names=(),
                            bound=(alias.asname or alias.name.split(".")[0],),
                            lazy=bool(node.is_lazy),
                            line=node.lineno,
                            aliased=alias.asname is not None,
                        )
                    )
            case ast.ImportFrom(module=module, names=aliases, level=level):
                absolute = _absolute(module, level, path)
                if absolute:
                    imports.append(
                        ImportRef(
                            module=absolute,
                            names=tuple(a.name for a in aliases),
                            bound=tuple(a.asname or a.name for a in aliases),
                            lazy=bool(node.is_lazy),
                            line=node.lineno,
                        )
                    )
            case ast.Name(id=name, ctx=ast.Load()):
                used.add(name)
            case ast.Attribute(ctx=ast.Load()):
                dotted = _chain(node)
                if dotted:
                    chains.add(dotted)
            case ast.Constant(value=str() as text):
                if _DOTTED_RE.match(text):
                    strings.append(text)
                if (
                    len(text) < 200
                    and _PATHISH_RE.match(text)
                    and ("/" in text or "." in text)
                ):
                    path_refs.add("~" + _norm(text))
            case ast.Call(func=func, args=[ast.Constant(value=str() as service), *_]):
                if _call_name(func) in _SERVICE_CALLS:
                    services.append(service)
            case _:
                pass
    module = _Module(file_path=path)
    module.collect(tree)
    walks: list[WalkSite] = []
    for call, frame in module.sites:
        site = module.walk_site(call, frame)
        if site is not None:
            walks.append(site)
    # Path expressions: the outermost of every `/` chain, and every Path(...).
    for expr, frame in module.path_exprs:
        for value in module.eval(expr, frame).values:
            if value.anchored and not _outside(value.path):
                path_refs.add("@" + value.path)
            elif not value.anchored and value.path:
                path_refs.add("~" + value.path)
    plain_bound = {b for ref in imports if not ref.names for b in ref.bound}
    return FileFacts(
        path=path,
        sha=sha,
        imports=tuple(imports),
        used_names=frozenset(used),
        attr_chains=frozenset(c for c in chains if c.split(".", 1)[0] in plain_bound),
        module_strings=tuple(dict.fromkeys(strings)),
        path_refs=tuple(sorted(path_refs)),
        services=tuple(dict.fromkeys(services)),
        walks=tuple(sorted(walks, key=lambda w: w.line)),
        declaration=parse_scan_declaration(source),
    )


# ── The repository listing and the caches ──────────────────────────────────


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def repo_listing(root: Path) -> list[str]:
    """Every file git counts: tracked, or new and not ignored; present now."""
    listed = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
        cwd=root,
        capture_output=True,
        check=True,
        timeout=60,
    )
    names = (n for n in listed.stdout.decode("utf-8").split("\0") if n)
    return sorted({n for n in names if (root / n).is_file()})


@dataclass(frozen=True, slots=True)
class _Stamp:
    """What a file looked like when it was last hashed."""

    size: int
    mtime_ns: int
    inode: int
    sha: str


@dataclass(slots=True)
class HashMemo:
    """File content hashes, remembered by (size, mtime_ns, inode) so a re-run
    hashes only what was touched."""

    path: Path
    entries: dict[str, _Stamp] = field(default_factory=dict)
    dirty: bool = False

    @staticmethod
    def load(path: Path) -> HashMemo:
        memo = HashMemo(path=path)
        try:
            raw = _as_dict(json.loads(path.read_text()))
        except OSError, ValueError:
            return memo
        for rel, row in raw.items():
            # A row this version cannot read is hashed afresh, never trusted.
            with contextlib.suppress(IndexError, CacheShapeError):
                cells = _as_list(row)
                memo.entries[rel] = _Stamp(
                    _as_int(cells[0]),
                    _as_int(cells[1]),
                    _as_int(cells[2]),
                    _as_str(cells[3]),
                )
        return memo

    def sha(self, root: Path, rel: str) -> str:
        full = root / rel
        try:
            st = full.stat()
        except OSError:
            return "missing"
        known = self.entries.get(rel)
        if (
            known is not None
            and known.size == st.st_size
            and known.mtime_ns == st.st_mtime_ns
            and known.inode == st.st_ino
        ):
            return known.sha
        digest = sha256_hex(full.read_bytes())
        self.entries[rel] = _Stamp(st.st_size, st.st_mtime_ns, st.st_ino, digest)
        self.dirty = True
        return digest

    def save(self) -> None:
        if not self.dirty:
            return
        rows: dict[str, Json] = {
            rel: [e.size, e.mtime_ns, e.inode, e.sha] for rel, e in self.entries.items()
        }
        _atomic_write(self.path, json.dumps(rows))


#: Below this many stale files a cold parse is not worth a thread pool.
_PARALLEL_PARSE_FROM = 64

#: Parser threads for a cold build.
_PARSE_WORKERS = 8


@dataclass(frozen=True, slots=True)
class _ParseJob:
    root: Path
    rel: str
    sha: str


def _parse_job(job: _ParseJob) -> FileFacts:
    source = (job.root / job.rel).read_text(encoding="utf-8", errors="replace")
    return extract_facts(job.rel, source, job.sha)


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text)
    Path(tmp).replace(path)


def _load_facts_cache(path: Path) -> dict[str, FileFacts]:
    try:
        raw = _as_dict(json.loads(path.read_text()))
        if raw.get("version") != FACTS_VERSION:
            return {}
        files = _as_dict(raw.get("files"))
    except OSError, ValueError:
        return {}
    out: dict[str, FileFacts] = {}
    for key, value in files.items():
        # A row this version cannot read is parsed afresh, never trusted.
        with contextlib.suppress(KeyError, IndexError, CacheShapeError):
            out[key] = FileFacts.from_json(value)
    return out


# ── The graph ───────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class GraphStats:
    files: int
    python_files: int
    parsed: int
    from_cache: int
    elapsed_ms: float


@dataclass(slots=True)
class RepoGraph:
    """The repository's dependency graph, node by node.

    Nodes are repo-relative paths (a module, or a data file a module names),
    ``path#Name`` for one lazily exported name of a module, ``?dotted`` for an
    import of a repository module that does not exist (a deleted file is
    still reached through it), and :data:`NATIVE_NODE`.
    """

    root: Path
    files: frozenset[str]
    shas: dict[str, str]
    facts: dict[str, FileFacts]
    edges: dict[str, set[str]] = field(default_factory=dict)
    reverse: dict[str, set[str]] = field(default_factory=dict)
    scopes: dict[str, tuple[Scope, ...]] = field(default_factory=dict)
    stats: GraphStats | None = None
    _dirs: frozenset[str] = frozenset()
    _module_files: dict[str, str] = field(default_factory=dict)
    _top_packages: frozenset[str] = frozenset()
    _services: dict[str, tuple[str, ...]] = field(default_factory=dict)
    _closures: dict[str, frozenset[str]] = field(default_factory=dict)
    #: Package ``__init__.py`` → the non-Python files it owns (templates,
    #: static files, SQL): a change to one reaches the package's importers,
    #: so each is an input of every test whose closure holds the package.
    _package_data: dict[str, list[str]] = field(default_factory=dict)

    # -- building ------------------------------------------------------------

    @staticmethod
    def build(root: Path, cache_dir: Path | None = None) -> RepoGraph:
        started = time.perf_counter()
        cache = cache_dir if cache_dir is not None else root / CACHE_DIRNAME
        listing = repo_listing(root)
        memo = HashMemo.load(cache / "hashes.json")
        shas = {rel: memo.sha(root, rel) for rel in listing}
        cached = _load_facts_cache(cache / "facts.json")
        facts: dict[str, FileFacts] = {}
        stale: list[_ParseJob] = []
        for rel in listing:
            if not rel.endswith(".py"):
                continue
            known = cached.get(rel)
            if known is not None and known.sha == shas[rel]:
                facts[rel] = known
            else:
                stale.append(_ParseJob(root, rel, shas[rel]))
        # Parsing is the cold cost (seconds for the whole tree); the files are
        # independent, so a free-threaded interpreter parses them in parallel.
        if len(stale) > _PARALLEL_PARSE_FROM:
            workers = min(_PARSE_WORKERS, os.process_cpu_count() or 1)
            with ContextIsolatingExecutor(max_workers=workers) as pool:
                parsed_facts = list(pool.map(_parse_job, stale))
        else:
            parsed_facts = [_parse_job(job) for job in stale]
        for one in parsed_facts:
            facts[one.path] = one
        parsed = len(parsed_facts)
        if parsed or len(cached) != len(facts):
            _atomic_write(
                cache / "facts.json",
                json.dumps(
                    {
                        "version": FACTS_VERSION,
                        "files": {k: v.to_json() for k, v in facts.items()},
                    }
                ),
            )
        memo.save()
        graph = RepoGraph(root=root, files=frozenset(listing), shas=shas, facts=facts)
        graph._link()
        graph.stats = GraphStats(
            files=len(listing),
            python_files=len(facts),
            parsed=parsed,
            from_cache=len(facts) - parsed,
            elapsed_ms=(time.perf_counter() - started) * 1000,
        )
        return graph

    def _link(self) -> None:
        dirs: set[str] = set()
        for rel in self.files:
            parent = posixpath.dirname(rel)
            while parent and parent not in dirs:
                dirs.add(parent)
                parent = posixpath.dirname(parent)
        self._dirs = frozenset(dirs)
        tops: set[str] = set()
        for rel in self.facts:
            module = rel[:-3]
            module = module.removesuffix("/__init__")
            self._module_files[module.replace("/", ".")] = rel
            if "/" in rel:
                tops.add(rel.split("/", 1)[0])
        self._top_packages = frozenset(tops)
        self._services = self._read_service_registry()
        for rel in self.files:
            if not rel.endswith(".py"):
                owner = self._owning_package(rel)
                if owner is not None:
                    self._package_data.setdefault(owner, []).append(rel)
        for rel, facts in self.facts.items():
            self._link_file(rel, facts)
        for rel in self.facts:
            self._link_conftests(rel)

    def _read_service_registry(self) -> dict[str, tuple[str, ...]]:
        """Service name → the modules starting it imports (its app, its seed),
        read from the registry's ``Service(...)`` declarations."""
        registry = "hyperdjango/services_registry.py"
        out: dict[str, tuple[str, ...]] = {}
        if registry not in self.files:
            return out
        source = (self.root / registry).read_text(encoding="utf-8")
        with contextlib.suppress(SyntaxError):
            for node in ast.walk(ast.parse(source)):
                if not (
                    isinstance(node, ast.Call) and _call_name(node.func) == "Service"
                ):
                    continue
                kw = {k.arg: _const_str(k.value) for k in node.keywords if k.arg}
                name = kw.get("name")
                if not name:
                    continue
                modules = [
                    p.split(":", 1)[0]
                    for p in (kw.get("app_path"), kw.get("seed_path"))
                    if p
                ]
                out[name] = tuple(modules)
        return out

    def _edge(self, src: str, dst: str) -> None:
        if src == dst:
            return
        self.edges.setdefault(src, set()).add(dst)
        self.reverse.setdefault(dst, set()).add(src)

    def resolve_module(self, name: str, importer: str) -> str | None:
        """The file a module name denotes for ``importer``, or None."""
        for base in self._import_roots(importer):
            dotted = f"{base}.{name}" if base else name
            found = self._module_files.get(dotted)
            if found is not None:
                return found
        return None

    def _import_roots(self, importer: str) -> list[str]:
        roots = [""]
        directory = posixpath.dirname(importer)
        probe = directory
        while probe:
            if f"{probe}/pyproject.toml" in self.files:
                roots.append(probe.replace("/", "."))
                break
            probe = posixpath.dirname(probe)
        if is_infra(importer):
            if directory:
                roots.append(directory.replace("/", "."))
            roots.append("scripts")
        return list(dict.fromkeys(roots))

    def _module_node(self, name: str, importer: str) -> str | None:
        if name == NATIVE_MODULE:
            return NATIVE_NODE
        found = self.resolve_module(name, importer)
        if found is not None:
            return found
        if name.split(".", 1)[0] in self._top_packages:
            return "?" + name
        return None

    def _import_targets(
        self, importer: str, module: str, names: Iterable[str]
    ) -> list[str]:
        """Every node importing ``module`` (and asking it for ``names``) runs."""
        targets: list[str] = []
        parts = module.split(".")
        for i in range(1, len(parts) + 1):
            node = self._module_node(".".join(parts[:i]), importer)
            if node is not None:
                targets.append(node)
        target = targets[-1] if targets and not targets[-1].startswith("?") else None
        for name in names:
            if name == "*":
                if target is not None:
                    targets.extend(self._exports_of(target))
                continue
            sub = self._module_node(f"{module}.{name}", importer)
            if sub is not None and not sub.startswith("?"):
                targets.append(sub)
            elif target is not None:
                targets.append(f"{target}#{name}")
        return targets

    def _exports_of(self, module_file: str) -> list[str]:
        facts = self.facts.get(module_file)
        if facts is None:
            return []
        return [
            f"{module_file}#{b}" for ref in facts.imports if ref.lazy for b in ref.bound
        ]

    def _link_file(self, rel: str, facts: FileFacts) -> None:
        infra = is_infra(rel)
        for ref in facts.imports:
            internally_used = any(b in facts.used_names for b in ref.bound)
            if ref.lazy and not internally_used:
                # An export: reached only through an importer asking for it.
                for bound in ref.bound:
                    names = ref.names
                    if ref.names and bound in ref.bound:
                        names = (ref.names[ref.bound.index(bound)],)
                    for t in self._import_targets(rel, ref.module, names):
                        self._edge(f"{rel}#{bound}", t)
                continue
            for t in self._import_targets(rel, ref.module, ref.names):
                self._edge(rel, t)
            if not ref.names:
                for t in self._attribute_requests(rel, ref, facts):
                    self._edge(rel, t)
        if infra:
            for text in facts.module_strings:
                module = text.split(":", 1)[0]
                if self.resolve_module(module, rel) is None:
                    continue
                for t in self._import_targets(rel, module, ()):
                    self._edge(rel, t)
            for service in facts.services:
                for module in self._services.get(service, ()):
                    for t in self._import_targets(rel, module, ()):
                        self._edge(rel, t)
        for ref in facts.path_refs:
            # A bare fragment in framework code is relative to the user's
            # project, not this repository; only infrastructure's are ours.
            if ref.startswith("~") and not infra:
                continue
            target = self._resolve_path_ref(rel, ref)
            if target is not None:
                self._edge(rel, target)
        if infra or facts.declaration is not None:
            self.scopes[rel] = self._effective_scopes(rel, facts)

    def _attribute_requests(
        self, rel: str, ref: ImportRef, facts: FileFacts
    ) -> list[str]:
        """``pkg.Name`` after ``import pkg``: the export (or submodule) asked for."""
        bound = ref.bound[0]
        prefix = bound + "."
        out: list[str] = []
        for chain in facts.attr_chains:
            if not chain.startswith(prefix):
                continue
            rest = chain[len(prefix) :].split(".")
            module = ref.module if ref.aliased else bound
            # Walk down while the chain names modules; the first name that is
            # not one is an attribute of the last module.
            for seg in rest:
                sub = self.resolve_module(f"{module}.{seg}", rel)
                if sub is not None:
                    out.append(sub)
                    module = f"{module}.{seg}"
                    continue
                owner = self.resolve_module(module, rel)
                if owner is not None:
                    out.append(f"{owner}#{seg}")
                break
        return out

    def _resolve_path_ref(self, rel: str, ref: str) -> str | None:
        kind, path = ref[0], ref[1:]
        if kind == "@":
            return path if path in self.files and path != rel else None
        if not path or _outside(path):
            return None
        for base in ("", posixpath.dirname(rel), "scripts"):
            candidate = _norm(posixpath.join(base, path))
            if candidate in self.files and candidate != rel:
                return candidate
        return None

    def _effective_scopes(self, rel: str, facts: FileFacts) -> tuple[Scope, ...]:
        decl = facts.declaration
        if decl is not None and decl.library and rel in WALK_LIBRARIES:
            return decl.scopes
        scopes: list[Scope] = list(decl.scopes) if decl is not None else []
        if is_infra(rel):
            for walk in facts.walks:
                scopes.extend(walk.scopes)
        return tuple(dict.fromkeys(scopes))

    def _link_conftests(self, rel: str) -> None:
        """A pytest file loads every ``conftest.py`` from its directory up."""
        name = posixpath.basename(rel)
        if not (name.startswith("test_") and rel.startswith(("tests/", "services/"))):
            return
        directory = posixpath.dirname(rel)
        while directory:
            conftest = f"{directory}/conftest.py"
            if conftest in self.files and conftest != rel:
                self._edge(rel, conftest)
            directory = posixpath.dirname(directory)

    # -- queries -------------------------------------------------------------

    def closure(self, test: str) -> frozenset[str]:
        """Every node ``test`` reaches (itself included)."""
        known = self._closures.get(test)
        if known is not None:
            return known
        seen = {test}
        queue = deque([test])
        while queue:
            node = queue.popleft()
            for nxt in self.edges.get(node, ()):
                if nxt not in seen:
                    seen.add(nxt)
                    queue.append(nxt)
        result = frozenset(seen)
        self._closures[test] = result
        return result

    def scopes_of(self, test: str) -> tuple[Scope, ...]:
        """The scan scopes of every scanning module in ``test``'s closure."""
        out: list[Scope] = []
        for node in self.closure(test):
            out.extend(self.scopes.get(node, ()))
        return tuple(dict.fromkeys(out))

    def inputs(self, test: str) -> list[tuple[str, str]]:
        """(path, content hash) of every file ``test``'s outcome depends on,
        sorted: its closure's files, and every file its scans cover."""
        closure = self.closure(test)
        paths = {n for n in closure if n in self.files}
        markers = sorted(n for n in closure if n not in self.files and "#" not in n)
        for node in closure:
            paths.update(self._package_data.get(node, ()))
        paths.update(g for g in GLOBAL_INPUTS if g in self.files)
        directory = posixpath.dirname(test)
        while directory:
            if f"{directory}/pyproject.toml" in self.files:
                paths.add(f"{directory}/pyproject.toml")
            directory = posixpath.dirname(directory)
        for scope in self.scopes_of(test):
            paths.update(p for p in self._files_under(scope.root) if scope.matches(p))
        rows = [(p, self.shas.get(p, "missing")) for p in sorted(paths)]
        rows.extend((m, "marker") for m in markers)
        return rows

    def _files_under(self, root: str) -> Iterator[str]:
        if not root:
            yield from self.files
            return
        prefix = root + "/"
        for p in self.files:
            if p == root or p.startswith(prefix):
                yield p

    def seeds_for(self, changed: str) -> tuple[list[str], str]:
        """The nodes a changed path stands for, and how it reaches tests."""
        if changed.startswith(NATIVE_PREFIX):
            return [NATIVE_NODE], "native"
        seeds: list[str] = []
        how = "import"
        if changed.endswith(".py"):
            seeds.append(changed)
            module = changed[:-3]
            module = module.removesuffix("/__init__")
            seeds.append("?" + module.replace("/", "."))
            if changed.startswith("scripts/"):
                seeds.append("?" + module[len("scripts/") :].replace("/", "."))
        else:
            seeds.append(changed)
            owner = self._owning_package(changed)
            if owner is not None:
                seeds.append(owner)
                how = "package data"
        for module, scopes in self.scopes.items():
            if any(s.matches(changed) for s in scopes):
                seeds.append(module)
        return seeds, how

    def _owning_package(self, path: str) -> str | None:
        directory = posixpath.dirname(path)
        while directory:
            init = f"{directory}/__init__.py"
            if init in self.files:
                return init
            directory = posixpath.dirname(directory)
        return None

    def reached_by(self, seeds: Iterable[str]) -> set[str]:
        """Every node from which one of ``seeds`` is reachable."""
        seen = set(seeds)
        queue = deque(seen)
        while queue:
            node = queue.popleft()
            for prev in self.reverse.get(node, ()):
                if prev not in seen:
                    seen.add(prev)
                    queue.append(prev)
        return seen

    def unplaced_walks(self) -> list[tuple[str, WalkSite]]:
        """Infra walks the evaluator cannot place and no declaration covers."""
        out: list[tuple[str, WalkSite]] = []
        for rel, facts in sorted(self.facts.items()):
            if not is_infra(rel) or facts.declaration is not None:
                continue
            out.extend((rel, w) for w in facts.walks if not w.placed)
        return out

    def declaration_problems(self) -> list[str]:
        """Declarations naming paths that do not exist, or misusing ``library``."""
        problems: list[str] = []
        for rel, facts in sorted(self.facts.items()):
            decl = facts.declaration
            if decl is None:
                continue
            if decl.library and rel not in WALK_LIBRARIES:
                problems.append(
                    f"{rel}:{decl.line}: `library` is only for the walk "
                    f"libraries ({', '.join(sorted(WALK_LIBRARIES))})"
                )
            if not decl.scopes and not decl.scratch and not decl.library:
                problems.append(f"{rel}:{decl.line}: the declaration names nothing")
            for scope in decl.scopes:
                if (
                    scope.root
                    and scope.root not in self._dirs
                    and scope.root not in self.files
                ):
                    problems.append(
                        f"{rel}:{decl.line}: {scope.label()} is not in the repository"
                    )
        return problems


# ── Selection ───────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class BaseChoice:
    """The revision a change set is measured from, and why that one."""

    rev: str
    sha: str
    rule: str


@dataclass(frozen=True, slots=True)
class ChangeSet:
    base: BaseChoice
    paths: tuple[str, ...]
    #: Python modules (not tests) whose diff from ``base`` is comments or
    #: whitespace only -- the same AST -- and so reach nothing.
    comment_only: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Chosen:
    """One selected test and the change that reached it."""

    test: str
    reason: str
    via: str
    reasons: int


@dataclass(frozen=True, slots=True)
class Selection:
    changes: ChangeSet
    considered: int
    chosen: tuple[Chosen, ...]
    unreached: tuple[str, ...]
    native_changed: bool
    global_changed: tuple[str, ...]

    def chosen_tests(self) -> frozenset[str]:
        return frozenset(c.test for c in self.chosen)


class AffectedError(RuntimeError):
    """The change set could not be computed (no git, an unknown revision)."""


def is_commit(root: Path, rev: str) -> bool:
    """Whether ``rev`` names a commit in this repository."""
    if not rev or rev.startswith("-"):
        return False
    r = _git(root, "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}")
    return r.returncode == 0


def default_base(root: Path) -> BaseChoice:
    """Off the trunk: the merge-base of the trunk and HEAD (what this branch
    changed). On the trunk, or with no trunk: ``HEAD~1`` (the last commit)."""
    # env-boundary: suite-local runner knob, not a framework setting.
    trunk = os.environ.get(TRUNK_ENV, "").strip() or TRUNK_BRANCH
    branch = _git(root, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    if branch != trunk and is_commit(root, trunk):
        mb = _git(root, "merge-base", trunk, "HEAD")
        if mb.returncode == 0 and mb.stdout.strip():
            sha = mb.stdout.strip()
            return BaseChoice(
                rev=sha,
                sha=sha,
                rule=f"merge-base of {trunk} and HEAD (on {branch or 'a detached HEAD'})",
            )
    if is_commit(root, "HEAD~1"):
        return explicit_base(root, "HEAD~1", rule=f"HEAD~1 (on {branch or trunk})")
    return explicit_base(root, "HEAD", rule="HEAD (no parent commit)")


def explicit_base(root: Path, rev: str, rule: str = "") -> BaseChoice:
    r = _git(root, "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}")
    if r.returncode != 0:
        raise AffectedError(f"--affected: {rev!r} is not a commit in {root}")
    return BaseChoice(rev=rev, sha=r.stdout.strip(), rule=rule or f"{rev} (named)")


def changed_paths(root: Path, base: BaseChoice) -> ChangeSet:
    """Files that differ between ``base`` and the working tree, plus every
    new file git does not ignore. Renames count as a deletion and an add."""
    diff = _git(root, "diff", "--name-only", "--no-renames", base.sha)
    if diff.returncode != 0:
        raise AffectedError(f"git diff {base.rev} failed: {diff.stderr.strip()}")
    untracked = _git(root, "ls-files", "--others", "--exclude-standard")
    changed = {p for p in diff.stdout.splitlines() if p}
    comment_only = {p for p in changed if _code_unchanged(root, base, p)}
    paths = changed - comment_only
    paths.update(p for p in untracked.stdout.splitlines() if p)
    return ChangeSet(
        base=base,
        paths=tuple(sorted(paths)),
        comment_only=tuple(sorted(comment_only)),
    )


def _is_test_file(path: str) -> bool:
    name = posixpath.basename(path)
    return name.startswith("test_") or name == "conftest.py"


def _code_unchanged(root: Path, base: BaseChoice, path: str) -> bool:
    """Whether ``path`` is a Python module (not a test) whose code is the
    same at ``base`` as in the working tree: its AST is equal, so only
    comments or whitespace moved. A test file always counts as changed (its
    comment markers steer the runner), and so does a file that does not
    parse on either side."""
    if not path.endswith(".py") or _is_test_file(path):
        return False
    current = root / path
    if not current.is_file():
        return False
    before = _git(root, "show", f"{base.sha}:{path}")
    if before.returncode != 0:
        return False
    try:
        return ast.dump(ast.parse(before.stdout)) == ast.dump(
            ast.parse(current.read_text(encoding="utf-8"))
        )
    except SyntaxError, UnicodeDecodeError:
        return False


def select(graph: RepoGraph, changes: ChangeSet, tests: Sequence[str]) -> Selection:
    """The tests among ``tests`` a change set reaches, each with its reason."""
    test_set = set(tests)
    reasons: dict[str, list[tuple[str, str]]] = {}
    unreached: list[str] = []
    native = False
    globals_hit: list[str] = []
    for changed in changes.paths:
        name = posixpath.basename(changed)
        if changed in GLOBAL_INPUTS:
            globals_hit.append(changed)
            for t in tests:
                reasons.setdefault(t, []).append((changed, "global"))
            continue
        if name == "pyproject.toml":
            directory = posixpath.dirname(changed) + "/"
            hit = [t for t in tests if t.startswith(directory)]
            for t in hit:
                reasons.setdefault(t, []).append((changed, "project config"))
            if not hit:
                unreached.append(changed)
            continue
        seeds, how = graph.seeds_for(changed)
        if how == "native":
            native = True
        scanners = {s for s in seeds if s in graph.scopes} - {changed}
        direct = graph.reached_by([s for s in seeds if s not in scanners])
        reached = graph.reached_by(seeds) if scanners else direct
        hit = [t for t in reached if t in test_set]
        for t in hit:
            reasons.setdefault(t, []).append((changed, how if t in direct else "scan"))
        if not hit:
            unreached.append(changed)
    chosen = tuple(
        Chosen(test=t, reason=r[0][0], via=r[0][1], reasons=len(r))
        for t, r in sorted(reasons.items())
    )
    return Selection(
        changes=changes,
        considered=len(test_set),
        chosen=chosen,
        unreached=tuple(unreached),
        native_changed=native,
        global_changed=tuple(globals_hit),
    )


# ── Command line (diagnostics) ──────────────────────────────────────────────

_PROJECT = Path(__file__).resolve().parent.parent.parent


def _cli_tests(root: Path) -> list[str]:
    tests = [p for p in repo_listing(root) if posixpath.basename(p).startswith("test_")]
    return [
        p
        for p in tests
        if p.endswith(".py")
        and (
            (p.startswith("scripts/") and p.count("/") == 1)
            or p.startswith("tests/")
            or "_tests/" in p
        )
    ]


def main(argv: Sequence[str]) -> int:
    """``select [BASE]`` | ``reach <path>...`` | ``closure <test>`` | ``scans`` | ``unplaced``."""
    if not argv:
        print(main.__doc__)
        return 2
    graph = RepoGraph.build(_PROJECT)
    stats = graph.stats
    assert stats is not None
    print(
        f"graph: {stats.files} files, {stats.python_files} python "
        f"({stats.parsed} parsed, {stats.from_cache} cached) in "
        f"{stats.elapsed_ms:.0f} ms"
    )
    command = argv[0]
    if command == "select":
        base = (
            explicit_base(_PROJECT, argv[1])
            if len(argv) > 1
            else default_base(_PROJECT)
        )
        changes = changed_paths(_PROJECT, base)
        sel = select(graph, changes, _cli_tests(_PROJECT))
        print(f"base: {base.rev} — {base.rule}; {len(changes.paths)} changed")
        print(f"selected {len(sel.chosen)} of {sel.considered}")
        for c in sel.chosen:
            print(f"  {c.test:<70} ← {c.reason} ({c.via})")
        for u in sel.unreached:
            print(f"  (reaches no test) {u}")
        return 0
    if command == "reach" and len(argv) > 1:
        base = BaseChoice(rev="(named)", sha="", rule="paths named on the command line")
        sel = select(graph, ChangeSet(base, tuple(argv[1:])), _cli_tests(_PROJECT))
        print(f"selected {len(sel.chosen)} of {sel.considered}")
        for c in sel.chosen:
            print(f"  {c.test:<70} ← {c.reason} ({c.via})")
        for u in sel.unreached:
            print(f"  (reaches no test) {u}")
        return 0
    if command == "closure" and len(argv) > 1:
        for path, sha in graph.inputs(argv[1]):
            print(f"  {sha[:12]}  {path}")
        for scope in graph.scopes_of(argv[1]):
            print(f"  scans {scope.label()}")
        return 0
    if command == "scans":
        for rel, scopes in sorted(graph.scopes.items()):
            if scopes:
                print(f"{rel}: {' '.join(s.label() for s in scopes)}")
        return 0
    if command == "unplaced":
        for rel, walk in graph.unplaced_walks():
            lines = (_PROJECT / rel).read_text(errors="replace").splitlines()
            text = lines[walk.line - 1].strip() if walk.line <= len(lines) else ""
            print(f"{rel}:{walk.line}: {walk.call}: {text}")
        for problem in graph.declaration_problems():
            print(problem)
        return 0
    print(main.__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
