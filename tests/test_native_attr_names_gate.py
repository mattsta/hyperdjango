"""Validation gate: no native source asks an object for an attribute or a
method by a C string on a request path.

Every ``*String`` form of a CPython lookup — ``PyObject_GetAttrString``,
``PyObject_HasAttrString``, ``PyObject_GetOptionalAttrString``,
``PyObject_SetAttrString``, ``PyObject_DelAttrString`` and
``PyObject_CallMethod(obj, "name", fmt, ...)`` — builds a NEW, never-interned
``str`` from the C literal on each call (the setters intern it, under the
interpreter's global intern lock). The type attribute cache is keyed on
interned names, so each such lookup misses it and walks the MRO the slow way,
which the free-threaded build serialises: a class attribute read by a fresh
name ran at 9 % of the machine's control across twenty-four threads, by an
interned name at 103 %, and the JSON writer's per-value lookups held an
enum-heavy dump at 6 %.

A per-call name is an entry of ``zig/src/names.zig``, interned and pinned at
module exec, and is used through ``pynames.get(.name)`` with the object form of
the call (``PyObject_GetAttr``, ``PyObject_GetOptionalAttr``,
``PyObject_CallMethodNoArgs``/``OneArg``, ``PyObject_VectorcallMethod``). A
C-string lookup is accepted only where it does not run per call, and says so
with an annotation on its own line or the comment line directly above it —
or, for a function every one of whose lookups is init-only, on the comment
block directly above the ``fn`` line:

    // attr-name: once: <why it runs a bounded number of times>

``once`` is the only accepted kind. A name that is runtime data goes through
the template engine's interned-name cache (``cachedName``) or is added to the
registry; an error path is still a per-call path under an error storm. The
number of accepted sites may only shrink.

The same rule holds for dict KEYS. ``PyDict_SetItemString`` and
``PyMapping_SetItemString`` intern the key they build from the C string, which
takes the interpreter's one intern lock on every call — the fast handler
dispatch did it three times per request, a drained span a dozen times, every
loop iteration of a template six; ``PyDict_GetItemString`` and the other
string-keyed readers build, hash and free a new string per call. A constant key
is a ``names.zig`` entry used with ``PyDict_SetItem`` / ``PyDict_GetItem``; a
runtime key goes through ``cachedName`` (template engine) or, for a snapshot
dict nobody builds per request, ``py.dictSetCStr``, which builds its key
un-interned. The string-keyed dict calls are scanned with the same annotation
and have their own ceiling.
"""

import pathlib
import re
import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from _treescan import shipped  # noqa: E402

_ROOT = pathlib.Path(__file__).resolve().parent.parent
_SRC = _ROOT / "zig" / "src"

#: The C-string forms. ``CallMethod`` is matched exactly — the ``NoArgs`` /
#: ``OneArg`` / ``ObjArgs`` forms take the name as an object.
_LOOKUP = re.compile(
    r"\bPyObject_(GetAttrString|HasAttrString|HasAttrStringWithError|"
    r"GetOptionalAttrString|SetAttrString|DelAttrString|CallMethod)\s*\("
)
#: The string-keyed dict and mapping calls.
_DICT_KEYED = re.compile(
    r"\b(PyDict_(SetItemString|GetItemString|GetItemStringRef|DelItemString|"
    r"ContainsString)|PyMapping_(GetItemString|SetItemString|HasKeyString|"
    r"HasKeyStringWithError|GetOptionalItemString|DelItemString))\s*\("
)
_ANNOTATION = re.compile(r"attr-name:\s*(\S+?):\s*\S")
_FN = re.compile(r"^\s*(pub\s+)?(export\s+)?(inline\s+)?(noinline\s+)?fn\s+\w+\s*\(")

#: The accepted (annotated, init-only) sites today. Fix a site rather than
#: raise this.
ACCEPTED_SITES_MAX = 24

#: The accepted (annotated, init-only) string-keyed dict sites: module exec's
#: bootstrap globals. Fix a site rather than raise this.
ACCEPTED_DICT_SITES_MAX = 2

#: Unannotated string-keyed dict sites in files another work package holds
#: this round, by path, with the count that may only shrink. Empty: the last
#: two (db.zig's `_db_stmt_cache_stats` and `_db_tcp_keepalive` snapshots) are
#: `py.dictSetCStr` now.
DEFERRED_DICT_SITES: dict[str, int] = {}


