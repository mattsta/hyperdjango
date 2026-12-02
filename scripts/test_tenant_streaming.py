# hyper-test: e2e
"""A streamed body keeps the tenant that created it, on both dispatch paths.

A streaming handler returns its response before a single chunk exists, so the
tenant contextvar ``TenantMiddleware`` set is already reset when the chunks are
pulled: a ``TenantMixin`` query inside an SSE generator would fail closed and
return nothing. ``Response.stream`` captures the tenant at creation and
re-enters it around every advance, which is one seam for both consumers —
``Response.send`` on the ASGI path and the native chunked pull on the Zig path
— so both are checked here:

- the native server, driven over a real socket, reports the requested tenant
  from inside the generator, chunk after chunk,
- ``Response.send`` (the ASGI consumer) does the same when the body is drained
  entirely OUTSIDE the tenant context, which is exactly when it runs,
- a response created with no tenant active stays untouched, so nothing is paid
  and nothing is invented for the ordinary case.

Run: uv run hyper-test tenant_streaming
"""

import asyncio
from pathlib import Path

from hyperdjango import HyperApp
from hyperdjango.response import Response
from hyperdjango.tenancy import (
    TenantMiddleware,
    TenantStatus,
    TenantVerifier,
    get_tenant,
    make_header_resolver,
)

CHUNKS = 3


async def every_tenant_is_active(tenant_id: int) -> TenantStatus:
    """No tenant table here: this file is about the streamed context, not the claim."""
    return TenantStatus.ACTIVE


app = HyperApp(debug=False)
app.use(
    TenantMiddleware(
        resolve_tenant=make_header_resolver(
            TenantVerifier(trusted_proxy=True, status=every_tenant_is_active)
        )
    )
)


async def tenant_events():
    """Report the tenant the generator itself can see, per chunk."""
    for index in range(CHUNKS):
        tenant = get_tenant()
        yield {
            "event": "tick",
            "data": f"{index}:{-1 if tenant is None else tenant.tenant_id}",
        }


@app.get("/stream")
async def stream(request):
    return Response.sse(tenant_events())


async def drain(response: Response) -> list[str]:
    """Consume a streaming response through the ASGI send path."""
    chunks: list[str] = []

    async def send_func(message):
        if message["type"] == "http.response.body" and message["body"]:
            chunks.append(message["body"].decode("utf-8"))

    await response.send(send_func)
    return chunks


async def asgi_checks() -> None:
    from hyperdjango.tenancy import tenant_context
    from hyperdjango.testkit import check

    with tenant_context(tenant_id=77):
        response = Response.sse(tenant_events())
    # Drained with NO tenant active — the situation every ASGI response is in
    # by the time its body is sent.
    check(
        "the tenant is gone by the time the body is drained",
        get_tenant() is None,
    )
    body = "".join(await drain(response))
    check(
        "every ASGI chunk sees the tenant the response was created in",
        [f"{i}:77" for i in range(CHUNKS)]
        == [
            line.removeprefix("data: ")
            for line in body.splitlines()
            if line.startswith("data: ")
        ],
        body,
    )

    untenanted = Response.sse(tenant_events())
    body = "".join(await drain(untenanted))
    check(
        "a response created with no tenant reports none",
        all(f"{i}:-1" in body for i in range(CHUNKS)),
        body,
    )


def main() -> bool:
    from e2e_helper import TEST_PORTS, AppRunner, http_get

    from hyperdjango.testkit import check, finish

    print("\n── ASGI dispatch path ──")
    asyncio.run(asgi_checks())

    print("\n── native dispatch path ──")
    with AppRunner(
        "test_tenant_streaming:app",
        port=TEST_PORTS["tenant_streaming"],
        readiness_path="/stream",
        env={"PYTHONPATH": str(Path(__file__).resolve().parent)},
    ) as runner:
        resp = http_get(runner.url("/stream"), headers={"X-Tenant-ID": "42"})
        check(
            "every native chunk sees the request's tenant",
            resp.status == 200
            and all(f"data: {i}:42" in resp.body for i in range(CHUNKS)),
            f"{resp.status} {resp.body!r}",
        )

        resp = http_get(runner.url("/stream"))
        check(
            "a request that claims no tenant streams with none",
            resp.status == 200 and "data: 0:-1" in resp.body,
            f"{resp.status} {resp.body!r}",
        )

    return finish()


if __name__ == "__main__":
    from hyperdjango.testkit import run_main

    run_main(main)
