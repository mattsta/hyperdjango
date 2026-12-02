"""Validation gate: every 4xx/5xx error body uses the unified contract.

Fails if any Response.json/JsonResponse call in hyperdjango/ or services/ builds
a bespoke 4xx/5xx error body instead of the unified {"detail","status"}(+"errors")
shape. See scripts/check_error_contract.py for the rule. Prevents the error-shape
drift (an {"error":...} key / a missing status field) this codebase kept
re-introducing.

Three scope failures this file exists to close, all of which let the contract
drift while the gate stayed green:

The Python half was judged by CONSTRUCTOR NAME. Only Response.json/JsonResponse
calls were looked at, so a 4xx built through Response(...)/Response.text/
Response.html — which cannot carry the unified body at all — was not a
violation, it was invisible. Response.file answered a missing file with
text/plain prose and an unsatisfiable Range with an empty typed body, both in
this gate's own scope, while it reported zero. Those constructions are judged
by SITE now, opt-out with an `# error-contract:` marker, exactly as the native
half is.

The native half was judged by LITERAL, not by site. The Zig HTTP server writes
error bodies before any Python code runs, so its shape is the first one a client
sees — but the gate only looked at string literals that already carried a
"detail" key, so a text/plain body, or a response with no body at all, was not a
violation; it was invisible. Twenty-two of fifty native sites were off-contract,
including every rung of the documented WebSocket pre-upgrade status ladder, and
the gate reported zero. The scan now enumerates SITES — every call to a native
response writer with a literal 4xx/5xx status, and every hand-written
"HTTP/1.1 4xx" status line — and the site count is asserted below, so a parser
change that stops finding sites fails instead of passing vacuously.

services/ was outside the gate entirely, with 52 bespoke bodies across 17
services, and a shipped service is where the error contract is most visible. It
is in scope now.

The gate covers the STATUS as well as the shape. HyperDjango answers one status
per thing-the-client-must-do: 401 authenticate, 403 obtain permission, 404
address another resource, 405 use another method, 409 resolve the conflict, 429
wait — and **400 for every request whose content the server understood and
refused**, whether it failed to parse, violated a schema, or was rejected field
by field by a serializer. The `errors` map names which part to change; 422 is
not used, because it asks a client for nothing 400 does not.
"""

import pathlib
import sys
from collections.abc import Callable

_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "scripts"))
import check_error_contract as gate  # noqa: E402
from _treescan import shipped  # noqa: E402

_Checker = Callable[[pathlib.Path], list[tuple[int, str]]]

# Every native site the scan must keep finding. The floor is what the tree holds
# today, less a margin: it exists so a regex or parser change that silently
# stops matching call sites fails LOUDLY instead of reporting a clean file it
# never actually read.
_MIN_NATIVE_SITES = 45

# The same floor for the native auto-CRUD responder, which reaches its writers
# through function pointers rather than by name and so was outside the scan
# entirely until it learned to follow them.
_MIN_DB_ROUTE_SITES = 15


def _violations_in(root: pathlib.Path, suffix: str, checker: _Checker) -> list[str]:
    out: list[str] = []
    for f in sorted(shipped(root, f"*{suffix}")):
        for lineno, text in checker(f):
            out.append(f"{f.relative_to(_ROOT)}:{lineno}: {text}")
    return out


def _all_violations() -> list[str]:
    return (
        _violations_in(_ROOT / "hyperdjango", ".py", gate.check_file)
        + _violations_in(_ROOT / "services", ".py", gate.check_file)
        + _violations_in(_ROOT / "zig" / "src", ".zig", gate.check_zig_file)
    )


def test_no_bespoke_error_bodies():
    violations = _all_violations()
    assert not violations, (
        f"{len(violations)} bespoke 4xx/5xx error body/ies. Return "
        "Response.error(status, detail) / raise HTTPException(...) in Python, call "
        "sendErrorResponse() in the native server, or annotate "
        "`error-contract: <why>`:\n" + "\n".join(violations[:50])
    )


def test_services_are_in_the_default_scope():
    """services/ must stay in DEFAULT_ROOTS.

    The 52 bodies found there accumulated because the directory was outside
    every gate in the tree. Pinning the root is cheaper than rediscovering that.
    """
    assert "services" in gate.DEFAULT_ROOTS, gate.DEFAULT_ROOTS


