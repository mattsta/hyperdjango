"""One field, one line: a header written under two spellings is merged on the wire.

# hyper-test: unit

Run: uv run hyper-test header_spellings_fold

What was wrong
--------------
HTTP field names are case-insensitive (RFC 9110 section 5.1), but
``Response.headers`` is a plain dict — a header write is one C-level store, and
folding names is the two serializers' job. The serializers folded each NAME to
its lower-case wire spelling and emitted every dict entry, so a field written
under two spellings went out as two lines. The platform's own writers read and
write the lower-case name only: ``set_ratelimit_headers`` asks
``"ratelimit" in headers`` before merging its policy into a list a handler
already wrote, so a handler that spelled it ``RateLimit`` — the IETF draft's own
spelling — was not seen. The limiter wrote a fresh ``ratelimit`` list and fresh
legacy ``x-ratelimit-*`` values beside it, and the response reached the client
with two ``ratelimit`` lines and an ``x-ratelimit-remaining`` of 59 while the
handler had reported the month's allowance spent. The same happened to ``Vary``
(``cache_adapters`` and the session layer write ``Vary``, others ``vary``) and
to any field two writers spelled differently.

Why it mattered
---------------
A client pacing itself by ``X-RateLimit-Remaining`` kept calling a quota that
was already exhausted, and a list field sent twice names its members twice
(the same policy with two different remainders). A singleton field sent twice is
a malformed response that a proxy may reject or resolve either way.

What this proves
----------------
On BOTH wires — the ASGI ``Response.send`` and the native tuple — and for the
same response: a handler's ``RateLimit``/``RateLimit-Policy`` plus the limiter's
lower-case lists go out as ONE ``ratelimit`` and ONE ``ratelimit-policy`` line
naming each policy once, with the tighter remainder kept when both name the same
policy, and the legacy ``x-ratelimit-*`` recomputed to the binding limit; the
same through a real ``RateLimitMiddleware`` in front of a handler; ``Vary``
spellings merge to each field once; any other field under three spellings is one
line carrying the values in written order; legacy-only fields keep the smallest
remainder. A response written wholly in lower case never enters the fold on
either path, so the per-request cost stays where it was. The two wires carry the
same header set.

Measured peak RSS: 95 MB. No server, no database.
"""

import asyncio

import hyperdjango.app as app_module
import hyperdjango.response as response_module
from hyperdjango.app import _response_to_zig_tuple
from hyperdjango.ratelimit import (
    QuotaPolicy,
    RateLimitMiddleware,
    ServiceLimit,
    set_ratelimit_headers,
)
from hyperdjango.ratelimit_client import parse_ratelimit, parse_ratelimit_policy
from hyperdjango.request import Request
from hyperdjango.response import Response
from hyperdjango.testkit import check, finish, run_main


async def _asgi_wire(response: Response) -> list[tuple[str, str]]:
    """The header list ``Response.send`` hands an ASGI server."""
    events: list[dict] = []

    async def send(message):
        events.append(message)

    await response.send(send)
    return [
        (name.decode("latin-1"), value.decode("latin-1"))
        for name, value in events[0]["headers"]
    ]


def _native_wire(response: Response) -> list[tuple[str, str]]:
    """The header list the native tuple puts on the wire (framing rebuilt)."""
    _status, content_type, body, extra = _response_to_zig_tuple(response)
    wire = [("content-type", content_type), ("content-length", str(len(body)))]
    for line in (extra or "").split("\r\n"):
        if line:
            name, _, value = line.partition(":")
            wire.append((name.strip(), value.strip()))
    return wire


def _wires(build) -> list[tuple[str, list[tuple[str, str]]]]:
    """Both wires of a freshly built response (each serializer gets its own)."""
    return [
        ("ASGI", asyncio.run(_asgi_wire(build()))),
        ("native", _native_wire(build())),
    ]


def _values(wire: list[tuple[str, str]], name: str) -> list[str]:
    return [value for key, value in wire if key == name]


