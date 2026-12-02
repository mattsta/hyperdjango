"""Scanner for THE bounds rule in ``zig/src/``, ranked by EXPOSURE.

Every byte that reaches a native function came from outside the process: a
request line, a header, a cookie, a query string, a multipart body, a JSON
document, SQL text and its parameters, a database row, a column name, template
source, a template context value, a WebSocket frame, a route pattern, an env
knob, a Python string and its length. None of those have a length this process
chooses, so a native function that sizes a stack buffer for the input it
*expected* is one request away from writing past it.

This scanner enumerates the sites where that can happen, asks each one to say
why it cannot, and — the part that decides what gets fixed first — works out
which of them an attacker can actually reach.

Categories of site
------------------

``fixed_array``
    A fixed-size array declaration (``[N]u8``, ``[N]T``, ``[_]T`` filled at
    run time). The buffer itself is the hazard; the declaration is where the
    bound is claimed.
``write_into_fixed``
    A ``@memcpy`` / ``std.mem.copy*`` / ``bufPrint`` / ``fmt.format`` /
    ``appendSlice`` whose destination is one of this function's fixed arrays.
``size_cast``
    An ``@intCast`` / ``@truncate`` applied to a value that came from a
    parameter (directly, or through a local assigned from one) — the place a
    length overflows *before* the bounds check that would have caught it.
``unchecked_catch``
    ``catch null`` / ``catch unreachable`` / bare ``unreachable`` / ``catch
    @panic`` — an error discarded or turned into a crash. On an input path a
    discarded error is a wrong answer and ``unreachable`` is a remote abort.
``pointer_walk``
    A ``[*]`` / ``[*c]`` many-pointer indexed or sliced with a length the
    caller chose. Zig bounds-checks a slice; it cannot bounds-check a raw
    many-pointer, so the length has to be right before it is used.

Exposure
--------

A site's exposure is the exposure of the function it sits in, and that is
COMPUTED, not asserted: ``HIGH_ENTRY_POINTS`` and ``MEDIUM_ENTRY_POINTS`` below
name the functions that receive something from outside this process, and
``exposure_by_function()`` walks the call graph forward from them.

``high``
    Reachable from bytes that enter the process. The HTTP request path in
    ``server.zig`` and everything it calls; WebSocket frame parsing; multipart;
    the SIMD string, JSON and template entry points; every ``callconv(.c)``
    function, because each one is a ``PyMethodDef`` whose arguments are chosen
    by a caller; and every PostgreSQL wire read, because the driver parses
    whatever the server on the other end of the socket sends.
``medium``
    Reachable from configuration or from the database's own catalogue —
    settings knobs, DDL, column names, enum labels. Wrong here is still wrong,
    but it takes an operator or a schema to reach, not a request.
``low``
    Internal only: values the process computed itself, and test or benchmark
    scaffolding.

The call graph is function-level and name-based: a function's body is scanned
for identifiers, and each identifier is resolved to a function of that name in
the same file, then in a file this one ``@import``s, then in the same directory
(which is how a Zig module's files see each other). That over-approximates —
two unrelated functions sharing a name pull each other's exposure up — and
over-approximation is the direction a security gate should err in.

The gate
--------

* Every ``high`` site must be SATISFIED: it carries a justification comment the
  scanner can read on the line above (or trailing),

      // bounded: <why the length cannot exceed N>
      // unreachable: <why this cannot be reached>
      // checked: <where the value was range-checked>

  or the scanner can see a bounds check for it in the enclosing function (a
  comparison of a runtime length against the array's own length, a ``@min``
  clamp, a ``std.math.cast``). A ``high`` site may NOT be allowlisted.
* ``medium`` and ``low`` sites may remain in the allowlist, which RATCHETS: an
  entry that is fixed must be removed, and a file may not grow a site the
  allowlist does not already name.

Run it:

    uv run python scripts/check_native_bounds.py
    uv run python scripts/check_native_bounds.py --report
    uv run python scripts/check_native_bounds.py --file=zig/src/server.zig
    uv run python scripts/check_native_bounds.py --write-allowlist
"""