def test_every_native_error_site_is_found_and_judged():
    """The Zig scan must SEE the sites, not silently find none.

    This is the anti-vacuity assertion the old one was not: that one pinned
    only that SOME detail-bearing bodies existed somewhere in server.zig, which
    cannot distinguish "the file conforms" from "most sites conform and the
    gate is blind to the rest".
    """
    server = _ROOT / "zig" / "src" / "server.zig"
    sites = gate.zig_error_sites(server)
    assert len(sites) >= _MIN_NATIVE_SITES, (
        f"only {len(sites)} native error sites found in server.zig — the scan "
        "has stopped seeing call sites and would pass vacuously"
    )
    # Every rung of the documented WebSocket pre-upgrade ladder, plus the
    # statuses the static-file and Django-bridge paths answer with.
    statuses = {site.status for site in sites}
    for expected in (400, 404, 405, 416, 426, 431, 500, 503):
        assert expected in statuses, (
            f"no native site emits {expected} any more — the ladder moved or the "
            f"scan lost it (found {sorted(statuses)})"
        )
    assert all(site.verdict == "" for site in sites), [
        (s.lineno, s.status, s.verdict) for s in sites if s.verdict
    ]


def test_the_native_auto_crud_responder_is_in_scope():
    """db.zig answers requests Python never sees, and was invisible to the scan.

    ``handleDbRoute`` is handed its response and error writers as function
    POINTERS, because the caller splices per-request CORS headers the responder
    knows nothing about. A scan that enumerates writers by NAME walked past
    every one of those calls, so the one path in the server that answers a
    request without entering Python was also the one path whose errors —
    ``{"error": "Not found"}``, ``{"error": "Query failed"}`` — nothing judged.
    """
    db = _ROOT / "zig" / "src" / "db.zig"
    sites = gate.zig_error_sites(db)
    assert len(sites) >= _MIN_DB_ROUTE_SITES, (
        f"only {len(sites)} native error sites found in db.zig — the scan has "
        "stopped following writers passed as function pointers"
    )
    statuses = {site.status for site in sites}
    for expected in (400, 404, 500, 503):
        assert expected in statuses, (
            f"no auto-CRUD site emits {expected} any more (found {sorted(statuses)})"
        )
    assert all(site.verdict == "" for site in sites), [
        (s.lineno, s.status, s.verdict) for s in sites if s.verdict
    ]


def test_gate_follows_a_writer_passed_as_a_function_pointer(tmp_path):
    """A bespoke body written through a pointer is still a bespoke body.

    Both spellings a responder uses: the pointer type written out at the
    parameter, and a named alias declared for it.
    """
    src = tmp_path / "ptr.zig"
    src.write_text(
        "fn respond(\n"
        "    stream: py.NetStream,\n"
        "    sendResponseFn: *const fn (py.NetStream, u16, []const u8, []const u8)"
        " void,\n"
        ") void {\n"
        '    sendResponseFn(stream, 404, "application/json",'
        ' "{\\"error\\": \\"Not found\\"}");\n'
        "}\n",
        encoding="utf-8",
    )
    violations = gate.check_zig_file(src)
    assert violations, "a bespoke body written through a fn pointer must be flagged"
    assert violations[0][1].startswith("404")

    src.write_text(
        "pub const ErrorWriter = *const fn (py.NetStream, u16, []const u8) void;\n"
        "fn respond(stream: py.NetStream, sendErrorFn: ErrorWriter) void {\n"
        '    sendErrorFn(stream, 503, "Database connection unavailable");\n'
        "}\n",
        encoding="utf-8",
    )
    assert gate.check_zig_file(src) == [], (
        "a call through a dedicated error writer builds the unified body itself"
    )
    assert [s.status for s in gate.zig_error_sites(src)] == [503], (
        "...and it must still be COUNTED as a site, or the scan passes vacuously"
    )


def test_gate_catches_a_planted_text_plain_native_error(tmp_path):
    """The exact shape the old gate could not see: a 4xx with a prose body."""
    src = tmp_path / "plain.zig"
    src.write_text(
        "fn serve() void {\n"
        '    sendResponse(stream, 404, "text/plain", "File not found");\n'
        "}\n",
        encoding="utf-8",
    )
    violations = gate.check_zig_file(src)
    assert violations, "a text/plain 404 body must be flagged"
    assert violations[0][1].startswith("404")