@dataclass(frozen=True, slots=True)
class Site:
    path: str
    line: int
    text: str


def _code_of(line: str) -> str:
    """The line with string literals blanked and its `//` comment removed."""
    out: list[str] = []
    in_string = False
    i = 0
    while i < len(line):
        ch = line[i]
        if in_string:
            if ch == "\\":
                i += 2
                continue
            if ch == '"':
                in_string = False
                out.append('"')
            i += 1
            continue
        if ch == '"':
            in_string = True
            out.append('"')
            i += 1
            continue
        if line.startswith("//", i):
            break
        out.append(ch)
        i += 1
    return "".join(out)


def _comment_block_above(lines: list[str], index: int) -> list[str]:
    """The contiguous `//` lines directly above line `index`."""
    block: list[str] = []
    j = index - 1
    while j >= 0 and lines[j].lstrip().startswith("//"):
        block.append(lines[j])
        j -= 1
    return block


def _annotated(texts: list[str]) -> bool:
    for text in texts:
        found = _ANNOTATION.search(text)
        if found and found.group(1) == "once":
            return True
    return False


def scan(
    path: str, source: str, pattern: re.Pattern[str] = _LOOKUP
) -> tuple[list[Site], list[Site]]:
    """(unannotated sites, accepted sites) of ``pattern`` in one source."""
    lines = source.splitlines()
    found: list[Site] = []
    accepted: list[Site] = []
    for index, line in enumerate(lines):
        if not pattern.search(_code_of(line)):
            continue
        site = Site(path, index + 1, line.strip())
        own = [line, *_comment_block_above(lines, index)]
        fn_header: list[str] = []
        for j in range(index, -1, -1):
            if _FN.match(lines[j]):
                fn_header = [lines[j], *_comment_block_above(lines, j)]
                break
        if _annotated(own) or _annotated(fn_header):
            accepted.append(site)
        else:
            found.append(site)
    return found, accepted


def native_sources() -> dict[str, str]:
    return {
        str(p.relative_to(_ROOT)): p.read_text(encoding="utf-8")
        for p in sorted(shipped(_SRC, "*.zig"))
    }


def _scan_all(pattern: re.Pattern[str] = _LOOKUP) -> tuple[list[Site], list[Site]]:
    found: list[Site] = []
    accepted: list[Site] = []
    for path, source in native_sources().items():
        f, a = scan(path, source, pattern)
        found.extend(f)
        accepted.extend(a)
    return found, accepted


def _undeferred(found: list[Site]) -> list[Site]:
    """The unannotated dict sites past each deferred file's allowance."""
    by_path: dict[str, list[Site]] = {}
    for site in found:
        by_path.setdefault(site.path, []).append(site)
    over: list[Site] = []
    for path, sites in by_path.items():
        if len(sites) > DEFERRED_DICT_SITES.get(path, 0):
            over.extend(sites)
    return over


def test_no_c_string_lookup_on_a_request_path():
    found, _ = _scan_all()
    assert not found, (
        f"{len(found)} C-string attribute/method lookup(s) with no `attr-name: once:` "
        "annotation. Add the name to zig/src/names.zig and use the object form of the "
        "call with `pynames.get(.name)`.\n"
        + "\n".join(f"{s.path}:{s.line} {s.text}" for s in found)
    )


def test_accepted_sites_only_shrink():
    _, accepted = _scan_all()
    assert len(accepted) <= ACCEPTED_SITES_MAX, (
        f"{len(accepted)} accepted C-string lookup(s), past the ceiling of {ACCEPTED_SITES_MAX}. "
        "Use the name registry instead of accepting a site.\n"
        + "\n".join(f"{s.path}:{s.line} {s.text}" for s in accepted)
    )


def test_no_string_keyed_dict_call_on_a_request_path():
    found, _ = _scan_all(_DICT_KEYED)
    over = _undeferred(found)
    assert not over, (
        f"{len(over)} string-keyed dict call(s) with no `attr-name: once:` annotation. "
        "Use PyDict_SetItem / PyDict_GetItem with a zig/src/names.zig key "
        "(`pynames.get(.name)`), the template engine's cachedName for a runtime "
        "key, or py.dictSetCStr for a snapshot dict.\n"
        + "\n".join(f"{s.path}:{s.line} {s.text}" for s in over)
    )


