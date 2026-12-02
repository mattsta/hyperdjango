"""
Every observability signal a tenanted request produces names its tenant.

# hyper-test: unit

What was wrong
--------------
Not one of the shipped series carried a tenant label, the request span carried
exactly five HTTP attributes and no tenant, and the access log record carried
request_id, path, method, client_ip and user_id and no tenant. The tenancy
middleware resolved a typed TenantRef on every request, put it in a contextvar,
and the observability layer never read it.

So "Acme says everything broke at 14:20" had a global 5xx rate, a global
latency histogram, and no query in Prometheus, Loki, Datadog or Honeycomb that
restricted to one tenant. On a platform whose entire purpose is isolating
tenants, nothing could be partitioned by one.

The read could not simply be added where it was wanted. `hyperdjango.tenancy`
imports the security log, the security log imports the telemetry metric
facade, and an import back the other way fails at import time against a
half-built module. Worse, the tenant resolver runs INSIDE the request span and
resets its contextvar as the chain unwinds, so an observability middleware
reading the tenancy contextvar would find it unset at span start (not yet
resolved) and unset again at span end (already reset) for the ordinary
registration order. The tenancy layer therefore pushes the fact at the one
moment both the span and the tenant exist.

What this proves
----------------
* A request resolved to a tenant carries `tenant.id` and `tenant.kind` on its
  span, with the id the resolver returned and the kind that resolver's typed
  TenantRef declared.
* The same request's log records carry `tenant_id` and `tenant_kind` in extra,
  injected by the auto-correlation patcher at emission time — which is what
  makes it work regardless of where the resolver sits in the stack.
* The HTTP counter and the duration histogram carry a `tenant_kind` label,
  never the id: the kind is a closed four-value enum, an id is unbounded and
  is the cardinality failure that takes an exposition down.
* A request with no tenant produces none of it: no span attribute, no log
  field, and the label reads "none" rather than going missing, so
  `sum without (tenant_kind)` still recovers the total.
* The tenant does not leak from one request into the next: the window the
  middleware opens is closed on the way out, including when the handler
  raised.
* Two different tenant kinds land on two different series.

Reverting the `note_active_tenant` call in the tenancy middleware leaves every
tenanted assertion failing: the span has no tenant attribute, the log record
has no tenant field, and the counter labels every request "none".
"""

import asyncio
import contextlib

from hyperdjango.request import Request
from hyperdjango.response import Response
from hyperdjango.telemetry import (
    NO_TENANT_LABEL,
    AlwaysSample,
    InMemorySink,
    TelemetryMiddleware,
    Tracer,
    auto_log_correlation_patcher,
    disable,
    enable,
)
from hyperdjango.telemetry.metrics import collect_prometheus_text
from hyperdjango.tenancy import TenantKind, TenantMiddleware, TenantRef
from hyperdjango.testkit import check, finish, run_main

ACME_ID = 4242
ORG_ID = 77


def _request(path: str = "/books") -> Request:
    return Request(method="GET", path=path, headers={"host": "test.local"})


def _middleware(sink: InMemorySink) -> TelemetryMiddleware:
    return TelemetryMiddleware(
        tracer=Tracer("test", sampler=AlwaysSample()),
        sinks=[sink],
        drain_interval_seconds=600.0,
    )


def _chain(telemetry: TelemetryMiddleware, tenant_mw, handler):
    """Telemetry outermost, the tenant resolver inside it — the ordinary
    registration order, and the one a naive contextvar read gets wrong."""

    async def run(request: Request) -> Response:
        async def inner(req: Request) -> Response:
            return await tenant_mw(req, handler)

        return await telemetry(request, inner)

    return run


def _patch_record() -> dict[str, object]:
    """A log record as the patcher sees one, patched in place."""
    record: dict[str, object] = {"extra": {}}
    auto_log_correlation_patcher(record)
    return record


