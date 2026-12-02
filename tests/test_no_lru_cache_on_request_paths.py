"""Validation gate: no ``functools.lru_cache`` on a per-request module.

A memoization that is pure profit on one thread is a process-wide
serialization point on twenty-four. ``functools.lru_cache`` keeps one table and
one recency order shared by every caller, and on the free-threaded interpreter
this platform targets it takes a critical section on the HIT as well as on the
miss — there is no read-only path through it. The scaling harness measures a
hit on a shared key at:

    1 thread      4.79 M/s    1.00x    100% of the machine's control
    8 threads     3.16 M/s    0.66x     12%
    24 threads    2.86 M/s    0.60x      9%

It does not merely fail to scale. It LOSES throughput as threads are added,
which means a cache put on a per-request path to make the path faster makes the
served process slower at exactly the width it is served at. The token engine's
static XOR mask was one of these; removing it was worth more than the
memoization ever saved.

What to reach for instead, in order:

1. **A precomputed table, pinned.** When the domain is bounded by program text
   — one entry per registered model, per signing key, per HTTP status the
   platform emits — compute every entry once at import or at construction and
   pin it with ``hyperdjango.immortal``. A pinned table read by key is among
   the fastest reads the primitives harness measures; there is no eviction
   because there is nothing to evict.
2. **A cache the calling thread owns**, reached through a native thread slot
   (``hyperdjango.threadstate``). The shape for a domain that is NOT bounded by
   program text — a public id per primary key, say. Each thread keeps its own
   table, so a hit touches nothing another thread can see.
3. **Nothing.** A helper cheap enough to run per call does not want a cache in
   front of it; the cache is a shared object on the path either way.

The scanned set is the platform's own per-request modules —
``scripts/_scaling_required.py``'s ``REQUIRED_MODULES``, the same list that
says which paths must be measurable at width. A module on that list is a module
every request runs, so the rule applies exactly there and the two lists move
together: add a hot module to the registry and this gate starts watching it.

The allowlist below carries a REASON per entry, and a reason is "this is not on
a request path", not "this is small". An entry whose file stops using the
decorator is removed, which the second test enforces.
"""

import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _scaling_required import REQUIRED_MODULES  # noqa: E402
from _treescan import read_source  # noqa: E402

#: A decorator application of either memoizer, in every import spelling.
#: ``functools.cached_property`` is a different primitive — per-instance, no
#: shared table — and is not matched.
_USE = re.compile(
    r"""
    ^\s*@\s*(?:functools\.)?lru_cache\b
  | ^\s*@\s*functools\.cache\s*(?:\#.*)?$
  | ^\s*@\s*cache\s*(?:\#.*)?$
    """,
    re.VERBOSE | re.MULTILINE,
)

#: Per-module exemptions, each with what makes it not a per-request call.
#: A module may appear here only because nothing a request runs reaches the
#: decorated function — never because the cached work looks cheap.
_ALLOWED: dict[str, str] = {
    "hyperdjango/templating.py": (
        "_engine_build_id stats the extension to name the disk bytecode cache "
        "directory. Its one caller is TemplateEngine.__post_init__, so it runs "
        "once per engine an application constructs and never on a render."
    ),
}


_PROSE = re.compile(
    r'"""[\s\S]*?"""|\'\'\'[\s\S]*?\'\'\''
    r'|"(?:[^"\\\n]|\\.)*"|\'(?:[^\'\\\n]|\\.)*\''
)


def _strip_docstrings(text: str) -> str:
    """Prose about the rule is not a use of it.

    Strings are blanked to the same number of newlines they spanned so a
    reported line number is the file's own. Comments are kept, because the
    pattern above has to be able to see a commented-out decorator as prose
    rather than match one inside a docstring.
    """
    blanked = _PROSE.sub(lambda m: "\n" * m.group(0).count("\n"), text)
    return "\n".join(line.split("#", 1)[0] for line in blanked.splitlines())


def _offenders() -> list[str]:
    found: list[str] = []
    for rel in REQUIRED_MODULES:
        if rel in _ALLOWED:
            continue
        path = REPO_ROOT / rel
        text = read_source(path)
        if text is None:
            continue  # a file another test removed mid-scan
        code = _strip_docstrings(text)
        for match in _USE.finditer(code):
            line = code.count("\n", 0, match.start()) + 1
            found.append(f"{rel}:{line}")
    return found


def test_no_memoizing_decorator_on_a_request_path():
    offenders = _offenders()
    assert not offenders, (
        "functools.lru_cache takes a critical section per call on the "
        "free-threaded build and LOSES throughput with thread count, so it is "
        "banned on the platform's per-request modules. Use a pinned "
        "precomputed table when the domain is bounded by program text, or a "
        "cache in a native thread slot when it is not:\n\n" + "\n".join(offenders)
    )


def test_the_allowlist_only_shrinks():
    """An entry whose file no longer memoizes is removed from the list."""
    stale = [
        rel
        for rel in _ALLOWED
        if (text := read_source(REPO_ROOT / rel)) is None
        or not _USE.search(_strip_docstrings(text))
    ]
    assert not stale, (
        f"no longer use a memoizing decorator — drop them from _ALLOWED: {stale}"
    )


def test_every_allowlist_entry_carries_a_reason():
    thin = [rel for rel, why in _ALLOWED.items() if len(why.split()) < 12]
    assert not thin, (
        f"an exemption needs a reason saying what makes it not per-request: {thin}"
    )


def test_the_gate_reads_the_hot_modules():
    """The scanned list is the registry's, and every file on it exists."""
    assert len(REQUIRED_MODULES) >= 15
    missing = [rel for rel in REQUIRED_MODULES if not (REPO_ROOT / rel).is_file()]
    assert not missing, missing
