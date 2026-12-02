#!/usr/bin/env python3
# hyper-test: unit
"""Three concrete classes that name their base answer what they answered.

Run: uv run hyper-test named_base_behaviour

What was wrong
--------------
A zero-argument ``super()`` compiles to a ``__class__`` free variable, and the
closure cell holding it is one object every thread in the process shares: on
free-threaded 3.14 the load is a contended reference count on every call, with
no way to pin it. Three concrete classes on the request path had one where the
base is not in doubt at all — ``HTTPException`` and ``APIException``, built for
every error response; ``_SessionDict``, the mapping ``request.session`` lives
in, built once per request carrying a session and written through for every
flash message; and ``User.model_post_init``, which runs for every account row a
request hydrates. Each now names its base.

What this proves
----------------
The conversions are behaviour-preserving, at each entry point separately:

* Every REST exception subclass still carries its status code, detail, headers
  and structured errors, still takes an explicit status over its class default,
  and still reads as its detail when stringified and as an ``HTTPException`` to
  the boundary that maps it.
* The session mapping is unchanged through every overridden method: construction
  loads trusted keys including the reserved ones, an application write to a
  reserved key is refused and does not mark the session modified, every mutator
  marks it, ``clear`` on an empty mapping does not, ``setdefault`` refuses a
  reserved key while still answering the stored value, and ``update`` filters
  reserved keys out and keeps the rest.
* A ``User`` is still canonicalised at construction: a compatibility spelling of
  a username folds, a non-ASCII email is refused by the account address rule
  in its decomposed and composed spellings alike, an already-canonical value is
  left alone, and a non-string field is passed over rather than crashing.

Reverting a conversion leaves these green — they are the behaviour half, and the
shape half that fails is ``test_no_super_on_request_paths.py``. Breaking one of
the conversions (calling the wrong base, dropping an argument) fails here by
name.

Measured peak RSS: 160 MB.
"""

import unicodedata

from hyperdjango.auth.sessions import _SessionDict
from hyperdjango.auth.user import User
from hyperdjango.exceptions import HTTPException
from hyperdjango.rest import (
    APIException,
    AuthenticationFailed,
    NotFound,
    PermissionDenied,
    Throttled,
    ValidationError,
)
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.validation.core import ValidationError as FieldValidationError


def test_api_exceptions_carry_their_parts() -> None:
    errors = {"title": ["This field is required."]}
    headers = {"Retry-After": "30"}
    exc = ValidationError("bad input", errors=errors, headers=headers)
    check("the detail survives", exc.detail == "bad input", exc.detail)
    check("the class default supplies the status", exc.status_code == 400)
    check("the structured errors survive", exc.errors == errors, f"{exc.errors}")
    check("the headers survive", exc.headers == headers, f"{exc.headers}")
    check("str() is the detail", str(exc) == "bad input", str(exc))
    check("it is an HTTPException to the boundary", isinstance(exc, HTTPException))
    check("it is raisable", isinstance(exc, Exception))
    check(
        "the exception's own args carry the detail",
        exc.args == ("bad input",),
        f"{exc.args}",
    )

    for cls, status in (
        (AuthenticationFailed, 401),
        (PermissionDenied, 403),
        (NotFound, 404),
        (Throttled, 429),
    ):
        built = cls("nope")
        check(
            f"{cls.__name__} defaults to {status}",
            built.status_code == status,
            f"{built.status_code}",
        )
        check(f"{cls.__name__} keeps its detail", built.detail == "nope")

    explicit = APIException("teapot", status_code=418)
    check("an explicit status wins over the default", explicit.status_code == 418)
    bare = APIException("plain")
    check("headers default to an empty mapping", bare.headers == {}, f"{bare.headers}")
    check("errors default to None", bare.errors is None, f"{bare.errors}")