from __future__ import annotations

import dataclasses
import json
import pathlib
import re
import sys
from dataclasses import dataclass, field

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import bounds_proofs  # noqa: E402
from _treescan import tree_files  # noqa: E402

_ROOT = pathlib.Path(__file__).resolve().parent.parent
ZIG_SRC = _ROOT / "zig" / "src"
ALLOWLIST_PATH = _ROOT / "scripts" / "native_bounds_allowlist.json"

CATEGORIES: tuple[str, ...] = (
    "fixed_array",
    "write_into_fixed",
    "size_cast",
    "unchecked_catch",
    "pointer_walk",
)

#: Weakest first. Comparisons and "the worst of these" use this order.
EXPOSURES: tuple[str, ...] = ("low", "medium", "high")

#: Justification prefixes accepted on the line above a site (or trailing it).
JUSTIFICATIONS: tuple[str, ...] = ("bounded:", "unreachable:", "checked:")

# ── the entry points, declared so they can be argued with ───────────────────

#: Functions that receive bytes from outside the process, as
#: ``path relative to zig/src :: function``. A ``*`` function name means every
#: function in that file; a trailing ``/*`` on the path means every file under
#: that directory. These are the roots of the exposure walk, and everything
#: they reach is ``high`` too.
#:
#: The rule for adding one: can a value this function reads be chosen by
#: something that is not this process? A socket, a Python argument, a database
#: server, a file the request named. If yes it belongs here.
HIGH_ENTRY_POINTS: tuple[str, ...] = (
    # The HTTP request path: accept, read, parse, dispatch, respond.
    "server.zig::workerLoopReactor",
    "server.zig::reactorLoop",
    "server.zig::serveConnectionBurst",
    "server.zig::handleConnection",
    "server.zig::handleOneRequest",
    "server.zig::armNewConnection",
    "server.zig::serveFile",
    # WebSocket: the upgrade decision and every frame after it.
    "websocket_server.zig::*",
    # Bodies, and the parsers the request path hands them to.
    "multipart.zig::*",
    "json_parser.zig::*",
    "string_ops.zig::*",
    "dhi_validator.zig::*",
    "dhi/simd_json_parser.zig::*",
    "dhi/validator.zig::*",
    # Route patterns, and the paths matched against them.
    "router.zig::*",
    "router_bridge.zig::*",
    # Template source, and the context values interpolated into it.
    "template_engine.zig::*",
    # The PostgreSQL wire, in both directions. The driver parses every byte the
    # server sends — row descriptions, data rows, error and notice fields, COPY
    # data, NOTIFY payloads — and a server can be compromised, proxied, or
    # simply wrong.
    "pg/reader.zig::*",
    "pg/result.zig::*",
    "pg/conn.zig::*",
    "pg/stmt.zig::*",
    "pg/types.zig::*",
    "pg/types/*::*",
    "pg/auth.zig::*",
    "pg/listener.zig::*",
    "pg/stream.zig::*",
    "pg/proto/*::*",
    "db.zig::*",
    # Everything a request's own bytes are rendered back through.
    "response.zig::*",
    "static_helpers.zig::*",
)

#: Functions reachable from configuration or from the database's own
#: catalogue: settings knobs read at boot, DDL, column names, enum labels,
#: metric names. An operator or a schema can reach these; a request cannot.
MEDIUM_ENTRY_POINTS: tuple[str, ...] = (
    "server.zig::resolveServerConfig",
    "server.zig::readHttpServerModel",
    "metrics_py.zig::*",
    "metrics/*::*",
    "file_watcher.zig::*",
    "hashring.zig::*",
    "where_compiler.zig::*",
    "model_validator.zig::*",
    "batch_validator.zig::*",
    "guard_eval.zig::*",
    "time_ops.zig::*",
    "log_helpers.zig::*",
    "reactor.zig::*",
    "profiler.zig::*",
    "main.zig::*",
    "py.zig::*",
    "h3.zig::*",
    "route_epoch.zig::*",
    "buffer/*::*",
)

