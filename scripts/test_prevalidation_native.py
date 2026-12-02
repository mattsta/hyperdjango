"""A request body the server can rule out is ruled out before the GIL.

``PRE_VALIDATION`` promises that incoming request bodies are checked in the
native extension before the interpreter is acquired, so the check runs in
parallel across every worker and a certainly-wrong body never competes for the
GIL at all. The validator that does it existed and was correct; nothing reached
it. Every route registered through the enhanced path, and only a registration
entry point nobody called could attach a schema, so the whole feature was
unreachable from a running application.

It is reachable now: a handler declares the body it accepts by naming a
validation model as the type of a parameter (``hyperdjango.body``), and the
route it is registered on gets that shape attached to it in the native server.
The route is otherwise unchanged — same dispatch, same middleware chain — with a
filter in front of it.

Two properties are asserted, and the second matters as much as the first:

* a body that violates the declared shape is answered 400, with the framework's
  unified ``{"detail","status","errors"}`` body, before the middleware chain
  runs — Python refuses the same body too, but only after the chain;
* a body the native pass cannot be sure about reaches the handler untouched.
  The native pass is a filter, never the authority — it may only reject what
  the Python validator would certainly reject too, so an ``int`` field given a
  whole-valued float (which Python accepts and coerces) must pass through.

And with the setting off, the same bad body is refused by Python, after the
middleware chain, with the same ``errors`` key.

# hyper-test: e2e
"""

from __future__ import annotations

import json
import socket
import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import TEST_PORTS  # noqa: E402

from hyperdjango import HyperApp, Response  # noqa: E402
from hyperdjango.testkit.e2e import AppRunner  # noqa: E402
from hyperdjango.testkit.reads import JSONObject, obj, parse_json_object  # noqa: E402
from hyperdjango.testkit.reads import field as read_field  # noqa: E402
from hyperdjango.validation.core import BaseModel, Field  # noqa: E402

PORT_ON = TEST_PORTS["prevalidation_native_on"]
PORT_OFF = TEST_PORTS["prevalidation_native_off"]


# ── App under test ───────────────────────────────────────────────────────────


class CreateNote(BaseModel):
    """The body shape /notes accepts."""

    title: str = Field(min_length=3, max_length=40)
    body: str
    # Deliberately an int: the native pass must NOT check it, because Python
    # accepts a whole-valued float here and coerces it.
    revision: int = 1
    pinned: bool = False
    tags: list[str] = Field(default_factory=list)


app = HyperApp(title="prevalidation-fixture")

# Counts handler entries, and POSTs that entered the middleware chain. A
# rejection before the GIL moves neither; the Python validator refuses the same
# body too, but only after the chain ran — which is how the tests tell a native
# rejection from a Python one.
HANDLER_CALLS = {"notes": 0, "free": 0, "chain": 0}


@app.use
async def count_chain(request, call_next):
    if request.method == "POST":
        HANDLER_CALLS["chain"] += 1
    return await call_next(request)


# The declaration: the body parameter's type.
@app.post("/notes")
async def create_note(request, note: CreateNote):
    HANDLER_CALLS["notes"] += 1
    return Response.json({"created": True, "title": note.title}, status=201)


@app.post("/free")
async def free_form(request):
    """No declared shape: every body reaches the handler."""
    HANDLER_CALLS["free"] += 1
    return Response.json({"ok": True}, status=201)


@app.get("/handler-calls")
async def handler_calls(request):
    return Response.json(HANDLER_CALLS)


# ── Harness ──────────────────────────────────────────────────────────────────

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}" + (f" ({detail})" if detail else ""))
    else:
        FAIL += 1
        print(f"  FAIL  {name}: {detail}")


@dataclass(slots=True)
class HttpReply:
    status: int
    body: bytes

    def json(self) -> JSONObject:
        """The body as a JSON object; a body that is not one raises, naming
        what it held."""
        return parse_json_object(self.body.decode("utf-8"))