def test_gate_catches_a_planted_bodiless_native_error(tmp_path):
    """The other shape it could not see: a status with no body at all."""
    src = tmp_path / "empty.zig"
    src.write_text(
        'fn deny() void {\n    sendResponse(stream, 503, "", "");\n}\n',
        encoding="utf-8",
    )
    violations = gate.check_zig_file(src)
    assert violations, "a 503 with no body must be flagged"
    assert "EMPTY body" in violations[0][1]


def test_gate_catches_a_planted_hand_written_status_line(tmp_path):
    """A status written straight onto the socket bypasses every writer."""
    src = tmp_path / "raw.zig"
    src.write_text(
        "fn upgrade() void {\n"
        '    stream.writeAll("HTTP/1.1 426 Upgrade Required\\r\\n\\r\\n") catch {};\n'
        "}\n",
        encoding="utf-8",
    )
    violations = gate.check_zig_file(src)
    assert violations, "a hand-written 426 status line must be flagged"
    assert violations[0][1].startswith("426")


def test_gate_catches_a_planted_wrong_content_type(tmp_path):
    """A conforming JSON body served as text/plain is still unparseable."""
    src = tmp_path / "ct.zig"
    src.write_text(
        "fn serve() void {\n"
        '    sendResponse(stream, 400, "text/plain", "{\\"detail\\":\\"Bad Request\\",\\"status\\":400}");\n'
        "}\n",
        encoding="utf-8",
    )
    violations = gate.check_zig_file(src)
    assert violations, "an application/json body served as text/plain must be flagged"
    assert "content-type" in violations[0][1]


def test_gate_catches_a_planted_bespoke_service_body(tmp_path):
    """The services/ half, on the shape that was there 31 times."""
    src = tmp_path / "svc.py"
    src.write_text(
        "def handler(request):\n"
        '    return Response.json({"error": "Page not found"}, status=404)\n',
        encoding="utf-8",
    )
    violations = gate.check_file(src)
    assert violations, "an {'error': ...} 404 body must be flagged"
    assert "error" in violations[0][1]


def test_a_native_site_can_opt_out_with_a_marker(tmp_path):
    """The escape hatch has to actually work, in the Zig comment spelling.

    ``_slop_markers.has_marker`` requires a literal ``#``, so a
    ``// error-contract:`` marker never matched it — the native half of the
    gate shipped an opt-out nobody could use, and a rule with an unusable
    escape hatch gets worked around instead of annotated.
    """
    src = tmp_path / "marked.zig"
    src.write_text(
        "fn serve() void {\n"
        "    // error-contract: RFC 7807 problem+json is what this endpoint promises.\n"
        '    sendResponse(stream, 404, "application/problem+json", "{\\"type\\":\\"x\\"}");\n'
        "}\n",
        encoding="utf-8",
    )
    assert gate.check_zig_file(src) == []
    # ...and a bare marker with no reason does not launder anything.
    src.write_text(
        "fn serve() void {\n"
        "    // error-contract\n"
        '    sendResponse(stream, 404, "application/problem+json", "{\\"type\\":\\"x\\"}");\n'
        "}\n",
        encoding="utf-8",
    )
    assert gate.check_zig_file(src), "a marker with no reason must not silence the gate"


def test_a_marker_in_a_detached_comment_does_not_vouch(tmp_path):
    """The window is the site's line plus the unbroken comment block above it."""
    src = tmp_path / "detached.zig"
    src.write_text(
        "fn serve() void {\n"
        "    // error-contract: this vouches for the line below IT, not past a gap.\n"
        "\n"
        '    sendResponse(stream, 404, "text/plain", "File not found");\n'
        "}\n",
        encoding="utf-8",
    )
    assert gate.check_zig_file(src), "a detached marker must not silence the gate"


def test_zig_normalizer_handles_format_braces():
    """`{d}}}` is a placeholder plus one literal brace, not two brace pairs."""
    raw = '{{"detail":"Validation failed","status":{d},"errors":{{"{s}":["{s}"]}}}}'
    assert (
        gate._zig_literal_to_json(raw)
        == '{"detail":"Validation failed","status":0,"errors":{"0":["0"]}}'
    )
    # A plain quoted body carries escaped quotes and no placeholders.
    assert (
        gate._zig_literal_to_json('{\\"detail\\":\\"Not Found\\",\\"status\\":404}')
        == '{"detail":"Not Found","status":404}'
    )