#: Files whose every function is scaffolding: a test fixture or a benchmark.
#: Nothing outside the process reaches them, whatever their names suggest.
TEST_ONLY_FILES: tuple[str, ...] = (
    "pg/t.zig",
    "test_locks.zig",
)

#: Function-name prefixes that mark scaffolding wherever they appear.
TEST_ONLY_PREFIXES: tuple[str, ...] = ("test", "expect")

#: Zig module names to the file that is that module's root, so an
#: ``@import("pg")`` resolves the same way an ``@import("pg.zig")`` does.
MODULE_ROOTS: dict[str, str] = {
    "pg": "pg/pg.zig",
    "buffer": "buffer/buffer.zig",
    "metrics": "metrics/metrics.zig",
    "validator": "dhi/validator.zig",
}

_RE_FN = re.compile(r"^\s*(?:pub\s+)?(?:export\s+)?(?:inline\s+)?fn\s+(\w+)\s*\(")
_RE_FIXED_ARRAY = re.compile(
    r"(?:var|const)\s+(\w+)\s*(?::\s*)?(?:=\s*)?.*?\[\s*(\d+|[A-Z_][A-Z0-9_]*)\s*\]\s*"
    r"(u8|i8|u16|i16|u32|i32|u64|i64|usize|isize|f32|f64|bool|\w+)"
)
_RE_FIELD_ARRAY = re.compile(
    r"^\s*(\w+)\s*:\s*\[\s*(\d+|[A-Z_][A-Z0-9_]*)\s*\]\s*"
    r"(u8|i8|u16|i16|u32|i32|u64|i64|usize|isize|f32|f64|bool|\w+)\s*(?:=|,)"
)
_RE_WRITE = re.compile(
    r"(@memcpy|std\.mem\.copyForwards|std\.mem\.copyBackwards|std\.mem\.copy|"
    r"bufPrint|bufPrintZ|std\.fmt\.format|\.appendSlice|\.writeAll)\s*\("
)
_RE_SIZE_CAST = re.compile(r"(@intCast|@truncate)\s*\(")
_RE_UNCHECKED = re.compile(
    r"catch\s+(null|unreachable|@panic)|(?<![\w.])unreachable\s*[;,)]"
)
_RE_MANYPTR_DECL = re.compile(r"(?:var|const)\s+(\w+)\s*:\s*\[\*c?\]")
_RE_TEST_BLOCK = re.compile(r'^\s*test\s+(?:"|\{)')
_RE_PARAMS = re.compile(r"\(([^)]*)\)")
_RE_IDENT = re.compile(r"[A-Za-z_]\w*")
#: A Zig payload capture — `for (xs, 0..) |x, i|`, `while (it.next()) |part|`,
#: `if (maybe) |value|`, `catch |err|`. Group 1 is the comma-separated binding
#: list. Anchored on a `)`/`else`/`catch` so a `|` used as bitwise-or or in a
#: union type is not read as a capture.
_RE_CAPTURE = re.compile(r"(?:\)|\belse\b|\bcatch\b)\s*\|([^|]*)\|")
_RE_IMPORT = re.compile(r'@import\("([^"]+)"\)')
_RE_CALLCONV_C = re.compile(r"callconv\(\.c\)", re.IGNORECASE)

#: Tokens whose presence in a line makes it a bounds check the scanner trusts.
_RE_VISIBLE_CHECK = re.compile(
    r"@min\s*\(|std\.math\.cast|std\.math\.add|std\.math\.mul|std\.math\.sub|"
    r"error\.(?:Overflow|TooLarge|TooLong|NoSpace|BufferTooSmall)|"
    r"(?:>=|<=|>|<)\s*[^;]*\.len|\.len\s*(?:>=|<=|>|<)"
)


@dataclass(frozen=True, slots=True)
class Site:
    """One place in ``zig/src/`` where an external length meets a buffer."""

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


