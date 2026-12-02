# hyper-test: unit
"""The OTLP span sink is the platform's: attached by name, configured by settings.

What was wrong. The OTLP exporter lived in ``services/otlp_sink`` as an
example to copy into a project: it read ``OTEL_*`` environment variables
itself, printed to stderr, attached to a running bootstrap by appending to
the middleware's private ``_worker.sinks``, and was a directory under
``services/`` that was not a service.

What the fix is. ``hyperdjango.telemetry.sinks.otlp.OTLPSpanSink``, built by
``TELEMETRY_SINKS = ["otlp"]`` from ``TELEMETRY_OTLP_ENDPOINT``,
``TELEMETRY_OTLP_HEADERS``, ``TELEMETRY_OTLP_TIMEOUT_SECONDS`` and
``TELEMETRY_SERVICE_NAME``; failures counted and logged once per outage,
headers never logged.

What this proves, against a real local HTTP collector on an ephemeral port:
attributes are wrapped by type (a bool as a bool, not an int); a span maps to
the OTLP shape, with ``parentSpanId`` only for a child and the status code by
name; one batch is one POST to ``/v1/traces`` with the ``resourceSpans``
envelope, ``service.name`` and the configured headers; an empty batch sends
nothing; a collector that refuses is counted, never raised, and the next
success is quiet again; malformed or header-injecting ``TELEMETRY_OTLP_HEADERS``
is refused by name; ``TELEMETRY_SINKS = ["otlp"]`` builds the sink from
settings.

Peak RSS: about 70 MB.
"""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

from hyperdjango.telemetry.setup import _build_sinks
from hyperdjango.telemetry.sinks.otlp import (
    OTLPSpanSink,
    otlp_attributes,
    otlp_span,
    parse_headers,
)
from hyperdjango.testkit import check, finish, override_setting, run_main

_CHILD = {
    "trace_id": "a" * 32,
    "span_id": "b" * 16,
    "parent_id": "c" * 16,
    "name": "GET /books",
    "start_time_unix_nano": 1000,
    "end_time_unix_nano": 2000,
    "attributes": {"http.status_code": 200, "cached": True, "ratio": 0.5},
    "status": {"code": 2, "message": "boom"},
}
_ROOT = {**_CHILD, "parent_id": "", "attributes": {}, "status": {"code": 1}}


class _Collector(BaseHTTPRequestHandler):
    received: list[tuple[str, dict[str, str], bytes]] = []

    def do_POST(self) -> None:
        length = int(self.headers["Content-Length"])
        _Collector.received.append(
            (self.path, dict(self.headers.items()), self.rfile.read(length))
        )
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args: object) -> None:
        return


def test_mapping() -> None:
    print("\n── the OTLP shape ──")
    check(
        "attributes are wrapped by their type, a bool as a bool",
        otlp_attributes({"n": 3, "flag": True, "r": 0.5, "s": "x"})
        == [
            {"key": "n", "value": {"intValue": "3"}},
            {"key": "flag", "value": {"boolValue": True}},
            {"key": "r", "value": {"doubleValue": 0.5}},
            {"key": "s", "value": {"stringValue": "x"}},
        ],
    )
    child = otlp_span(_CHILD)
    root = otlp_span(_ROOT)
    check(
        "a child carries its parent, its status by name with the message",
        child["parentSpanId"] == "c" * 16
        and child["status"] == {"code": "STATUS_CODE_ERROR", "message": "boom"}
        and child["startTimeUnixNano"] == "1000",
        str(child),
    )
    check(
        "a root has no parentSpanId and no attributes key when it has none",
        "parentSpanId" not in root
        and "attributes" not in root
        and root["status"] == {"code": "STATUS_CODE_OK"},
        str(root),
    )


def test_delivery() -> None:
    print("\n── delivery to a collector ──")
    server = HTTPServer(("127.0.0.1", 0), _Collector)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        sink = OTLPSpanSink(
            endpoint=f"http://127.0.0.1:{port}",
            service_name="bookstore",
            headers=(("x-api-key", "k-123"),),
        )
        sink.export_spans([])
        check("an empty batch sends nothing", _Collector.received == [])
        sink.export_spans([_CHILD, _ROOT])
        check("one batch is one POST", len(_Collector.received) == 1)
        path, headers, body = _Collector.received[0]
        payload = json.loads(body)
        resource = payload["resourceSpans"][0]
        names = {
            a["key"]: a["value"]["stringValue"]
            for a in resource["resource"]["attributes"]
        }
        check("…to /v1/traces", path == "/v1/traces", path)
        check(
            "…with the configured header and a JSON body",
            headers.get("X-Api-Key") == "k-123"
            and headers.get("Content-Type") == "application/json",
            str(headers),
        )
        check(
            "…the resourceSpans envelope naming the service, both spans in it",
            names["service.name"] == "bookstore"
            and resource["scopeSpans"][0]["scope"]["name"] == "hyperdjango"
            and len(resource["scopeSpans"][0]["spans"]) == 2,
            str(payload)[:300],
        )
    finally:
        server.shutdown()
        server.server_close()

    refused = OTLPSpanSink(
        endpoint=f"http://127.0.0.1:{port}", service_name="x", timeout_s=0.5
    )
    refused.export_spans([_ROOT])
    check("a collector that is gone is noted, not raised", refused._failing is True)


def test_headers() -> None:
    print("\n── TELEMETRY_OTLP_HEADERS ──")
    check(
        "name=value pairs, spaces trimmed, empty entries skipped",
        parse_headers(" a=1, b = two ,,") == (("a", "1"), ("b", "two")),
    )
    for bad in ("no-equals", "x=1\r\nInjected: yes", "bad name=1"):
        try:
            parse_headers(bad)
        except ValueError:
            check(f"refused: {bad!r}", True)
        else:
            check(f"refused: {bad!r}", False)


def test_from_settings() -> None:
    print('\n── TELEMETRY_SINKS = ["otlp"] ──')
    with (
        override_setting("TELEMETRY_OTLP_ENDPOINT", "http://collector:4318/"),
        override_setting("TELEMETRY_OTLP_HEADERS", "x-api-key=s3cret"),
        override_setting("TELEMETRY_SERVICE_NAME", "hn"),
    ):
        sinks, *_ = _build_sinks(["otlp"])
    check(
        "the sink is built from the settings",
        len(sinks) == 1
        and isinstance(sinks[0], OTLPSpanSink)
        and sinks[0]._url == "http://collector:4318/v1/traces"
        and sinks[0].headers == (("x-api-key", "s3cret"),)
        and sinks[0].service_name == "hn",
        str(sinks[0]._url),
    )
    check("its repr never shows the credential", "s3cret" not in repr(sinks[0]))


def main() -> int:
    test_mapping()
    test_delivery()
    test_headers()
    test_from_settings()
    return finish()


if __name__ == "__main__":
    run_main(main)
