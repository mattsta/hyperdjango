#!/usr/bin/env python
"""Enforcement gate: every 4xx/5xx error body must use the unified contract.

The framework's ONE error-response shape is ``{"detail": ..., "status": ...}``
(plus an optional ``"errors"``), produced by ``exception_to_response`` /
``HTTPException`` / ``Response.error``. A hand-built error body that drifts from
it (an ``{"error":...}`` key, a missing ``status`` field, a bespoke structure)
breaks clients that parse errors uniformly and is exactly the drift this
codebase kept re-introducing.

Python: FAILS (exit 1) if a ``Response.json(...)`` / ``JsonResponse(...)`` call
has a 4xx/5xx **literal** status and a **dict-literal** body whose keys are not
a subset of {detail, status, errors} that also includes detail+status — and, by
SITE, if a 4xx/5xx is built through a constructor that cannot produce that body
at all: ``Response(...)``/``cls(...)``, ``Response.text``, ``Response.html``.
That second rule is the same inversion the native half went through. Judging
only the JSON constructors made the Python half opt-in by constructor name,
so a 404 answered as ``text/plain`` prose and a 416 answered with an empty
typed body — both inside ``Response.file`` itself — were not violations, they
were invisible, and the gate reported zero with them in the tree.

Native: the Zig HTTP server writes error bodies before any Python code runs, so
its shape is the first one a client sees. The rule is applied there by SITE, not
by literal. Every call to a native response writer with a literal 4xx/5xx status
is found and judged, and so is every hand-written ``HTTP/1.1 4xx``/``5xx``
status line. That is the important half of this gate's history: it used to judge
only literals that already carried a ``"detail"`` key, so a ``text/plain`` error
body, or a response with no body at all, was not a violation — it was invisible.
The gate reported zero while 22 of 50 native sites were off-contract, including
every rung of the documented WebSocket pre-upgrade status ladder. Judging the
site inverts the rule from opt-in to opt-out, which is what the Python half
always did.

Services: ``services/`` is in the default scope. It was outside every gate, and
52 bespoke error bodies had accumulated there.

Dynamic bodies (a variable), non-literal statuses, and calls through
``exception_to_response`` are not flagged (they can't be, or are the sanctioned
path). A deliberately-different contract (RFC 9457 problem+json, a bulk
partial-success body, an RFC-mandated bodiless response) is allowed with a
prover comment on the call or in the comment block directly above it:

    # error-contract: <why this shape is intentional>       (Python)
    // error-contract: <why this shape is intentional>      (Zig)

Run: uv run python scripts/check_error_contract.py [paths...]
Default paths: hyperdjango/ services/ zig/src/
"""

# hyper-test-scans: hyperdjango/ services/ zig/src/

from __future__ import annotations

import ast
import collections.abc
import dataclasses
import json
import pathlib
import pathlib as _pathlib
import re
import sys
import sys as _sys

from _slop_markers import has_marker

# The gate is also run through runpy from the repository root, where its own
# directory is not on the import path; the shared reader lives beside it.
_sys.path.insert(0, str(_pathlib.Path(__file__).resolve().parent))
from _treescan import read_source, tree_files  # noqa: E402

# The pattern itself lives in _slop_markers.marker_pattern; this is the name.
MARKER_NAME = "error-contract"
_ALLOWED_KEYS = {"detail", "status", "errors"}

DEFAULT_ROOTS = ("hyperdjango", "services", "zig/src")


def _status_of(call: ast.Call) -> int | None:
    """The literal status of a Response.json/JsonResponse call, or None."""
    # keyword: status=NNN
    for kw in call.keywords:
        if (
            kw.arg == "status"
            and isinstance(kw.value, ast.Constant)
            and isinstance(kw.value.value, int)
        ):
            return kw.value.value
    # JsonResponse(body, NNN) — 2nd positional
    if (
        len(call.args) >= 2
        and isinstance(call.args[1], ast.Constant)
        and isinstance(call.args[1].value, int)
    ):
        return call.args[1].value
    return None


