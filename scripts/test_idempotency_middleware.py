"""IdempotencyMiddleware with the in-memory backend: what a keyed request gets.

The platform had no ``Idempotency-Key`` support, so a client retrying a POST it
never saw the answer to — a timeout, a dropped connection — ran the handler a
second time: a second charge, a second invitation, a second API key. The
middleware makes a keyed unsafe request execute at most once per (key, caller,
method, path) and answers every retry from what the first one produced.

This file drives the middleware through a real ``HyperApp`` and asserts on what
a caller receives and on how many times the handler ran:

* a retry with the same key and request is a replay — same status, body and
  handler headers, ``Idempotent-Replayed: true``, handler ran once — and never
  carries the first response's ``Set-Cookie`` or request id;
* the JSON body is compared canonically, other bodies byte for byte;
* the same key on a different request is 422 in the unified error shape;
* a duplicate while the first is running is 409 with ``Retry-After`` and does
  not run the handler;
* two callers using the same key get their own executions, and a keyed request
  with no identity is refused unless ``anonymous="client_ip"``;
* a response larger than the bound is delivered, its key stays held, and a
  retry gets the status with ``Idempotency-Body-Omitted: size``;
* safe methods and unkeyed requests pass straight through;
* a route declared with ``require_idempotency_key`` refuses a missing key (400)
  and a streamed response (500);
* a chain that raises gives the key back, so a retry executes;
* the backend's own contract: lease takeover voids the old token, capacity
  refuses rather than evicting, expired entries purge;
* ``hyperdjango_idempotency_total`` counts each outcome;
* the stack refuses the middleware registered outside identity.
"""

# hyper-test: unit

import asyncio
from dataclasses import dataclass, field
from typing import ClassVar

from hyperdjango.app import HyperApp
from hyperdjango.auth.user import AnonymousUser, SessionUser
from hyperdjango.idempotency import (
    BODY_OMITTED_HEADER,
    REPLAYED_HEADER,
    ClaimOutcome,
    IdempotencyMiddleware,
    MemoryIdempotencyBackend,
    StoredResponse,
    make_scope,
    parse_idempotency_key,
    require_idempotency_key,
)
from hyperdjango.middleware.ordering import IdentityEstablisher, MiddlewareOrder
from hyperdjango.request import Request
from hyperdjango.response import Response
from hyperdjango.standalone_middleware import MiddlewareStack
from hyperdjango.telemetry import disable, enable
from hyperdjango.telemetry.metrics import collect_prometheus_text
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, run_main


@dataclass(slots=True, eq=False)
class HeaderIdentity(IdentityEstablisher):
    """Test identity: ``x-test-user: <id>`` signs in as that user id."""

    middleware_order: ClassVar[MiddlewareOrder] = MiddlewareOrder(
        reason="test identity, reads its own header"
    )

    async def __call__(self, request, call_next):
        raw = request.headers.get("x-test-user")
        if raw is None:
            request.user = AnonymousUser()
        else:
            request.user = SessionUser({"id": int(raw), "username": f"u{raw}"})
        return await call_next(request)


@dataclass(slots=True)
class Counter:
    """How many times each handler ran."""

    calls: dict[str, int] = field(default_factory=dict)

    def bump(self, name: str) -> int:
        self.calls[name] = self.calls.get(name, 0) + 1
        return self.calls[name]


def build_app(
    counter: Counter,
    *,
    anonymous: str = "refuse",
    max_response_bytes: int = 256,
    gate: asyncio.Event | None = None,
) -> HyperApp:
    app = HyperApp("idempotency-unit")
    app.use(HeaderIdentity())
    app.use(
        IdempotencyMiddleware(
            backend=MemoryIdempotencyBackend(),
            anonymous=anonymous,
            max_response_bytes=max_response_bytes,
        )
    )

    @app.post("/charges")
    async def charge(request):
        n = counter.bump("charge")
        response = Response.json({"charge": n, "echo": request.body.decode()}, 201)
        response.headers["x-charge-id"] = f"ch_{n}"
        response.set_cookie("fresh", f"cookie{n}")
        return response

    @app.get("/charges")
    async def list_charges(request):
        return Response.json({"list": counter.bump("list")})

    @app.post("/big")
    async def big(request):
        counter.bump("big")
        return Response.json({"blob": "x" * 1000}, 201)

    @app.post("/slow")
    async def slow(request):
        counter.bump("slow")
        await gate.wait()
        return Response.json({"slow": True})

    @app.post("/required")
    @require_idempotency_key
    async def required(request):
        return Response.json({"required": counter.bump("required")})

    @app.post("/required-stream")
    @require_idempotency_key
    async def required_stream(request):
        counter.bump("stream")

        async def chunks():
            yield b"a"

        return Response.stream(chunks())

    return app