def test_zig_comment_blanking_does_not_eat_strings():
    """A `//` inside a string literal is not a comment.

    Getting this wrong in either direction is silently expensive: eating a
    string truncates a call the scan then cannot parse, and failing to blank a
    comment lets prose that mentions sendResponse register as a site.
    """
    src = 'const url = "http://x/y"; // comment with sendResponse(a, 404, "b", "c")\n'
    blanked = gate._blank_zig_comments(src)
    assert '"http://x/y"' in blanked
    assert "sendResponse" not in blanked
    assert len(blanked) == len(src)


def test_native_validator_answers_with_its_python_twins_statuses():
    """The pre-GIL body validator is the Python pre-view validator, in Zig.

    Rejecting the same request with a different status depending on which of
    the two ran is drift, so both statuses are pinned here against the Python
    middleware that owns the same job.
    """
    middleware = (_ROOT / "hyperdjango" / "middleware" / "validation.py").read_text(
        encoding="utf-8"
    )
    assert '"detail": "Invalid JSON body", "status": 400' in middleware
    assert '"detail": "Validation error", "status": 400' in middleware

    native = (_ROOT / "zig" / "src" / "dhi_validator.zig").read_text(encoding="utf-8")
    assert "pub const INVALID_STATUS: u16 = 400;" in native
    assert '"detail":"Validation error","status":{d}' in native
    # A body the native parser cannot read is passed to Python, whose JSON
    # reader accepts more (NaN, a repeated key) and answers its own 400 for
    # what neither can read — so the native layer has no malformed answer of
    # its own to drift.
    assert "Invalid JSON body" not in native
    assert 'catch return .{ .ok = "" }' in native


def test_one_status_for_a_rejected_request_body():
    """A request the server understood and refused is a 400, from every layer.

    The rule (stated in hyperdjango/exceptions.py): a status says what the
    client must do differently. 401 authenticate, 403 get permission, 404
    address something else, 405 use another method, 409 resolve state, 429
    wait — and 400 for everything that asks only "send different content". A
    body that would not parse, a body that parsed and violated a schema, and a
    serializer that rejected a field all ask for that one thing, so they answer
    with one status and let the `errors` map say which part to change.

    This existed as two conventions: the pre-view middleware and the native
    pre-GIL validator answered 422 while REST's ValidationError answered 400,
    so the code a client saw depended on which layer rejected the request
    first — and the exception registry disagreed with ITSELF, mapping a
    single-field ValidationError to 400 and the plural ValidationErrors to 422.
    Each layer is pinned below so neither can drift back.
    """
    from hyperdjango import rest
    from hyperdjango.exceptions import _EXC_STATUS
    from hyperdjango.validation.core.validator import ValidationError, ValidationErrors

    # The REST surface — the status every viewset, serializer and @action uses.
    assert rest.ValidationError.default_status_code == 400
    assert rest.APIException.default_status_code == 400

    # The validation engine's exceptions, however many fields failed.
    assert _EXC_STATUS[ValidationError][0] == 400
    assert _EXC_STATUS[ValidationErrors][0] == 400, (
        "the plural of a validation failure is the same failure"
    )

    # Nothing in the validation path may answer 422 again.
    for rel in (
        "hyperdjango/middleware/validation.py",
        "hyperdjango/validation/core/validator.py",
        "zig/src/dhi_validator.zig",
    ):
        text = (_ROOT / rel).read_text(encoding="utf-8")
        assert "422" not in text, f"{rel} reintroduced a 422 validation status"


def test_the_status_list_is_the_one_the_openapi_generator_reads():
    """The published contract and the enforced one come from one list.

    The Error component is referenced by every error response the generator
    emits, and the set of statuses it was emitted for used to be a separate,
    shorter hand-written rule inside openapi.py — 400 and 404, while the code
    answered seven. Both read exceptions.ERROR_STATUSES now.

    406 and 415 are in the list because REST content negotiation and REST body
    parsing answer them on routes the document describes, and each asks the
    client for something specific — another Accept, another Content-Type —
    which it can only do if the operation names the status.
    """
    from hyperdjango.exceptions import ERROR_STATUSES

    assert set(ERROR_STATUSES) == {400, 401, 403, 404, 405, 406, 409, 415, 429}
    assert all(desc.strip() for desc in ERROR_STATUSES.values())

    openapi = (_ROOT / "hyperdjango" / "openapi.py").read_text(encoding="utf-8")
    assert "from hyperdjango.exceptions import ERROR_STATUSES" in openapi, (
        "openapi.py must read the statuses from the one list, not restate them"
    )
    assert "ERROR_STATUSES[status]" in openapi