def _is_error_response_call(call: ast.Call) -> bool:
    f = call.func
    # Response.json(...)
    if (
        isinstance(f, ast.Attribute)
        and f.attr == "json"
        and isinstance(f.value, ast.Name)
        and f.value.id == "Response"
    ):
        return True
    # JsonResponse(...)
    return bool(isinstance(f, ast.Name) and f.id == "JsonResponse")


#: The names a Response is constructed under. ``cls`` is how ``Response``'s own
#: classmethods spell it, and two of this gate's findings lived there.
_RESPONSE_NAMES = frozenset({"Response", "cls"})

#: Constructors that produce a NON-JSON body. A 4xx/5xx built through one of
#: these is off the unified contract by construction — there is no dict literal
#: to inspect, the body is prose, markup or nothing — so the site itself is the
#: violation, exactly as a native writer call site is.
_NON_JSON_MEMBERS = frozenset({"text", "html"})


def _non_json_error_call(call: ast.Call) -> str | None:
    """The spelling of a non-JSON Response construction, or None.

    ``Response(...)`` / ``cls(...)`` (a raw body, whatever its content type),
    ``Response.text(...)`` and ``Response.html(...)``. Judged by SITE, not by
    body shape: the Python half used to judge only ``Response.json`` /
    ``JsonResponse`` calls, so a 404 answered as ``text/plain`` prose, or a 416
    answered with an empty typed body, was not a violation — it was invisible,
    and the gate reported zero while ``Response.file`` answered both that way.
    """
    f = call.func
    if isinstance(f, ast.Name) and f.id in _RESPONSE_NAMES:
        return f"{f.id}()"
    if (
        isinstance(f, ast.Attribute)
        and f.attr in _NON_JSON_MEMBERS
        and isinstance(f.value, ast.Name)
        and f.value.id in _RESPONSE_NAMES
    ):
        return f"{f.value.id}.{f.attr}()"
    return None


def _body_keys(call: ast.Call) -> set[str] | None:
    """Return the string keys of the body dict literal (1st positional), or None
    if the body is not a plain dict literal we can inspect."""
    if not call.args:
        return None
    body = call.args[0]
    if not isinstance(body, ast.Dict):
        return None
    keys: set[str] = set()
    for k in body.keys:
        if isinstance(k, ast.Constant) and isinstance(k.value, str):
            keys.add(k.value)
        else:
            return None  # a non-string / computed key — don't classify
    return keys


def check_file(path: pathlib.Path) -> list[tuple[int, str]]:
    src = read_source(path, errors="strict")
    if src is None:
        return []
    lines = src.splitlines()
    try:
        tree = ast.parse(src, filename=str(path))
    except SyntaxError as e:  # pragma: no cover
        return [(e.lineno or 0, f"SYNTAX ERROR: {e.msg}")]

    violations: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        spelling = _non_json_error_call(node)
        if spelling is not None:
            status = _status_of(node)
            if status is None or not (400 <= status <= 599):
                continue
            start = node.lineno
            end = node.end_lineno or start
            if has_marker(lines, start, end, MARKER_NAME):
                continue
            violations.append((start, f"{status} through {spelling} — not JSON"))
            continue
        if not _is_error_response_call(node):
            continue
        status = _status_of(node)
        if status is None or not (400 <= status <= 599):
            continue
        keys = _body_keys(node)
        if keys is None:
            continue  # dynamic body — cannot classify, not flagged
        # Unified: keys ⊆ {detail,status,errors} AND contains detail+status.
        if keys <= _ALLOWED_KEYS and "detail" in keys and "status" in keys:
            continue
        start = node.lineno
        end = (
            getattr(node, "end_lineno", start) or start
        )  # error-contract: end_lineno may be None on edge AST nodes
        if has_marker(lines, start, end, MARKER_NAME):
            continue
        violations.append((start, f"{status} body keys {sorted(keys)}"))
    return violations


# ── Native (Zig) error sites ─────────────────────────────────────────────────

# A Zig format placeholder: {s}, {d}, {any}, {x:0>4}, {}. The regex is anchored
# at a candidate `{` so that a JSON object opening — `{"detail"...` — never
# looks like one. Substituting 0 for every placeholder leaves a well-formed JSON
# document whichever side of the quotes it sat on: "{s}" becomes "0", a bare
# {d} becomes 0.
_ZIG_FMT_SPEC = re.compile(r'\{[a-zA-Z]*(?::[^{}"]*)?\}')

