#!/usr/bin/env python3
# hyper-test: unit
"""Nested refusals have one shape, and nothing unreadable becomes a value.

Nested models. A model nested in another was refused in a different shape by
each engine. The native constructor — the path every plain model takes —
reported a nested model's failure as the nested exception's text under the
outer field (``{"inner": ["Validation failed:\\nemail: …"]}``); for an element
of a ``list[Model]`` it threw the reasons away (``"Item 0: cannot coerce dict
to model"``) and kept an element that was neither a mapping nor a model (a
``list[Inner]`` field held an ``int``). The Python validator let a nested
model's ``ValidationErrors`` escape with the inner field names bare
(``"email"``, not ``"inner.email"``), losing every sibling error; a mapping of
models flattened them into one message; the request pre-validator named a list
element ``items[0].email``; a serializer's nested errors reached the unified
400 as a nested mapping. The hybrid constructor (an optional nested model, a
pattern) raised the native half's refusal before checking the nested half; the
batch validator ran a class's compiled specs even where they covered only part
of the class. Now every engine keys a nested failure by its dotted path —
``inner.email``, ``items.0.email``, ``tags.k.email`` — and reports every
failing field.

Proved here: for a native model, a hybrid one, one with a field validator (the
Python path) and one with a pattern, through ``cls(**kw)``, ``model_validate``
and the batch validator, a valid mapping builds the nested model and a list of
them; an invalid one is refused with each failing field under its dotted path,
siblings included; a non-model element is refused; ``validate_write`` and a
typed request body's 400 carry the same keys; a nested serializer's 400 is
keyed ``address.city``. The pre-validator's keys are proved by its Zig unit
test ("errors are keyed as the Python validator keys them"), run by
``scripts/test_zig_unit_tests.py``.

Booleans. ``conf.parse_bool`` read every string it did not recognise as
``False``: a form's ``on=banana`` became ``False``, ``HYPER_DEBUG=ture`` became
DEBUG off. It now reads true/false, yes/no, on/off, 1/0 (and "" as false) and
refuses anything else by name, and each caller reports the refusal as its own:
the typed body's 400, a form error, a serializer error, an env setting ignored
by its variable name. Proved here for each of those callers.

Multipart text. A text field was decoded with ``errors="replace"`` while an
urlencoded one refused bad UTF-8. Proved here: a UTF-8 field reads as its text
and a binary file part stays bytes; a field that is not UTF-8 is the unified
400 naming it, with no U+FFFD anywhere.

OpenAPI. A ``body: SomeSerializer`` parameter annotation was documented as a
request body that dispatch never reads or injects. Proved here: only
``@api_input`` and a validation model typed as a parameter produce a
``requestBody``.

Measured peak RSS: 148 MB (run JSON peak_rss_mb).
"""

from __future__ import annotations

from typing import Annotated

from hyperdjango import HyperApp, Response
from hyperdjango.conf import load_env_settings, parse_bool
from hyperdjango.exceptions import HTTPException
from hyperdjango.forms import BooleanField
from hyperdjango.openapi import api_input, generate_openapi
from hyperdjango.serializers import Serializer, SerializerField
from hyperdjango.site_config import _coerce as site_coerce
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.types import JSONValue
from hyperdjango.validation.core import (
    BaseModel,
    Field,
    ValidationError,
    ValidationErrors,
    field_validator,
)
from hyperdjango.validation.core.batch import validate_model_batch
from hyperdjango.validation.core.model import validate_write

# ── Models under test ────────────────────────────────────────────────────────


class Inner(BaseModel):
    email: str = Field(min_length=3)
    n: int = 0


class Native(BaseModel):
    """Every field native: the ultra-fast constructor."""

    inner: Inner
    items: list[Inner] = []
    tags: dict[str, Inner] = {}


class OptionalNested(BaseModel):
    """An optional nested model is left to Python: the hybrid constructor."""

    inner: Inner | None = None
    items: list[Inner] = []
    tags: dict[str, Inner] = {}


class WithValidator(BaseModel):
    """A field validator puts the class on the Python path."""

    inner: Inner | None = None
    items: list[Inner] = []
    tags: dict[str, Inner] = {}
    name: str = ""

    @field_validator("name")
    @classmethod
    def _keep(cls, value: str) -> str:
        return value


