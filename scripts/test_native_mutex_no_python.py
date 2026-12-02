#!/usr/bin/env python3
"""No native lock is held across Python by a thread a stop-the-world pause
could wait on — in any native source.

The class: on the free-threaded build any Python call can stop at a safe point
(an import waits for the import lock, an allocation can start a collection
that stops the world, a contended per-object lock detaches, a reattach waits
for a pause another thread asked for, a last ``Py_DECREF`` runs a finalizer).
So a holder stops inside Python with a native mutex held, a second ATTACHED
thread blocks on that mutex without ever reaching a safe point, and the pause
waits for the second thread forever: the whole process stops.

What was wrong, first in the driver: the types the decoder builds were resolved
lazily under a native mutex held across ``PyImport_ImportModule``, the TIMETZ
zone table was filled under one across building a ``datetime.timezone``, and
the column cache, ``_db_listen``, ``_db_configure`` and
``_db_clear_stmt_cache`` built or released Python objects under their locks.
Then everywhere else: the server's route registry raised its refusals and took
handler references under ``route_registry_mutex``, taken with a plain lock by
every registering thread; the coroutine runner and the native logger were
resolved lazily under their own mutexes across an import; the WHERE compiler
interned its attribute names under one; the WebSocket send paths took the
per-connection write mutex ATTACHED and restored their thread state while still
holding it, after a socket send that can block for as long as the peer keeps
its window shut; the hash ring raised, built strings and dicts, and dropped
node instances under its reader/writer lock and its registry mutex; and the
reader-epoch reclaim ran the retired entries' free functions — which drop
handler and router references, and so run finalizers — under
``retire_mutex``.

The fix, by shape. Resolve once at module exec and read with plain loads (the
driver's types, the WHERE compiler's names). Resolve with no lock and publish
with a compare-and-swap (the TIMETZ zones, the coroutine runner, the native
logger). Decide under the lock and run the Python after it (``_db_listen``,
``_db_configure``, the hash ring, the reclaim). Detach before taking the lock
and reattach after releasing it (the WebSocket write mutex, which is held
across a blocking send). Where the Python belongs under the lock, every site
takes it with ``py.Mutex.lockDetaching`` — one trylock when free, and a waiter
that lets go of its thread state for the wait, as CPython's own PyMutex does
(the driver's column cache, the route registry, the router bridge's writers,
the reader epoch's exclusive window).

What this proves: a scanner over EVERY native source (``zig/src/**/*.zig``)
finds every region in which a native lock taken with ``lock()`` /
``lockShared()`` is held — to the matching unlock at the same depth, or to the
end of the block when the unlock is deferred — and every call into Python
inside one: a CPython API call (``c.Py…``), a ``py.zig`` helper that reaches
one, a call through a retired entry's ``free_fn``, or a function of the same
source that reaches one (followed transitively). An incref is not a call into
Python: it runs nothing, allocates nothing and has no safe point, so
``Py_INCREF``/``Py_IncRef`` (and ``py.incref``, ``py.pyNone``, which are only
that) are allowed under a lock — the hash ring's instance lookup and the
WebSocket route registry depend on it. It also finds every plain ``lock()`` of
a lock some site takes with ``lockDetaching``. It finds none. The same scanner,
run over small sources written here, reports each shape the code used to have
and does not report a lock released before the call, Python under
``lockDetaching``, or an incref under a lock — so a clean answer is the
scanner's verdict and not its blindness.

A lock line may be accepted only by an annotation on the lock line itself:
``// mutex-thread: native-only <why>`` (no thread that reaches this lock has a
Python thread state) or ``// python-under-lock: <why>``. Accepted sites are
counted and the count may only shrink (``ACCEPTED_SITES_MAX``); today it is
zero. ``tests/test_native_mutex_gate.py`` holds the same verdict as a gate.

Peak RSS: ~40 MB; pure text scan.

Run: uv run hyper-test native_mutex_no_python
     uv run python scripts/test_native_mutex_no_python.py --report-all
"""

# hyper-test: unit

from __future__ import annotations

import pathlib
import re
import sys
from dataclasses import dataclass

from hyperdjango.testkit import check, finish, run_main