def post(client, path, body, key=None, user="1", **extra):
    headers = {"content-type": "application/json", **extra}
    if key is not None:
        headers["idempotency-key"] = key
    if user is not None:
        headers["x-test-user"] = user
    return client.post(path, data=body, headers=headers)


def test_replay() -> None:
    counter = Counter()
    client = TestClient(build_app(counter))
    first = post(client, "/charges", b'{"amount": 5, "currency": "usd"}', key="k-1")
    second = post(client, "/charges", b'{"amount": 5, "currency": "usd"}', key="k-1")
    check("the first keyed POST executes: 201", first.status == 201, str(first.status))
    check(
        "the retry is answered, not executed: handler ran once",
        counter.calls.get("charge") == 1,
        str(counter.calls),
    )
    check("the retry carries the stored status", second.status == 201)
    check("and the stored body", second.body == first.body, repr(second.body))
    check(
        "and the handler's own header",
        second.headers.get("x-charge-id") == "ch_1",
        repr(second.headers),
    )
    check(
        "and is marked as a replay",
        second.headers.get(REPLAYED_HEADER) == "true",
        repr(second.headers),
    )
    check(
        "the first response is not marked",
        REPLAYED_HEADER not in first.headers,
    )
    check(
        "the first response's Set-Cookie is not replayed",
        "set-cookie" not in second.headers and "fresh" in first.headers["set-cookie"],
        repr(second.headers),
    )
    check(
        "the retry has its own request id",
        second.headers.get("x-request-id") != first.headers.get("x-request-id"),
    )

    reordered = post(client, "/charges", b'{ "currency":"usd", "amount":5 }', key="k-1")
    check(
        "a re-serialised JSON body with the same content is the same request",
        reordered.status == 201
        and reordered.headers.get(REPLAYED_HEADER) == "true"
        and counter.calls.get("charge") == 1,
        f"status={reordered.status} calls={counter.calls}",
    )

    quoted = post(client, "/charges", b'{"amount": 7}', key='"k-quoted"')
    bare = post(client, "/charges", b'{"amount": 7}', key="k-quoted")
    check(
        "the Structured Field String and the bare token name the same key",
        bare.headers.get(REPLAYED_HEADER) == "true" and bare.body == quoted.body,
        repr(bare.headers),
    )


def test_mismatch() -> None:
    counter = Counter()
    client = TestClient(build_app(counter))
    post(client, "/charges", b'{"amount": 5}', key="k-m")
    other = post(client, "/charges", b'{"amount": 6}', key="k-m")
    check("the same key on a different body is 422", other.status == 422)
    body = other.json()
    check(
        "in the unified error shape, naming the header",
        body.get("status") == 422
        and isinstance(body.get("detail"), str)
        and "Idempotency-Key" in body.get("errors", {}),
        repr(body),
    )
    check("and the handler did not run again", counter.calls.get("charge") == 1)
    query = client.post(
        "/charges?x=1",
        data=b'{"amount": 5}',
        headers={
            "content-type": "application/json",
            "idempotency-key": "k-m",
            "x-test-user": "1",
        },
    )
    check("a different query string is a different request: 422", query.status == 422)
    raw_a = client.post(
        "/charges",
        data=b"a=1&b=2",
        headers={"idempotency-key": "k-raw", "x-test-user": "1"},
    )
    raw_b = client.post(
        "/charges",
        data=b"b=2&a=1",
        headers={"idempotency-key": "k-raw", "x-test-user": "1"},
    )
    check(
        "a non-JSON body is compared byte for byte",
        raw_a.status == 201 and raw_b.status == 422,
        f"{raw_a.status} {raw_b.status}",
    )


