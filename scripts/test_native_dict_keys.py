"""Native code keys dicts by interned, pinned names, never by a C string.

# hyper-test: e2e

Run: uv run hyper-test native_dict_keys

What was wrong
--------------
``PyDict_SetItemString`` builds a ``str`` from the C literal and INTERNS it on
every call, and interning takes the interpreter's one intern lock;
``PyDict_GetItemString`` builds, hashes and frees a new ``str`` per call. Native
code keyed dicts that way on per-request and per-value paths: the fast body
dispatch set its three handler keyword arguments (``path_params``,
``query_string``, ``body``) per request, the span drain set a dozen keys per
drained span and every attribute key besides, and the template engine read
``loop.cycle``'s ``index0``, ``loop.changed``'s ``_changed_prev``,
``previtem``'s ``_prev``, a recursive loop's ``__call__``, the ``sum``/``min``/
``max`` builtins, and every item's attribute for ``groupby``, ``selectattr``,
``sort(attribute=)`` and a member read off a dict that a filter returned. The
native response builder (``_rv_*``) keyed its state dict the same way.

The span drain had a correctness defect on the same line: it copied each
attribute key into a NUL-terminated buffer and handed it to
``PyDict_SetItemString``, which reads a C string — so a key holding a NUL byte
was stored cut short at the NUL, under a DIFFERENT name.

The fix: every constant key is an entry of ``zig/src/names.zig`` (interned and
pinned at module exec) used with ``PyDict_SetItem``/``PyDict_GetItem``; a
runtime key in the template engine goes through its per-thread name cache
(``dictGetName``); a span attribute key is built from its own length; the
snapshot dicts a stats call builds on demand use ``py.dictSetCStr``, which
builds its key un-interned. ``tests/test_native_attr_names_gate.py`` now refuses
a string-keyed dict call anywhere under ``zig/src`` without an ``attr-name:
once:`` annotation.

What this proves
----------------
What each rewritten site hands back, since a key looked up or stored under the
wrong object is a silent miss rather than an error. The fast body dispatch
delivers ``path_params``, ``query_string`` and ``body`` to the handler
over the wire, and omits the two optional ones when the request has none. A
span attribute whose key holds a NUL byte drains under its whole key, and a
drained span carries exactly the OpenTelemetry keys it always did. The loop
helpers, ``sum``/``min``/``max``, ``groupby``, ``selectattr``, ``sort(attribute=)``,
a recursive loop and a member of a filter's result render exactly what Jinja2
renders for the same template and context — including attribute names longer
than the name cache's 32-byte inline copy and names that are not ASCII. The
``_rv_*`` builder's state dict has its keys and values, and a header set under
a non-ASCII name reads back. The stats snapshots keep their keys.

Measured peak RSS: one small fixture server and a handful of renders; well
under 100 MB.
"""

import json
import os
import socket
import sys
import time
from pathlib import Path

import jinja2

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import TEST_PORTS, AppRunner  # noqa: E402

from hyperdjango import HyperApp, Response  # noqa: E402
from hyperdjango import _hyperdjango_native as native  # noqa: E402
from hyperdjango.telemetry import (  # noqa: E402
    AlwaysSample,
    InMemorySink,
    TelemetryMiddleware,
    Tracer,
    disable,
    enable,
)
from hyperdjango.templating import TemplateEngine  # noqa: E402
from hyperdjango.testkit import check, finish, run_main  # noqa: E402

PORT = TEST_PORTS["native_dict_keys"]

app = HyperApp(title="native-dict-keys-fixture")


@app.get("/plain")
async def plain(request):
    return Response.text("plain-ok")


def _echo_kwargs(**kwargs):
    """Fast body-dispatch handler: answers with the keyword arguments it got.

    ``bytes`` are not JSON, so the body goes back as its latin-1 text; the
    type of every value goes back beside it.
    """
    shown = {
        name: (value.decode("latin-1") if isinstance(value, bytes) else value)
        for name, value in kwargs.items()
    }
    kinds = {name: type(value).__name__ for name, value in kwargs.items()}
    payload = json.dumps({"kwargs": shown, "kinds": kinds}, sort_keys=True)
    return (200, "application/json", payload.encode(), None)


