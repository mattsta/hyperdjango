"""The native response path fails closed, and never drops part of a response.

Two response paths unpack a handler's result tuple — the "enhanced" path used by
every ``HyperApp`` route, and the "fast" path used by argument-free and
positional-argument handlers. They used to disagree about what a malformed
result means: the fast path answered 500, while the enhanced path silently
substituted ``200``, an empty body, and ``application/json``. A handler bug
therefore shipped as a plausible-looking success.

The same fail-open reflex appeared at three more places on that path, all
covered here:

* a header block too large to serialize was sent as the handler's status and
  body with every extra header — ``Set-Cookie`` included — silently missing;
* the fast path never read the extra-header slot at all, so a handler dispatched
  through it shipped without its cookies and custom headers;
* the pre-rendered response cache stored only the body and replayed it under a
  hardcoded ``200 application/json``, so a cached ``404 text/html`` became a
  ``200 application/json`` on every request after the first.

Every degraded response now answers 500 with the framework's unified
``{"detail","status"}`` body and bumps ``hyperdjango_native_response_degraded_total``,
which is the only remaining signal that the degradation happened at all.

Drives the live Zig HTTP server over raw sockets, so it requires the rebuilt
extension (``uv run hyper-build``).

# hyper-test: e2e
"""

import json
import os
import socket
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import TEST_PORTS, AppRunner  # noqa: E402

from hyperdjango import HyperApp, Response  # noqa: E402
from hyperdjango import _hyperdjango_native as native  # noqa: E402
from hyperdjango.testkit.reads import field, parse_json_object  # noqa: E402

PORT = TEST_PORTS["native_response_contract"]

DEGRADED_METRIC = "hyperdjango_native_response_degraded_total"

# ── App under test ───────────────────────────────────────────────────────────
app = HyperApp(title="native-response-contract-fixture")


@app.get("/ok")
async def ok(request):
    return Response.text("ok-body")


@app.get("/cookie")
async def cookie(request):
    """A normal enhanced-path response that carries a Set-Cookie."""
    resp = Response.text("cookie-body")
    resp.set_cookie("sess", "abc123", httponly=True)
    return resp


@app.get("/many-headers")
async def many_headers(request):
    """A header block far past the 4 KiB stack buffer the native path prefers.

    The heap fallback must carry every one of these; the previous fallback
    dropped the whole block and still answered 200.
    """
    resp = Response.text("big-headers-body")
    for i in range(120):
        resp.headers[f"X-Pad-{i:03d}"] = "p" * 60
    resp.headers["X-Sentinel"] = "survived"
    resp.set_cookie("bigsess", "zzz999")
    return resp


@app.get("/metrics-native")
async def metrics_native(request):
    """Prometheus exposition of the shared native metric registry."""
    return Response(
        body=native._metric_registry_write_prometheus(),
        status=200,
        headers={"content-type": "text/plain; version=0.0.4"},
    )


# ── Raw native routes: results the HyperApp wrapper could never produce ──────
# Registered directly against the native server from a startup hook (which runs
# before the server begins accepting) so the unpacker sees them verbatim.


def _short_tuple(*_args):
    return (200, "text/plain")


def _no_status(*_args):
    return ("not-an-int", "text/plain", b"body", None)


def _status_too_high(*_args):
    return (999, "text/plain", b"body", None)


def _status_too_low(*_args):
    return (42, "text/plain", b"body", None)


def _not_a_tuple(*_args):
    return {"status": 200}


def _bad_body(*_args):
    return (200, "text/plain", 12345, None)


def _raw_ok(*_args):
    return (200, "text/plain", b"raw-ok-body", None)


def _fast_short_tuple():
    return (200, "text/plain")


def _fast_not_found():
    """A fast-path response whose status and content type are NOT the defaults."""
    return (404, "text/html", b"<b>nope</b>", None)


def _fast_needs_param(n):
    """A positional fast-path handler whose only parameter has no default."""
    return (200, "text/plain", f"n={n}".encode(), None)


def _fast_with_headers():
    return (
        200,
        "text/plain",
        b"fast-headers-body",
        "\r\nX-Fast-Sentinel: survived\r\nset-cookie: fastsess=qqq; Path=/",
    )