def test_deferred_dict_sites_only_shrink():
    """A deferred file's allowance is exactly what it holds: a site fixed there
    lowers the count here, so the allowance can never cover a new one."""
    found, _ = _scan_all(_DICT_KEYED)
    held: dict[str, int] = {}
    for site in found:
        held[site.path] = held.get(site.path, 0) + 1
    stale = {
        path: (allowed, held.get(path, 0))
        for path, allowed in DEFERRED_DICT_SITES.items()
        if held.get(path, 0) != allowed
    }
    assert not stale, f"DEFERRED_DICT_SITES (allowed, held) disagree: {stale}"


def test_accepted_dict_sites_only_shrink():
    _, accepted = _scan_all(_DICT_KEYED)
    assert len(accepted) <= ACCEPTED_DICT_SITES_MAX, (
        f"{len(accepted)} accepted string-keyed dict call(s), past the ceiling of "
        f"{ACCEPTED_DICT_SITES_MAX}. Use a names.zig key instead of accepting a site.\n"
        + "\n".join(f"{s.path}:{s.line} {s.text}" for s in accepted)
    )


def test_the_scanner_sees_each_dict_shape():
    source = "\n".join(
        [
            "fn hot(d: *c.PyObject, v: *c.PyObject) void {",
            '    _ = c.PyDict_SetItemString(d, "body", v);',  # 2: found
            '    _ = c.PyDict_GetItemString(d, "index0");',  # 3: found
            '    _ = c.PyMapping_GetItemString(d, "k");',  # 4: found
            '    _ = c.PyMapping_SetItemString(d, "k", v);',  # 5: found
            "    _ = c.PyDict_SetItem(d, pynames.get(.body), v);",  # object form
            '    // PyDict_SetItemString(d, "in a comment", v)',
            '    _ = py.dictSetCStr(d, "snapshot", v);',  # un-interned helper
            '    _ = c.PyDict_SetItemString(d, "x", v); // attr-name: once: exec.',  # 9: accepted
            "}",
        ]
    )
    found, accepted = scan("probe.zig", source, _DICT_KEYED)
    assert [s.line for s in found] == [2, 3, 4, 5], found
    assert [s.line for s in accepted] == [9], accepted
    assert [s.line for s in _undeferred(found)] == [2, 3, 4, 5]


def test_the_scan_reaches_every_native_source():
    sources = native_sources()
    assert len(sources) >= 80 and "zig/src/names.zig" in sources, (
        f"scanned {len(sources)} sources"
    )


def test_the_scanner_sees_each_shape():
    """The scanner's verdicts on small sources: a clean answer above is its
    verdict and not its blindness."""
    source = "\n".join(
        [
            "fn hot(o: *c.PyObject) void {",
            '    _ = c.PyObject_GetAttrString(o, "isoformat");',  # 2: found
            '    _ = c.PyObject_HasAttrString(o, "x");',  # 3: found
            '    _ = c.PyObject_CallMethod(o, "strip", null);',  # 4: found
            "    _ = c.PyObject_CallMethodNoArgs(o, pynames.get(.strip));",  # object form
            '    // PyObject_GetAttrString(o, "in a comment")',
            '    py.setError("PyObject_GetAttrString in a string", .{});',
            "    // attr-name: once: resolved a single time and pinned.",
            '    _ = c.PyObject_GetAttrString(o, "dumps");',  # 9: accepted
            '    _ = c.PyObject_GetAttrString(o, "y"); // attr-name: once: same line.',  # 10: accepted
            "    // attr-name: runtime: not an accepted kind.",
            '    _ = c.PyObject_GetAttrString(o, "z");',  # 12: found
            "}",
            "",
            "// attr-name: once: module-exec type resolution.",
            "fn resolve(m: *c.PyObject) void {",
            '    _ = c.PyObject_GetAttrString(m, "Decimal");',  # 17: accepted
            '    _ = c.PyObject_SetAttrString(m, "a", m);',  # 18: accepted
            "}",
        ]
    )
    found, accepted = scan("probe.zig", source)
    assert [s.line for s in found] == [2, 3, 4, 12], found
    assert [s.line for s in accepted] == [9, 10, 17, 18], accepted
