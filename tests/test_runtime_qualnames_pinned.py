"""Validation gate: a function's name strings, when set at run time, are pinned.

Calling an ``async def`` builds a coroutine, and a coroutine takes a reference
on its function's ``__name__`` and ``__qualname__`` when it is built and drops
both when it finishes (a generator and an async generator do the same). A name
a ``def`` or ``class`` statement declares is a code constant, interned — and on
the free-threaded build an interned string is immortal, so that reference
costs nothing. A name ASSIGNED at run time is whatever string the right-hand
side produced: an f-string, or the name of a class ``type()`` built, is an
ordinary object, and then every thread that calls the function writes the one
reference count that string carries, twice per call.

Measured on the timestamp mixin's compiled ``save`` (``hyperdjango/mrobind.py``
gives it the qualified name ``"<Model>.save"``, built with an f-string): the
compiled hook held a model save at 58 % of the machine's no-shared-state
control where the identical body defined in a module read 142-161 %, and
pinning nothing but that one string moved it to 106-112 %.

The rule this gate holds: every assignment to ``__name__`` or ``__qualname__``
in the package — ``obj.__name__ = value`` or ``setattr(obj, "__name__",
value)`` — has a value that is a string literal (interned, immortal already)
or is wrapped in ``immortal(...)`` where it is assigned. Pinning is right
because such a name belongs to a function built once for something that lives
for the process — a compiled hook, a registered view, a route's wrapper — so
the string lives for the process either way, and the pin keeps nothing that
was not already kept.

A site that is neither must be listed in :data:`CONSTRUCTION_ONLY` with the
reason its function is never called on a request — a synchronous wrapper (a
call builds a frame, which references the function and its code, never the
function's name), or a function run on one background thread. An entry is
keyed by file, enclosing function and assignment target, so a new site beside
an old one is not covered by it.

``__doc__`` and ``__module__`` are not held here: neither a call nor a
coroutine references them.

Reverting a pin fails this: take ``immortal(...)`` off any of the assignments
it names and the case fails with the file, line and target.
"""

import ast
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

PACKAGE = REPO_ROOT / "hyperdjango"

#: The attributes a coroutine (or generator) takes a reference on.
NAME_ATTRS = frozenset({"__name__", "__qualname__"})

#: Sites whose function never runs on a request, keyed by
#: ``(repo-relative path, enclosing function qualname, assignment target)``.
#: Every entry says why.
CONSTRUCTION_ONLY: dict[tuple[str, str, str], str] = {
    (
        "hyperdjango/batchwriter.py",
        "BatchWriter.install",
        "_flush_batch_writer.__name__",
    ): (
        "the flush coroutine runs once per flush tick, on the one scheduler "
        "thread, never on a request; and a writer is per-application, so "
        "pinning its name would leak one string per writer a test builds"
    ),
    ("hyperdjango/tasks.py", "TaskDecorator.__init__", "self.__name__"): (
        "an attribute of the decorator INSTANCE, not a function's name: calling "
        "the instance builds no coroutine of its own, and the coroutine of the "
        "function it wraps takes that function's name, a def's interned one"
    ),
    ("hyperdjango/humanize.py", "TimeBucketCached.__init__", "self.__name__"): (
        "an attribute of the cache INSTANCE, not a function's name: calling the "
        "instance is synchronous and builds no coroutine, and the value copied "
        "is a def's own name, an interned string"
    ),
    (
        "hyperdjango/templating.py",
        "Library.inclusion_tag.decorator",
        "wrapper.__name__",
    ): (
        "a synchronous wrapper registered once per template library: a call "
        "never references the function's name; the value copied is a def's "
        "own name, an interned string"
    ),
}


@dataclass(frozen=True, slots=True)
class NameAssignment:
    """One run-time assignment to a function's name attribute."""

    path: str
    line: int
    scope: str
    target: str
    pinned: bool


