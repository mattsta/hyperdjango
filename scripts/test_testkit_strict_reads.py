#!/usr/bin/env python3
"""The strict response reader fails at the read, naming the field.

``hyperdjango.testkit.reads`` and ``E2EResponse.expect``/``.field`` replace the
lenient ``_json(r).get("field", default)`` idiom in e2e tests: a renamed or
removed field must raise where it is read, naming its path, the expected type,
what was found and the body — never read as a default a later check accepts.

Each reader is driven here on a present field of the right type, a missing
field, a field of the wrong type, ``null`` (distinct from absence), a step
through a scalar, list indexing, and a body that is not JSON. No server: the
``E2EResponse`` is built directly.
"""

# hyper-test: unit

from collections.abc import Callable

from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.e2e import E2EResponse
from hyperdjango.testkit.reads import (
    E2EContractError,
    arr,
    field,
    has,
    ints,
    nullable,
    nullable_obj,
    obj,
    objs,
    optional,
    strs,
)
from hyperdjango.types import JSONValue

BODY: JSONValue = {
    "id": "req-1",
    "count": 3,
    "ratio": 2,
    "share": 0.5,
    "open": True,
    "client_app": None,
    "snapshot": {"client_app": "checkout", "rate_card": {"name": "peak"}},
    "lines": [{"provider": "acme"}, {"provider": "globex"}],
    "tags": ["a", "b"],
    "ids": [1, 2],
    "mixed": [{"x": 1}, 2],
}


def _raises(fn: Callable[[], JSONValue], *needles: str) -> str:
    """The message of the E2EContractError ``fn`` raises ("" when it does not
    raise); every needle must appear in it."""
    try:
        fn()
    except E2EContractError as error:
        message = str(error)
        return message if all(n in message for n in needles) else f"MISSING {message}"
    return ""


def _check_raises(name: str, fn: Callable[[], JSONValue], *needles: str) -> None:
    message = _raises(fn, *needles)
    check(name, message != "" and not message.startswith("MISSING"), message)


def test_required_scalars() -> None:
    print("\n=== field: present, typed, never a default ===")
    check("a str reads", field(BODY, "id", str) == "req-1")
    check("an int reads", field(BODY, "count", int) == 3)
    check("a bool reads", field(BODY, "open", bool) is True)
    check("a float reads", field(BODY, "share", float) == 0.5)
    ratio = field(BODY, "ratio", float)
    check("a JSON integer reads as a float", ratio == 2.0 and isinstance(ratio, float))
    check("a nested path reads", field(BODY, "snapshot.rate_card.name", str) == "peak")
    check("a list index reads", field(BODY, "lines.1.provider", str) == "globex")
    _check_raises(
        "a missing field raises naming the path and 'missing'",
        lambda: field(BODY, "key", str),
        "'key'",
        "expected str",
        "missing",
        "req-1",
    )
    _check_raises(
        "a wrong type raises naming both types",
        lambda: field(BODY, "count", str),
        "'count'",
        "expected str",
        "found int",
    )
    _check_raises(
        "null is not a required str",
        lambda: field(BODY, "client_app", str),
        "found null",
    )
    _check_raises(
        "a bool is not an int", lambda: field(BODY, "open", int), "found bool"
    )
    _check_raises(
        "a missing intermediate object names the step",
        lambda: field(BODY, "quote.total", str),
        "'quote' absent",
    )
    _check_raises(
        "a step through a scalar is refused",
        lambda: field(BODY, "id.value", str),
        "cannot read 'value'",
    )
    _check_raises(
        "an index past the list is missing",
        lambda: field(BODY, "lines.5.provider", str),
        "list of 2",
    )


