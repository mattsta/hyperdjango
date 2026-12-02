"""The JSON-value rule refuses NaN and ±Infinity, as the bind writer it stands for does.

What was wrong. ``require_json_value`` is documented as the bind writer's rule
for code that must decide BEFORE anything is written (a field's ``validate``,
a store checking a value before its SQL), but it passed every float. The bind
writer refuses a non-finite float — it has no JSON form — so a value this rule
approved could still be refused at the write, after the caller had decided it
was storable, and a store that bound through the driver instead learned of it
only from PostgreSQL.

What this proves. NaN, Infinity and -Infinity are refused with ValueError at
the top level and at depth, the message spelling the value and where it sits
(``JSONField['a'][0]``) as the bind writer spells it; finite floats (0.0,
-0.0, 1e308) pass; ``JSONField.validate`` refuses the same values.

Run: uv run hyper-test json_value_rule_nonfinite
"""

# hyper-test: unit

from hyperdjango.fields import JSONField
from hyperdjango.jsonvalue import require_json_value
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.types import JSONValue

REFUSED: tuple[tuple[JSONValue, str, str], ...] = (
    (float("nan"), "NaN", "where"),
    (float("inf"), "Infinity", "where"),
    (float("-inf"), "-Infinity", "where"),
    ({"a": [float("nan")]}, "NaN", "where['a'][0]"),
    ([1, {"b": float("-inf")}], "-Infinity", "where[1]['b']"),
)

PASSED: tuple[JSONValue, ...] = (0.0, -0.0, 1e308, {"x": [1.5, -2.0]})


def _refusal(value: JSONValue) -> str:
    try:
        require_json_value(value, "where")
    except ValueError as exc:
        return str(exc)
    return ""


def main() -> bool:
    for value, spelled, place in REFUSED:
        text = _refusal(value)
        check(
            f"{value!r} is refused, spelled {spelled} at {place}",
            text.startswith(f"{place}: the float {spelled} has no JSON form"),
            text or "accepted",
        )
    for value in PASSED:
        check(f"{value!r} passes", _refusal(value) == "")
    try:
        JSONField().validate({"reading": float("nan")})
        field_text = ""
    except ValueError as exc:
        field_text = str(exc)
    check(
        "JSONField.validate refuses a NaN inside a document",
        field_text.startswith("JSONField['reading']: the float NaN"),
        field_text or "accepted",
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