class WithPattern(BaseModel):
    """A pattern beside an optional nested model: the hybrid constructor."""

    code: Annotated[str, Field(pattern=r"^[a-z]+\Z")] = "a"
    inner: Inner | None = None
    items: list[Inner] = []
    tags: dict[str, Inner] = {}


class RequiredWithValidator(BaseModel):
    """A required nested model on the Python path."""

    inner: Inner
    name: str = ""

    @field_validator("name")
    @classmethod
    def _keep(cls, value: str) -> str:
        return value


ENGINES: tuple[type[BaseModel], ...] = (
    Native,
    OptionalNested,
    WithValidator,
    WithPattern,
)
BAD = {"email": "a"}
GOOD = {"email": "good"}


def _refusal(build) -> dict[str, list[str]] | str:
    """The errors a construction raised, field → messages; or what it built."""
    try:
        built = build()
    except ValidationErrors as exc:
        out: dict[str, list[str]] = {}
        for e in exc.errors:
            out.setdefault(e.field, []).append(e.message)
        return out
    except ValidationError as exc:
        return {exc.field: [exc.message]}
    return f"built {built!r}"


# ── (a)(b) nested models, every engine ───────────────────────────────────────


def _nested_engines() -> None:
    print("\n── nested model errors, every engine ──")
    for cls in ENGINES:
        name = cls.__name__
        valid = cls(
            inner={"email": "abcd"},
            items=[{"email": "abcd"}, Inner(email="wxyz")],
            tags={"k": {"email": "efgh"}},
        )
        check(
            f"{name}: dict items build the nested models",
            isinstance(valid.inner, Inner)
            and [type(i) for i in valid.items] == [Inner, Inner]
            and valid.items[0].email == "abcd"
            and isinstance(valid.tags["k"], Inner),
            repr(valid),
        )

        for how, build in (
            ("kw", lambda cls=cls: cls(inner=BAD)),
            ("mv", lambda cls=cls: cls.model_validate({"inner": BAD})),
        ):
            got = _refusal(build)
            check(
                f"{name} ({how}): a nested model's failure is keyed inner.email",
                isinstance(got, dict) and list(got) == ["inner.email"],
                got,
            )

        got = _refusal(
            lambda cls=cls: cls.model_validate(
                {
                    "inner": GOOD,
                    "items": [{"email": "abcd"}, BAD, {"email": "okay", "n": "x"}],
                }
            )
        )
        check(
            f"{name}: each refused list element is keyed items.<i>.<field>",
            isinstance(got, dict)
            and sorted(got) == ["items.1.email", "items.2.n"]
            and "Length" in got["items.1.email"][0],
            got,
        )

        got = _refusal(lambda cls=cls: cls(inner=GOOD, items=[{"email": "abcd"}, 7]))
        check(
            f"{name}: an element that is neither a mapping nor a model is refused",
            isinstance(got, dict)
            and list(got) == ["items"]
            and got["items"] == ["Item 1: Expected Inner or dict, got int"],
            got,
        )

        got = _refusal(lambda cls=cls: cls(inner=GOOD, tags={"k": BAD}))
        check(
            f"{name}: a refused mapping value is keyed tags.<key>.<field>",
            isinstance(got, dict) and list(got) == ["tags.k.email"],
            got,
        )

        got = _refusal(lambda cls=cls: cls(inner=BAD, items=[BAD]))
        check(
            f"{name}: sibling failures are all reported",
            isinstance(got, dict) and sorted(got) == ["inner.email", "items.0.email"],
            got,
        )

        batch = validate_model_batch(
            [{"inner": GOOD}, {"inner": BAD, "items": [BAD]}], cls
        )
        check(
            f"{name}: the batch validator names the same paths",
            batch[0] is None
            and sorted(f for f, _ in batch[1]) == ["inner.email", "items.0.email"],
            batch,
        )

    for how, build in (
        ("kw", lambda: RequiredWithValidator(inner=BAD, name="n")),
        ("mv", lambda: RequiredWithValidator.model_validate({"inner": BAD})),
    ):
        got = _refusal(build)
        check(
            f"a required nested model on the Python path ({how}) is keyed inner.email",
            isinstance(got, dict) and list(got) == ["inner.email"],
            got,
        )

    got = _refusal(lambda: validate_write(Native, {"inner": BAD, "items": [BAD]}))
    check(
        "validate_write keeps the path the validator named (no second prefix)",
        isinstance(got, dict) and sorted(got) == ["inner.email", "items.0.email"],
        got,
    )