def request(port: int, method: str, path: str, body: bytes = b"") -> HttpReply:
    head = (
        f"{method} {path} HTTP/1.1\r\n"
        f"Host: 127.0.0.1:{port}\r\n"
        f"Content-Type: application/json\r\n"
        f"Content-Length: {len(body)}\r\n"
        f"Connection: close\r\n\r\n"
    ).encode()
    with socket.create_connection(("127.0.0.1", port), timeout=10.0) as s:
        s.settimeout(10.0)
        s.sendall(head + body)
        raw = b""
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            raw += chunk
    head_bytes, _, payload = raw.partition(b"\r\n\r\n")
    first = head_bytes.split(b"\r\n", 1)[0].split(b" ")
    status = int(first[1]) if len(first) > 1 else 0
    return HttpReply(status=status, body=payload)


def post_json(port: int, path: str, payload: dict[str, object]) -> HttpReply:
    return request(port, "POST", path, json.dumps(payload).encode())


def handler_call_count(port: int, key: str) -> int:
    reply = request(port, "GET", "/handler-calls")
    return read_field(reply.json(), key, int)


VALID = {"title": "a real title", "body": "some body text"}


def assert_rejected_before_the_handler(
    port: int, name: str, payload: dict[str, object], field: str | None
) -> None:
    """A body the declared shape rules out: 400, unified body, chain untouched."""
    before = handler_call_count(port, "notes")
    chain_before = handler_call_count(port, "chain")
    reply = post_json(port, "/notes", payload)
    after = handler_call_count(port, "notes")
    chain_after = handler_call_count(port, "chain")

    check(f"{name} answers 400", reply.status == 400, f"status={reply.status}")
    parsed = reply.json()
    detail = read_field(parsed, "detail", str)
    check(
        f"{name} uses the unified error body",
        read_field(parsed, "status", int) == 400,
        f"detail={detail!r} {reply.body[:200]!r}",
    )
    if field is not None:
        errors = obj(parsed, "errors")
        check(
            f"{name} names the field that failed",
            any(field in k for k in errors),
            repr(errors),
        )
    check(
        f"{name} never reached the handler",
        after == before,
        f"handler calls {before} -> {after}",
    )
    check(
        f"{name} was refused before the middleware chain (natively)",
        chain_after == chain_before,
        f"chain calls {chain_before} -> {chain_after}",
    )