# Every native response writer, and where its status, body and content-type
# arguments sit. A `body_index` of None marks a writer that BUILDS the unified
# body itself, so a call to it conforms by construction — which is the whole
# point of having one writer instead of a hand-rolled string per site.
_ZIG_WRITERS: dict[str, tuple[int, int | None, int | None]] = {
    # name: (status_index, body_index, content_type_index)
    "sendResponse": (1, 3, 2),
    "sendFullResponse": (1, 3, None),
    "sendResponseWithExtraHeaders": (1, 4, 2),
    "sendErrorResponse": (1, None, None),
    "sendErrorResponseWithHeaders": (1, None, None),
    # The terminal variants: the same three writers, with `_conn_close` set
    # first so the `Connection:` token the response advertises matches the
    # socket being closed after it. They delegate the body, so a call to one
    # conforms exactly as a call to the writer it wraps does — and a scan that
    # did not know them would report the WebSocket ladder and the framing
    # reject as having vanished.
    "sendTerminalError": (1, None, None),
    "sendTerminalErrorWithHeaders": (1, None, None),
    "sendTerminalResponse": (1, 3, 2),
}

# A writer does not have to be reached by its own name. The native auto-CRUD
# responder is handed its writers as function POINTERS, because the caller
# splices per-request policy headers the responder knows nothing about — and a
# scan that enumerates writers by name walks straight past every call through
# one, which is how a family of `{"error": "..."}` bodies lived inside this
# gate's own scope without ever being judged.
#
# A pointer is recognised by its SIGNATURE, which is the thing that determines
# what a call through it means: `(NetStream, u16, content_type, body)` is a
# response writer with the same argument layout as `sendResponse`, and
# `(NetStream, u16, detail)` is an error writer that builds the unified body
# itself. Both spellings are followed — the type written out at the parameter,
# and a named alias declared for it.
_ZIG_FN_PTR_RESPONSE = (
    r"\*const fn\s*\(\s*py\.NetStream\s*,\s*u16\s*,"
    r"\s*\[\]const u8\s*,\s*\[\]const u8\s*,?\s*\)\s*void"
)
_ZIG_FN_PTR_ERROR = (
    r"\*const fn\s*\(\s*py\.NetStream\s*,\s*u16\s*,\s*\[\]const u8\s*,?\s*\)\s*void"
)
#: Signature → the (status, body, content-type) argument layout of a call
#: through a pointer of that signature. A `None` body means the writer builds
#: the unified body itself, exactly as for `sendErrorResponse`.
_ZIG_FN_PTR_LAYOUTS: tuple[tuple[str, tuple[int, int | None, int | None]], ...] = (
    (_ZIG_FN_PTR_RESPONSE, (1, 3, 2)),
    (_ZIG_FN_PTR_ERROR, (1, None, None)),
)
_ZIG_ALIAS_DECL = r"(?:pub\s+)?const\s+(\w+)\s*=\s*{sig}\s*;"
_ZIG_PARAM_DECL = r"(\w+)\s*:\s*{sig}\s*[,)]"


def _zig_pointer_writers(scan: str) -> dict[str, tuple[int, int | None, int | None]]:
    """Names in `scan` that hold a response- or error-writer function pointer.

    An alias declared for the signature counts as the signature, so a parameter
    typed `sendErrorFn: ErrorWriter` is followed as readily as one that spells
    the pointer out.
    """
    found: dict[str, tuple[int, int | None, int | None]] = {}
    for signature, layout in _ZIG_FN_PTR_LAYOUTS:
        aliases: set[str] = set()
        aliases.update(
            match.group(1)
            for match in re.finditer(_ZIG_ALIAS_DECL.format(sig=signature), scan)
        )
        spellings = [signature, *(re.escape(name) for name in sorted(aliases))]
        for spelling in spellings:
            for match in re.finditer(_ZIG_PARAM_DECL.format(sig=spelling), scan):
                found[match.group(1)] = layout
    return found