# ── (b) the unified 400 ──────────────────────────────────────────────────────


class Address(Serializer):
    city: str = SerializerField(min_length=2)


class PersonSerializer(Serializer):
    name: str = SerializerField()
    address: Address = SerializerField()


class Order(BaseModel):
    buyer: Inner
    lines: list[Inner]


app = HyperApp(title="nested-errors")


@app.post("/orders")
async def create_order(request, order: Order):
    return Response.json({"lines": len(order.lines)}, status=201)


class Flags(BaseModel):
    on: bool = False
    note: str = ""


@app.post("/flags")
async def create_flag(request, body: Flags):
    return Response.json({"on": body.on}, status=201)


def _unified_400() -> None:
    print("\n── the unified 400 ──")
    client = TestClient(app)
    r = client.post(
        "/orders",
        json={"buyer": BAD, "lines": [{"email": "abcd"}, BAD]},
    )
    errors = r.json().get("errors", {})
    check(
        "a typed body's nested refusal is a 400 keyed by dotted path",
        r.status == 400 and sorted(errors) == ["buyer.email", "lines.1.email"],
        r.json(),
    )

    serializer = PersonSerializer(input_data={"name": "n", "address": {"city": "x"}})
    try:
        serializer.is_valid(raise_exception=True)
        refused: dict[str, list[str]] | None = None
    except HTTPException as exc:
        refused = exc.errors
    check(
        "a nested serializer's refusal reaches the 400 as address.city",
        refused is not None and list(refused) == ["address.city"],
        refused,
    )


# ── (c) booleans ─────────────────────────────────────────────────────────────


class FormFlags(BaseModel):
    on: bool = False


class FormArguments(BaseModel):
    """A mapping field a form sends as text: its JSON object."""

    kwargs: dict[str, JSONValue] = Field(default_factory=dict)


def _booleans() -> None:
    print("\n── booleans are read or refused, never guessed ──")
    spellings = {
        "true": True, "YES": True, " on ": True, "1": True,
        "false": False, "No": False, "off": False, "0": False, "": False,
    }  # fmt: skip
    check(
        "every documented spelling reads as its value",
        all(parse_bool(text) is value for text, value in spellings.items()),
    )
    check("a bool and 0/1 pass through", parse_bool(True) and not parse_bool(0))
    for bad in ("banana", "ture", "2", "-1", 2, None, [], "x" * 5000):
        try:
            parse_bool(bad)
            refused = ""
        except ValueError as exc:
            refused = str(exc)
        check(
            f"parse_bool refuses {str(bad)[:12]!r} by name",
            "is not a boolean" in refused and len(refused) < 160,
            refused,
        )

    got = _refusal(lambda: FormFlags.model_validate_strings({"on": "banana"}))
    check(
        "model_validate_strings refuses 'banana' for a bool field, by name",
        isinstance(got, dict) and list(got) == ["on"],
        got,
    )
    check(
        "model_validate_strings reads 'off' as False and 'on' as True",
        FormFlags.model_validate_strings({"on": "off"}).on is False
        and FormFlags.model_validate_strings({"on": "on"}).on is True,
    )

    check(
        "model_validate_strings reads a mapping field's text as its JSON object",
        FormArguments.model_validate_strings({"kwargs": '{"a": 1, "b": [2]}'}).kwargs
        == {"a": 1, "b": [2]},
    )
    check(
        "an empty mapping text is the field's default",
        FormArguments.model_validate_strings({"kwargs": ""}).kwargs == {},
    )
    for bad in ("{not json", "[1, 2]", "7"):
        got = _refusal(
            lambda bad=bad: FormArguments.model_validate_strings({"kwargs": bad})
        )
        check(
            f"model_validate_strings refuses {bad!r} for a mapping field, by name",
            isinstance(got, dict) and list(got) == ["kwargs"],
            got,
        )

    client = TestClient(app)
    r = client.post("/flags", data={"on": "banana"})
    check(
        "a form body's unreadable boolean is a 400 naming the field",
        r.status == 400 and "on" in r.json().get("errors", {}),
        r.json(),
    )

    loaded = load_env_settings(env={"HYPER_DEBUG": "ture"}, dotenv_path=None)
    check(
        "HYPER_DEBUG=ture is refused (not loaded), never read as DEBUG off",
        "DEBUG" not in loaded,
        loaded,
    )
    check(
        "HYPER_DEBUG=off still loads as False",
        load_env_settings(env={"HYPER_DEBUG": "off"}, dotenv_path=None).get("DEBUG")
        is False,
    )

    try:
        site_coerce("maybe", bool, "SITE_DARK")
        site_refused = ""
    except ValueError as exc:
        site_refused = str(exc)
    check(
        "a site-config bool env var names its variable when refused",
        site_refused.startswith("SITE_DARK:"),
        site_refused,
    )

    field = BooleanField()
    check("an unchecked checkbox (absent) is False", field.clean(None) is False)
    try:
        field.clean("banana")
        form_refused = False
    except ValueError:
        form_refused = True
    check("a form BooleanField refuses 'banana'", form_refused)

    class FlagSerializer(Serializer):
        on: bool = SerializerField()

    s = FlagSerializer(input_data={"on": "banana"})
    check(
        "a serializer bool field refuses 'banana' by name",
        not s.is_valid() and "on" in s.errors,
        s.errors,
    )