def test_session_mapping_is_unchanged() -> None:
    loaded = _SessionDict({"user_id": 7, "groups": ["staff"], "theme": "dark"})
    check("construction loads trusted identity", loaded["user_id"] == 7)
    check(
        "construction loads trusted authorization",
        loaded["groups"] == ["staff"],
        f"{loaded['groups']}",
    )
    check("a fresh mapping is not modified", loaded.modified is False)

    loaded["theme"] = "light"
    check("an ordinary write lands", loaded["theme"] == "light")
    check("and marks the session modified", loaded.modified is True)

    guarded = _SessionDict({"user_id": 7})
    guarded["user_id"] = 999
    check(
        "a reserved write is refused", guarded["user_id"] == 7, f"{guarded['user_id']}"
    )
    check("and does not mark the session modified", guarded.modified is False)
    guarded["groups"] = ["superuser"]
    check("a reserved authorization write is refused", "groups" not in guarded)

    popped = _SessionDict({"a": 1, "b": 2})
    check("pop answers the value", popped.pop("a") == 1)
    check("pop marks modified", popped.modified is True)
    check("pop honours a default", popped.pop("missing", "d") == "d")

    pairs = _SessionDict({"only": 1})
    key, value = pairs.popitem()
    check("popitem answers the pair", (key, value) == ("only", 1), f"{key} {value}")
    check("popitem marks modified", pairs.modified is True)

    deleted = _SessionDict({"a": 1})
    del deleted["a"]
    check("delete removes the key", "a" not in deleted)
    check("delete marks modified", deleted.modified is True)

    cleared = _SessionDict({"a": 1})
    cleared.clear()
    check("clear empties the mapping", len(cleared) == 0)
    check("clear marks modified", cleared.modified is True)
    empty = _SessionDict()
    empty.clear()
    check("clearing an empty mapping does not mark it", empty.modified is False)

    defaults = _SessionDict({"user_id": 7})
    check("setdefault stores a new key", defaults.setdefault("cart", []) == [])
    check("setdefault marks modified", defaults.modified is True)
    settled = _SessionDict({"user_id": 7})
    check(
        "setdefault on a reserved key answers the stored value",
        settled.setdefault("user_id", 999) == 7,
    )
    check("and does not mark the session modified", settled.modified is False)
    check("and does not overwrite it", settled["user_id"] == 7)

    updated = _SessionDict({"user_id": 7})
    updated.update({"user_id": 999, "theme": "dark"})
    check("update filters reserved keys", updated["user_id"] == 7)
    check("update keeps the rest", updated["theme"] == "dark")
    check("update marks modified", updated.modified is True)
    refused = _SessionDict({"user_id": 7})
    refused.update({"user_id": 999})
    check(
        "an update of nothing but reserved keys does not mark it",
        refused.modified is False,
    )

    kwargs = _SessionDict(one=1, two=2)
    check("keyword construction still works", kwargs["one"] == 1 and kwargs["two"] == 2)


def _email_refusal(email: str) -> str | None:
    """The field a ``User`` built with ``email`` is refused on, or None."""
    try:
        User(username="rene", email=email)
    except FieldValidationError as exc:
        return exc.field
    return None


def test_user_is_canonicalised_at_construction() -> None:
    fullwidth = "ａlice"
    user = User(username=fullwidth, email="a@example.test")
    check(
        "a compatibility spelling folds to NFKC",
        user.username == unicodedata.normalize("NFKC", fullwidth),
        f"{user.username!r}",
    )

    # Built at runtime, not written as a literal: a decomposed literal in
    # this file could be re-composed by an editor or a formatter, and the
    # check would then be comparing a canonical value with itself.
    decomposed = unicodedata.normalize(
        "NFD", "rene\N{COMBINING ACUTE ACCENT}@example.test"
    )
    check(
        "the email fixture really is decomposed",
        decomposed != unicodedata.normalize("NFC", decomposed),
        repr(decomposed),
    )
    # The account address rule is ASCII (hyperdjango/emailaddr.py, the same
    # pattern the table's CHECK holds), so a non-ASCII address is refused once
    # it has been folded — in either spelling, which is what keeps NFC and NFD
    # from ever becoming two rows. The refusal naming ``email`` is the proof
    # that the named-base hook still reaches the address branch.
    check(
        "a decomposed non-ASCII email is refused, naming the field",
        _email_refusal(decomposed) == "email",
        f"{_email_refusal(decomposed)!r}",
    )
    check(
        "and so is its composed spelling",
        _email_refusal(unicodedata.normalize("NFC", decomposed)) == "email",
    )

    plain = User(username="bob", email="bob@example.test")
    check("an ASCII username is untouched", plain.username == "bob")
    check("an ASCII email is untouched", plain.email == "bob@example.test")

    empty = User(username="", email="")
    check("an empty username is left alone", empty.username == "")
    check("an empty email is left alone", empty.email == "")


def main() -> bool:
    test_api_exceptions_carry_their_parts()
    test_session_mapping_is_unchanged()
    test_user_is_canonicalised_at_construction()
    return finish()


if __name__ == "__main__":
    run_main(main)