ROOT = pathlib.Path(__file__).resolve().parents[1]
NATIVE_ROOT = ROOT / "zig" / "src"
DRIVER_SOURCES: tuple[pathlib.Path, ...] = (
    NATIVE_ROOT / "db.zig",
    *sorted((NATIVE_ROOT / "pg").glob("*.zig")),
)
# The Python helpers the native sources call as `py.name(...)`.
PY_HELPERS = NATIVE_ROOT / "py.zig"
# The annotations that accept a lock line. Nothing else does.
EXEMPT_MARKERS: tuple[str, ...] = (
    "// python-under-lock:",
    "// mutex-thread: native-only",
)
# How many lock lines may carry one of the annotations above, across every
# native source. Shrink-only: a site fixed must lower it, a new annotation must
# not raise it.
ACCEPTED_SITES_MAX = 0

_LOCK = re.compile(r"\b([A-Za-z_][\w.\[\]]*)\.(lock|lockShared)\(\);")
# `py.Mutex.lockDetaching`: the waiter lets go of its thread state, so a holder
# may run Python under the lock.
_LOCK_DETACHING = re.compile(r"\b([A-Za-z_][\w.\[\]]*)\.lockDetaching\(\);")
_FN_DEF = re.compile(
    r"^\s*(?:pub\s+)?(?:inline\s+|noinline\s+|export\s+|extern\s+)?fn\s+(\w+)\s*\("
)
_CALL = re.compile(r"\b([A-Za-z_]\w*)\s*\(")
# A call into the CPython API. Left out: the thread-state calls a blocking
# section makes (they are how a wait lets go of the interpreter; the rule for
# them under a lock is blocking.zig's, a section begins before the lock), and
# the increfs — an incref runs nothing and has no safe point.
_NOT_PYTHON = (
    r"(?!Eval_SaveThread\b|ThreadState_GetUnchecked\b"
    r"|_INCREF\b|_IncRef\b|_XINCREF\b|_XIncRef\b|_NewRef\b|_XNewRef\b)"
)
_CAPI = re.compile(
    rf"\bc\._?Py{_NOT_PYTHON}\w*\s*\(|\bpy\.(?:Py|_Py){_NOT_PYTHON}\w*\s*\("
)
_PY_HELPER_CALL = re.compile(r"\bpy\.([a-z_]\w*)\s*\(")
# Calls through a function pointer whose targets drop Python references: the
# reader epoch's retired entries (`free_fn` releases a displaced handler or a
# router's bindings, and a last reference runs a finalizer).
_INDIRECT_PYTHON = re.compile(r"\.free_fn\s*\(")
_STRING = re.compile(r'"(?:\\.|[^"\\])*"')


@dataclass(frozen=True, slots=True)
class Finding:
    path: str
    lock_line: int
    lock_name: str
    call_line: int
    call: str


@dataclass(frozen=True, slots=True)
class FnBody:
    name: str
    lines: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Accepted:
    path: str
    line: int
    text: str


def _code(line: str) -> str:
    """The line without its comment and with string literals blanked."""
    no_strings = _STRING.sub('""', line)
    cut = no_strings.find("//")
    return no_strings if cut < 0 else no_strings[:cut]


def _depth_delta(code: str) -> int:
    return code.count("{") - code.count("}")


def _exempt(raw: str) -> bool:
    return any(marker in raw for marker in EXEMPT_MARKERS)


def _functions(lines: list[str]) -> list[FnBody]:
    """Every `fn` in a source, with the lines of its body."""
    out: list[FnBody] = []
    i = 0
    while i < len(lines):
        m = _FN_DEF.match(_code(lines[i]))
        if not m:
            i += 1
            continue
        depth = 0
        started = False
        body: list[str] = []
        j = i
        while j < len(lines):
            code = _code(lines[j])
            body.append(code)
            depth += _depth_delta(code)
            if "{" in code:
                started = True
            if started and depth <= 0:
                break
            if not started and code.rstrip().endswith(";"):
                break  # an extern declaration: no body
            j += 1
        out.append(FnBody(name=m.group(1), lines=tuple(body)))
        i = j + 1
    return out


def _bare_calls(code: str) -> list[re.Match[str]]:
    """Calls spelled `name(`, not `x.name(` — a function of the same source."""
    return [
        m
        for m in _CALL.finditer(code)
        if m.start(1) == 0 or code[m.start(1) - 1] != "."
    ]


def _direct_python(code: str, helpers: frozenset[str]) -> str:
    capi = _CAPI.search(code)
    if capi:
        return capi.group(0)
    indirect = _INDIRECT_PYTHON.search(code)
    if indirect:
        return indirect.group(0)
    for m in _PY_HELPER_CALL.finditer(code):
        if m.group(1) in helpers:
            return m.group(0)
    return ""


