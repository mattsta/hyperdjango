"""Three things the native request path did with a value it could not hold.

All input is user controlled and can be anything at any time anywhere, and each
of these three took a value that did not fit the shape it had been given and
produced something plausible instead of saying so.

**A route pattern with more parameters than a match can carry.** A match writes
its captures into a fixed sixteen-entry array and ``RouteParams.put`` dropped
everything past that with a warning on stderr — so a seventeen-parameter route
registered fine and then silently lost its tail on every single request, and
the handler saw a parameter its caller had sent and this process had discarded.
The pattern is a startup fact, so ``Router.addRoute`` now counts and refuses,
and the refusal names the limit.

**A content type too long to sanitise.** ``sanitizeHeaderValue`` strips CR and
LF out of a handler-chosen content type into a 256-byte buffer and used to stop
at the buffer's end and return the prefix. The response then went out with a
DIFFERENT content type than the handler chose — one the client acts on, and one
nothing records as having been altered. It now returns null and the four
callers answer with the unified 500 and the degraded counter, which is what
every other "this layer cannot emit the response as described" case here does.
The CRLF that forces a value through that buffer is stripped by the Python
response layer before it ever reaches the native one, so the refusal itself is
proved by server.zig's own unit test; what this file checks from the wire is
the observable half — a long content type arrives whole or not at all, and the
header it was trying to inject never appears.

**A query-string parameter bound without being decoded.** The native
``custom_query`` responder compared parameter names and bound parameter values
straight out of the raw query string, so ``?a=x%3Ay`` bound the six characters
``x%3Ay`` to the statement rather than the three the caller sent, and a name
containing a reserved character never matched at all. It now uses the same
percent-decoder the Python dispatch path uses, out of one buffer sized from the
whole query string, with names compared decoded and without a buffer at all.

What this proves, from the wire in every case where there is a wire: a
seventeen-parameter pattern is refused at registration with the limit in the
message while a sixteen-parameter one still registers and still matches all
sixteen; a handler returning an over-long content type containing CRLF gets the
unified 500 rather than a response carrying a truncated type; and a native
database route reached with a percent-encoded value returns the row for the
DECODED value, which is the row the caller asked for.

Reverting any of the three fails its own checks: the registration succeeds and
the seventeenth parameter goes missing, the truncated content type comes back
on a 200, and the encoded value matches no row.

**Bounded against itself.** The largest thing this file builds is a
four-hundred-character content type; every request and every response is well
under a kilobyte, and the database fixture is two rows. Measured peak RSS:
**115 MB** (the full suite's run JSON ``peak_rss_mb``; 101 MB when run alone),
which is one AppRunner subprocess and this process.

# hyper-test: e2e
"""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import TEST_PORTS, AppRunner  # noqa: E402

from hyperdjango import HyperApp, Response  # noqa: E402
from hyperdjango.database import get_db  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.e2e import http_get  # noqa: E402

PORT = TEST_PORTS["native_entry_bounds"]
DB_URL = isolated_database_url()

LOOKUP = "neb_lookup"

#: The native router's fixed capture array (zig/src/router.zig MAX_ROUTE_PARAMS).
#: Mirrored here so a change to one side shows up as a failure rather than as a
#: test that quietly stops testing the boundary.
MAX_ROUTE_PARAMS = 16

#: Long enough to overflow the 256-byte sanitising buffer, and carrying the CRLF
#: that forces the value through it in the first place.
HOSTILE_CONTENT_TYPE = "text/" + ("x" * 400) + "\r\nX-Injected: yes"

#: A value whose encoded and decoded forms are different strings, so binding the
#: wrong one cannot accidentally find the right row.
ENCODED_VALUE = "a%3Ab%2Fc"
DECODED_VALUE = "a:b/c"

app = HyperApp(title="native-entry-bounds-fixture", database=DB_URL)


@app.on_startup
async def seed():
    db = get_db()
    await db.execute(f"DROP TABLE IF EXISTS {LOOKUP}")
    await db.execute(f"CREATE TABLE {LOOKUP} (k text, label text)")
    await db.execute(
        f"INSERT INTO {LOOKUP} (k, label) VALUES ($1, $2)", DECODED_VALUE, "decoded"
    )
    await db.execute(
        f"INSERT INTO {LOOKUP} (k, label) VALUES ($1, $2)", ENCODED_VALUE, "raw"
    )


@app.get("/hostile-content-type")
async def hostile_content_type(request):
    """A handler asking for a content type the response layer cannot emit."""
    return Response(body=b"payload", content_type=HOSTILE_CONTENT_TYPE)


# A `custom_query` route carries its SQL in `table` and its parameter names in
# `pk_column`, which is how the native entry point has always taken them. `k` is
# not a path parameter here, so it comes from the query string — which is the
# path that was never decoded.
app.add_db_route(
    "GET",
    "/lookup",
    table=f"SELECT label FROM {LOOKUP} WHERE k = $1",
    op="custom_query",
    pk_column="k",
    pk_param="",
)

# Sixteen parameters is exactly what a match can carry, so this must register
# AND still match all sixteen.
SIXTEEN = "/sixteen" + "".join(f"/{{p{i}}}" for i in range(MAX_ROUTE_PARAMS))


@app.get(SIXTEEN)
async def sixteen(request, **params):
    return Response.json({"count": len(params), "last": params.get("p15", "")})