async def _in_flight() -> None:
    counter = Counter()
    gate = asyncio.Event()
    app = build_app(counter, gate=gate)

    def keyed() -> Request:
        return Request(
            method="POST",
            path="/slow",
            headers={
                "content-type": "application/json",
                "idempotency-key": "k-slow",
                "x-test-user": "1",
            },
            body=b"{}",
        )

    first_task = asyncio.ensure_future(app.handle(keyed()))
    while counter.calls.get("slow") != 1:
        await asyncio.sleep(0)
    duplicate = await app.handle(keyed())
    check("a duplicate while the first runs is 409", duplicate.status == 409)
    check(
        "with Retry-After",
        duplicate.headers.get("retry-after") == "1",
        repr(duplicate.headers),
    )
    check(
        "and the handler did not run for it",
        counter.calls.get("slow") == 1,
        str(counter.calls),
    )
    gate.set()
    first = await first_task
    after = await app.handle(keyed())
    check("the first completes normally", first.status == 200)
    check(
        "a retry after completion is the replay",
        after.status == 200
        and after.headers.get(REPLAYED_HEADER) == "true"
        and counter.calls.get("slow") == 1,
        f"{after.status} {counter.calls}",
    )


def test_in_flight_conflict() -> None:
    asyncio.run(_in_flight())


def test_principal_isolation() -> None:
    counter = Counter()
    client = TestClient(build_app(counter))
    alice = post(client, "/charges", b'{"amount": 1}', key="shared", user="1")
    bob = post(client, "/charges", b'{"amount": 1}', key="shared", user="2")
    check(
        "two callers with the same key each execute",
        counter.calls.get("charge") == 2,
        str(counter.calls),
    )
    check(
        "and the second caller is not answered with the first's response",
        REPLAYED_HEADER not in bob.headers and bob.body != alice.body,
        repr(bob.body),
    )
    anonymous = post(client, "/charges", b'{"amount": 1}', key="anon", user=None)
    check(
        "a keyed request with no identity is refused with 400",
        anonymous.status == 400 and counter.calls.get("charge") == 2,
        f"{anonymous.status} {counter.calls}",
    )

    ip_counter = Counter()
    ip_client = TestClient(build_app(ip_counter, anonymous="client_ip"))
    one = post(ip_client, "/charges", b"{}", key="anon", user=None)
    two = post(ip_client, "/charges", b"{}", key="anon", user=None)
    check(
        "anonymous='client_ip' scopes the key to the address instead",
        one.status == 201
        and two.headers.get(REPLAYED_HEADER) == "true"
        and ip_counter.calls.get("charge") == 1,
        f"{one.status} {two.headers} {ip_counter.calls}",
    )


def test_size_bound() -> None:
    counter = Counter()
    client = TestClient(build_app(counter, max_response_bytes=256))
    first = post(client, "/big", b"{}", key="k-big")
    retry = post(client, "/big", b"{}", key="k-big")
    check(
        "the first caller gets the whole oversized response",
        first.status == 201 and len(first.body) > 1000,
        str(len(first.body)),
    )
    check(
        "the key stays held: the handler ran once",
        counter.calls.get("big") == 1,
        str(counter.calls),
    )
    check(
        "the retry gets the status with no body, and says why",
        retry.status == 201
        and retry.body == b""
        and retry.headers.get(BODY_OMITTED_HEADER) == "size"
        and retry.headers.get(REPLAYED_HEADER) == "true",
        f"{retry.status} {retry.body!r} {retry.headers}",
    )
    check(
        "an empty replayed body is not described as JSON",
        "json" not in retry.headers.get("content-type", ""),
        repr(retry.headers),
    )


def test_passthrough() -> None:
    counter = Counter()
    client = TestClient(build_app(counter))
    for _ in range(2):
        client.get("/charges", headers={"idempotency-key": "k-get", "x-test-user": "1"})
    check(
        "a safe method with a key executes every time",
        counter.calls.get("list") == 2,
        str(counter.calls),
    )
    a = post(client, "/charges", b"{}")
    b = post(client, "/charges", b"{}")
    check(
        "an unkeyed POST executes every time and is never marked",
        counter.calls.get("charge") == 2
        and REPLAYED_HEADER not in a.headers
        and REPLAYED_HEADER not in b.headers,
        str(counter.calls),
    )