@dataclass(slots=True)
class _FnState:
    """What the scanner knows about the function it is currently inside."""

    name: str = "<file>"
    depth: int = 0
    params: set[str] = field(default_factory=set)
    tainted: set[str] = field(default_factory=set)
    fixed_arrays: dict[str, str] = field(default_factory=dict)
    many_pointers: set[str] = field(default_factory=set)
    check_lines: list[int] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class ZigFunction:
    """One function body, reduced to what the call-graph walk needs."""

    path: str
    name: str
    callees: frozenset[str]
    is_ffi: bool


def _normalize(text: str) -> str:
    """Collapse a line to a key that survives reformatting but not rewriting."""
    stripped = text.strip()
    stripped = re.sub(r"\s+", " ", stripped)
    return stripped[:160]


def _justified(lines: list[str], idx: int) -> str:
    """Return the justification for line ``idx`` (0-based), or ""."""
    candidates: list[str] = []
    trailing = lines[idx].split("//", 1)
    if len(trailing) == 2:
        candidates.append(trailing[1].strip())
    # Walk back through the whole contiguous comment block above the site: a
    # justification is prose, and prose that needs three lines to say why a
    # bound holds is a better justification than one squeezed onto one.
    back = idx - 1
    while back >= 0 and back > idx - 16:
        prev = lines[back].strip()
        if not prev.startswith("//"):
            break
        candidates.append(prev.lstrip("/").strip())
        back -= 1
    for cand in candidates:
        for prefix in JUSTIFICATIONS:
            if cand.startswith(prefix) and len(cand) > len(prefix) + 3:
                return cand
    return ""


def _strip_code(line: str) -> str:
    """The code part of a line — comments carry no sites."""
    return line.split("//", 1)[0]


# ── the call graph, and the exposure walk over it ───────────────────────────


def _rel(path: pathlib.Path) -> str:
    """A path relative to ``zig/src``, the spelling the entry lists use."""
    return str(path.relative_to(ZIG_SRC)).replace("\\", "/")


def _imports_of(rel: str, text: str) -> frozenset[str]:
    """The files this one can call into directly, as ``zig/src``-relative."""
    here = pathlib.PurePosixPath(rel).parent
    out: set[str] = set()
    for target in _RE_IMPORT.findall(text):
        if target in MODULE_ROOTS:
            out.add(MODULE_ROOTS[target])
            continue
        if not target.endswith(".zig"):
            continue
        parts: list[str] = []
        for part in (here / target).parts:
            if part == "..":
                if parts:
                    parts.pop()
            elif part != ".":
                parts.append(part)
        out.add("/".join(parts))
    return frozenset(out)


def build_call_graph(root: pathlib.Path = ZIG_SRC) -> dict[str, list[ZigFunction]]:
    """Every function in the tree, with the identifiers its body mentions."""
    graph: dict[str, list[ZigFunction]] = {}
    for path in sorted(tree_files(root, "*.zig")):
        rel = _rel(path)
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        fns: list[ZigFunction] = []
        current: str | None = None
        current_is_ffi = False
        body: list[str] = []
        depth = 0
        start_depth = 0
        for raw in lines:
            code = _strip_code(raw)
            match = _RE_FN.match(code)
            if match and current is None:
                current = match.group(1)
                current_is_ffi = bool(_RE_CALLCONV_C.search(code))
                start_depth = depth
                body = [code]
                depth += code.count("{") - code.count("}")
                continue
            if current is not None:
                body.append(code)
                depth += code.count("{") - code.count("}")
                if depth <= start_depth:
                    fns.append(
                        ZigFunction(
                            rel,
                            current,
                            frozenset(_RE_IDENT.findall("\n".join(body))),
                            current_is_ffi,
                        )
                    )
                    current = None
                continue
            depth += code.count("{") - code.count("}")
        if current is not None:
            fns.append(
                ZigFunction(
                    rel,
                    current,
                    frozenset(_RE_IDENT.findall("\n".join(body))),
                    current_is_ffi,
                )
            )
        graph[rel] = fns
    return graph


def _matches(pattern: str, rel: str, name: str) -> bool:
    """Does ``file::fn`` (with ``*`` wildcards) select this function?"""
    pat_file, _, pat_fn = pattern.partition("::")
    if pat_fn not in ("*", name):
        return False
    if pat_file == rel:
        return True
    if pat_file.endswith("/*"):
        return rel.startswith(pat_file[:-1])
    return False