@app.on_startup
def _register_fast_routes():
    native._server_add_route_fast(
        "POST",
        "/echo/{item_id}",
        _echo_kwargs,
        "body_sync",
        "item_id:int",
        _echo_kwargs,
    )


def raw_request(host: str, port: int, wire: bytes, timeout: float = 10.0) -> bytes:
    with socket.create_connection((host, port), timeout=timeout) as s:
        s.settimeout(timeout)
        s.sendall(wire)
        chunks: list[bytes] = []
        while True:
            try:
                b = s.recv(65536)
            except TimeoutError, OSError:
                break
            if not b:
                break
            chunks.append(b)
        return b"".join(chunks)


def post(host: str, port: int, target: str, body: bytes) -> dict[str, dict[str, str]]:
    wire = (
        f"POST {target} HTTP/1.1\r\nHost: {host}:{port}\r\n"
        f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n"
    ).encode("latin-1") + body
    raw = raw_request(host, port, wire)
    return json.loads(raw.partition(b"\r\n\r\n")[2])


# ── fast body dispatch ───────────────────────────────────────────────────────


def check_body_dispatch(host: str, port: int) -> None:
    got = post(host, port, "/echo/7?x=1&y=two", b"payload-bytes")
    check(
        "body dispatch: path_params, query_string and body arrive by name",
        got["kwargs"]
        == {
            "path_params": {"item_id": "7"},
            "query_string": "x=1&y=two",
            "body": "payload-bytes",
        },
        str(got),
    )
    check(
        "body dispatch: path_params is a dict, the body bytes",
        got["kinds"] == {"path_params": "dict", "query_string": "str", "body": "bytes"},
        str(got["kinds"]),
    )
    bare = post(host, port, "/echo/8", b"")
    check(
        "body dispatch: no query and no body pass path_params alone",
        bare["kwargs"] == {"path_params": {"item_id": "8"}},
        str(bare),
    )


# ── span drain ───────────────────────────────────────────────────────────────


def _drain_one(set_attrs) -> dict[str, object]:
    sink = InMemorySink()
    tracer = Tracer("dict-keys", sampler=AlwaysSample())
    mw = TelemetryMiddleware(tracer=tracer, sinks=[sink], drain_interval_seconds=600.0)
    with tracer.start_span("keyed") as span:
        set_attrs(span)
    mw.drain_now()
    mw.shutdown()
    return sink.spans[0] if sink.spans else {}


def check_span_drain() -> None:
    enable()
    try:

        def attrs(span) -> None:
            span.set_attr_str("http.method", "GET")
            span.set_attr_str("a\x00b", "nul-in-key")
            span.set_attr_str("grüße", "non-ascii-key")

        drained = _drain_one(attrs)
    finally:
        disable()
    check(
        "span drain: a key holding a NUL byte keeps its whole name",
        drained.get("attributes", {}).get("a\x00b") == "nul-in-key"
        and "a" not in drained.get("attributes", {}),
        repr(drained.get("attributes")),
    )
    check(
        "span drain: ordinary and non-ASCII keys drain unchanged",
        drained.get("attributes", {}).get("http.method") == "GET"
        and drained.get("attributes", {}).get("grüße") == "non-ascii-key",
        repr(drained.get("attributes")),
    )
    check(
        "span drain: the drained span carries its OpenTelemetry keys",
        {
            "trace_id",
            "span_id",
            "parent_id",
            "name",
            "start_time_unix_nano",
            "end_time_unix_nano",
            "status",
            "attributes",
        }
        <= set(drained)
        and drained.get("name") == "keyed"
        and drained.get("status") == {"code": 0, "message": ""},
        repr(drained),
    )


# ── template engine ──────────────────────────────────────────────────────────

_LONG = "an_attribute_name_well_past_thirty_two_bytes"