def test_null_and_absence() -> None:
    print("\n=== nullable, optional, has: presence and null are distinct ===")
    check("a present null reads as None", nullable(BODY, "client_app", str) is None)
    check(
        "a present value reads through nullable",
        nullable(BODY, "snapshot.client_app", str) == "checkout",
    )
    _check_raises(
        "nullable still requires presence (the vacuous-None case)",
        lambda: nullable(BODY, "retired_app", str),
        "'retired_app'",
        "missing",
    )
    _check_raises(
        "nullable refuses a wrong non-null type",
        lambda: nullable(BODY, "count", str),
        "found int",
    )
    check("an absent optional reads None", optional(BODY, "cursor", str) is None)
    check("a present optional reads", optional(BODY, "id", str) == "req-1")
    _check_raises(
        "a present optional of the wrong type raises",
        lambda: optional(BODY, "count", str),
        "found int",
    )
    check("has sees a present null", has(BODY, "client_app"))
    check("has sees a nested key", has(BODY, "snapshot.rate_card"))
    check("has does not see an absent key", not has(BODY, "cursor"))


def test_containers() -> None:
    print("\n=== obj, arr, objs, strs, ints ===")
    check("obj reads an object", obj(BODY, "snapshot.rate_card") == {"name": "peak"})
    check("obj of the empty path is the body", obj(BODY) is BODY)
    _check_raises("obj refuses a list", lambda: obj(BODY, "lines"), "found list")
    check("nullable_obj reads null as None", nullable_obj(BODY, "client_app") is None)
    check(
        "nullable_obj reads an object",
        nullable_obj(BODY, "snapshot") == obj(BODY, "snapshot"),
    )
    check("arr reads a list", arr(BODY, "tags") == ["a", "b"])
    _check_raises(
        "arr refuses an object", lambda: arr(BODY, "snapshot"), "found object"
    )
    _check_raises("arr of a missing key raises", lambda: arr(BODY, "items"), "missing")
    check(
        "objs reads a list of objects",
        [x["provider"] for x in objs(BODY, "lines")] == ["acme", "globex"],
    )
    _check_raises(
        "objs names the item that is not an object",
        lambda: objs(BODY, "mixed"),
        "'mixed.1'",
        "expected object",
    )
    check("strs reads a list of strings", strs(BODY, "tags") == ["a", "b"])
    check("ints reads a list of integers", ints(BODY, "ids") == [1, 2])
    _check_raises("strs names the wrong item", lambda: strs(BODY, "ids"), "'ids.0'")


def _response(status: int, body: str) -> E2EResponse:
    return E2EResponse(
        status=status,
        headers={},
        body=body,
        method="POST",
        url="http://127.0.0.1:1/api/v1/requests",
    )


def test_response_reads() -> None:
    print("\n=== E2EResponse.expect / .field / .object name the request ===")
    ok = _response(201, '{"id": "req-9", "items": []}')
    check(
        "expect returns the object at the status",
        ok.expect(201) == {"id": "req-9", "items": []},
    )
    check(
        "expect accepts any of several statuses", ok.expect(200, 201)["id"] == "req-9"
    )
    check("field reads the body", ok.field("id", str) == "req-9")
    _check_raises(
        "expect refuses another status, naming method, url, status and body",
        lambda: ok.expect(200),
        "POST http://127.0.0.1:1/api/v1/requests -> 201",
        "expected status 200",
        "req-9",
    )
    _check_raises(
        "a response field read names the request",
        lambda: ok.field("key", str),
        "-> 201",
        "'key'",
        "missing",
    )
    html = _response(500, "<html>boom</html>")
    _check_raises(
        "a body that is not JSON raises, never reads as {}",
        lambda: html.object(),
        "not JSON",
        "<html>boom",
        "-> 500",
    )
    listed = _response(200, "[1, 2]")
    _check_raises("a list body is not an object", lambda: listed.object(), "found list")
    check("expect_list reads a list body", listed.expect_list(200) == [1, 2])
    _check_raises(
        "expect_list refuses an object body",
        lambda: ok.expect_list(201),
        "expected JSON list",
    )


def main() -> bool:
    test_required_scalars()
    test_null_and_absence()
    test_containers()
    test_response_reads()
    return finish()


if __name__ == "__main__":
    run_main(main)