def _is_test_only(rel: str, name: str) -> bool:
    if rel in TEST_ONLY_FILES:
        return True
    lowered = name.lower()
    return any(lowered.startswith(p) for p in TEST_ONLY_PREFIXES)


def exposure_by_function(
    graph: dict[str, list[ZigFunction]] | None = None,
) -> dict[tuple[str, str], str]:
    """``(file, function)`` → exposure, by walking forward from the entries.

    Resolution of a callee name is deliberately narrow-then-wide: the same
    file, then a file this one imports, then the same directory. A Zig module's
    files see each other, and a name that matches nothing anywhere is not a
    call at all.
    """
    graph = graph if graph is not None else build_call_graph()
    imports: dict[str, frozenset[str]] = {
        rel: _imports_of(
            rel, (ZIG_SRC / rel).read_text(encoding="utf-8", errors="replace")
        )
        for rel in graph
    }

    by_name: dict[str, set[tuple[str, str]]] = {}
    for rel, fns in graph.items():
        for fn in fns:
            by_name.setdefault(fn.name, set()).add((rel, fn.name))
    callees_of: dict[tuple[str, str], frozenset[str]] = {
        (fn.path, fn.name): fn.callees for fns in graph.values() for fn in fns
    }

    def resolve(caller: tuple[str, str], name: str) -> list[tuple[str, str]]:
        rel = caller[0]
        candidates = by_name.get(name, set())
        if not candidates:
            return []
        same_file = [c for c in candidates if c[0] == rel]
        if same_file:
            return same_file
        imported = [c for c in candidates if c[0] in imports[rel]]
        if imported:
            return imported
        here = pathlib.PurePosixPath(rel).parent
        return [c for c in candidates if pathlib.PurePosixPath(c[0]).parent == here]

    result: dict[tuple[str, str], str] = {}
    # Weakest level first, so a function both walks reach keeps the stronger one.
    for level, patterns in (
        ("medium", MEDIUM_ENTRY_POINTS),
        ("high", HIGH_ENTRY_POINTS),
    ):
        frontier: list[tuple[str, str]] = []
        for rel, fns in graph.items():
            for fn in fns:
                if _is_test_only(rel, fn.name):
                    continue
                # Every PyMethodDef entry: its arguments are a caller's, and the
                # caller is Python code this process does not choose.
                if (fn.is_ffi and level == "high") or any(
                    _matches(p, rel, fn.name) for p in patterns
                ):
                    frontier.append((rel, fn.name))
        seen: set[tuple[str, str]] = set()
        while frontier:
            node = frontier.pop()
            if node in seen or _is_test_only(*node):
                continue
            seen.add(node)
            if EXPOSURES.index(level) >= EXPOSURES.index(result.get(node, "low")):
                result[node] = level
            for name in callees_of.get(node, frozenset()):
                for target in resolve(node, name):
                    if target not in seen:
                        frontier.append(target)
    return result


def file_exposure(expo: dict[tuple[str, str], str]) -> dict[str, str]:
    """A file's exposure: the worst of any function in it.

    File-scope sites — a struct field's fixed array, a constant table — belong
    to no function, so they take the reach of the file that declares them.
    """
    out: dict[str, str] = {}
    for (rel, _fn), level in expo.items():
        if EXPOSURES.index(level) > EXPOSURES.index(out.get(rel, "low")):
            out[rel] = level
    return out


# ── the scan ────────────────────────────────────────────────────────────────