@app.on_startup
def _register_raw_routes():
    native._server_add_route("GET", "/raw/short-tuple", _short_tuple)
    native._server_add_route("GET", "/raw/no-status", _no_status)
    native._server_add_route("GET", "/raw/status-too-high", _status_too_high)
    native._server_add_route("GET", "/raw/status-too-low", _status_too_low)
    native._server_add_route("GET", "/raw/not-a-tuple", _not_a_tuple)
    native._server_add_route("GET", "/raw/bad-body", _bad_body)
    native._server_add_route("GET", "/raw/ok", _raw_ok)

    # Fast (no-args) dispatch tag, plus the pre-rendered response cache so a
    # second request to the same key is served from the cached bytes.
    native._server_add_route_fast(
        "GET",
        "/fast/short-tuple",
        _fast_short_tuple,
        "simple_sync_noargs",
        "",
        _fast_short_tuple,
    )
    native._server_add_route_fast(
        "GET",
        "/fast/not-found",
        _fast_not_found,
        "simple_sync_noargs",
        "",
        _fast_not_found,
    )
    native._server_add_route_fast(
        "GET",
        "/fast/headers",
        _fast_with_headers,
        "simple_sync_noargs",
        "",
        _fast_with_headers,
    )
    # Positional fast dispatch with one required (no-default) parameter, so a
    # request that omits it exercises the missing-parameter rejection.
    native._server_add_route_fast(
        "GET",
        "/fast/needs-param",
        _fast_needs_param,
        "simple_sync",
        "n:int",
        _fast_needs_param,
    )
    native._server_enable_response_cache()


# ── Harness ──────────────────────────────────────────────────────────────────
PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}" + (f" ({detail})" if detail else ""))
    else:
        FAIL += 1
        print(f"  FAIL  {name}: {detail}")


def raw_get(host, port, path, timeout=10.0):
    """Send one GET over a fresh socket and return the complete raw response."""
    req = (
        f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nConnection: close\r\n\r\n"
    ).encode()
    with socket.create_connection((host, port), timeout=timeout) as s:
        s.settimeout(timeout)
        s.sendall(req)
        chunks = []
        while True:
            try:
                b = s.recv(65536)
            except TimeoutError:
                break
            if not b:
                break
            chunks.append(b)
    return b"".join(chunks)


def split_response(raw: bytes) -> tuple[int, dict[str, list[str]], bytes]:
    """Split raw wire bytes into (status, headers-with-repeats, body)."""
    head, _, body = raw.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    status = int(lines[0].split(" ")[1]) if len(lines[0].split(" ")) > 1 else 0
    headers: dict[str, list[str]] = {}
    for line in lines[1:]:
        if ":" not in line:
            continue
        k, _, v = line.partition(":")
        headers.setdefault(k.strip().lower(), []).append(v.strip())
    return status, headers, body


def metric_value(host, port, name: str) -> float:
    raw = raw_get(host, port, "/metrics-native")
    _status, _headers, body = split_response(raw)
    for line in body.decode("utf-8", "replace").splitlines():
        if line.startswith("#"):
            continue
        parts = line.split(" ")
        if parts and parts[0] == name:
            return float(parts[-1])
    return 0.0


# ── Checks ───────────────────────────────────────────────────────────────────

DEGRADING_PATHS = (
    ("/raw/short-tuple", "result tuple shorter than (status, content_type, body)"),
    ("/raw/no-status", "status slot is not an int"),
    ("/raw/status-too-high", "status above the HTTP range"),
    ("/raw/status-too-low", "status below the HTTP range"),
    ("/raw/bad-body", "body slot is neither bytes nor str"),
)

UNIFIED_500 = {"detail": "Internal Server Error", "status": 500}


