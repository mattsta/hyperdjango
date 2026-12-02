"""The native field validator agrees with the Python one on strict bytes and on how it names a type.

# hyper-test: unit

Run: uv run hyper-test native_strict_type_names

What was wrong
--------------
Two disagreements between the native validator (``model_validator.zig``
``validateField``, behind every natively compiled class and the per-field
``validate_field``) and the Python closure it stands in for:

* A strict ``bytes`` field (type code 5) checked ``PyBytes_Check``, which
  accepts a bytes SUBCLASS; the Python strict check is ``type(value) is
  bytes``. The same model accepted a value on the native path that it refused
  on the Python path.
* A strict ``str`` field (type code 3) checked ``PyUnicode_Check`` and never
  looked at ``strict``, so a str SUBCLASS — a ``StrEnum`` member among them —
  was kept as itself where the Python strict check, ``type(value) is str``,
  refuses it. A strict ``bool`` field was refused in the lax words.
* The "got <type>" part of a type error named the value's type by
  ``tp_name``, which carries the module for a static C type —
  ``Expected str, got decimal.Decimal`` — where the Python validator says
  ``type(value).__name__`` (``got Decimal``). Error text a caller matches on
  changed with the path the class happened to compile to.

What the platform does now
--------------------------
Strict codes 3 and 5 use the exact check and say ``Expected exactly str`` /
``Expected exactly bytes``, and strict code 4 ``Expected exactly bool``, as
the Python strict check does (lax is unchanged: a str subclass is kept); every "got <type>" in the native validator names the
type by ``py.typeShortNameZ`` — ``__name__``, the last dotted component of
``tp_name`` (shared with the JSON writer's messages).

What this proves
----------------
Each case is refused with the Python validator's exact text, on the class
construction path (the compiled spec) and the per-field native validator.

Peak RSS: under 60 MB.
"""

from __future__ import annotations

import datetime as dt
import decimal
import enum
from typing import Annotated

from hyperdjango.testkit import check, finish, run_main
from hyperdjango.validation.core import BaseModel, Field, Strict
from hyperdjango.validation.core.validator import ValidationError, ValidationErrors


class Blob(bytes):
    """A bytes subclass: strict refuses it, lax keeps it."""


class Mood(enum.StrEnum):
    """A str subclass whose members strict str refuses and lax str keeps."""

    CALM = "calm"


class Label(str):
    """A plain str subclass."""


class StrictStr(BaseModel):
    value: str = Field(strict=True)


class StrictBool(BaseModel):
    value: bool = Field(strict=True)


class StrictBytes(BaseModel):
    value: Annotated[bytes, Strict()]


class LaxBytes(BaseModel):
    value: bytes


class StrictInt(BaseModel):
    value: int = Field(strict=True)


class StrictFloat(BaseModel):
    value: float = Field(strict=True)


class LaxInt(BaseModel):
    value: int


class LaxFloat(BaseModel):
    value: float


class Text(BaseModel):
    value: str


class Flag(BaseModel):
    value: bool


class Mapping(BaseModel):
    value: dict


CASES: tuple[
    tuple[str, type[BaseModel], bytes | decimal.Decimal | dt.datetime | str | int, str],
    ...,
] = (
    (
        "strict str, a StrEnum member",
        StrictStr,
        Mood.CALM,
        "Expected exactly str, got Mood",
    ),
    (
        "strict str, a str subclass",
        StrictStr,
        Label("x"),
        "Expected exactly str, got Label",
    ),
    ("strict str, bytes", StrictStr, b"x", "Expected exactly str, got bytes"),
    ("strict bool, an int", StrictBool, 1, "Expected exactly bool, got int"),
    (
        "strict bytes, a bytes subclass",
        StrictBytes,
        Blob(b"x"),
        "Expected exactly bytes, got Blob",
    ),
    ("strict bytes, a str", StrictBytes, "x", "Expected exactly bytes, got str"),
    (
        "lax bytes, a Decimal",
        LaxBytes,
        decimal.Decimal(1),
        "Expected bytes, got Decimal",
    ),
    (
        "strict int, a Decimal",
        StrictInt,
        decimal.Decimal(1),
        "Expected exactly int, got Decimal",
    ),
    (
        "strict float, a Decimal",
        StrictFloat,
        decimal.Decimal(1),
        "Expected exactly float, got Decimal",
    ),
    (
        "lax int, a datetime",
        LaxInt,
        dt.datetime(2024, 1, 1),
        "Expected int, got datetime",
    ),
    ("lax float, a date", LaxFloat, dt.date(2024, 1, 1), "Expected float, got date"),
    ("str, a Decimal", Text, decimal.Decimal(1), "Expected str, got Decimal"),
    ("bool, a datetime", Flag, dt.datetime(2024, 1, 1), "Expected bool, got datetime"),
    ("dict, a Decimal", Mapping, decimal.Decimal(1), "Expected dict, got Decimal"),
)


def _construct_message(
    cls: type[BaseModel], value: bytes | decimal.Decimal | dt.datetime | str | int
) -> str:
    try:
        cls(value=value)
    except ValidationErrors as exc:
        return "; ".join(e.message for e in exc.errors)
    return "ACCEPTED"


def _field_message(
    cls: type[BaseModel], value: bytes | decimal.Decimal | dt.datetime | str | int
) -> str:
    try:
        cls.__dhi_validators__["value"](value)
    except ValidationError as exc:
        return exc.message
    return "ACCEPTED"


def test_native_refusals_read_like_the_python_ones() -> None:
    for name, cls, value, message in CASES:
        check(
            f"{name}: the class compiles to the native path", cls.__dhi_use_ultra_fast__
        )
        got = _construct_message(cls, value)
        check(f"{name}: construction says {message!r}", got == message, got)
        got = _field_message(cls, value)
        check(f"{name}: the field validator says {message!r}", got == message, got)


def test_lax_bytes_still_takes_a_subclass() -> None:
    kept = LaxBytes(value=Blob(b"x")).value
    check("lax bytes keeps a bytes subclass", kept == b"x", repr(kept))
    exact = StrictBytes(value=b"x").value
    check(
        "strict bytes takes exact bytes",
        type(exact) is bytes and exact == b"x",
        repr(exact),
    )


def test_strict_str_keeps_exact_str_and_lax_keeps_a_subclass() -> None:
    exact = StrictStr(value="x").value
    check(
        "strict str takes exact str", type(exact) is str and exact == "x", repr(exact)
    )

    class LaxStr(BaseModel):
        value: str

    kept = LaxStr(value=Mood.CALM).value
    check("lax str keeps a StrEnum member as itself", kept is Mood.CALM, repr(kept))


def main() -> bool:
    test_native_refusals_read_like_the_python_ones()
    test_lax_bytes_still_takes_a_subclass()
    test_strict_str_keeps_exact_str_and_lax_keeps_a_subclass()
    return finish()


if __name__ == "__main__":
    run_main(main)