def scan_file(
    path: pathlib.Path,
    expo: dict[tuple[str, str], str] | None = None,
    file_expo: dict[str, str] | None = None,
) -> list[Site]:
    """Enumerate every bounds-relevant site in one Zig source file."""
    # A path outside the repository keeps its own spelling rather than failing:
    # the scanner is usable on one file anywhere, which is what lets its
    # behaviour be driven on a fixture instead of only on this tree.
    rel = str(path.relative_to(_ROOT)) if path.is_relative_to(_ROOT) else path.name
    zig_rel = _rel(path) if path.is_relative_to(ZIG_SRC) else rel
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    sites: list[Site] = []
    state = _FnState()
    brace_depth = 0
    test_depth = -1
    # Struct FIELD arrays live at file scope, but the per-function state is
    # rebuilt at every `fn` line — so a field array declared in a struct was
    # recorded into whichever function happened to be open where the struct was
    # declared and thrown away at the next one. A `@memcpy(self.name_buf[..])`
    # inside a method was then not a bounds site for any struct in the tree,
    # which is the hole a real overflow lived in. Collect them once, for the
    # whole file, and consult both maps when a write names a destination.
    field_arrays: dict[str, str] = {}
    for raw_line in lines:
        fa = _RE_FIELD_ARRAY.match(_strip_code(raw_line))
        if fa:
            field_arrays[fa.group(1)] = fa.group(2)

    def level(fn_name: str) -> str:
        if expo is None or _is_test_only(zig_rel, fn_name):
            return "low"
        if fn_name == "<file>":
            return (file_expo or {}).get(zig_rel, "low")
        return expo.get((zig_rel, fn_name), "low")

    for idx, raw in enumerate(lines):
        code = _strip_code(raw)
        if test_depth >= 0:
            # Inside a `test` block. Nothing outside the process reaches it, and
            # `catch unreachable` there is the correct spelling of "this fixture
            # cannot fail" — so a test block carries no bounds sites.
            brace_depth += code.count("{") - code.count("}")
            if brace_depth <= test_depth:
                test_depth = -1
            continue
        if _RE_TEST_BLOCK.match(code):
            test_depth = brace_depth
            brace_depth += code.count("{") - code.count("}")
            continue
        fn_match = _RE_FN.match(code)
        if fn_match:
            state = _FnState(name=fn_match.group(1), depth=brace_depth)
            params_match = _RE_PARAMS.search(code)
            if params_match:
                for part in params_match.group(1).split(","):
                    if ":" in part:
                        # `removeprefix`, not `lstrip`: lstrip takes a SET of
                        # characters, so it ate any leading run of c/o/m/p/t/i/
                        # m/e/space from the name itself — `count` became
                        # `unt`, `ptr` became `r`, `time` became nothing at all.
                        # A parameter under a mangled name is a parameter that
                        # is never tainted, and every cast and every derived
                        # local reading it went unrecorded.
                        state.params.add(
                            part.split(":", 1)[0]
                            .strip()
                            .removeprefix("comptime")
                            .strip()
                        )
            # EVERY parameter is tainted, not only the ones that look like
            # input. That is this scanner's cross-function taint, and it is
            # deliberately stronger than a bounded-hop argument analysis: a Zig
            # function is judged on what it can be HANDED, and because the
            # exposure walk marks every callee of a reachable function
            # reachable too, a value crossing any number of call boundaries
            # stays tainted at each of them. A parameter that could only ever
            # hold something this process computed still has to show its bound.
            # That costs a comment and buys never needing to be right about
            # which caller a later refactoring will add.
            state.tainted = set(state.params)

        brace_depth += code.count("{") - code.count("}")
        if brace_depth <= state.depth and not fn_match and state.name != "<file>":
            # Left the function body; sites after this are file scope again.
            if brace_depth < state.depth:
                state = _FnState(depth=brace_depth)

        if _RE_VISIBLE_CHECK.search(code):
            state.check_lines.append(idx)

        # (a) fixed-size arrays
        arr = _RE_FIXED_ARRAY.search(code) or _RE_FIELD_ARRAY.match(code)
        if arr and "undefined" not in code.split("=", 1)[0]:
            name, size, _elem = arr.group(1), arr.group(2), arr.group(3)
            state.fixed_arrays[name] = size
            just = _justified(lines, idx)
            sites.append(
                Site(
                    rel,
                    idx + 1,
                    "fixed_array",
                    _normalize(code),
                    state.name,
                    bool(just),
                    just,
                    level(state.name),
                )
            )

        # (b) writes into one of this function's fixed arrays
        if _RE_WRITE.search(code):
            dests = [
                n
                for n in _RE_IDENT.findall(code)
                if n in state.fixed_arrays or n in field_arrays
            ]
            if dests:
                just = _justified(lines, idx)
                checked = any(
                    c < idx and dests[0] in _strip_code(lines[c])
                    for c in state.check_lines
                ) or bool(_RE_VISIBLE_CHECK.search(code))
                sites.append(
                    Site(
                        rel,
                        idx + 1,
                        "write_into_fixed",
                        _normalize(code),
                        state.name,
                        bool(just) or checked,
                        just or ("visible bounds check" if checked else ""),
                        level(state.name),
                    )
                )

        # (c) size casts on parameter-derived values
        for cast in _RE_SIZE_CAST.finditer(code):
            tail = code[cast.end() :]
            idents = set(_RE_IDENT.findall(tail[:120]))
            if not (idents & state.tainted):
                continue
            just = _justified(lines, idx)
            checked = bool(_RE_VISIBLE_CHECK.search(code))
            sites.append(
                Site(
                    rel,
                    idx + 1,
                    "size_cast",
                    _normalize(code),
                    state.name,
                    bool(just) or checked,
                    just or ("visible bounds check" if checked else ""),
                    level(state.name),
                )
            )

        # taint propagation: a local assigned from a tainted expression is tainted
        assign = re.match(r"\s*(?:var|const)\s+(\w+)\s*(?::[^=]*)?=\s*(.*)", code)
        if assign and set(_RE_IDENT.findall(assign.group(2))) & state.tainted:
            state.tainted.add(assign.group(1))

        # …and so is a value bound by a payload CAPTURE. `for (bytes, 0..) |b, i|`
        # and `while (it.next()) |part|` introduce names the scanner used to know
        # nothing about, so an `@intCast` of one was never a size_cast site — the
        # detector that exists precisely to catch a length overflowing before the
        # check. A capture is tainted when the expression it destructures names
        # anything tainted, which includes the index of a `0..` range over a
        # tainted slice: that index is bounded by the slice's length, and the
        # length is the attacker's number.
        for cap in _RE_CAPTURE.finditer(code):
            head = code[: cap.start()]
            if not (set(_RE_IDENT.findall(head)) & state.tainted):
                continue
            for name in cap.group(1).split(","):
                bound = name.strip().lstrip("*").strip()
                if bound and bound != "_":
                    state.tainted.add(bound)

        # (d) discarded errors and crashes
        if _RE_UNCHECKED.search(code):
            just = _justified(lines, idx)
            sites.append(
                Site(
                    rel,
                    idx + 1,
                    "unchecked_catch",
                    _normalize(code),
                    state.name,
                    bool(just),
                    just,
                    level(state.name),
                )
            )

        # (e) many-pointer walks: the DECLARATION is free, the indexing is not
        decl = _RE_MANYPTR_DECL.search(code)
        if decl:
            state.many_pointers.add(decl.group(1))
        walked = [
            n
            for n in state.many_pointers
            if re.search(rf"(?<![\w.]){re.escape(n)}\s*\[", code)
        ]
        if walked:
            just = _justified(lines, idx)
            checked = bool(_RE_VISIBLE_CHECK.search(code))
            sites.append(
                Site(
                    rel,
                    idx + 1,
                    "pointer_walk",
                    _normalize(code),
                    state.name,
                    bool(just) or checked,
                    just or ("visible bounds check" if checked else ""),
                    level(state.name),
                )
            )

    return sites