def test_invalid_keys() -> None:
    counter = Counter()
    client = TestClient(build_app(counter))
    for label, key in (
        ("longer than 255", "k" * 256),
        ("containing a space", "a b"),
        ("containing a quote", 'a"b'),
        ("containing a backslash", "a\\b"),
        ("non-ASCII", "clé"),
        ("empty quotes", '""'),
    ):
        response = post(client, "/charges", b"{}", key=key)
        check(f"a key {label} is 400", response.status == 400, str(response.status))
    check(
        "and no refused key ran the handler",
        counter.calls.get("charge") is None,
        str(counter.calls),
    )
    check(
        "a 255-character key is accepted",
        parse_idempotency_key("k" * 255) == "k" * 255,
    )
    check(
        "a hostile 1 MiB header is refused by length",
        parse_idempotency_key("k" * (1 << 20)) is None,
    )


def test_required_route() -> None:
    counter = Counter()
    client = TestClient(build_app(counter))
    missing = post(client, "/required", b"{}")
    check(
        "a required route without a key is 400 and does not run",
        missing.status == 400 and counter.calls.get("required") is None,
        f"{missing.status} {counter.calls}",
    )
    check(
        "in the unified error shape",
        "Idempotency-Key" in missing.json().get("errors", {}),
        repr(missing.body),
    )
    keyed = post(client, "/required", b"{}", key="k-req")
    check("with a key it runs", keyed.status == 200 and counter.calls["required"] == 1)
    stream = post(client, "/required-stream", b"{}", key="k-stream")
    check(
        "a streamed response from a required route is refused with 500",
        stream.status == 500,
        str(stream.status),
    )

    bare = HyperApp("idempotency-no-middleware")
    bare.use(HeaderIdentity())

    @bare.post("/required")
    @require_idempotency_key
    async def required_without_middleware(request):
        counter.bump("unguarded")
        return Response.json({})

    unguarded = post(TestClient(bare), "/required", b"{}", key="k-x")
    check(
        "a keyed request no middleware claimed is refused, not run unguarded",
        unguarded.status == 500 and counter.calls.get("unguarded") is None,
        f"{unguarded.status} {counter.calls}",
    )


def test_chain_exception_releases() -> None:
    counter = Counter()
    failures = {"left": 1}

    @dataclass(slots=True)
    class FlakyInner:
        middleware_order: ClassVar[MiddlewareOrder] = MiddlewareOrder(reason="test")

        async def __call__(self, request, call_next):
            if failures["left"]:
                failures["left"] -= 1
                raise RuntimeError("inner middleware failed")
            return await call_next(request)

    app = HyperApp("idempotency-flaky")
    app.use(HeaderIdentity())
    app.use(IdempotencyMiddleware(backend=MemoryIdempotencyBackend()))
    app.use(FlakyInner())

    @app.post("/op")
    async def op(request):
        return Response.json({"n": counter.bump("op")})

    client = TestClient(app)
    failed = post(client, "/op", b"{}", key="k-flaky")
    retried = post(client, "/op", b"{}", key="k-flaky")
    check("the raising chain answers 500", failed.status == 500)
    check(
        "the key was given back: the retry executes",
        retried.status == 200
        and REPLAYED_HEADER not in retried.headers
        and counter.calls.get("op") == 1,
        f"{retried.status} {counter.calls}",
    )