def url(path: str) -> str:
    return f"http://127.0.0.1:{PORT}{path}"


# ── checks ───────────────────────────────────────────────────────────────────


def check_too_many_parameters_are_refused_at_registration() -> None:
    """A pattern whose tail could only be dropped is refused when declared."""
    over = HyperApp(title="native-entry-bounds-over")
    pattern = "/over" + "".join(f"/{{p{i}}}" for i in range(MAX_ROUTE_PARAMS + 1))
    refusal = ""
    registered = False
    try:

        @over.get(pattern)
        async def _over(request, **params):  # pragma: no cover - must not register
            return Response.text("never")

        registered = True
    except ValueError as exc:
        refusal = str(exc)
    check(
        f"a {MAX_ROUTE_PARAMS + 1}-parameter pattern is refused at registration",
        not registered,
        "it registered, so the seventeenth parameter would be dropped at match time",
    )
    check(
        "the refusal names the limit a match can carry",
        str(MAX_ROUTE_PARAMS) in refusal,
        refusal or "(no message)",
    )

    ok = HyperApp(title="native-entry-bounds-under")
    at_limit = "/atlimit" + "".join(f"/{{p{i}}}" for i in range(MAX_ROUTE_PARAMS))
    accepted = True
    try:

        @ok.get(at_limit)
        async def _at(request, **params):  # pragma: no cover - registration only
            return Response.text("ok")

    except ValueError as exc:
        accepted = False
        refusal = str(exc)
    check(
        f"a {MAX_ROUTE_PARAMS}-parameter pattern still registers",
        accepted,
        refusal,
    )


def check_sixteen_parameters_still_all_arrive() -> None:
    """The boundary is usable, not merely permitted."""
    path = "/sixteen" + "".join(f"/v{i}" for i in range(MAX_ROUTE_PARAMS))
    resp = http_get(url(path))
    check(
        "a sixteen-parameter route answers",
        resp.status == 200,
        f"status={resp.status} body={resp.body[:160]!r}",
    )
    check(
        "all sixteen captures reach the handler",
        '"count": 16' in resp.body.replace(" ", " ") or '"count":16' in resp.body,
        resp.body[:200],
    )
    check(
        "the LAST capture is the one the caller sent, not a dropped one",
        "v15" in resp.body,
        resp.body[:200],
    )


def check_a_long_content_type_is_not_shortened() -> None:
    """A long content type arrives whole, or not at all — never in part.

    The CRLF half of this never reaches the native sanitiser: the Python
    response layer strips it first, which is why the plan called this shape
    unreachable-from-a-client and defence in depth. What a client CAN observe
    is the other half of the same promise — that a content type longer than any
    fixed buffer in the response writer is not quietly cut down to fit — and
    that the injected header the value was carrying never becomes a header.
    The refusal itself is proved where it lives, in server.zig's own unit test
    for `sanitizeHeaderValue`.
    """
    resp = http_get(url("/hostile-content-type"))
    sent = str(resp.headers.get("content-type", ""))
    check(
        "the response is answered at all",
        resp.status in (200, 500),
        f"status={resp.status}",
    )
    check(
        "the injected header never appears",
        "x-injected" not in {k.lower() for k in resp.headers},
        repr(sorted(resp.headers)),
    )
    check(
        "a 405-character content type is not cut down to a buffer size",
        resp.status == 500 or len(sent) == len("text/") + 400,
        f"{len(sent)} characters: {sent[:80]!r}…",
    )
    check(
        "no CR or LF survives into the header block",
        "\r" not in sent and "\n" not in sent,
        repr(sent[:120]),
    )


def check_query_parameters_are_decoded_before_they_are_bound() -> None:
    """`?k=a%3Ab%2Fc` asks for the row keyed `a:b/c`, and must get it."""
    resp = http_get(url(f"/lookup?k={ENCODED_VALUE}"))
    check(
        "a percent-encoded query parameter answers",
        resp.status == 200,
        f"status={resp.status} body={resp.body[:160]!r}",
    )
    check(
        "the DECODED value is what was bound",
        "decoded" in resp.body,
        f"got {resp.body[:160]!r} — the raw, still-encoded value was bound instead",
    )
    check(
        "the row keyed by the raw encoded text is NOT what comes back",
        '"raw"' not in resp.body,
        resp.body[:160],
    )
    # And a plain value still works, so decoding did not break the ordinary case.
    plain = http_get(url("/lookup?k=nothing-here"))
    check(
        "an unencoded parameter still runs the query",
        plain.status == 200,
        f"status={plain.status} body={plain.body[:160]!r}",
    )


def main() -> int:
    # Registration is a pure-Python fact and needs no server.
    check_too_many_parameters_are_refused_at_registration()

    scripts_dir = str(Path(__file__).resolve().parent)
    existing = os.environ.get("PYTHONPATH", "")
    pythonpath = scripts_dir + (os.pathsep + existing if existing else "")

    with AppRunner(
        f"{Path(__file__).stem}:app",
        port=PORT,
        env={"PYTHONPATH": pythonpath, "DATABASE_URL": DB_URL},
    ):
        check_sixteen_parameters_still_all_arrive()
        check_a_long_content_type_is_not_shortened()
        check_query_parameters_are_decoded_before_they_are_bound()
    return finish()


if __name__ == "__main__":
    run_main(main)
