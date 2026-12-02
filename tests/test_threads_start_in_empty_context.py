"""Validation gate: every thread the platform starts is a ``platform_thread``.

On the free-threaded build ``sys.flags.thread_inherit_context`` is 1, so a
``threading.Thread`` started without ``context=`` begins in a copy of the
context of whoever called ``start()``. The platform starts most of its threads
lazily — the WebSocket loop pool on the first connection, the meter flusher on
the first buffered event, the task queue on the first ``.delay()`` — and first
use is normally a request. That request's tenant, span, log context and every
other ContextVar became the thread's baseline for the life of the process, and
the copy shared the request's objects with the new thread (the scaling cost in
``docs/performance-ramp.md`` rule 15).

A second contract rides on the same construction: a thread the platform
starts is a per-op database thread. It takes a pool connection for each
operation and gives it back, where a native request worker pins one for its
life; the pool equation counts only the request workers, so a background
thread that pinned took a connection from the headroom for good, and enough of
them (two durable queues, a scheduler and a book job beside 24 workers) left
the pool with nothing for the next thread to ask.

So, in ``hyperdjango/`` and ``services/``:

* A thread is built by ``hyperdjango.threadstart.platform_thread`` — empty
  context, per-op database use. ``threading.Thread(...)`` itself is constructed
  only there, and only with ``context=contextvars.Context()``.
* ``threading.Timer`` is refused: it takes no context. Start a thread whose
  target waits, with ``context=``.
* ``ThreadPoolExecutor(...)`` is refused: its workers are spawned inside
  ``submit`` with no context and run every item in it, so an item sees the
  context of whichever submit spawned its thread and leaves its writes for the
  next item. ``hyperdjango.threadstart.ContextIsolatingExecutor`` starts its
  threads empty, runs each item in a copy of its submitter's context, and
  marks each thread per-op.
* ``loop.run_in_executor(None, ...)`` is refused: the loop's default executor
  may be the stdlib one (any loop the platform does not own), with the same
  defect. ``asyncio.to_thread`` states the per-call contract whatever the loop.
* A subclass of ``threading.Thread`` and ``_thread.start_new_thread`` are
  refused: neither has a construction this gate can read the context of.

``_EXEMPT`` is keyed by ``path::enclosing function`` so it survives line moves,
and only shrinks: an entry whose site no longer offends fails
``test_exemptions_only_shrink``. It is empty.
"""

from __future__ import annotations

import ast
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402
from _under_conversion import exempt  # noqa: E402

SCAN_DIRS = ("hyperdjango", "services")

#: ``path::function`` → why the site may start a thread this gate refuses.
_EXEMPT: dict[str, str] = {}

#: The one module that constructs ``threading.Thread``.
_THREAD_HOME = "hyperdjango/threadstart.py"


@dataclass(frozen=True, slots=True)
class Site:
    """One thread-starting construction the gate refuses."""

    rel: str
    line: int
    scope: str
    what: str

    @property
    def key(self) -> str:
        return f"{self.rel}::{self.scope}"

    def render(self) -> str:
        return f"{self.rel}:{self.line} ({self.scope}): {self.what}"


@dataclass(frozen=True, slots=True)
class Scan:
    """What one file holds: the refused sites and the constructions accepted."""

    offenders: tuple[Site, ...]
    accepted: int


@dataclass(slots=True)
class _Names:
    """How this module spells the names the gate looks for."""

    threading_mods: set[str]
    futures_mods: set[str]
    thread_mods: set[str]
    contextvars_mods: set[str]
    thread_names: set[str]
    timer_names: set[str]
    executor_names: set[str]
    context_names: set[str]
    start_new_names: set[str]