# The writer's own `fn name(` declaration is not a call site; without the
# negative lookbehind each writer would report itself as an unjudgeable site.
def _zig_call_pattern(names: collections.abc.Iterable[str]) -> re.Pattern[str]:
    alternatives = "|".join(re.escape(name) for name in sorted(names, reverse=True))
    return re.compile(r"(?<!fn )\b(" + alternatives + r")\s*\(")


_ZIG_CALL = _zig_call_pattern(_ZIG_WRITERS)
_ZIG_STATUS_LINE = re.compile(r"HTTP/1\.1 ([45]\d\d)\b")
_ZIG_CONST = re.compile(
    r"^\s*(?:pub\s+)?const\s+(\w+)(?:\s*:[^=]+)?\s*=\s*([^;]+);", re.MULTILINE
)
_ZIG_STRING = re.compile(r'"((?:[^"\\]|\\.)*)"')
_ZIG_MARKER = re.compile(rf"//\s*{re.escape(MARKER_NAME)}\s*:\s*\S")


@dataclasses.dataclass(frozen=True, slots=True)
class NativeErrorSite:
    """One place the native layer emits a status >= 400.

    ``verdict`` is "" when the site conforms; otherwise it says how it does not.
    A site is recorded whether or not it conforms, so the NUMBER of sites is
    itself assertable — a parser change that stopped finding sites would
    otherwise make the gate vacuously green, which is precisely how it stayed
    green through 22 off-contract sites.
    """

    lineno: int
    status: int
    writer: str
    body: str
    verdict: str


def _has_zig_marker(lines: list[str], lineno: int) -> bool:
    """The Zig spelling of the prover comment, with the same window semantics
    as the Python one: the site's own line, or the unbroken run of ``//``
    comment lines directly above it.

    ``_slop_markers.has_marker`` cannot be reused here — its pattern requires a
    literal ``#``, so a ``// error-contract:`` marker never matched it and the
    native half of this gate had an escape hatch nobody could actually use.
    """
    if lineno - 1 < len(lines) and _ZIG_MARKER.search(lines[lineno - 1]):
        return True
    idx = lineno - 2
    while idx >= 0:
        stripped = lines[idx].strip()
        if not stripped.startswith("//"):
            return False
        if _ZIG_MARKER.search(stripped):
            return True
        idx -= 1
    return False


def _blank_zig_comments(src: str) -> str:
    """``src`` with every ``//`` comment body replaced by spaces.

    Length and line structure are preserved so offsets still map to line
    numbers. A ``//`` inside a string literal is not a comment, and a multiline
    string line (a ``\\\\`` prefix) is content from the ``\\\\`` on.
    """
    out: list[str] = []
    for line in src.split("\n"):
        if line.lstrip().startswith("\\\\"):
            out.append(line)
            continue
        in_str = False
        i = 0
        cut = len(line)
        while i < len(line):
            ch = line[i]
            if in_str:
                if ch == "\\":
                    i += 2
                    continue
                if ch == '"':
                    in_str = False
            elif ch == '"':
                in_str = True
            elif ch == "/" and line.startswith("//", i):
                cut = i
                break
            i += 1
        out.append(line[:cut] + " " * (len(line) - cut))
    return "\n".join(out)


def _zig_const_strings(src: str) -> dict[str, str]:
    """File-level ``const NAME = "..."`` (and ``"a" ++ "b"``) string values.

    A site whose body is a named constant — ``DEGRADED_BODY`` — is judged on
    what that constant holds, so naming the body does not hide it.
    """
    consts: dict[str, str] = {}
    for match in _ZIG_CONST.finditer(src):
        name, rhs = match.group(1), match.group(2).strip()
        pieces = [p.strip() for p in rhs.split("++")]
        if not all(
            p.startswith('"') and p.endswith('"') and len(p) >= 2 for p in pieces
        ):
            continue
        consts[name] = "".join(p[1:-1] for p in pieces)
    return consts