def python_reaching(bodies: list[FnBody], helpers: frozenset[str]) -> frozenset[str]:
    """Names of the functions of one source that call into Python, directly or
    through another function of the same source."""
    reaching = {
        b.name for b in bodies if any(_direct_python(ln, helpers) for ln in b.lines)
    }
    calls = {
        b.name: {m.group(1) for ln in b.lines for m in _bare_calls(ln)} for b in bodies
    }
    changed = True
    while changed:
        changed = False
        for name, callees in calls.items():
            if name not in reaching and callees & reaching:
                reaching.add(name)
                changed = True
    return frozenset(reaching)


def py_helpers(text: str) -> frozenset[str]:
    """The `py.zig` functions that reach the CPython API."""
    return python_reaching(_functions(text.splitlines()), frozenset())


def _python_call_in(
    code: str, reaching: frozenset[str], helpers: frozenset[str]
) -> str:
    direct = _direct_python(code, helpers)
    if direct:
        return direct
    for m in _bare_calls(code):
        if m.group(1) in reaching:
            return m.group(0)
    return ""


def scan(
    path_label: str, text: str, reaching: frozenset[str], helpers: frozenset[str]
) -> list[Finding]:
    """Every Python call made while a native lock taken in `text` is held."""
    lines = text.splitlines()
    findings: list[Finding] = []
    detaching = {
        m.group(1) for ln in lines for m in _LOCK_DETACHING.finditer(_code(ln))
    }
    for idx, raw in enumerate(lines):
        code = _code(raw)
        m = _LOCK.search(code)
        if not m or _exempt(raw):
            continue
        name = m.group(1)
        if name in detaching:
            # Some holder of this lock runs Python under it, so a waiter must
            # not be attached: every site takes it with lockDetaching.
            findings.append(
                Finding(
                    path_label, idx + 1, name, idx + 1, "lock() of a lockDetaching lock"
                )
            )
            continue
        unlock = (
            f"{name}.unlock()" if m.group(2) == "lock" else f"{name}.unlockShared()"
        )
        # Deferred unlock: held to the end of the enclosing block.
        deferred = False
        for k in range(idx + 1, min(idx + 3, len(lines))):
            nxt = _code(lines[k]).strip()
            if not nxt:
                continue
            deferred = nxt.startswith("defer ") and unlock in nxt
            break
        depth = 0
        for j in range(idx + 1, len(lines)):
            cj = _code(lines[j])
            stripped = cj.strip()
            if (
                not deferred
                and depth == 0
                and unlock in cj
                and not stripped.startswith(("errdefer", "defer"))
            ):
                break
            call = _python_call_in(cj, reaching, helpers)
            if call and not (
                stripped.startswith(("defer", "errdefer")) and unlock in cj
            ):
                findings.append(Finding(path_label, idx + 1, name, j + 1, call.strip()))
            depth += _depth_delta(cj)
            if depth < 0:
                break  # the enclosing block closed: the lock is released
    return findings


_HELPERS_TEXT = PY_HELPERS.read_text(encoding="utf-8")
HELPERS = py_helpers(_HELPERS_TEXT)


def scan_sources(sources: dict[str, str]) -> list[Finding]:
    """Scan each source against its own functions (a bare call names a function
    of the same file) and py.zig's helpers."""
    out: list[Finding] = []
    for label, text in sources.items():
        reaching = python_reaching(_functions(text.splitlines()), HELPERS)
        out.extend(scan(label, text, reaching, HELPERS))
    return out


def accepted_sites(sources: dict[str, str]) -> list[Accepted]:
    """Every lock line the annotations accept."""
    out: list[Accepted] = []
    for label, text in sources.items():
        for idx, raw in enumerate(text.splitlines()):
            if _LOCK.search(_code(raw)) and _exempt(raw):
                out.append(Accepted(label, idx + 1, raw.strip()))
    return out


def native_sources() -> dict[str, str]:
    """Every native source, keyed by its path from the repository root."""
    return {
        str(p.relative_to(ROOT)): p.read_text(encoding="utf-8")
        for p in sorted(NATIVE_ROOT.rglob("*.zig"))
    }


def lock_sites(sources: dict[str, str]) -> int:
    return sum(
        len(_LOCK.findall(_code(ln))) + len(_LOCK_DETACHING.findall(_code(ln)))
        for t in sources.values()
        for ln in t.splitlines()
    )


