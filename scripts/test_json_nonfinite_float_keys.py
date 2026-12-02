"""A non-str dict key: refused by the untyped writers, spelled and restored by the model writer.

Run: uv run hyper-test json_nonfinite_float_keys
     uv run hyper-test json_nonfinite_float_keys --build=debug

A JSON object key is a string. ``json.dumps`` coerces an int, float, bool or
None key to its text, and whoever reads the document gets that text back:
``{1: "a"}`` reads ``{"1": "a"}``, ``{None: 1}`` reads ``{"null": 1}``,
``{math.inf: 1}`` reads ``{"Infinity": 1}`` — a different value with nothing
to say so.

* **The untyped writers refuse.** ``fast_json_dumps`` (behind
  ``Response.json``) has no reader that knows a key's type, so any key that is
  not a str is a TypeError naming it.
* **The model writer spells.** ``model_dump_json`` is read back by the model,
  and a ``dict[float, V]`` field turns the key text back into the float — so
  the model writer writes the key the way ``json.dumps`` spells it
  (``"Infinity"``, ``"-Infinity"``, ``"NaN"``, ``repr`` for a finite float),
  and ``model_validate_json`` restores it.

Peak RSS: under 60 MB — every document is a few bytes.
"""

# hyper-test: unit

from __future__ import annotations

import json
import math

from hyperdjango.native import build_mode, fast_json_dumps
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.validation.core import BaseModel

INF = math.inf
NAN = math.nan


class FloatKeys(BaseModel):
    value: dict[float, int]


class IntKeys(BaseModel):
    value: dict[int, str]


def test_the_untyped_writer_refuses_every_non_str_key() -> None:
    for name, document in (
        ("a non-finite float key", {INF: 1}),
        ("a NaN key", {NAN: 1}),
        ("a finite float key", {1.5: 1}),
        ("an int key", {1: "a"}),
        ("a bool key", {True: "a"}),
        ("a None key", {None: "a"}),
        ("a non-str key nested in a list", [{"a": {-INF: 1}}]),
    ):
        try:
            got: object = fast_json_dumps(document)
        except TypeError as exc:
            check(f"{name}: refused by name", "must be str" in str(exc), str(exc))
            continue
        check(f"{name}: refused", False, f"wrote {got!r}")


def test_the_model_writer_spells_a_float_key_as_json_dumps_does() -> None:
    keys = {INF: 1, -INF: 2, 1.5: 3, -0.25: 4, 1e300: 5}
    text = FloatKeys(value=keys).model_dump_json()
    spelled = json.loads(text)["value"]
    want = json.loads(json.dumps(keys))
    check("the key texts are json.dumps's", spelled == want, text)


def test_a_typed_model_restores_its_keys() -> None:
    keys = {INF: 1, -INF: 2, 1.5: 3}
    back = FloatKeys.model_validate_json(FloatKeys(value=keys).model_dump_json()).value
    check("float keys come back as floats", back == keys, repr(back))
    ints = {1: "a", 2**40: "b", -3: "c"}
    back_ints = IntKeys.model_validate_json(IntKeys(value=ints).model_dump_json()).value
    check("int keys come back as ints", back_ints == ints, repr(back_ints))
    nan_back = FloatKeys.model_validate_json(
        FloatKeys(value={NAN: 7}).model_dump_json()
    ).value
    nan_key = next(iter(nan_back))
    check(
        "a NaN key comes back as a NaN float",
        isinstance(nan_key, float) and math.isnan(nan_key) and nan_back[nan_key] == 7,
        repr(nan_back),
    )


def main() -> bool:
    print("=" * 70)
    print(f"Non-str dict keys — build under test: {build_mode}")
    print("=" * 70)
    test_the_untyped_writer_refuses_every_non_str_key()
    test_the_model_writer_spells_a_float_key_as_json_dumps_does()
    test_a_typed_model_restores_its_keys()
    print()
    return finish()


if __name__ == "__main__":
    run_main(main)