_TEMPLATES: dict[str, str] = {
    "loop helpers": (
        "{% for item in items %}{{ loop.cycle('odd', 'even') }}"
        "{% if loop.changed(item.kind) %}[{{ item.kind }}]{% endif %}"
        "{% if loop.previtem %}<{{ loop.previtem.name }}>{% endif %}{% endfor %}"
    ),
    "sum min max": (
        "{{ items|map(attribute='price')|sum }} "
        "{{ items|map(attribute='price')|min }} "
        "{{ items|map(attribute='price')|max }}"
    ),
    "groupby": "{% for g in items|groupby('kind') %}{{ g.grouper }}:{{ g.list|length }};{% endfor %}",
    "selectattr": "{% for item in items|selectattr('flag') %}{{ item.name }},{% endfor %}",
    "sort attribute": "{% for item in items|sort(attribute='name') %}{{ item.name }},{% endfor %}",
    "sort long attribute": (
        "{% for item in items|sort(attribute='"
        + _LONG
        + "') %}{{ item.name }},{% endfor %}"
    ),
    "selectattr non-ascii": "{% for item in items|selectattr('grüße') %}{{ item.name }},{% endfor %}",
    "member of a filter result": "{{ (items|first).name }} {{ (items|last)."
    + _LONG
    + " }}",
    "recursive loop": (
        "{% for node in tree recursive %}{{ node.label }}"
        "{% if node.children %}({{ loop(node.children) }}){% endif %}{% endfor %}"
    ),
}


def _context() -> dict[str, object]:
    names = ["delta", "alpha", "charlie", "bravo", "echo"]
    return {
        "items": [
            {
                "name": name,
                "price": (i + 1) * 1.5,
                "kind": "ab"[i // 3],
                "flag": i % 2 == 0,
                _LONG: 10 - i,
                "grüße": i == 3,
            }
            for i, name in enumerate(names)
        ],
        "tree": [
            {"label": "root", "children": [{"label": "leaf", "children": []}]},
            {"label": "solo", "children": []},
        ],
    }


def check_templates() -> None:
    engine = TemplateEngine(autoescape=False, auto_reload=False)
    reference = jinja2.Environment(autoescape=False)
    for name, source in _TEMPLATES.items():
        expected = reference.from_string(source).render(**_context())
        got = engine.render_string(source, _context())
        check(
            f"template: {name} renders what Jinja2 renders",
            got == expected,
            f"{got!r} != {expected!r}",
        )


# ── native response builder and stats snapshots ──────────────────────────────


def check_response_builder() -> None:
    state = native._rv_new(201)
    check(
        "_rv_new: the state dict holds status_code, headers and body",
        state == {"status_code": 201, "headers": {}, "body": b""},
        repr(state),
    )
    native._rv_set_header(state, "x-grüße", "v1")
    check(
        "_rv_set_header/_rv_get_header: a non-ASCII header name reads back",
        native._rv_get_header(state, "x-grüße") == "v1"
        and native._rv_get_header(state, "absent") is None,
        repr(state),
    )
    native._rv_json(state, '{"a": 1}')
    check(
        "_rv_json: content type and body",
        state["headers"].get("content-type") == "application/json"
        and state["body"] == b'{"a": 1}',
        repr(state),
    )
    native._rv_text(state, "hello")
    native._rv_set_body_bytes(state, b"\x00\xff")
    check(
        "_rv_text/_rv_set_body_bytes: content type and body",
        state["headers"].get("content-type") == "text/plain; charset=utf-8"
        and state["body"] == b"\x00\xff",
        repr(state),
    )


def check_snapshots() -> None:
    config = native._native_config_snapshot()
    check(
        "native config snapshot keeps its keys",
        "http_server_model" in config and "max_request_headers" in config,
        repr(sorted(config)),
    )
    pool = native._server_pool_stats()
    check(
        "server pool stats keep their keys",
        set(pool)
        == {"requested_threads", "started_threads", "reactor_shards", "running"},
        repr(pool),
    )


def main() -> bool:
    print("=" * 70)
    print("Native dict keys: interned, pinned names, never a C string")
    print("=" * 70)
    check_span_drain()
    check_templates()
    check_response_builder()
    check_snapshots()

    scripts_dir = str(Path(__file__).resolve().parent)
    existing = os.environ.get("PYTHONPATH", "")
    pythonpath = scripts_dir + (os.pathsep + existing if existing else "")
    with AppRunner(
        "test_native_dict_keys:app",
        port=PORT,
        env={"PYTHONPATH": pythonpath},
    ) as r:
        time.sleep(0.2)
        check_body_dispatch(r.host, r.port)
    return finish()


if __name__ == "__main__":
    run_main(main)
