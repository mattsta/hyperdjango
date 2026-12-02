#!/usr/bin/env python3
"""Tests for PreValidationMiddleware — schema rejection before view dispatch.

Covers:
1. The 400 body is the framework's unified error shape — {"detail", "status",
   "errors"} with errors a field → messages map, matching Response.error and the
   OpenAPI Error component.
2. Multiple failures on one field collapse into that field's message list.
3. A view with no hyper_schema, a non-write method, and a non-JSON content type
   are all passed through untouched.
4. A malformed JSON body is a 400 too, distinguished by carrying no errors map.
5. A valid body populates request.hyper_validated and request.hyper_data.
6. PRE_VALIDATION gates the whole behaviour: with it off, a schema-carrying
   view is not validated at all and nothing is attached to the request.
"""

# hyper-test: unit

import json
import os
import sys
from unittest.mock import patch

os.environ["DJANGO_SETTINGS_MODULE"] = "tests.admin_settings"

import django

django.setup()

from django.test import RequestFactory

from hyperdjango.conf import DEFAULTS
from hyperdjango.middleware.validation import PreValidationMiddleware, _format_errors
from hyperdjango.validation.core import BaseModel, Field
from hyperdjango.validation.core.validator import ValidationError, ValidationErrors

PASS = 0
FAIL = 0
ERRORS: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    global PASS, FAIL
    if condition:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        msg = f"  FAIL  {name}" + (f": {detail}" if detail else "")
        print(msg)
        ERRORS.append(msg)


class CreateUserSchema(BaseModel):
    name: str = Field(min_length=3, max_length=10)
    age: int = Field(ge=0, le=150)


def create_user(request):
    return None


create_user.hyper_schema = CreateUserSchema


def plain_view(request):
    return None


def body_of(response) -> dict[str, object]:
    return json.loads(response.content.decode("utf-8"))


def enabled():
    """PRE_VALIDATION on, the way an application turns pre-validation on."""
    return patch.dict(DEFAULTS, {"PRE_VALIDATION": True})