def format_findings(found: list[Finding]) -> str:
    return "\n".join(
        f"{f.path}:{f.lock_line} {f.lock_name}.lock() held at {f.path}:{f.call_line}: {f.call}"
        for f in found
    )


# ── The shapes the scanner must see ────────────────────────────────────────

_DEFERRED_IMPORT = """
fn ensureThing() void {
    thing_mutex.lock();
    defer thing_mutex.unlock();
    const m = c.PyImport_ImportModule("decimal") orelse return;
    _ = m;
}
"""

_TRANSITIVE = """
fn newZone(secs: i64) ?*c.PyObject {
    return makeDelta(secs);
}
fn makeDelta(secs: i64) ?*c.PyObject {
    return c.PyLong_FromLongLong(secs);
}
fn zoneFor(secs: i64) ?*c.PyObject {
    zones_mutex.lock();
    defer zones_mutex.unlock();
    const z = newZone(secs) orelse return null;
    return z;
}
"""

_MANUAL_UNLOCK_AFTER = """
fn fill(self: *Thing) void {
    self.mutex.lock();
    if (self.done) {
        self.mutex.unlock();
        return;
    }
    const s = py.newString("x");
    self.mutex.unlock();
    _ = s;
}
"""

_RELEASED_BEFORE = """
fn snapshot(self: *Thing) ?*c.PyObject {
    self.mutex.lock();
    const n = self.count;
    self.mutex.unlock();
    return py.newInt(n);
}
fn scoped(self: *Thing) ?*c.PyObject {
    {
        self.mutex.lock();
        defer self.mutex.unlock();
        self.count += 1;
    }
    return c.PyLong_FromLong(1);
}
"""

_DETACHING = """
fn build(self: *Thing) ?*c.PyObject {
    self.mutex.lockDetaching();
    defer self.mutex.unlock();
    return c.PyTuple_New(2);
}
fn peek(self: *Thing) usize {
    self.mutex.lock();
    defer self.mutex.unlock();
    return self.count;
}
"""

_EXEMPT = """
fn exempt(self: *Thing) void {
    self.mutex.lock(); // python-under-lock: fixture for the exemption
    defer self.mutex.unlock();
    _ = c.PyLong_FromLong(1);
}
fn native(self: *Thing) void {
    self.other.lock(); // mutex-thread: native-only fixture for the second exemption
    defer self.other.unlock();
    _ = c.PyLong_FromLong(1);
}
"""

# The WebSocket send shape: detached for the send, but the thread state is
# restored while the write mutex is still held.
_REATTACH_UNDER_LOCK = """
fn send(conn: *Conn) void {
    conn.write_mutex.lock();
    const saved = py.PyEval_SaveThread();
    sendText(conn.stream) catch {};
    py.PyEval_RestoreThread(saved);
    conn.write_mutex.unlock();
}
"""

# The fixed shape: detach before the lock, reattach after it.
_DETACH_AROUND_LOCK = """
fn send(conn: *Conn) void {
    const saved = py.PyEval_SaveThread();
    conn.write_mutex.lock();
    sendText(conn.stream) catch {};
    conn.write_mutex.unlock();
    py.PyEval_RestoreThread(saved);
}
"""

# An incref under a read lock is not Python; a decref is.
_INCREF_AND_DECREF = """
fn instance(ring: *Ring) ?*c.PyObject {
    ring.lock.lockShared();
    defer ring.lock.unlockShared();
    const inst = ring.get() orelse return py.pyNone();
    c.Py_INCREF(inst);
    return inst;
}
fn remove(ring: *Ring) void {
    ring.lock.lock();
    defer ring.lock.unlock();
    c.Py_DECREF(ring.take());
}
"""

# A retired entry's free function run under the retirement mutex.
_FREE_FN_UNDER_LOCK = """
fn reclaim() void {
    retire_mutex.lock();
    defer retire_mutex.unlock();
    for (retired.items) |item| item.free_fn(item.ctx);
}
"""