def _handler_quota_then_limiter() -> Response:
    """A handler's month quota in the IETF spelling, then the per-minute limiter."""
    response = Response.json({"ok": True})
    response.headers["RateLimit-Policy"] = '"monthly";q=1000;w=2592000'
    response.headers["RateLimit"] = '"monthly";r=0;t=86400'
    set_ratelimit_headers(
        response,
        [QuotaPolicy(name="minute", quota=60, window_seconds=60)],
        [ServiceLimit(policy_name="minute", remaining=59, reset=60)],
    )
    return response


def check_ratelimit_lists_merge_across_spellings() -> None:
    for label, wire in _wires(_handler_quota_then_limiter):
        limits = _values(wire, "ratelimit")
        policies = _values(wire, "ratelimit-policy")
        check(f"{label}: one ratelimit line", len(limits) == 1, repr(wire))
        check(f"{label}: one ratelimit-policy line", len(policies) == 1, repr(wire))
        named = {
            str(item["policy_name"]): item["r"]
            for item in parse_ratelimit(limits[0] if limits else "")
        }
        check(
            f"{label}: the list names both the handler's and the limiter's limit",
            named == {"monthly": 0, "minute": 59},
            repr(named),
        )
        check(
            f"{label}: each policy is described once",
            sorted(
                str(p["name"])
                for p in parse_ratelimit_policy(policies[0] if policies else "")
            )
            == ["minute", "monthly"],
            repr(policies),
        )
        check(
            f"{label}: the legacy remainder is the binding (spent) limit",
            _values(wire, "x-ratelimit-remaining") == ["0"],
            repr(_values(wire, "x-ratelimit-remaining")),
        )
        check(
            f"{label}: and its limit and reset are that policy's",
            _values(wire, "x-ratelimit-limit") == ["1000"]
            and _values(wire, "x-ratelimit-reset") == ["86400"],
            repr(wire),
        )


def _same_policy_two_spellings() -> Response:
    response = Response.text("x")
    response.headers["RATELIMIT"] = '"default";r=3;t=10'
    response.headers["ratelimit"] = '"default";r=7;t=10'
    return response


def check_same_policy_keeps_the_tighter_remainder() -> None:
    for label, wire in _wires(_same_policy_two_spellings):
        limits = _values(wire, "ratelimit")
        check(
            f"{label}: a policy under two spellings is named once, with the "
            "smaller remainder",
            limits == ['"default";r=3;t=10'],
            repr(limits),
        )


async def _through_the_middleware() -> Response:
    middleware = RateLimitMiddleware(
        max_requests=60, window_seconds=60, policy_name="minute"
    )

    async def handler(_request):
        response = Response.json({"ok": True})
        response.headers["RateLimit-Policy"] = '"monthly";q=1000;w=2592000'
        response.headers["RateLimit"] = '"monthly";r=0;t=86400'
        return response

    request = Request(
        method="GET",
        path="/",
        headers={},
        query_string="",
        body=b"",
        scope={"client": ("10.9.8.7", 4242)},
    )
    return await middleware(request, handler)


def check_the_real_limiter_in_front_of_a_handler() -> None:
    def build() -> Response:
        return asyncio.run(_through_the_middleware())

    for label, wire in _wires(build):
        limits = _values(wire, "ratelimit")
        named = sorted(
            str(item["policy_name"])
            for item in parse_ratelimit(limits[0] if limits else "")
        )
        check(
            f"{label}: behind RateLimitMiddleware, one ratelimit line with both "
            "policies",
            len(limits) == 1 and named == ["minute", "monthly"],
            repr(limits),
        )
        check(
            f"{label}: and the legacy remainder is the handler's spent quota",
            _values(wire, "x-ratelimit-remaining") == ["0"],
            repr(_values(wire, "x-ratelimit-remaining")),
        )


def _vary_three_ways() -> Response:
    response = Response.text("x")
    response.headers["vary"] = "Cookie"
    response.headers["Vary"] = "Accept-Encoding, cookie"
    response.headers["VARY"] = "HX-Request"
    return response


def check_vary_merges_fields_once() -> None:
    for label, wire in _wires(_vary_three_ways):
        check(
            f"{label}: Vary under three spellings is one line, each field once",
            _values(wire, "vary") == ["Cookie, Accept-Encoding, HX-Request"],
            repr(_values(wire, "vary")),
        )