def _is_pinned(value: ast.expr) -> bool:
    """A literal string, or a value wrapped in ``immortal(...)`` where assigned."""
    if isinstance(value, ast.Constant) and isinstance(value.value, str):
        return True
    if isinstance(value, ast.Call):
        func = value.func
        if isinstance(func, ast.Name) and func.id == "immortal":
            return True
        if isinstance(func, ast.Attribute) and func.attr == "immortal":
            return True
    return False


class _Finder(ast.NodeVisitor):
    def __init__(self, path: str) -> None:
        self.path = path
        self.scope: list[str] = []
        self.found: list[NameAssignment] = []

    def _enter(self, node: ast.AST, name: str) -> None:
        self.scope.append(name)
        self.generic_visit(node)
        self.scope.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._enter(node, node.name)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._enter(node, node.name)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._enter(node, node.name)

    def _record(self, node: ast.AST, target: str, value: ast.expr) -> None:
        self.found.append(
            NameAssignment(
                path=self.path,
                line=node.lineno,
                scope=".".join(self.scope),
                target=target,
                pinned=_is_pinned(value),
            )
        )

    def visit_Assign(self, node: ast.Assign) -> None:
        for target in node.targets:
            if isinstance(target, ast.Attribute) and target.attr in NAME_ATTRS:
                self._record(node, ast.unparse(target), node.value)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        target = node.target
        if (
            isinstance(target, ast.Attribute)
            and target.attr in NAME_ATTRS
            and node.value is not None
        ):
            self._record(node, ast.unparse(target), node.value)
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        if (
            isinstance(func, ast.Name)
            and func.id == "setattr"
            and len(node.args) == 3
            and isinstance(node.args[1], ast.Constant)
            and node.args[1].value in NAME_ATTRS
        ):
            target = f"{ast.unparse(node.args[0])}.{node.args[1].value}"
            self._record(node, target, node.args[2])
        self.generic_visit(node)


def _assignments() -> list[NameAssignment]:
    found: list[NameAssignment] = []
    for path in sorted(shipped(PACKAGE, "*.py")):
        text = read_source(path)
        if text is None:
            continue  # a file another test removed mid-scan
        rel = str(path.relative_to(REPO_ROOT))
        finder = _Finder(rel)
        finder.visit(ast.parse(text, filename=rel))
        found.extend(finder.found)
    return found


def _key(site: NameAssignment) -> tuple[str, str, str]:
    return (site.path, site.scope, site.target)


def test_every_runtime_name_is_pinned_or_construction_only():
    offenders = [
        f"{site.path}:{site.line} ({site.scope}) {site.target}"
        for site in _assignments()
        if not site.pinned and _key(site) not in CONSTRUCTION_ONLY
    ]
    assert not offenders, (
        "a function name set at run time is an ordinary string, and every "
        "coroutine the function builds takes a reference on it — one count "
        "every calling thread shares. Wrap the value in immortal(...) where it "
        "is assigned, or, if the function never runs on a request, list the "
        "site in CONSTRUCTION_ONLY with the reason:\n\n" + "\n".join(offenders)
    )


def test_construction_only_list_only_shrinks():
    """An entry whose site is gone, or is now pinned, is removed from the list."""
    live = {_key(site) for site in _assignments() if not site.pinned}
    stale = [key for key in CONSTRUCTION_ONLY if key not in live]
    assert not stale, (
        f"no longer an unpinned site — drop from CONSTRUCTION_ONLY: {stale}"
    )


def test_the_gate_sees_the_pinned_sites():
    """The scan reaches the sites the rule was written for, pinned."""
    pinned = {(site.path, site.target) for site in _assignments() if site.pinned}
    for expected in (
        ("hyperdjango/mrobind.py", "compiled.__qualname__"),
        ("hyperdjango/views.py", "dispatch.__qualname__"),
        ("hyperdjango/views.py", "view.__qualname__"),
        ("hyperdjango/rest.py", "view.__qualname__"),
        ("hyperdjango/app.py", "wrapper.__name__"),
    ):
        assert expected in pinned, f"{expected} not found pinned by the scan"
