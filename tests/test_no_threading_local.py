"""Validation gate: ``threading.local`` is not used anywhere in this codebase.

The rule is about the WRITE. On the free-threaded interpreter this platform
targets, a ``threading.local`` attribute write serializes process-wide —
measured at 0.18M ops/s across 64 threads against 158M/s for a plain attribute
on a thread-owned object, the 880x cliff that once capped the reactor at ~66k
rps. There is no "harmless" use: a write once per thread lifetime is the wrong
primitive, and the next reader of the file cannot tell that it was meant to
stay rare.

What the rule is NOT about is the read, and an earlier version of this
docstring had that wrong. ``scripts/bench_per_thread_primitives_scaling.py``
is the harness; on this platform, per read, across 8 threads (2026-09-22,
control 6.50x at 8 threads and 12.03x at 24, taken under other work — read the
ratios, since every row is scaled alike):

    a module-level name whose value is IMMORTAL        95M/s   7.68x
    ``ContextVar.get()`` on a PINNED variable, set     93M/s   6.75x
    ``ContextVar.get()`` on a PINNED variable, unset   91M/s  11.46x
    a plain attribute on an object the thread owns     91M/s   7.75x
    a PINNED module-level dict, read by key            79M/s  10.56x
    a native thread slot, ``_tls_get(_SLOT)``          75M/s   8.72x
    ``threading.get_ident()`` on its own               72M/s  11.81x
    a module-level name holding a PINNED object        63M/s   8.33x
    a native thread flag, enter + exit                 53M/s   6.93x
    ``get_ident()`` in a dict NOTHING shares           26M/s   7.70x
    ----- the cliff: everything below reads a SHARED, UNPINNED object -----
    ``ContextVar.get()`` unpinned, unset               11M/s   1.02x
    a module-level name holding an ordinary object    7.1M/s   0.45x
    ``get_ident()`` in a MODULE-level dict            4.7M/s   0.95x
    an unpinned module-level dict, read by key        4.6M/s   0.68x
    an index into a module-level tuple                4.5M/s   1.41x
    ``ContextVar.get()`` unpinned, set                3.9M/s   0.66x
    ``threading.local`` attribute read                 13M/s   0.80x

The ``threading.local`` row is the last reading taken while the primitive was
still in the tree; the harness cannot carry a row this gate forbids, so that
one number is history and every other is from the run that closed the list.

The two ContextVar pairs are the same read either side of the cliff, and they
are why this list was wrong about ContextVars for as long as it was. The rows
that once read as "a ContextVar costs what a shared container costs" were
measuring the module-level NAME that reaches the variable, not
``ContextVar.get`` — a ContextVar caches the calling thread's answer on itself,
so the lookup was thread-local all along. Pinning the variable takes the same
set-and-read from 3.9M/s at 0.66x to 93M/s at 6.75x across eight threads, and
from 3.8M/s to 130M/s at twenty-four.

The lookup is not what costs: the SAME ``get_ident()`` lookup is thirty times
faster in a dict nothing shares than in a module-level one, and a tuple index
is no better than a dict. What costs is that every thread reads one container,
whose reference count they all share. So a ``get_ident()``-keyed table is not
automatically cheaper than the primitive it replaces — it is cheaper only when
it is reached through something the thread already owns, or looked up ONCE and
the result held for the work that follows (``templating._slot()`` is the
reference: one lookup per render, thread-owned attribute traffic after). Read
once per operation off a module-level table, it measures about six times WORSE
than the ``threading.local`` it replaced, because the local's storage is
per-thread and only its handle is shared.

That last sentence is why this list was not empty for a long time. The two
paths that read per-thread state through an object every thread SHARES — an
ambient ``get_current_timeline()``, which takes no argument and so has nothing
of its own to reach a mirror through, and a log handler every thread emits
through — had no shape available that beat the local, and each exemption was
held open by a measurement rather than by an intention.

``hyperdjango.threadstate`` is the shape that measurement never had: an index
into a Zig ``threadlocal`` array, reached from the calling thread's own thread
pointer, with no Python container and no reference count anywhere on the path.
It reads ten times faster than the local it replaces, and an ambient function
can reach it, because what has to be found is a module-level small int rather
than an object.

So the order to reach for, per-operation:

1. A native thread slot or flag — ``thread_slot(name)`` / ``thread_flag(name)``
   allocated once at import, read through ``_tls_get`` / ``_tls_flag_enter``
   bound as a module-level name. The answer whenever the state is per thread
   and the reader has no object of its own to reach it through, and the only
   shape here that reads nothing shared at all. A flag additionally tests and
   takes in ONE call, which is what a re-entrancy guard needs and what no
   read-then-write pair can promise.
2. State the thread already holds — a closure, a local, an entry it looked up
   once at the top of the work.
3. A ``ContextVar`` when the state belongs to a REQUEST rather than a thread —
   **pinned**, with ``hyperdjango.immortal.immortal`` around the construction.
   It is the only shape that is correct when two requests share a thread, and
   pinned it is among the fastest reads in the table above rather than below
   the cliff. Unpinned it is not a ContextVar problem: it is a module-level
   name holding an ordinary object, which is the one shape this whole list is
   about. ``tests/test_process_lifetime_tables.py`` names the platform's own,
   and ``scripts/test_contextvar_pinned.py`` walks their modules so a new one
   arriving without the pin fails by name.
4. A module-level latch whose value is immortal (a bool), to answer "there is
   nothing to look up" without touching anything shared. This is what makes
   the profile gate and the timeline read free in a process that never
   profiles and never instruments.
5. A ``get_ident()``-keyed table, when the read is amortized.

The exemption list below is EMPTY, and it stays present so that a future entry
still has to arrive with a measurement rather than an intention.
"""