def scan_tree(root: pathlib.Path = ZIG_SRC) -> list[Site]:
    """Every site under ``zig/src/``, vendored subtrees included, ranked."""
    expo = exposure_by_function()
    fexpo = file_exposure(expo)
    out: list[Site] = []
    for path in sorted(tree_files(root, "*.zig")):
        out.extend(scan_file(path, expo, fexpo))
    return out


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
            "Ratcheting allowlist for scripts/check_native_bounds.py. Every entry is a "
            "native site that writes, casts, walks or discards on an external length "
            "without a bound the scanner can see and without a `// bounded:` / "
            "`// unreachable:` / `// checked:` justification. `exposure` is computed by "
            "a call-graph walk from the entry points declared in that scanner: high = "
            "reachable from bytes that enter the process, medium = from configuration "
            "or the database's catalogue, low = internal only. A HIGH site may NOT be "
            "listed here - the gate requires it fixed or justified. Entries only ever "
            "come OUT of this file. Every entry must carry a `reason` saying what "
            "bounds it in fact; the gate refuses an empty one, because the ratchet "
            "guarantees the list only shrinks and guarantees nothing about whether "
            "anyone has judged what is on it."
        ),
        "entries": {k: v.as_json() for k, v in sorted(entries.items())},
        # The proofs this file's zero rests on, recorded beside it so the doctor
        # can report them without re-scanning the tree. Re-derived every run by
        # the gate, so it cannot drift into fiction.
        "proofs": bounds_proofs.record(
            bounds_proofs.native_proofs(), bounds_proofs.driven_constants()
        ),
    }
    ALLOWLIST_PATH.write_text(
        json.dumps(payload, indent=2, sort_keys=False) + "\n", encoding="utf-8"
    )
    for key in unreasoned:
        print(f"  NO REASON — fill it in before committing: {key}")
    return sum(e.count for e in entries.values())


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
        "native bounds — unsatisfied sites by exposure",
        "",
        f"  high   {totals['high']:>5}   reachable from bytes entering the process",
        f"  medium {totals['medium']:>5}   reachable from configuration or the catalogue",
        f"  low    {totals['low']:>5}   internal only",
        f"  total  {sum(totals.values()):>5}",
        "",
        f"{'file':<46}{'high':>6}{'medium':>8}{'low':>6}",
    ]
    for path in sorted(
        per_file, key=lambda p: (-per_file[p]["high"], -sum(per_file[p].values()), p)
    ):
        row = per_file[path]
        lines.append(f"{path:<46}{row['high']:>6}{row['medium']:>8}{row['low']:>6}")
    lines.append("")
    lines.append("by category")
    for cat in CATEGORIES:
        by_expo = {
            e: sum(n for (_p, c, x), n in hist.items() if c == cat and x == e)
            for e in EXPOSURES
        }
        lines.append(
            f"  {cat:<18} high {by_expo['high']:>5}  "
            f"medium {by_expo['medium']:>5}  low {by_expo['low']:>5}"
        )
    return "\n".join(lines)