def _names(tree: ast.Module) -> _Names:
    found = _Names(
        {"threading"},
        {"concurrent.futures"},
        {"_thread"},
        {"contextvars"},
        set(),
        set(),
        set(),
        set(),
        set(),
    )
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                bound = alias.asname or alias.name
                if alias.name == "threading":
                    found.threading_mods.add(bound)
                elif alias.name == "concurrent.futures":
                    found.futures_mods.add(alias.asname or "concurrent.futures")
                elif alias.name == "_thread":
                    found.thread_mods.add(bound)
                elif alias.name == "contextvars":
                    found.contextvars_mods.add(bound)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            for alias in node.names:
                bound = alias.asname or alias.name
                if node.module == "threading":
                    if alias.name == "Thread":
                        found.thread_names.add(bound)
                    elif alias.name == "Timer":
                        found.timer_names.add(bound)
                elif node.module == "concurrent.futures":
                    if alias.name == "ThreadPoolExecutor":
                        found.executor_names.add(bound)
                elif node.module == "concurrent" and alias.name == "futures":
                    found.futures_mods.add(bound)
                elif node.module == "contextvars" and alias.name == "Context":
                    found.context_names.add(bound)
                elif node.module == "_thread" and alias.name == "start_new_thread":
                    found.start_new_names.add(bound)
    return found


def _dotted(node: ast.expr) -> str | None:
    """``a.b.c`` for a Name/Attribute chain, else None."""
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    parts.append(node.id)
    return ".".join(reversed(parts))


def _is(func: ast.expr, mods: set[str], attr: str, names: set[str]) -> bool:
    dotted = _dotted(func)
    if dotted is None:
        return False
    if dotted in names:
        return True
    head, _, tail = dotted.rpartition(".")
    return tail == attr and head in mods


def _is_empty_context(value: ast.expr, names: _Names) -> bool:
    return (
        isinstance(value, ast.Call)
        and not value.args
        and not value.keywords
        and _is(value.func, names.contextvars_mods, "Context", names.context_names)
    )


def _scopes(tree: ast.Module) -> dict[int, str]:
    """``id(node)`` → the qualified name of the function or class around it."""
    scope_of: dict[int, str] = {}

    def visit(node: ast.AST, scope: str) -> None:
        for child in ast.iter_child_nodes(node):
            inner = scope
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                inner = f"{scope}.{child.name}" if scope != "<module>" else child.name
            scope_of[id(child)] = inner
            visit(child, inner)

    visit(tree, "<module>")
    return scope_of


def scan_source(text: str, rel: str) -> Scan:
    """Judge one module's source."""
    tree = ast.parse(text)
    names = _names(tree)
    scope_of = _scopes(tree)
    offenders: list[Site] = []
    accepted = 0

    def refuse(node: ast.AST, what: str) -> None:
        offenders.append(
            Site(rel, node.lineno, scope_of.get(id(node), "<module>"), what)
        )

    home = rel == _THREAD_HOME

    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            for base in node.bases:
                if _is(base, names.threading_mods, "Thread", names.thread_names):
                    refuse(node, f"class {node.name} subclasses threading.Thread")
            continue
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if _is(func, names.threading_mods, "Thread", names.thread_names):
            context = next((k.value for k in node.keywords if k.arg == "context"), None)
            if not home:
                refuse(node, "threading.Thread (use threadstart.platform_thread)")
            elif context is None or not _is_empty_context(context, names):
                refuse(node, "threading.Thread without context=contextvars.Context()")
        elif _dotted(func) in ("platform_thread", "threadstart.platform_thread"):
            accepted += 1
        elif _is(func, names.threading_mods, "Timer", names.timer_names):
            refuse(node, "threading.Timer (takes no context=)")
        elif _is(func, names.futures_mods, "ThreadPoolExecutor", names.executor_names):
            refuse(
                node, "ThreadPoolExecutor (use threadstart.ContextIsolatingExecutor)"
            )
        elif _is(func, names.thread_mods, "start_new_thread", names.start_new_names):
            refuse(node, "_thread.start_new_thread")
        elif (
            isinstance(func, ast.Attribute)
            and func.attr == "run_in_executor"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and node.args[0].value is None
        ):
            refuse(node, "run_in_executor(None, ...) (use asyncio.to_thread)")
    return Scan(tuple(offenders), accepted)