def _other_field_three_ways() -> Response:
    response = Response.text("x")
    response.headers["Cache-Control"] = "no-store"
    response.headers["cache-control"] = "private"
    response.headers["CACHE-CONTROL"] = "max-age=0"
    return response


def check_any_field_is_one_line() -> None:
    for label, wire in _wires(_other_field_three_ways):
        check(
            f"{label}: any field under three spellings is one line, values in "
            "written order",
            _values(wire, "cache-control") == ["no-store, private, max-age=0"],
            repr(_values(wire, "cache-control")),
        )
        check(
            f"{label}: no name reaches the wire with an upper-case letter",
            all(name == name.lower() for name, _ in wire),
            repr(wire),
        )


def _same_value_twice() -> Response:
    response = Response.text("x")
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["x-content-type-options"] = "nosniff"
    return response


def check_a_repeated_value_is_said_once() -> None:
    for label, wire in _wires(_same_value_twice):
        check(
            f"{label}: the same value under two spellings is one line, said once",
            _values(wire, "x-content-type-options") == ["nosniff"],
            repr(_values(wire, "x-content-type-options")),
        )


def _legacy_only() -> Response:
    response = Response.text("x")
    response.headers["X-RateLimit-Remaining"] = "12"
    response.headers["x-ratelimit-remaining"] = "4"
    response.headers["X-RateLimit-Limit"] = "100"
    response.headers["x-ratelimit-limit"] = "10"
    return response


def check_legacy_only_keeps_the_binding_remainder() -> None:
    for label, wire in _wires(_legacy_only):
        check(
            f"{label}: legacy-only fields keep the smallest remainder",
            _values(wire, "x-ratelimit-remaining") == ["4"],
            repr(wire),
        )
        check(
            f"{label}: and the limit written beside that remainder, on one line",
            _values(wire, "x-ratelimit-limit") == ["10"],
            repr(wire),
        )


def check_both_wires_agree() -> None:
    for build in (
        _handler_quota_then_limiter,
        _same_policy_two_spellings,
        _vary_three_ways,
        _other_field_three_ways,
        _same_value_twice,
        _legacy_only,
    ):
        (_, asgi), (_, native) = _wires(build)
        check(
            f"{build.__name__}: ASGI and native carry the same header set",
            sorted(asgi) == sorted(native),
            f"asgi={sorted(asgi)} native={sorted(native)}",
        )


def check_lower_case_responses_never_fold() -> None:
    """The fold is reached only by a name not already in its wire spelling."""
    entered: list[str] = []
    real = response_module.fold_header_spellings

    def counting(headers: dict[str, str]) -> dict[str, str]:
        entered.append("fold")
        return real(headers)

    def lower_case() -> Response:
        response = Response.json({"ok": True})
        set_ratelimit_headers(
            response,
            [QuotaPolicy(name="minute", quota=60, window_seconds=60)],
            [ServiceLimit(policy_name="minute", remaining=59, reset=60)],
        )
        response.headers["vary"] = "Cookie"
        return response

    response_module.fold_header_spellings = counting
    app_module.fold_header_spellings = counting
    try:
        asyncio.run(_asgi_wire(lower_case()))
        _native_wire(lower_case())
        check(
            "a response written in lower case reaches the fold on neither path",
            entered == [],
            repr(entered),
        )
        asyncio.run(_asgi_wire(_vary_three_ways()))
        _native_wire(_vary_three_ways())
        check(
            "a response with a capitalised name folds once per serialization",
            entered == ["fold", "fold"],
            repr(entered),
        )
    finally:
        response_module.fold_header_spellings = real
        app_module.fold_header_spellings = real


def main() -> bool:
    check_ratelimit_lists_merge_across_spellings()
    check_same_policy_keeps_the_tighter_remainder()
    check_the_real_limiter_in_front_of_a_handler()
    check_vary_merges_fields_once()
    check_any_field_is_one_line()
    check_a_repeated_value_is_said_once()
    check_legacy_only_keeps_the_binding_remainder()
    check_both_wires_agree()
    check_lower_case_responses_never_fold()
    return finish()


if __name__ == "__main__":
    run_main(main)