def main() -> int:
    for arg in sys.argv[1:]:
        if arg.startswith("--file="):
            target = _ROOT / arg.removeprefix("--file=")
            expo = exposure_by_function()
            for site in unsatisfied(scan_file(target, expo, file_exposure(expo))):
                print(site.render())
            return 0
    sites = scan_tree()
    if "--write-allowlist" in sys.argv:
        total = write_allowlist(sites)
        print(f"wrote {ALLOWLIST_PATH.relative_to(_ROOT)}: {total} allowlisted site(s)")
        return 0
    if "--report" in sys.argv:
        print(render_report(sites))
        # The proofs this report's zero rests on. Every `// bounded:` is a claim
        # the gate accepted on sight, so how many there are — and how many name
        # a constant anything actually exercises — belongs in the same artefact
        # as the count they satisfied.
        print()
        print(
            bounds_proofs.render(
                bounds_proofs.native_proofs(), bounds_proofs.driven_constants()
            )
        )
        return 0
    if "--proofs" in sys.argv:
        proofs = bounds_proofs.native_proofs()
        print(bounds_proofs.render(proofs, bounds_proofs.driven_constants()))
        for proof in proofs:
            if proof.names_a_constant:
                print("  " + proof.render())
        return 0
    by_cat = dict.fromkeys(CATEGORIES, 0)
    for site in sites:
        by_cat[site.category] += 1
    print(f"{len(sites)} site(s) total, {len(unsatisfied(sites))} unsatisfied")
    for cat in CATEGORIES:
        bad = sum(1 for s in sites if s.category == cat and not s.satisfied)
        print(f"  {cat:<18} {by_cat[cat]:>5} total  {bad:>5} unsatisfied")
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
