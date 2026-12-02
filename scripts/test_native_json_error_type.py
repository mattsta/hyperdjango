"""Malformed JSON raises ValueError, on every path that parses it.

The native SIMD parser reported every malformed-input failure through
``py.setError``, which raises ``RuntimeError`` — the exception a C extension
raises when something went wrong INSIDE it, not when its caller handed it bad
bytes. ``json.loads`` raises ``JSONDecodeError``, a ``ValueError``, so a caller
that wrote the idiomatic ``except ValueError:`` around the platform's parser did
not catch a parse failure at all: the RuntimeError went past it. Callers had to
know about it one at a time, and the ones that did carried
``except (ValueError, RuntimeError)`` with a comment explaining the native
parser — the admin's JSON column coercion, the JSON body validator, the fixture
loader, the test client's ``.json()``.

The failure that discipline is guarding against is not hypothetical. A textarea
typo in a JSONB admin field, or a malformed body posted to a validated endpoint,
would have surfaced as a 500 from a RuntimeError nobody caught, instead of a
form error beside the field and a 400.

``py.zig`` has had ``setValueError`` for input validation since the error
contract was written down. This test proves every JSON parse failure now goes
through it:

  1. the flat native entry point raises ValueError for eleven malformed shapes;
  2. the exception is NOT a RuntimeError — a subclass relationship would let the
     old catch sites keep passing;
  3. a request body that is not JSON is a 400 with the platform's error shape,
     not a 500;
  4. the admin's JSON-column coercion turns the same text into the ValueError
     its form-error path expects.

# hyper-test: unit
"""

import asyncio

from hyperdjango.admin.utils import _coerce_value
from hyperdjango.exceptions import HTTPException
from hyperdjango.native import fast_json_loads
from hyperdjango.request import Request
from hyperdjango.testkit import check, finish, run_main

MALFORMED = (
    ("empty", ""),
    ("bare comma", ","),
    ("unterminated object", '{"a": 1'),
    ("unterminated array", "[1, 2"),
    ("unterminated string", '"abc'),
    ("missing colon", '{"a" 1}'),
    ("non-string key", "{1: 2}"),
    ("trailing garbage in object", '{"a": 1,,}'),
    ("bad literal", "tru"),
    ("bare minus", "-"),
    ("unexpected character", "@"),
)


def _raised(text: str) -> BaseException | None:
    try:
        fast_json_loads(text)
    except BaseException as exc:  # noqa: BLE001 - the type IS the subject
        return exc
    return None


def _parser_raises_value_error() -> None:
    for name, text in MALFORMED:
        exc = _raised(text)
        check(
            f"{name}: rejected",
            exc is not None,
            f"parsed {text!r} without complaint",
        )
        if exc is None:
            continue
        check(
            f"{name}: ValueError",
            isinstance(exc, ValueError),
            f"{type(exc).__name__}: {exc}",
        )
        check(
            f"{name}: not a RuntimeError",
            not isinstance(exc, RuntimeError),
            f"{type(exc).__name__}: {exc}",
        )


async def _request_body_is_a_400() -> None:
    request = Request(
        method="POST",
        path="/x",
        headers={"content-type": "application/json"},
        body=b'{"a": 1',
    )
    status = 0
    try:
        await request.json()
    except HTTPException as exc:
        status = exc.status_code
    check("malformed request body is a 400", status == 400, f"status {status}")


def _admin_json_column_is_a_form_error() -> None:
    exc: BaseException | None = None
    try:
        _coerce_value('{"a": 1', dict)
    except BaseException as caught:  # noqa: BLE001 - the type IS the subject
        exc = caught
    check(
        "admin JSON column: ValueError naming the problem",
        isinstance(exc, ValueError) and "not valid JSON" in str(exc),
        f"{type(exc).__name__}: {exc}",
    )


def _well_formed_still_parses() -> None:
    check("object parses", fast_json_loads('{"a": [1, 2]}') == {"a": [1, 2]})
    check("scalar parses", fast_json_loads("12") == 12)
    check(
        "admin JSON column accepts a mapping",
        _coerce_value('{"a": 1}', dict) == {"a": 1},
    )


def main() -> bool:
    _parser_raises_value_error()
    asyncio.run(_request_body_is_a_400())
    _admin_json_column_is_a_form_error()
    _well_formed_still_parses()
    return finish()


if __name__ == "__main__":
    run_main(main)