import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

SCAN_DIRS = ("hyperdjango", "services", "scripts", "tests", "benchmarks")

# A construction or subclass of threading.local, in either import spelling.
_USE = re.compile(
    r"""
    (?<![\w.])threading\.local\b(?!\w)      # threading.local(...) / class X(threading.local)
  | ^\s*from\s+threading\s+import\s+[^\n]*\blocal\b   # from threading import local
  | (?<![\w.])_thread\._local\b
    """,
    re.VERBOSE | re.MULTILINE,
)

# Exempted uses, keyed by repo-relative path, with the measurement that earns
# each one. Adding an entry means a `--compare` table showing that every
# alternative in the docstring's order is slower on the path in question; an
# intention to remove it later is not a reason.
#
# Empty, and kept: the two entries that stood here — the middleware timeline
# mirror and a log handler's emit guard — were the two paths whose reader has
# no object of its own to reach per-thread state through, and both moved to a
# native thread slot and a native thread flag. The mechanism stays because the
# next such path will arrive, and it has to arrive with numbers.
_PENDING_REMOVAL: dict[str, str] = {}


def _sources() -> list[Path]:
    found: list[Path] = []
    for name in SCAN_DIRS:
        base = REPO_ROOT / name
        if base.is_dir():
            found.extend(sorted(shipped(base, "*.py")))
    return found


_PROSE = re.compile(
    r'"""[\s\S]*?"""|\'\'\'[\s\S]*?\'\'\''  # docstrings and block strings
    r'|"(?:[^"\\\n]|\\.)*"|\'(?:[^\'\\\n]|\\.)*\''  # one-line string literals
)


def _strip_comments_and_docstrings(text: str) -> str:
    """Prose about the rule is not a use of the primitive.

    Strings and comments are blanked to the same number of newlines they
    spanned, so a reported line number is the file's own.
    """
    blanked = _PROSE.sub(lambda m: "\n" * m.group(0).count("\n"), text)
    return "\n".join(line.split("#", 1)[0] for line in blanked.splitlines())


def _offenders() -> list[str]:
    found: list[str] = []
    for path in _sources():
        if path.name == Path(__file__).name:
            continue
        text = read_source(path)
        if text is None:
            continue  # a scratch file another test removed mid-scan
        code = _strip_comments_and_docstrings(text)
        if not _USE.search(code):
            continue
        rel = str(path.relative_to(REPO_ROOT))
        if rel in _PENDING_REMOVAL:
            continue
        for match in _USE.finditer(code):
            line = code.count("\n", 0, match.start()) + 1
            found.append(f"{rel}:{line}")
    return found


def test_no_threading_local_anywhere():
    offenders = _offenders()
    assert not offenders, (
        "threading.local takes a process-wide lock on the free-threaded build "
        "and is banned in this codebase. Keep per-thread state on an object the "
        "thread owns (a closure, a get_ident()-keyed table entry) or a "
        "ContextVar:\n\n" + "\n".join(offenders)
    )


def test_pending_list_only_shrinks():
    """An entry that no longer uses the primitive is removed from the list."""
    stale = [
        rel
        for rel in _PENDING_REMOVAL
        if not (REPO_ROOT / rel).exists()
        or not _USE.search(
            _strip_comments_and_docstrings((REPO_ROOT / rel).read_text())
        )
    ]
    assert not stale, (
        f"no longer use threading.local — drop them from _PENDING_REMOVAL: {stale}"
    )


def test_the_gate_reads_the_suite():
    assert len(_sources()) > 500