async def _backend_contract() -> None:
    backend = MemoryIdempotencyBackend(max_entries=2)
    scope = make_scope("p", "POST", "/x", "k")
    first = await backend.claim(scope, "f" * 64, ttl=60, lease=0)
    takeover = await backend.claim(scope, "f" * 64, ttl=60, lease=60)
    check(
        "a claim whose lease ended is taken over",
        first.outcome is ClaimOutcome.CLAIMED
        and takeover.outcome is ClaimOutcome.CLAIMED
        and takeover.token != first.token,
    )
    stale = await backend.complete(
        scope, first.token, StoredResponse(200, {}, b"late"), 60
    )
    check("the displaced owner can no longer complete it", stale is False)
    done = await backend.complete(
        scope, takeover.token, StoredResponse(200, {}, b"ok"), 60
    )
    replay = await backend.claim(scope, "f" * 64, ttl=60, lease=60)
    check(
        "the new owner's response is the one replayed",
        done and replay.outcome is ClaimOutcome.REPLAY and replay.stored.body == b"ok",
    )

    await backend.claim(make_scope("p", "POST", "/y", "k"), "f" * 64, 60, 60)
    full = await backend.claim(make_scope("p", "POST", "/z", "k"), "f" * 64, 60, 60)
    check(
        "a full store refuses a new key rather than evicting a live one",
        full.outcome is ClaimOutcome.FULL,
    )

    expiring = MemoryIdempotencyBackend()
    await expiring.claim(make_scope("p", "POST", "/e", "k"), "f" * 64, ttl=0, lease=60)
    await expiring.claim(make_scope("p", "POST", "/l", "k"), "f" * 64, 60, 60)
    purged = await expiring.purge_expired()
    check(
        "purge removes expired entries and keeps live ones",
        purged == 1 and expiring.stats().entries == 1,
        f"purged={purged} stats={expiring.stats()}",
    )

    capped = MemoryIdempotencyBackend(max_bytes=4)
    capped_scope = make_scope("p", "POST", "/c", "k")
    claim = await capped.claim(capped_scope, "f" * 64, 60, 60)
    await capped.complete(
        capped_scope,
        claim.token,
        StoredResponse(200, {"content-type": "application/json"}, b"12345"),
        60,
    )
    kept = await capped.claim(capped_scope, "f" * 64, 60, 60)
    check(
        "a body past the byte budget is omitted, the key still held",
        kept.outcome is ClaimOutcome.REPLAY
        and kept.stored.body == b""
        and str(kept.stored.body_omitted) == "capacity"
        and capped.stats().body_bytes == 0,
        repr(kept),
    )


def test_backend_contract() -> None:
    asyncio.run(_backend_contract())


def _series(text: str, result: str) -> float:
    prefix = f'hyperdjango_idempotency_total{{result="{result}"}} '
    for line in text.splitlines():
        if line.startswith(prefix):
            return float(line[len(prefix) :])
    return 0.0


def test_telemetry() -> None:
    enable()
    try:
        before = collect_prometheus_text().decode()
        counter = Counter()
        client = TestClient(build_app(counter))
        post(client, "/charges", b"{}", key="t-1")
        post(client, "/charges", b"{}", key="t-1")
        post(client, "/charges", b'{"a":1}', key="t-1")
        post(client, "/required", b"{}")
        post(client, "/charges", b"{}", key="bad key")
        after = collect_prometheus_text().decode()
    finally:
        disable()
    for result in ("stored", "replayed", "mismatch", "missing", "invalid"):
        delta = _series(after, result) - _series(before, result)
        check(f"result={result} counted once", delta == 1.0, f"delta={delta}")


def test_ordering_declared() -> None:
    stack = MiddlewareStack()
    stack.add(IdempotencyMiddleware(backend=MemoryIdempotencyBackend()))
    stack.add(HeaderIdentity())
    refused = ""
    try:
        stack.validate()
    except RuntimeError as exc:
        refused = str(exc)
    check(
        "registered outside identity, the stack refuses to start",
        "IdempotencyMiddleware" in refused and "IdentityEstablisher" in refused,
        refused,
    )


def main() -> bool:
    print("\n── replay ──")
    test_replay()
    print("\n── mismatch ──")
    test_mismatch()
    print("\n── in flight ──")
    test_in_flight_conflict()
    print("\n── principal isolation ──")
    test_principal_isolation()
    print("\n── size bound ──")
    test_size_bound()
    print("\n── passthrough ──")
    test_passthrough()
    print("\n── key validation ──")
    test_invalid_keys()
    print("\n── required routes ──")
    test_required_route()
    print("\n── chain failure ──")
    test_chain_exception_releases()
    print("\n── backend contract ──")
    test_backend_contract()
    print("\n── telemetry ──")
    test_telemetry()
    print("\n── ordering ──")
    test_ordering_declared()
    return finish()


if __name__ == "__main__":
    run_main(main)
