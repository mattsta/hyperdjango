"""Gate: a body that wraps another iterator is a class, never a generator.

An async generator function that iterates a stream it was HANDED — a
response body, an upstream relay, an export, an event source — and yields
leaks what it wraps. Closing the wrapper is how every consumer releases a
body (the native chunk loop's ``close()`` when the client goes away, the
middleware chain dropping a response, ``Response.send``'s ``finally``), and:

* an async generator closed before its first step runs none of its code, so
  its ``finally`` never reaches the wrapped iterator;
* ``async for`` never closes its source, so a generator closed mid-stream
  leaves the wrapped iterator suspended for the collector, which cannot run
  an async ``finally`` at all.

The upstream connection, the database cursor, the file stays open. The shape
that cannot leak is a pinned class whose ``aclose()`` closes the wrapped
iterator whether or not a step ran — ``hyperdjango.response.MappedStream``
for a per-item transform, ``_SseStream`` / ``_TenantBoundStream`` /
``_GzipStream`` for the platform's own.

What the scan flags, in ``hyperdjango/`` and ``services/``: a generator
function (``async def`` or ``def`` with ``yield``) that iterates — ``for`` /
``async for``, or ``__anext__`` / ``anext`` / ``__next__`` / ``next``, or
``yield from`` — an iterator it did not create: a parameter, a variable of
an enclosing scope, or an attribute of one (``self.body``,
``response._stream_iter``), directly, through ``aiter`` / ``iter`` /
``enumerate``, or handed to an adapter call (``adapt(body)``). An iterator
the generator creates itself (``qs.aiterator(n)``, ``range(n)``) is its own
and is not flagged; one bound by ``async with aclosing(...)`` /
``with closing(...)`` is closed with it. Stepping asynchronously (``async
for``, ``__anext__``, ``anext``) is always a body; a sync step is flagged
only when what it iterates reads as one (``body``, ``stream``, ``chunks``,
``source``, ``upstream``, ``events``…): a sync loop over a list owns nothing
to release.

A generator that genuinely cannot leak says why on its ``def`` line (or the
loop's line): ``# body-wrapper: <why it cannot leak>``.
"""

from __future__ import annotations

import ast
import re
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