def _split_call_args(text: str, open_idx: int) -> list[str] | None:
    """The top-level arguments of the call whose ``(`` is at ``open_idx``."""
    args: list[str] = []
    depth = 0
    start = open_idx + 1
    i = open_idx
    in_str = False
    in_char = False
    while i < len(text):
        ch = text[i]
        if in_str:
            if ch == "\\":
                i += 2
                continue
            if ch == '"':
                in_str = False
        elif in_char:
            if ch == "\\":
                i += 2
                continue
            if ch == "'":
                in_char = False
        elif ch == '"':
            in_str = True
        elif ch == "'":
            in_char = True
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
            if depth == 0:
                args.append(text[start:i])
                return [a.strip() for a in args]
        elif ch == "," and depth == 1:
            args.append(text[start:i])
            start = i + 1
        i += 1
    return None


def _zig_literal_to_json(text: str) -> str:
    """Normalize one Zig string literal into the JSON document it emits.

    Single left-to-right pass, because `{d}}}` is a placeholder followed by one
    literal `}` and a naive pairwise replace of `}}` mis-splits it.
    """
    out: list[str] = []
    i = 0
    while i < len(text):
        if text.startswith("{{", i) or text.startswith("}}", i):
            # Escaped literal brace in a format string.
            out.append(text[i])
            i += 2
            continue
        if text[i] == "{":
            spec = _ZIG_FMT_SPEC.match(text, i)
            if spec is not None:
                out.append("0")
                i = spec.end()
                continue
        out.append(text[i])
        i += 1
    # `\"` inside a quoted Zig literal is just a quote in the emitted bytes.
    return "".join(out).replace('\\"', '"')


def _zig_body_literals(lines: list[str]) -> list[tuple[int, str]]:
    """Every string literal in a Zig source, as (line number, raw text).

    Covers both literal forms the tree uses: a run of `\\\\`-prefixed multiline
    string lines, and a plain quoted `"..."` literal.
    """
    found: list[tuple[int, str]] = []
    block_start = 0
    block: list[str] = []

    def flush() -> None:
        if block:
            found.append((block_start, "".join(block)))
            block.clear()

    for lineno, line in enumerate(lines, start=1):
        stripped = line.strip()
        if stripped.startswith("\\\\"):
            if not block:
                block_start = lineno
            block.append(stripped[2:])
            continue
        flush()
        for match in _ZIG_STRING.finditer(line):
            found.append((lineno, match.group(1)))
    flush()
    return found


def _judge_zig_body(raw: str) -> str:
    """Empty string when ``raw`` is the unified body, else what is wrong."""
    candidate = _zig_literal_to_json(raw).strip()
    if not candidate.startswith("{"):
        return f"non-JSON body {candidate[:60]!r}"
    try:
        body = json.loads(candidate)
    except ValueError:
        return f"unparseable error body {candidate[:60]!r}"
    if not isinstance(body, dict):
        return f"non-object body {candidate[:60]!r}"
    keys = set(body)
    if not keys <= _ALLOWED_KEYS:
        return f"body keys {sorted(keys)}"
    if "detail" not in keys:
        return f"body keys {sorted(keys)} (no detail)"
    if "status" not in keys:
        return f"body keys {sorted(keys)} (no status)"
    if not isinstance(body["detail"], str):
        return "detail is not a string"
    if not isinstance(body["status"], int):
        return "status is not an integer"
    return ""