def test_scanner_sees_the_shapes() -> None:
    print("\n-- the scanner reports each shape the code used to have --")
    check(
        "py.zig's helpers are told apart: setError and newString reach Python; "
        "incref, pyNone and timestamp do not",
        {"setError", "newString"} <= HELPERS
        and not ({"incref", "pyNone", "timestamp"} & HELPERS),
        repr(sorted(HELPERS)),
    )
    found = scan_sources({"deferred": _DEFERRED_IMPORT})
    check(
        "an import under a deferred unlock",
        [f.call for f in found] == ["c.PyImport_ImportModule("],
        repr(found),
    )
    found = scan_sources({"transitive": _TRANSITIVE})
    check(
        "a Python call reached through two local functions",
        [f.call for f in found] == ["newZone("],
        repr(found),
    )
    found = scan_sources({"manual": _MANUAL_UNLOCK_AFTER})
    check(
        "a helper call before a manual unlock, past an early-exit unlock",
        [f.call for f in found] == ["py.newString("],
        repr(found),
    )
    found = scan_sources({"released": _RELEASED_BEFORE})
    check(
        "no report when the lock is released before the call", found == [], repr(found)
    )
    found = scan_sources({"detaching": _DETACHING})
    check(
        "Python under lockDetaching is allowed; a plain lock of the same lock is not",
        [(f.lock_line, f.call) for f in found]
        == [(8, "lock() of a lockDetaching lock")],
        repr(found),
    )
    found = scan_sources({"exempt": _EXEMPT})
    check("both annotations exempt their lock line", found == [], repr(found))
    check(
        "both annotated lines are counted as accepted",
        [a.line for a in accepted_sites({"exempt": _EXEMPT})] == [3, 8],
        repr(accepted_sites({"exempt": _EXEMPT})),
    )
    found = scan_sources({"reattach": _REATTACH_UNDER_LOCK})
    check(
        "a thread state restored while the lock is held",
        [f.call for f in found] == ["py.PyEval_RestoreThread("],
        repr(found),
    )
    found = scan_sources({"detach_around": _DETACH_AROUND_LOCK})
    check(
        "no report when the thread detaches before the lock and reattaches after",
        found == [],
        repr(found),
    )
    found = scan_sources({"refs": _INCREF_AND_DECREF})
    check(
        "an incref under a lock is allowed; a decref is reported",
        [(f.lock_line, f.call) for f in found] == [(10, "c.Py_DECREF(")],
        repr(found),
    )
    found = scan_sources({"reclaim": _FREE_FN_UNDER_LOCK})
    check(
        "a retired entry's free function under the retirement lock",
        [f.call for f in found] == [".free_fn("],
        repr(found),
    )


def test_no_native_source_holds_a_lock_across_python() -> None:
    print("\n-- every native source --")
    sources = native_sources()
    driver = {
        str(p.relative_to(ROOT)): p.read_text(encoding="utf-8") for p in DRIVER_SOURCES
    }
    driver_locks = lock_sites(driver)
    all_locks = lock_sites(sources)
    check(
        f"the scan covers the driver's locks ({driver_locks} lock sites)",
        driver_locks >= 30,
        str(driver_locks),
    )
    check(
        f"the scan covers every native source's locks ({all_locks} lock sites in "
        f"{len(sources)} sources)",
        # A floor on reach beyond the driver, not a count to hold: removing a
        # lock from a source lowers it (the metric vectors' hit path dropped
        # its reader lock — thirteen sites — when it became lock-free; the
        # vendored labeled vectors, deleted with the Zig 0.17 move, held
        # twenty-four more).
        all_locks >= driver_locks + 55 and len(sources) >= 80,
        f"{all_locks} lock sites, {len(sources)} sources",
    )
    found = scan_sources(sources)
    check(
        "no native lock is held across a call into Python",
        found == [],
        format_findings(found),
    )
    accepted = accepted_sites(sources)
    check(
        f"annotated lock lines stay at or under {ACCEPTED_SITES_MAX} "
        f"({len(accepted)} today)",
        len(accepted) <= ACCEPTED_SITES_MAX,
        "\n".join(f"{a.path}:{a.line} {a.text}" for a in accepted),
    )


def report_all() -> bool:
    """`--report-all`: the scan over every native source, printed and not
    judged (the test above judges it)."""
    sources = native_sources()
    found = scan_sources(sources)
    if found:
        print(format_findings(found))
    for a in accepted_sites(sources):
        print(f"accepted {a.path}:{a.line} {a.text}")
    print(f"{len(found)} finding(s) across {len(sources)} native source(s)")
    return True


def main() -> bool:
    test_scanner_sees_the_shapes()
    test_no_native_source_holds_a_lock_across_python()
    return finish()


if __name__ == "__main__":
    run_main(report_all if "--report-all" in sys.argv[1:] else main)