def _span_attrs(sink: InMemorySink, name: str) -> dict[str, str]:
    """The attributes of the drained span with this name.

    By name rather than by position: the sink accumulates across requests and
    the ring does not promise drain order.
    """
    for span in sink.spans:
        if span.get("name") == name:
            return span.get("attributes", {})
    return {}


def _series(name: str, labels: dict[str, str]) -> float:
    text = collect_prometheus_text().decode("utf-8")
    for line in text.splitlines():
        if line.startswith("#") or not line.startswith(name + "{"):
            continue
        head, _, value_str = line.rpartition(" ")
        body = head[len(name) + 1 : -1]
        parts: dict[str, str] = {}
        for kv in body.split(","):
            if "=" in kv:
                key, raw = kv.split("=", 1)
                parts[key.strip()] = raw.strip().strip('"')
        if all(parts.get(k) == v for k, v in labels.items()):
            return float(value_str)
    return 0.0


def _run_tenanted(
    sink: InMemorySink, ref: TenantRef | None, path: str
) -> dict[str, object]:
    """One request through telemetry → tenancy → handler.

    Returns the log record the handler emitted, patched with whatever the
    correlation patcher injected at that moment.
    """
    captured: dict[str, object] = {}

    async def handler(request: Request) -> Response:
        captured.update(_patch_record())
        return Response(status=200, headers={})

    telemetry = _middleware(sink)
    tenant_mw = TenantMiddleware(resolve_tenant=lambda _req: ref)
    try:
        asyncio.run(_chain(telemetry, tenant_mw, handler)(_request(path)))
        telemetry.drain_now()
    finally:
        telemetry.shutdown()
    return captured


def test_tenanted_request_names_its_tenant() -> None:
    sink = InMemorySink()
    before = _series(
        "hyperdjango_http_requests_total",
        {"method": "GET", "status": "200", "tenant_kind": "tenant"},
    )
    record = _run_tenanted(
        sink, TenantRef(tenant_id=ACME_ID, kind=TenantKind.TENANT), "/books"
    )

    attrs = _span_attrs(sink, "GET /books")
    check(
        "the span carries the tenant id the resolver returned",
        attrs.get("tenant.id") == str(ACME_ID),
        f"got {attrs!r}",
    )
    check(
        "the span carries the kind that resolver's TenantRef declared",
        attrs.get("tenant.kind") == "tenant",
        f"got {attrs!r}",
    )

    extra = record["extra"]
    check(
        "the log record carries the tenant id",
        extra.get("tenant_id") == ACME_ID,
        f"got {extra!r}",
    )
    check(
        "the log record carries the tenant kind",
        extra.get("tenant_kind") == "tenant",
        f"got {extra!r}",
    )

    after = _series(
        "hyperdjango_http_requests_total",
        {"method": "GET", "status": "200", "tenant_kind": "tenant"},
    )
    check(
        "the request counter is labelled by tenant kind",
        after == before + 1,
        f"{before} -> {after}",
    )
    check(
        "the duration histogram is labelled by tenant kind",
        _series(
            "hyperdjango_http_request_duration_seconds_count",
            {"method": "GET", "tenant_kind": "tenant"},
        )
        >= 1,
    )
    text = collect_prometheus_text().decode("utf-8")
    check(
        "the tenant id is never a metric label",
        str(ACME_ID) not in text,
        "an id in the exposition is the unbounded-cardinality failure",
    )


def test_untenanted_request_names_nothing() -> None:
    sink = InMemorySink()
    before = _series(
        "hyperdjango_http_requests_total",
        {"method": "GET", "status": "200", "tenant_kind": NO_TENANT_LABEL},
    )
    record = _run_tenanted(sink, None, "/public")

    attrs = _span_attrs(sink, "GET /public")
    check(
        "an untenanted request's span carries no tenant attribute",
        "tenant.id" not in attrs and "tenant.kind" not in attrs,
        f"got {attrs!r}",
    )
    extra = record["extra"]
    check(
        "an untenanted request's log record carries no tenant field",
        "tenant_id" not in extra and "tenant_kind" not in extra,
        f"got {extra!r}",
    )
    after = _series(
        "hyperdjango_http_requests_total",
        {"method": "GET", "status": "200", "tenant_kind": NO_TENANT_LABEL},
    )
    check(
        "untenanted traffic counts under an explicit label, not a missing one",
        after == before + 1,
        f"{before} -> {after}",
    )