_ROOTS = (REPO_ROOT / "hyperdjango", REPO_ROOT / "services")
_MARKER = "# body-wrapper:"
_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)
# Builtins that hand back the iterator they are given (or one over it).
_PASS_THROUGH = frozenset({"aiter", "iter", "enumerate"})
# Builtins whose result is a new value, never an iterator over their arguments.
_NOT_ADAPTERS = frozenset(
    {
        "range",
        "len",
        "sorted",
        "list",
        "tuple",
        "dict",
        "set",
        "frozenset",
        "min",
        "max",
        "sum",
        "str",
        "bytes",
        "int",
    }
)
_STEP_METHODS = frozenset({"__anext__", "__next__"})
_ASYNC_STEPS = frozenset({"__anext__", "anext"})
_STEP_FUNCTIONS = frozenset({"anext", "next"})
_CLOSERS = frozenset({"aclosing", "closing"})
# What a sync generator's iterable must be called for it to read as a body.
_BODY_NAME = re.compile(
    r"body|stream|chunk|source|upstream|relay|event|piece|lines|reader|iter",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class Finding:
    line: int
    function: str
    iterated: str


def _own_nodes(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> list[ast.AST]:
    """Every node of ``fn``'s own body, not of a function or class inside it."""
    found: list[ast.AST] = []
    stack: list[ast.AST] = [n for n in fn.body if not isinstance(n, _SCOPES)]
    while stack:
        node = stack.pop()
        found.append(node)
        stack.extend(
            c for c in ast.iter_child_nodes(node) if not isinstance(c, _SCOPES)
        )
    return found


def _sources(expr: ast.expr) -> list[ast.Name]:
    """The names an iterated expression reads its iterator from: the name
    itself (through attributes, subscripts, ``await`` and the pass-through
    builtins), or the bare names handed to an adapter call
    (``adapt(body)``). Empty when the expression makes a new iterator of its
    own (``qs.aiterator(100)``, ``range(n)``)."""
    while True:
        if isinstance(expr, ast.Name):
            return [expr]
        if isinstance(expr, ast.Attribute | ast.Subscript | ast.Await):
            expr = expr.value
            continue
        if not (isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name)):
            return []
        name = expr.func.id
        if name in _PASS_THROUGH and expr.args:
            expr = expr.args[0]
            continue
        if name in _NOT_ADAPTERS:
            return []
        return [arg for arg in expr.args if isinstance(arg, ast.Name)]


def _closed_names(nodes: list[ast.AST]) -> set[str]:
    """Names bound by ``async with aclosing(...) as name`` (or ``closing``)."""
    names: set[str] = set()
    for node in nodes:
        if not isinstance(node, ast.With | ast.AsyncWith):
            continue
        for item in node.items:
            ctx = item.context_expr
            if (
                isinstance(ctx, ast.Call)
                and isinstance(ctx.func, ast.Name | ast.Attribute)
                and (ctx.func.id if isinstance(ctx.func, ast.Name) else ctx.func.attr)
                in _CLOSERS
                and isinstance(item.optional_vars, ast.Name)
            ):
                names.add(item.optional_vars.id)
    return names


def _iterated(nodes: list[ast.AST]) -> list[tuple[int, ast.expr, bool]]:
    """Every expression the function's own body steps through, and whether it
    steps asynchronously (``async for``, ``__anext__``, ``anext``)."""
    found: list[tuple[int, ast.expr, bool]] = []
    for node in nodes:
        if isinstance(node, ast.For | ast.AsyncFor):
            found.append((node.lineno, node.iter, isinstance(node, ast.AsyncFor)))
        elif isinstance(node, ast.YieldFrom):
            found.append((node.lineno, node.value, False))
        elif isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr in _STEP_METHODS:
                found.append((node.lineno, func.value, func.attr in _ASYNC_STEPS))
            elif (
                isinstance(func, ast.Name) and func.id in _STEP_FUNCTIONS and node.args
            ):
                found.append((node.lineno, node.args[0], func.id in _ASYNC_STEPS))
    return found


def scan_source(source: str) -> list[Finding]:
    """Generator functions in ``source`` that iterate a stream they were handed."""
    tree = ast.parse(source)
    lines = source.splitlines()
    findings: list[Finding] = []
    for fn in ast.walk(tree):
        if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        nodes = _own_nodes(fn)
        if not any(isinstance(n, ast.Yield | ast.YieldFrom) for n in nodes):
            continue
        if _MARKER in lines[fn.lineno - 1]:
            continue
        args = fn.args
        params = {
            a.arg
            for a in args.posonlyargs
            + args.args
            + args.kwonlyargs
            + [a for a in (args.vararg, args.kwarg) if a is not None]
        }
        stored = {
            n.id
            for n in nodes
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
        }
        closed = _closed_names(nodes)
        for line, expr, steps_async in _iterated(nodes):
            names = [
                n.id
                for n in _sources(expr)
                if n.id not in closed and (n.id in params or n.id not in stored)
            ]
            if not names:
                continue
            text = ast.unparse(expr)
            # Stepping a handed iterator asynchronously is a body; a sync one
            # is when it reads as one (a sync loop over a list owns nothing).
            if not steps_async and not _BODY_NAME.search(text):
                continue
            if _MARKER in lines[line - 1]:
                continue
            findings.append(Finding(line, fn.name, text))
    return findings


def _scan_tree() -> list[str]:
    found: list[str] = []
    for root in _ROOTS:
        for path in sorted(shipped(root, "*.py")):
            source = read_source(path)
            if source is None:
                continue
            rel = path.relative_to(REPO_ROOT).as_posix()
            found += [
                f"{rel}:{f.line} {f.function}() iterates {f.iterated}"
                for f in scan_source(source)
            ]
    return found


# ── the detector ────────────────────────────────────────────────────────────


def test_flags_an_async_generator_over_a_parameter() -> None:
    source = (
        "async def wrap(body):\n"
        "    async for chunk in body:\n"
        "        yield chunk.upper()\n"
    )
    assert [f.iterated for f in scan_source(source)] == ["body"]


def test_flags_a_closure_over_the_enclosing_scope() -> None:
    source = (
        "async def handler(request):\n"
        "    upstream = await open_upstream()\n"
        "    async def relay():\n"
        "        async for piece in upstream:\n"
        "            yield piece\n"
        "    return relay()\n"
    )
    assert [(f.function, f.iterated) for f in scan_source(source)] == [
        ("relay", "upstream")
    ]


def test_flags_an_attribute_a_pass_through_and_a_manual_step() -> None:
    source = (
        "async def a(response):\n"
        "    async for c in aiter(response._stream_iter):\n"
        "        yield c\n"
        "async def b(self):\n"
        "    while True:\n"
        "        yield await self.source.__anext__()\n"
        "async def c(stream):\n"
        "    yield await anext(stream)\n"
    )
    assert [f.function for f in scan_source(source)] == ["a", "b", "c"]


def test_flags_a_sync_generator_over_a_body() -> None:
    source = (
        "def gz(body):\n"
        "    for chunk in body:\n"
        "        yield chunk\n"
        "def delegate(stream):\n"
        "    yield from stream\n"
    )
    assert [f.function for f in scan_source(source)] == ["gz", "delegate"]


def test_flags_the_shapes_that_leaked() -> None:
    # CompressionMiddleware's former gzip stream: a closure stepping the
    # handed body through an adapter, and the adapter itself.
    gzip_shape = (
        "async def __call__(self, request, call_next):\n"
        "    response = await call_next(request)\n"
        "    original_iter = response._stream_iter\n"
        "    async def _gzip_stream():\n"
        "        async for chunk in _ensure_async_iter(original_iter):\n"
        "            yield compress(chunk)\n"
        "    response._stream_iter = _gzip_stream()\n"
        "async def _ensure_async_iter(it):\n"
        "    async for chunk in it:\n"
        "        yield chunk\n"
    )
    assert sorted(f.function for f in scan_source(gzip_shape)) == [
        "_ensure_async_iter",
        "_gzip_stream",
    ]
    # The organization export route's former NDJSON lines.
    export_shape = (
        "async def export(request, slug):\n"
        "    chunks = await service.export_organization(actor, org)\n"
        "    async def lines():\n"
        "        async for chunk in chunks:\n"
        "            yield dumps(chunk) + b'\\n'\n"
        "    return Response.stream(lines())\n"
    )
    assert [f.function for f in scan_source(export_shape)] == ["lines"]


def test_does_not_flag_what_cannot_leak() -> None:
    source = (
        # A sync generator over a list owns nothing to release.
        "def pairs(items):\n"
        "    for item in items:\n"
        "        yield item, item\n"
        # Nor does a sync loop over a list inside an async generator.
        "async def dump(classes, n):\n"
        "    for cls in classes:\n"
        "        async for row in cls.objects.aiterator(n):\n"
        "            yield row\n"
        # An iterator the generator creates is its own.
        "async def rows(qs):\n"
        "    async for row in qs.aiterator(100):\n"
        "        yield row\n"
        "async def pages(qs):\n"
        "    for i in range(0, len(qs), 10):\n"
        "        yield i\n"
        # Bound by aclosing: closed with the generator.
        "async def exported(make):\n"
        "    async with aclosing(make()) as rows:\n"
        "        async for row in rows:\n"
        "            yield row\n"
        # A local the generator built.
        "async def local():\n"
        "    stream = build()\n"
        "    async for c in stream:\n"
        "        yield c\n"
        # Not a generator: iterating is fine.
        "async def drain(body):\n"
        "    async for c in body:\n"
        "        pass\n"
        # The class shape.
        "class Wrapped:\n"
        "    async def __anext__(self):\n"
        "        return await self.source.__anext__()\n"
        # Stated.
        "async def fine(body):  # body-wrapper: body is a tuple of bytes\n"
        "    for c in body:\n"
        "        yield c\n"
    )
    assert scan_source(source) == []


# ── the tree ────────────────────────────────────────────────────────────────


def test_no_generator_wraps_a_body() -> None:
    offenders = _scan_tree()
    assert offenders == [], (
        "a generator that iterates a stream it was handed leaks it when closed "
        "(before its first step it runs nothing; `async for` never closes its "
        "source): wrap it in hyperdjango.response.MappedStream or a pinned "
        "class whose aclose() closes what it wraps, bind it with aclosing(), "
        f"or state `{_MARKER} <why it cannot leak>` on the def line:\n"
        + "\n".join(offenders)
    )