def main() -> None:
    factory = RequestFactory()
    mw = PreValidationMiddleware(lambda request: None)

    # ── 0. The setting is the switch ──
    print("\n=== PRE_VALIDATION gate ===")

    check(
        "PRE_VALIDATION defaults to off",
        DEFAULTS["PRE_VALIDATION"] is False,
        repr(DEFAULTS["PRE_VALIDATION"]),
    )

    request = factory.post(
        "/users/",
        data=json.dumps({"name": "x", "age": -1}),
        content_type="application/json",
    )
    with patch.dict(DEFAULTS, {"PRE_VALIDATION": False}):
        check(
            "an invalid body passes through untouched while the setting is off",
            mw.process_view(request, create_user, (), {}) is None,
        )
    check(
        "nothing is attached to the request while the setting is off",
        # dynamic-attr: hyper_validated/hyper_data are attached to an HttpRequest
        # by the middleware itself; their ABSENCE is the assertion, and absence
        # has no native-syntax form.
        not hasattr(request, "hyper_validated") and not hasattr(request, "hyper_data"),
    )

    request = factory.post(
        "/users/",
        data=json.dumps({"name": "alice", "age": 30}),
        content_type="application/json",
    )
    with patch.dict(DEFAULTS, {"PRE_VALIDATION": False}):
        mw.process_view(request, create_user, (), {})
    check(
        "a valid body is not pre-parsed while the setting is off",
        # dynamic-attr: same as above — asserting the attribute was never set.
        not hasattr(request, "hyper_validated"),
    )

    request = factory.post("/users/", data="{not json", content_type="application/json")
    with patch.dict(DEFAULTS, {"PRE_VALIDATION": False}):
        check(
            "malformed JSON is the view's problem while the setting is off",
            mw.process_view(request, create_user, (), {}) is None,
        )

    # Everything below runs with pre-validation enabled.
    stack = enabled()
    stack.start()

    # ── 1. Error grouping is field → list of messages ──
    print("\n=== Error body shape ===")

    single = ValidationError("email", "Invalid email address")
    check(
        "a single failure maps its field to a one-message list",
        _format_errors(single) == {"email": ["Invalid email address"]},
        repr(_format_errors(single)),
    )

    multi = ValidationErrors(
        [
            ValidationError("name", "String too short"),
            ValidationError("age", "Value must be >= 0"),
        ]
    )
    check(
        "each field gets its own message list",
        _format_errors(multi)
        == {"name": ["String too short"], "age": ["Value must be >= 0"]},
        repr(_format_errors(multi)),
    )

    repeated = ValidationErrors(
        [
            ValidationError("name", "String too short"),
            ValidationError("name", "Must not contain digits"),
        ]
    )
    check(
        "two failures on one field share that field's list",
        _format_errors(repeated)
        == {"name": ["String too short", "Must not contain digits"]},
        repr(_format_errors(repeated)),
    )

    empty = ValidationErrors([])
    check("no failures yields an empty map", _format_errors(empty) == {})

    check(
        "the result is a mapping, not a list of records",
        isinstance(_format_errors(multi), dict),
    )

    # ── 2. The 400 response carries that shape ──
    print("\n=== 400 response ===")

    request = factory.post(
        "/users/",
        data=json.dumps({"name": "x", "age": -1}),
        content_type="application/json",
    )
    response = mw.process_view(request, create_user, (), {})
    check("invalid body is rejected", response is not None)
    check(f"status is 400 (got {response.status_code})", response.status_code == 400)

    body = body_of(response)
    check("body carries detail", body["detail"] == "Validation error")
    check("body carries status", body["status"] == 400)
    check("body carries errors", isinstance(body["errors"], dict), repr(body["errors"]))
    check(
        "the failing field is a key in errors",
        "name" in body["errors"] or "age" in body["errors"],
        repr(body["errors"]),
    )
    check(
        "every errors value is a list of strings",
        all(
            isinstance(v, list) and all(isinstance(m, str) for m in v)
            for v in body["errors"].values()
        ),
        repr(body["errors"]),
    )
    check(
        "the body has no keys beyond the unified shape",
        set(body) == {"detail", "status", "errors"},
        repr(sorted(body)),
    )

    # ── 3. Pass-through cases ──
    print("\n=== Pass-through ===")

    request = factory.post(
        "/plain/", data=json.dumps({"anything": 1}), content_type="application/json"
    )
    check(
        "a view with no schema is not validated",
        mw.process_view(request, plain_view, (), {}) is None,
    )

    request = factory.get("/users/")
    check(
        "a read method is not validated",
        mw.process_view(request, create_user, (), {}) is None,
    )

    request = factory.post("/users/", data="name=x", content_type="text/plain")
    check(
        "a non-JSON content type is not validated",
        mw.process_view(request, create_user, (), {}) is None,
    )

    # ── 4. Malformed JSON is a 400 with no errors map ──
    print("\n=== Malformed body ===")

    request = factory.post("/users/", data="{not json", content_type="application/json")
    response = mw.process_view(request, create_user, (), {})
    check("malformed JSON is rejected", response is not None)
    check(f"status is 400 (got {response.status_code})", response.status_code == 400)
    body = body_of(response)
    check("400 body carries detail", body["detail"] == "Invalid JSON body")
    check("400 body carries status", body["status"] == 400)
    # Both rejections are 400; what separates them is the errors map, which a
    # body that never parsed cannot have.
    check("a body that did not parse carries no errors map", "errors" not in body)

    # ── 5. A valid body reaches the view pre-validated ──
    print("\n=== Valid body ===")

    request = factory.post(
        "/users/",
        data=json.dumps({"name": "alice", "age": 30}),
        content_type="application/json",
    )
    check(
        "a valid body is not rejected",
        mw.process_view(request, create_user, (), {}) is None,
    )
    check("validated instance attached", request.hyper_validated.name == "alice")
    check(
        "plain data attached",
        request.hyper_data["name"] == "alice" and request.hyper_data["age"] == 30,
        repr(request.hyper_data),
    )

    stack.stop()

    print(f"\n{'=' * 60}")
    print(f"Results: {PASS} passed, {FAIL} failed")
    if ERRORS:
        print("\nFailures:")
        for e in ERRORS:
            print(f"  {e}")
    print("=" * 60)
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
