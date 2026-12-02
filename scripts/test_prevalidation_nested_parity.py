#!/usr/bin/env python3
# hyper-test: e2e
"""A nested request body is pre-validated natively, and refused as Python refuses it.

The native pre-GIL validator could check a nested model and every element of a
list of models, and name each failure by its dotted path, but it was never
given a nested schema: ``hyperdjango/native_schema.py`` described only a body
model's own scalar fields, so a declared body's nested fields reached the
interpreter unchecked whatever they held. And where the native pass did refuse,
it named only the first failure, in words of its own ("String too short",
"Field is required"), where the Python validator names every failing field in
its own words — so a client got a different ``errors`` map depending on which
layer refused the body.

Now the descriptor carries the nested model's schema and the list element's
schema, built by the same rules as the body's own; the native pass checks every
field it describes and reports every failure keyed and worded as Python keys
and words it. Beside that, three ways it could refuse a body Python accepts are
closed: a body its JSON parser cannot read (``NaN``, a repeated key) is passed
to Python instead of answered "Invalid JSON"; a string's length is not checked
where Python measures it after a case conversion (``"ß".upper()`` is ``"SS"``);
and a model with a ``mode="before"`` model validator, which may rewrite the
mapping, is not described at all.

Proved here against one app served twice, with ``PRE_VALIDATION`` on and off:
for every body below that fails only in ways the native pass checks, the native
refusal happens before the middleware chain runs, and its ``errors`` map is
EXACTLY the map Python answers with the setting off — nested fields, list
elements, elements that are not objects, nulls, several failures at once, a
body that is not an object. And every body Python accepts is accepted with the
setting on.

Measured peak RSS: 317 MB (run JSON peak_rss_mb).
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
from hyperdjango.testkit import check, finish, run_main  # noqa: E402
from hyperdjango.testkit.e2e import AppRunner  # noqa: E402
from hyperdjango.testkit.reads import (  # noqa: E402
    JSONObject,
    field,
    obj,
    parse_json_object,
)
from hyperdjango.validation.core import BaseModel, Field, model_validator  # noqa: E402

PORT_ON = TEST_PORTS["prevalidation_nested_on"]
PORT_OFF = TEST_PORTS["prevalidation_nested_off"]


# ── App under test ───────────────────────────────────────────────────────────


class Contact(BaseModel):
    email: str = Field(min_length=3, max_length=40)
    ok: bool = False
    # Python measures the upper-cased value: "ß" is "SS", two characters.
    code: str = Field(default="AB", min_length=2, to_upper=True)


class Loose(BaseModel):
    """A before-validator fills what the body leaves out."""

    name: str

    @model_validator(mode="before")
    @classmethod
    def _fill(cls, data):
        if isinstance(data, dict) and "name" not in data:
            return {**data, "name": "filled"}
        return data


class Line(BaseModel):
    sku: str
    # An int: Python takes a whole float here, so the native pass must not
    # check it.
    qty: int = 1
    contact: Contact | None = None


class Order(BaseModel):
    title: str
    contact: Contact
    lines: list[Line] = Field(default_factory=list)
    backup: Contact | None = None
    loose: Loose | None = None
    score: float = 0.0


app = HyperApp(title="prevalidation-nested")

# POSTs that entered the middleware chain: a native refusal moves nothing.
CALLS = {"chain": 0, "orders": 0}


@app.use
async def count_chain(request, call_next):
    if request.method == "POST":
        CALLS["chain"] += 1
    return await call_next(request)


@app.post("/orders")
async def create_order(request, order: Order):
    CALLS["orders"] += 1
    return Response.json({"lines": len(order.lines)}, status=201)


@app.get("/calls")
async def calls(request):
    return Response.json(CALLS)


# ── Harness ──────────────────────────────────────────────────────────────────


@dataclass(slots=True)
class Reply:
    status: int
    body: bytes

    def json(self) -> JSONObject:
        """The body as a JSON object; a body that is not one raises, naming
        what it held."""
        return parse_json_object(self.body.decode("utf-8"))


def _send(port: int, method: str, path: str, body: bytes = b"") -> Reply:
    head = (
        f"{method} {path} HTTP/1.1\r\n"
        f"Host: 127.0.0.1:{port}\r\n"
        "Content-Type: application/json\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Connection: close\r\n\r\n"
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
    return Reply(status=int(first[1]) if len(first) > 1 else 0, body=payload)


def _chain_calls(port: int) -> int:
    return field(_send(port, "GET", "/calls").json(), "chain", int)


GOOD = {"email": "abc@example.com"}

# Bodies that fail only in ways the native pass checks, each with what it
# exercises.
REFUSED: list[tuple[str, bytes]] = [
    (
        "a nested field below its length",
        json.dumps({"title": "t", "contact": {"email": "ab"}}).encode(),
    ),
    (
        "a nested required field missing",
        json.dumps({"title": "t", "contact": {}}).encode(),
    ),
    (
        "a nested model given a scalar",
        json.dumps({"title": "t", "contact": 5}).encode(),
    ),
    (
        "a nested model given null",
        json.dumps({"title": "t", "contact": None}).encode(),
    ),
    (
        "an optional nested model given a string",
        json.dumps({"title": "t", "contact": GOOD, "backup": "x"}).encode(),
    ),
    (
        "list elements: not objects, a bad field, a bad nested field",
        json.dumps(
            {
                "title": "t",
                "contact": GOOD,
                "lines": [
                    5,
                    {"sku": 1},
                    {"sku": "s", "contact": {"email": "a\u0001bc"}},
                    "x",
                ],
            }
        ).encode(),
    ),
    (
        "several failures at once, at every depth",
        json.dumps(
            {
                "title": None,
                "contact": {"email": "x", "ok": "yes"},
                "lines": "not-a-list",
            }
        ).encode(),
    ),
    (
        "every required field missing",
        b"{}",
    ),
    (
        "a body that is not an object",
        b"[1, 2]",
    ),
]

# Bodies Python accepts: each must be accepted with the native pass on.
ACCEPTED: list[tuple[str, bytes]] = [
    ("a valid body", json.dumps({"title": "t", "contact": GOOD}).encode()),
    (
        "a whole float for an int inside a list element",
        json.dumps(
            {"title": "t", "contact": GOOD, "lines": [{"sku": "s", "qty": 5.0}]}
        ).encode(),
    ),
    (
        "null in an optional nested model",
        json.dumps({"title": "t", "contact": GOOD, "backup": None}).encode(),
    ),
    (
        "a string whose case conversion lengthens it into range",
        json.dumps(
            {"title": "t", "contact": {"email": "abc@example.com", "code": "ß"}}
        ).encode(),
    ),
    (
        "a nested model whose before-validator fills a missing field",
        json.dumps({"title": "t", "contact": GOOD, "loose": {}}).encode(),
    ),
    (
        "a NaN token Python's JSON reader reads",
        b'{"title": "t", "contact": {"email": "abc@example.com"}, "score": NaN}',
    ),
    (
        "a repeated key Python's JSON reader reads as its last value",
        b'{"title": 5, "title": "t", "contact": {"email": "abc@example.com"}}',
    ),
]


def _refusals_off() -> dict[str, Reply]:
    runner = AppRunner(
        module_app="scripts.test_prevalidation_nested_parity:app",
        port=PORT_OFF,
        env={"HYPER_PRE_VALIDATION": "0"},
    )
    runner.start()
    try:
        out: dict[str, Reply] = {}
        for name, body in REFUSED:
            out[name] = _send(PORT_OFF, "POST", "/orders", body)
        for name, body in ACCEPTED:
            reply = _send(PORT_OFF, "POST", "/orders", body)
            check(
                f"Python accepts {name}",
                reply.status == 201,
                f"{reply.status} {reply.body[:200]!r}",
            )
        return out
    finally:
        runner.stop()


def _compare_on(python: dict[str, Reply]) -> None:
    runner = AppRunner(
        module_app="scripts.test_prevalidation_nested_parity:app",
        port=PORT_ON,
        env={"HYPER_PRE_VALIDATION": "1"},
    )
    runner.start()
    try:
        for name, body in REFUSED:
            before = _chain_calls(PORT_ON)
            reply = _send(PORT_ON, "POST", "/orders", body)
            after = _chain_calls(PORT_ON)
            py = python[name]
            check(
                f"{name}: Python refuses it with 400",
                py.status == 400,
                f"{py.status} {py.body[:300]!r}",
            )
            # The refusal carries its errors map; a body without one fails here.
            py_errors = obj(py.json(), "errors")
            check(
                f"{name}: refused natively, before the middleware chain",
                reply.status == 400 and after == before,
                f"{reply.status} chain {before}->{after} {reply.body[:200]!r}",
            )
            native_errors = obj(reply.json(), "errors")
            check(
                f"{name}: the native errors map is Python's",
                native_errors == py_errors,
                f"native={native_errors!r} python={py_errors!r}",
            )
        for name, body in ACCEPTED:
            reply = _send(PORT_ON, "POST", "/orders", body)
            check(
                f"with the native pass on, {name} is accepted",
                reply.status == 201,
                f"{reply.status} {reply.body[:300]!r}",
            )
    finally:
        runner.stop()


def main() -> bool:
    print("=" * 70)
    print("Nested body pre-validation: native refusal == Python refusal")
    print("=" * 70)
    python = _refusals_off()
    _compare_on(python)
    return finish()


if __name__ == "__main__":
    run_main(main)