# ── (d) multipart text is UTF-8 or refused ───────────────────────────────────

BOUNDARY = "xBOUNDARYx"


def _multipart(text_value: bytes, file_bytes: bytes) -> bytes:
    return (
        f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="note"\r\n\r\n'.encode()
        + text_value
        + f"\r\n--{BOUNDARY}\r\n".encode()
        + b'Content-Disposition: form-data; name="upload"; filename="a.bin"\r\n'
        + b"Content-Type: application/octet-stream\r\n\r\n"
        + file_bytes
        + f"\r\n--{BOUNDARY}--\r\n".encode()
    )


@app.post("/upload")
async def upload(request):
    form = await request.form()
    files = await request.files()
    return Response.json(
        {"note": form["note"][0], "size": len(files["upload"].data)}, status=201
    )


def _multipart_utf8() -> None:
    print("\n── multipart text fields are UTF-8 or refused ──")
    client = TestClient(app)
    headers = {"content-type": f"multipart/form-data; boundary={BOUNDARY}"}
    r = client.post(
        "/upload", data=_multipart(b"caf\xc3\xa9", b"\xff\xfe\x00"), headers=headers
    )
    check(
        "a UTF-8 text field reads as its text; a binary file part stays bytes",
        r.status == 201 and r.json() == {"note": "café", "size": 3},
        r.json(),
    )
    r = client.post(
        "/upload", data=_multipart(b"caf\xe9", b"\xff\xfe\x00"), headers=headers
    )
    body = r.json()
    check(
        "a text field that is not UTF-8 is the unified 400 naming the field",
        r.status == 400
        and "note" in body.get("errors", {})
        and b"\xef\xbf\xbd" not in r.body,
        body,
    )


# ── (e) OpenAPI documents only what dispatch reads ───────────────────────────


class NoteSerializer(Serializer):
    title: str = SerializerField()


docs_app = HyperApp(title="openapi-bodies")


@docs_app.post("/annotated")
async def annotated(request, note: NoteSerializer):
    return Response.json({})


@docs_app.post("/decorated")
@api_input(NoteSerializer)
async def decorated(request):
    return Response.json({})


@docs_app.post("/typed")
async def typed(request, order: Order):
    return Response.json({})


def _openapi() -> None:
    print("\n── OpenAPI documents only what dispatch reads ──")
    paths = generate_openapi(docs_app)["paths"]
    check(
        "a serializer-annotated parameter is not documented as a body",
        "requestBody" not in paths["/annotated"]["post"],
        paths["/annotated"]["post"].get("requestBody"),
    )
    check(
        "@api_input documents the serializer body",
        "requestBody" in paths["/decorated"]["post"],
    )
    check(
        "a validation model typed as a parameter is documented",
        "requestBody" in paths["/typed"]["post"],
    )


def main() -> bool:
    _nested_engines()
    _unified_400()
    _booleans()
    _multipart_utf8()
    _openapi()
    return finish()


if __name__ == "__main__":
    run_main(main)