def _sources() -> list[Path]:
    found: list[Path] = []
    for name in SCAN_DIRS:
        base = REPO_ROOT / name
        if base.is_dir():
            found.extend(
                p
                for p in sorted(shipped(base, "*.py"))
                if not exempt(p, "test_threads_start_in_empty_context")
            )
    return found


def _scan_tree() -> tuple[list[Site], int]:
    offenders: list[Site] = []
    accepted = 0
    for path in _sources():
        text = read_source(path)
        if text is None:
            continue  # removed by another test mid-scan
        result = scan_source(text, str(path.relative_to(REPO_ROOT)))
        offenders.extend(result.offenders)
        accepted += result.accepted
    return offenders, accepted


def test_every_thread_names_its_context():
    offenders, _ = _scan_tree()
    unexempt = [site for site in offenders if site.key not in _EXEMPT]
    assert not unexempt, (
        "A thread started without an explicit context inherits the starter's on "
        "the free-threaded build — the first request's tenant and trace become "
        "its baseline for good — and a thread that is not per-op pins a pool "
        "connection the pool equation never counted. Build it with "
        "threadstart.platform_thread, use threadstart.ContextIsolatingExecutor "
        "for a pool and asyncio.to_thread for a one-off call:\n\n"
        + "\n".join(site.render() for site in unexempt)
    )


def test_exemptions_only_shrink():
    offenders, _ = _scan_tree()
    live = {site.key for site in offenders}
    stale = sorted(key for key in _EXEMPT if key not in live)
    assert not stale, f"no longer offend — drop them from _EXEMPT: {stale}"


def test_the_gate_reads_the_platform():
    """The scan finds the platform's own threads, so an empty verdict means
    something: every one of them was read and passed."""
    _, accepted = _scan_tree()
    assert accepted >= 15, accepted
    assert len(_sources()) > 300


def test_the_gate_refuses_each_shape():
    """Each refused spelling is refused, and each accepted one accepted."""
    refused = scan_source(
        "import threading\n"
        "import threading as th\n"
        "import concurrent.futures\n"
        "from threading import Thread, Timer\n"
        "from concurrent.futures import ThreadPoolExecutor as TPE\n"
        "import _thread\n"
        "import asyncio\n"
        "def f(loop, ctx):\n"
        "    threading.Thread(target=f)\n"
        "    th.Thread(target=f, daemon=True)\n"
        "    Thread(target=f)\n"
        "    threading.Thread(target=f, context=contextvars.Context())\n"
        "    Timer(1.0, f)\n"
        "    threading.Timer(1.0, f)\n"
        "    concurrent.futures.ThreadPoolExecutor(max_workers=2)\n"
        "    TPE()\n"
        "    _thread.start_new_thread(f, ())\n"
        "    loop.run_in_executor(None, f)\n"
        "class W(threading.Thread):\n"
        "    pass\n",
        "probe.py",
    )
    assert sorted(site.line for site in refused.offenders) == list(range(9, 20)), [
        site.render() for site in refused.offenders
    ]
    assert refused.accepted == 0

    accepted = scan_source(
        "from hyperdjango import threadstart\n"
        "from hyperdjango.threadstart import platform_thread\n"
        "def f(loop, ex):\n"
        "    platform_thread(f, name='a')\n"
        "    threadstart.platform_thread(f, name='b')\n"
        "    loop.run_in_executor(ex, f)\n",
        "probe.py",
    )
    assert accepted.offenders == ()
    assert accepted.accepted == 2

    home = scan_source(
        "import contextvars\n"
        "import threading\n"
        "def platform_thread(f):\n"
        "    threading.Thread(target=f, context=contextvars.Context())\n"
        "    threading.Thread(target=f)\n",
        _THREAD_HOME,
    )
    assert [site.line for site in home.offenders] == [5], [
        site.render() for site in home.offenders
    ]