def run_with_prevalidation_on(port: int) -> None:
    print("\n── PRE_VALIDATION on ──")

    # A valid body goes all the way through.
    before = handler_call_count(port, "notes")
    reply = post_json(port, "/notes", VALID)
    check("a valid body is created", reply.status == 201, f"status={reply.status}")
    check(
        "a valid body reaches the handler",
        handler_call_count(port, "notes") == before + 1,
    )

    # Everything the declared shape rules out, ruled out before the GIL.
    assert_rejected_before_the_handler(
        port, "a missing required field", {"title": "a real title"}, "body"
    )
    assert_rejected_before_the_handler(
        port,
        "a field of the wrong type",
        {"title": 12345, "body": "some body text"},
        "title",
    )
    assert_rejected_before_the_handler(
        port, "a string below its minimum length", {"title": "ab", "body": "b"}, "title"
    )
    assert_rejected_before_the_handler(
        port,
        "a string above its maximum length",
        {"title": "x" * 41, "body": "b"},
        "title",
    )
    assert_rejected_before_the_handler(
        port,
        "a list field given a scalar",
        {"title": "a real title", "body": "b", "tags": "not-a-list"},
        "tags",
    )
    assert_rejected_before_the_handler(
        port,
        "a bool field given a string",
        {"title": "a real title", "body": "b", "pinned": "yes"},
        "pinned",
    )

    # A body that is not JSON at all: rejected, and with only a detail, since
    # there is no field to attribute it to.
    before = handler_call_count(port, "notes")
    reply = request(port, "POST", "/notes", b"{not json at all")
    check("a body that is not JSON answers 400", reply.status == 400, f"{reply.status}")
    check(
        "a body that is not JSON never reached the handler",
        handler_call_count(port, "notes") == before,
    )

    # ── The filter must not over-reject ──────────────────────────────────────
    # An int field given a whole-valued float is ACCEPTED by the Python
    # validator, which coerces it. The native pass must therefore not check int
    # fields at all — if it did, this valid request would become a 400 that no
    # application code could explain.
    before = handler_call_count(port, "notes")
    reply = post_json(port, "/notes", {**VALID, "revision": 5.0})
    check(
        "a whole-valued float for an int field is left to Python",
        reply.status == 201,
        f"status={reply.status} body={reply.body[:160]!r}",
    )
    check(
        "and it reached the handler",
        handler_call_count(port, "notes") == before + 1,
    )

    # A length is a count of characters, as Python's len() counts it: forty
    # accented letters are forty characters in eighty UTF-8 bytes, inside
    # max_length=40. Measured in bytes the native pass refused them — a valid
    # request turned into a 400 the handler never saw.
    before = handler_call_count(port, "notes")
    reply = post_json(port, "/notes", {**VALID, "title": "é" * 40})
    check(
        "forty two-byte characters fit max_length=40",
        reply.status == 201,
        f"status={reply.status} body={reply.body[:160]!r}",
    )
    check(
        "and they reached the handler",
        handler_call_count(port, "notes") == before + 1,
    )
    assert_rejected_before_the_handler(
        port,
        "forty-one two-byte characters",
        {**VALID, "title": "é" * 41},
        "title",
    )

    # A str field refuses NUL and the C0 controls other than TAB/LF/CR, in
    # Python — and the native pass refuses the same ones, before the GIL.
    assert_rejected_before_the_handler(
        port,
        "a NUL in a str field",
        {**VALID, "body": "before\u0000after"},
        "body",
    )
    assert_rejected_before_the_handler(
        port,
        "a unit separator in a str field",
        {**VALID, "title": "a real\u001ftitle"},
        "title",
    )
    before = handler_call_count(port, "notes")
    reply = post_json(port, "/notes", {**VALID, "body": "line one\n\tline two\r\n"})
    check(
        "TAB, LF and CR are text and pass",
        reply.status == 201,
        f"status={reply.status} body={reply.body[:160]!r}",
    )
    check(
        "and that body reached the handler",
        handler_call_count(port, "notes") == before + 1,
    )

    # An unknown extra key is not the native pass's business either.
    reply = post_json(port, "/notes", {**VALID, "surprise": {"deep": [1, 2, 3]}})
    check(
        "an unknown extra key is passed through", reply.status == 201, f"{reply.status}"
    )

    # A route with no declared shape accepts anything.
    before = handler_call_count(port, "free")
    reply = post_json(port, "/free", {"anything": [1, "two", None]})
    check("a route with no declared shape accepts anything", reply.status == 201)
    check(
        "and its handler ran",
        handler_call_count(port, "free") == before + 1,
    )


def run_with_prevalidation_off(port: int) -> None:
    print("\n── PRE_VALIDATION off ──")
    # The setting is the switch for the native pass: with it off, no schema is
    # attached and the same body the native pass would have refused enters the
    # middleware chain — and the Python validator refuses it there, with the
    # same unified body keyed by the same field.
    before = handler_call_count(port, "notes")
    chain_before = handler_call_count(port, "chain")
    reply = post_json(port, "/notes", {"title": 12345, "body": "b"})
    check(
        "with the setting off the body enters the chain",
        handler_call_count(port, "chain") == chain_before + 1,
        f"status={reply.status}",
    )
    check(
        "and Python refuses it with the same errors key",
        reply.status == 400 and "title" in obj(reply.json(), "errors"),
        repr(reply.body[:200]),
    )
    check(
        "before the handler",
        handler_call_count(port, "notes") == before,
    )


def main() -> int:
    print("=" * 70)
    print("Pre-GIL request body validation")
    print("=" * 70)

    runner_on = AppRunner(
        module_app="scripts.test_prevalidation_native:app",
        port=PORT_ON,
        env={"HYPER_PRE_VALIDATION": "1"},
    )
    runner_on.start()
    try:
        run_with_prevalidation_on(PORT_ON)
    finally:
        runner_on.stop()

    runner_off = AppRunner(
        module_app="scripts.test_prevalidation_native:app",
        port=PORT_OFF,
        env={"HYPER_PRE_VALIDATION": "0"},
    )
    runner_off.start()
    try:
        run_with_prevalidation_off(PORT_OFF)
    finally:
        runner_off.stop()

    print(f"\nResults: {PASS} passed, {FAIL} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