def zig_error_sites(path: pathlib.Path) -> list[NativeErrorSite]:
    """Every native site that emits a status >= 400, judged.

    Two shapes are found: a call to a response writer whose status argument is
    an integer literal in [400, 599], and a hand-written ``HTTP/1.1 4xx`` status
    line in a string literal. A site whose status is computed at runtime cannot
    be judged from the source, and is recorded only when it goes through a
    dedicated error writer — which is what makes those correct.
    """
    src = path.read_text(encoding="utf-8")
    lines = src.splitlines()
    scan = _blank_zig_comments(src)
    consts = _zig_const_strings(scan)
    # The writers reachable by name, plus this file's own function-pointer
    # parameters — a call through one of those is a call to a writer.
    writers = {**_ZIG_WRITERS, **_zig_pointer_writers(scan)}
    call_pattern = _zig_call_pattern(writers)
    # Offset → line number, for a call found in the flat text.
    line_starts = [0]
    for line in scan.split("\n"):
        line_starts.append(line_starts[-1] + len(line) + 1)

    def lineno_of(offset: int) -> int:
        lo, hi = 0, len(line_starts) - 1
        while lo < hi - 1:
            mid = (lo + hi) // 2
            if line_starts[mid] <= offset:
                lo = mid
            else:
                hi = mid
        return lo + 1

    sites: list[NativeErrorSite] = []

    for match in call_pattern.finditer(scan):
        writer = match.group(1)
        args = _split_call_args(scan, match.end() - 1)
        if args is None:
            continue
        status_index, body_index, ct_index = writers[writer]
        if len(args) <= status_index:
            continue
        status_text = args[status_index]
        is_error_writer = body_index is None
        if not status_text.isdigit():
            # A computed status. Only a dedicated error writer can be trusted
            # with one, and that call IS the fix for the sites that used to
            # pass an empty body through the generic writer.
            if is_error_writer:
                sites.append(
                    NativeErrorSite(lineno_of(match.start()), 0, writer, "<built>", "")
                )
            continue
        status = int(status_text)
        if not (400 <= status <= 599):
            continue
        lineno = lineno_of(match.start())
        if is_error_writer:
            sites.append(NativeErrorSite(lineno, status, writer, "<built>", ""))
            continue
        if len(args) <= body_index:
            continue
        body_arg = args[body_index]
        if _has_zig_marker(lines, lineno):
            sites.append(NativeErrorSite(lineno, status, writer, body_arg, ""))
            continue
        if body_arg.startswith('"') and body_arg.endswith('"'):
            literal = body_arg[1:-1]
            verdict = "EMPTY body" if not literal else _judge_zig_body(literal)
        elif body_arg in consts:
            verdict = _judge_zig_body(consts[body_arg])
        else:
            verdict = f"body is not a literal or a known constant: {body_arg[:60]!r}"
        if not verdict and ct_index is not None and len(args) > ct_index:
            ct_arg = args[ct_index]
            ct = consts.get(ct_arg, ct_arg[1:-1] if ct_arg.startswith('"') else ct_arg)
            if ct != "application/json":
                verdict = f"content-type {ct!r}, want 'application/json'"
        sites.append(NativeErrorSite(lineno, status, writer, body_arg, verdict))

    for lineno, raw in _zig_body_literals(scan.splitlines()):
        found = _ZIG_STATUS_LINE.search(raw)
        if found is None:
            continue
        marked = _has_zig_marker(lines, lineno)
        sites.append(
            NativeErrorSite(
                lineno,
                int(found.group(1)),
                "status-line",
                raw[:60],
                ""
                if marked
                else "hand-written status line — route it through sendErrorResponse",
            )
        )

    return sites


def check_zig_file(path: pathlib.Path) -> list[tuple[int, str]]:
    """Flag native error sites that drift from the unified contract."""
    return [
        (site.lineno, f"{site.status} {site.verdict}")
        for site in zig_error_sites(path)
        if site.verdict
    ]


def main(argv: list[str]) -> int:
    roots = [pathlib.Path(p) for p in argv[1:]] or [
        pathlib.Path(p) for p in DEFAULT_ROOTS
    ]
    files: list[pathlib.Path] = []
    for root in roots:
        if root.is_dir():
            files.extend(sorted(tree_files(root, "*.py")))
            files.extend(sorted(tree_files(root, "*.zig")))
        elif root.suffix in {".py", ".zig"}:
            files.append(root)

    total = 0
    native_sites = 0
    for f in files:
        if f.suffix == ".zig":
            sites = zig_error_sites(f)
            native_sites += len(sites)
            found = [(s.lineno, f"{s.status} {s.verdict}") for s in sites if s.verdict]
        else:
            found = check_file(f)
        for lineno, text in found:
            print(
                f"{f}:{lineno}: bespoke error body — {text} (want {{'detail','status'}})"
            )
            total += 1

    if total:
        print(
            f"\nFAILED: {total} bespoke 4xx/5xx error body/ies.\n"
            "Return Response.error(status, detail) / raise HTTPException(status, detail)\n"
            "in Python, call sendErrorResponse() in the native server, OR annotate a\n"
            "deliberately-different contract with `error-contract: <why>`.",
            file=sys.stderr,
        )
        return 1
    print(
        f"OK: every 4xx/5xx error body in {len(files)} files uses the unified "
        f"contract ({native_sites} native sites judged)."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
