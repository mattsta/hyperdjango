"""A model's JSON form spells a non-str dict key only where a typed reader restores it.

# hyper-test: unit

Run: uv run hyper-test model_json_spelled_keys

What was wrong
--------------
The model writer (``model_dump_json``: the native walk in
``json_writer.zig`` ``.model`` mode, and the Python path through
``_serialize_for_json`` + ``json.dumps`` that an ``indent`` takes) wrote EVERY
non-str dict key as its text, on the strength of one reader: a
``dict[int, V]`` field whose key coercion turns ``"1"`` back into ``1``. Most
keys have no such reader. A None key was written ``"null"`` and read back as
the str ``"null"``; any non-str key under a bare ``dict`` (or ``dict[str, V]``)
annotation, and any key of a dict nested below the field's top level, read
back as its text — a different key, with nothing to say so. And the keys a
reader DOES coerce were not all spelled: a ``dict[Decimal, V]`` or
``dict[UUID, V]`` field was refused by both writers.

What the platform does now
--------------------------
The model writer spells a non-str key only for a top-level key of a field
whose reader coerces it — ``dict[K, V]`` with K int, float, bool, Decimal or
UUID, not strict (``coercion.json_key_text``: digits, ``true``/``false``, a
float's repr or ``NaN``/``Infinity``/``-Infinity``, the Decimal's or UUID's
str). The native walk learns that from the field's compiled spec (a coerced
field with no exact class) and asks for it explicitly; the Python path from
the class's ``__dhi_spelled_key_fields__``. Every other non-str key, and
every None key, is refused with a TypeError on both paths.

What this proves
----------------
Each spelled key type comes back as the key that went in through both
writers, and both writers produce the same document; each refused shape is a
TypeError naming the key's type on both writers, never a document.

Peak RSS: under 60 MB — every document is a few bytes.
"""

from __future__ import annotations

import decimal
import json
import uuid
from collections.abc import Callable

from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.roundtrip import Level, difference
from hyperdjango.validation.core import BaseModel


class IntKeys(BaseModel):
    value: dict[int, str]


class FloatKeys(BaseModel):
    value: dict[float, str]


class BoolKeys(BaseModel):
    value: dict[bool, str]


class DecimalKeys(BaseModel):
    value: dict[decimal.Decimal, str]


class UuidKeys(BaseModel):
    value: dict[uuid.UUID, str]


class OptionalIntKeys(BaseModel):
    value: dict[int, str] | None = None


class BareDict(BaseModel):
    value: dict


class StrKeys(BaseModel):
    value: dict[str, int]


class NestedIntKeys(BaseModel):
    value: dict[int, dict]


_U = uuid.UUID("7d444840-9dc0-11d1-b245-5ffdce74fad2")

SPELLED: tuple[
    tuple[
        str,
        type[BaseModel],
        dict[int | float | bool | decimal.Decimal | uuid.UUID, str],
        str,
    ],
    ...,
] = (
    (
        "int keys",
        IntKeys,
        {1: "a", -(2**70): "b"},
        '{"1":"a","-1180591620717411303424":"b"}',
    ),
    (
        "float keys",
        FloatKeys,
        {1.5: "a", -0.0: "b", float("inf"): "c"},
        '{"1.5":"a","-0.0":"b","Infinity":"c"}',
    ),
    ("bool keys", BoolKeys, {True: "a", False: "b"}, '{"true":"a","false":"b"}'),
    (
        "Decimal keys, exponent kept",
        DecimalKeys,
        {decimal.Decimal("1.10"): "a", decimal.Decimal("-0"): "b"},
        '{"1.10":"a","-0":"b"}',
    ),
    ("UUID keys", UuidKeys, {_U: "a"}, '{"' + str(_U) + '":"a"}'),
    ("an Optional dict[int, V]", OptionalIntKeys, {7: "a"}, '{"7":"a"}'),
)


def _writers(box: BaseModel) -> tuple[tuple[str, Callable[[], str]], ...]:
    return (
        ("native", box.model_dump_json),
        ("indent", lambda: box.model_dump_json(indent=1)),
    )


def test_spelled_keys_come_back_as_themselves() -> None:
    for name, cls, value, field_json in SPELLED:
        check(
            f"{name}: the class takes the native model writer",
            cls.__dhi_native_dump_ok__,
        )
        box = cls(value=value)
        native = box.model_dump_json()
        check(
            f"{name}: the native writer spells the keys",
            native == '{"value":' + field_json + "}",
            native,
        )
        python_path = json.dumps(
            box.model_dump(mode="json"), separators=(",", ":"), ensure_ascii=False
        )
        check(
            f"{name}: the Python path writes the same document",
            python_path == native,
            f"python={python_path!r} native={native!r}",
        )
        for label, write in _writers(box):
            back = cls.model_validate_json(write()).value
            diff = difference(value, back)
            check(
                f"{name}: {label} writer → model_validate_json restores the keys",
                diff is None,
                diff or "",
            )


def _refused(write: Callable[[], str]) -> str:
    try:
        text = write()
    except TypeError as exc:
        return str(exc)
    return f"WROTE {text!r}"


REFUSED: tuple[tuple[str, BaseModel, str], ...] = (
    ("a None key under a bare dict", BareDict(value={None: "a"}), "NoneType"),
    ("an int key under a bare dict", BareDict(value={1: "a"}), "int"),
    ("a bool key under a bare dict", BareDict(value={True: "a"}), "bool"),
    ("an int key under dict[str, V]", StrKeys(value={1: 2}), "int"),
    ("an int key of a nested dict", NestedIntKeys(value={1: {2: "x"}}), "int"),
    ("a None key of a nested dict", NestedIntKeys(value={1: {None: "x"}}), "NoneType"),
    ("an IntEnum key under dict[int, V]", IntKeys(value={Level.LOW: "a"}), "Level"),
)


def test_every_other_non_str_key_is_refused_by_name() -> None:
    for name, box, type_name in REFUSED:
        for label, write in (
            *_writers(box),
            ("model_dump(mode=json)", lambda b=box: repr(b.model_dump(mode="json"))),
        ):
            got = _refused(write)
            check(
                f"{name}: {label} refuses with a TypeError naming {type_name}",
                got
                == f"a JSON object key must be str, not {type_name}: it would read back as its text",
                got,
            )


def main() -> bool:
    test_spelled_keys_come_back_as_themselves()
    test_every_other_non_str_key_is_refused_by_name()
    return finish()


if __name__ == "__main__":
    run_main(main)