def run(host, port):
    # --- baseline sanity: the normal paths still work -----------------------
    status, headers, body = split_response(raw_get(host, port, "/ok"))
    check("normal route still answers 200", status == 200, f"status={status}")
    check("normal route body intact", body == b"ok-body", repr(body[:64]))

    status, headers, body = split_response(raw_get(host, port, "/raw/ok"))
    check("well-formed raw tuple answers 200", status == 200, f"status={status}")
    check("well-formed raw tuple body intact", body == b"raw-ok-body", repr(body[:64]))

    # --- enhanced path fails closed -----------------------------------------
    before = metric_value(host, port, DEGRADED_METRIC)
    for path, why in DEGRADING_PATHS:
        status, _headers, body = split_response(raw_get(host, port, path))
        check(f"500 when {why}", status == 500, f"{path} -> {status}")
        try:
            parsed = json.loads(body)
        except ValueError:
            parsed = None
        check(
            f"unified error body when {why}",
            parsed == UNIFIED_500,
            f"{path} -> {body[:120]!r}",
        )
    after = metric_value(host, port, DEGRADED_METRIC)
    check(
        "degraded counter tracks every degraded response",
        after - before >= len(DEGRADING_PATHS),
        f"{before} -> {after}",
    )

    # A non-tuple result was already a 500; assert it stays one.
    status, _headers, _body = split_response(raw_get(host, port, "/raw/not-a-tuple"))
    check("500 when the result is not a tuple", status == 500, f"status={status}")

    # --- extra headers survive, on both the small and the oversized block ----
    status, headers, body = split_response(raw_get(host, port, "/cookie"))
    check("cookie response answers 200", status == 200, f"status={status}")
    check(
        "Set-Cookie present on the wire",
        any("sess=abc123" in v for v in headers.get("set-cookie", [])),
        str(headers.get("set-cookie")),
    )

    status, headers, body = split_response(raw_get(host, port, "/many-headers"))
    check("oversized header block still answers 200", status == 200, f"status={status}")
    check(
        "oversized header block is not dropped",
        headers.get("x-sentinel") == ["survived"],
        f"x-sentinel={headers.get('x-sentinel')}",
    )
    check(
        "Set-Cookie survives an oversized header block",
        any("bigsess=zzz999" in v for v in headers.get("set-cookie", [])),
        str(headers.get("set-cookie")),
    )
    check(
        "every padded header survives",
        sum(1 for k in headers if k.startswith("x-pad-")) == 120,
        f"{sum(1 for k in headers if k.startswith('x-pad-'))} of 120",
    )
    check("oversized-header body intact", body == b"big-headers-body", repr(body[:64]))

    # --- fast path: fails closed, and carries its extra headers -------------
    status, _headers, body = split_response(raw_get(host, port, "/fast/short-tuple"))
    check("fast path 500s on a short tuple", status == 500, f"status={status}")
    # Repeat: a degraded response must never be cached and replayed as one.
    status, _headers, _body = split_response(raw_get(host, port, "/fast/short-tuple"))
    check("fast path 500 is stable on repeat", status == 500, f"status={status}")

    status, headers, body = split_response(raw_get(host, port, "/fast/headers"))
    check("fast path answers 200 with headers", status == 200, f"status={status}")
    check(
        "fast path emits its extra headers",
        headers.get("x-fast-sentinel") == ["survived"],
        f"x-fast-sentinel={headers.get('x-fast-sentinel')}",
    )
    check(
        "fast path emits its Set-Cookie",
        any("fastsess=qqq" in v for v in headers.get("set-cookie", [])),
        str(headers.get("set-cookie")),
    )
    check("fast path body intact", body == b"fast-headers-body", repr(body[:64]))

    # --- a request the server understood and refused answers 400 ------------
    # The framework has one status for that whole class. A route parameter with
    # no default and no value in the path or query is exactly that case, so it
    # must read 400 with the unified body — not the 422 it used to answer,
    # which made the status depend on which layer turned the request away.
    status, _headers, body = split_response(raw_get(host, port, "/fast/needs-param"))
    check("missing required param answers 400", status == 400, f"status={status}")
    parsed = parse_json_object(body.decode("utf-8"))
    check(
        "missing required param uses the unified error body",
        field(parsed, "status", int) == 400 and "detail" in parsed,
        repr(body[:120]),
    )
    status, _headers, body = split_response(
        raw_get(host, port, "/fast/needs-param?n=7")
    )
    check(
        "the same route answers 200 once the param is supplied",
        status == 200,
        f"status={status}",
    )
    check("supplied param reaches the handler", body == b"n=7", repr(body[:64]))

    # A per-response header block must never be replayed from the cache.
    status2, headers2, _body2 = split_response(raw_get(host, port, "/fast/headers"))
    check(
        "fast path keeps its headers on repeat",
        status2 == 200 and headers2.get("x-fast-sentinel") == ["survived"],
        f"status={status2} x-fast-sentinel={headers2.get('x-fast-sentinel')}",
    )

    # --- the response cache replays the WHOLE response, not just the body ---
    first = split_response(raw_get(host, port, "/fast/not-found"))
    second = split_response(raw_get(host, port, "/fast/not-found"))
    check(
        "cache miss keeps the handler's status", first[0] == 404, f"status={first[0]}"
    )
    check(
        "cache miss keeps the handler's content type",
        first[1].get("content-type") == ["text/html"],
        str(first[1].get("content-type")),
    )
    check(
        "cache HIT keeps the handler's status", second[0] == 404, f"status={second[0]}"
    )
    check(
        "cache HIT keeps the handler's content type",
        second[1].get("content-type") == ["text/html"],
        str(second[1].get("content-type")),
    )
    check("cache HIT keeps the body", second[2] == b"<b>nope</b>", repr(second[2][:64]))
    check("cache HIT matches the miss byte for byte", first[2] == second[2])


def main():
    print("=" * 70)
    print("Native response contract (fail-closed, headers never silently dropped)")
    print("=" * 70)

    scripts_dir = str(Path(__file__).resolve().parent)
    existing = os.environ.get("PYTHONPATH", "")
    pythonpath = scripts_dir + (os.pathsep + existing if existing else "")

    with AppRunner(
        "test_native_response_contract:app",
        port=PORT,
        # The degraded-response counter is a native server metric, and the
        # native metrics register only when telemetry is on — so a run that
        # means to assert on the counter has to ask for telemetry.
        env={"PYTHONPATH": pythonpath, "HYPER_TELEMETRY_ENABLED": "1"},
    ) as r:
        time.sleep(0.1)
        run(r.host, r.port)

    print(f"\nResults: {PASS} passed, {FAIL} failed")
    return FAIL == 0


if __name__ == "__main__":
    sys.exit(0 if main() else 1)