def test_two_kinds_are_two_series() -> None:
    sink = InMemorySink()
    before = _series(
        "hyperdjango_http_requests_total",
        {"method": "GET", "status": "200", "tenant_kind": "org"},
    )
    _run_tenanted(
        sink, TenantRef(tenant_id=ORG_ID, kind=TenantKind.ORGANIZATION), "/orgs"
    )
    after = _series(
        "hyperdjango_http_requests_total",
        {"method": "GET", "status": "200", "tenant_kind": "org"},
    )
    check(
        "an organization-scoped request lands on its own series",
        after == before + 1,
        f"{before} -> {after}",
    )
    attrs = _span_attrs(sink, "GET /orgs")
    check(
        "the org span names its own kind and id",
        attrs.get("tenant.kind") == "org" and attrs.get("tenant.id") == str(ORG_ID),
        f"got {attrs!r}",
    )


def test_tenant_does_not_leak_between_requests() -> None:
    sink = InMemorySink()
    _run_tenanted(sink, TenantRef(tenant_id=ACME_ID, kind=TenantKind.TENANT), "/books")
    # A request that never enters the tenancy middleware at all, on the same
    # thread, straight after a tenanted one.
    telemetry = _middleware(sink)

    async def handler(request: Request) -> Response:
        return Response(status=200, headers={})

    before = _series(
        "hyperdjango_http_requests_total",
        {"method": "GET", "status": "200", "tenant_kind": NO_TENANT_LABEL},
    )
    try:
        asyncio.run(telemetry(_request("/health"), handler))
        telemetry.drain_now()
    finally:
        telemetry.shutdown()
    after = _series(
        "hyperdjango_http_requests_total",
        {"method": "GET", "status": "200", "tenant_kind": NO_TENANT_LABEL},
    )
    check(
        "the next request does not inherit the last one's tenant",
        after == before + 1,
        f"{before} -> {after}",
    )
    attrs = _span_attrs(sink, "GET /health")
    check(
        "nor does its span",
        "tenant.id" not in attrs,
        f"got {attrs!r}",
    )


def test_window_closes_when_the_handler_raises() -> None:
    sink = InMemorySink()
    telemetry = _middleware(sink)
    tenant_mw = TenantMiddleware(
        resolve_tenant=lambda _req: TenantRef(tenant_id=ACME_ID, kind=TenantKind.TENANT)
    )

    async def boom(request: Request) -> Response:
        raise RuntimeError("handler failed")

    before = _series(
        "hyperdjango_http_requests_total",
        {"method": "GET", "status": "500", "tenant_kind": "tenant"},
    )
    try:
        with contextlib.suppress(RuntimeError):
            asyncio.run(_chain(telemetry, tenant_mw, boom)(_request("/boom")))
        telemetry.drain_now()
    finally:
        telemetry.shutdown()
    after = _series(
        "hyperdjango_http_requests_total",
        {"method": "GET", "status": "500", "tenant_kind": "tenant"},
    )
    check(
        "a failed tenanted request is still counted under its tenant kind",
        after == before + 1,
        f"{before} -> {after}",
    )
    record = _patch_record()
    check(
        "and the tenant does not survive the request that raised",
        "tenant_id" not in record["extra"],
        f"got {record!r}",
    )


def main() -> bool:
    enable()
    try:
        test_tenanted_request_names_its_tenant()
        test_untenanted_request_names_nothing()
        test_two_kinds_are_two_series()
        test_tenant_does_not_leak_between_requests()
        test_window_closes_when_the_handler_raises()
    finally:
        disable()
    return finish()


if __name__ == "__main__":
    run_main(main)
