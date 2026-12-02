"""
Native JSON serialization survives a sequence that will not report its length.

# hyper-test: unit

Run: uv run hyper-test native_json_sequence_size

`json_dumps_native` type-checks a value with `PyList_Check` / `PyTuple_Check`
and then asked `PySequence_Size` how long it was, casting the answer straight
into a `usize`. Both checks pass for a SUBCLASS, and a subclass's `__len__` is
Python code: it can raise, and then `PySequence_Size` returns -1. Cast into an
unsigned length that is 18446744073709551615, and the loop that follows walks
it. Under ReleaseFast that is an unbounded loop calling `PySequence_GetItem`
past the end of the object, on the path that serialises every JSON response a
handler returns. Under a build that keeps Zig's safety checks it is an
immediate panic — which is exactly the kind of thing only a Debug run asks
about, and the suite had never had one.

The fix clamps the length at zero and clears the pending exception, so a
sequence that will not say how long it is serialises as an empty array. That
is the honest rendering: the alternative answers are a crash and a walk off the
end of an object.

What this proves, on outcomes a caller can observe: the call RETURNS, it
returns valid JSON, the array it produced for the lying object is empty, and
the objects around it in the same document are serialised correctly — a
neighbour losing its value would mean the clamp had swallowed more than the one
value it is about.

Peak RSS from the run JSON: 0.0 MB over 0 samples — every input here is one
small object.
"""

import json

from hyperdjango.native import build_mode, fast_json_dumps
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.memory import cap_own_data

#: Nothing here allocates; the ceiling keeps the file unable to hurt the host.
SELF_DATA_BUDGET_BYTES = 256 * 1024 * 1024

cap_own_data(SELF_DATA_BUDGET_BYTES)


class RaisingLengthList(list):
    """A list subclass whose length cannot be read.

    `PyList_Check` says yes; `PySequence_Size` says -1 and sets an exception.
    """

    def __len__(self) -> int:
        raise ValueError("this sequence refuses to report a length")


class RaisingLengthTuple(tuple):
    """The same shape on the tuple branch of the serializer."""

    def __len__(self) -> int:
        raise ValueError("this sequence refuses to report a length")


def _dumps(value: object) -> tuple[str | None, str]:
    """Serialize to TEXT, returning (text, error) — never raising out of a check.

    The native serializer answers in bytes; every assertion below is about the
    JSON document, so it is decoded once here rather than at each of them.
    """
    try:
        raw = fast_json_dumps(value)
        return (raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw), ""
    except Exception as exc:  # noqa: BLE001
        # blind-except: the point of the check is which failures reach a
        # caller, so every exception type has to be reportable as an outcome
        # rather than ending the file.
        return None, f"{type(exc).__name__}: {exc}"


def _check_a_lying_sequence_serializes_to_an_empty_array() -> None:
    for label, hostile in (
        ("list subclass", RaisingLengthList([1, 2, 3])),
        ("tuple subclass", RaisingLengthTuple((1, 2, 3))),
    ):
        text, error = _dumps(hostile)
        check(f"a {label} with an unreadable length returns", text is not None, error)
        if text is None:
            continue
        check(f"a {label} produces valid JSON", _parses(text), text[:120])
        check(
            f"a {label} serializes as an empty array",
            text.replace(" ", "") == "[]",
            text[:120],
        )


def _check_neighbours_keep_their_values() -> None:
    """The clamp is about ONE value, and must not reach the ones beside it."""
    document = {
        "before": [1, 2, 3],
        "hostile": RaisingLengthList([9, 9, 9]),
        "after": {"nested": ["a", "b"]},
        "count": 42,
    }
    text, error = _dumps(document)
    check("a document containing the hostile value returns", text is not None, error)
    if text is None:
        return
    check("the document is valid JSON", _parses(text), text[:200])
    parsed = json.loads(text)
    check(
        "the value before it is intact", parsed.get("before") == [1, 2, 3], text[:200]
    )
    check(
        "the value after it is intact",
        parsed.get("after") == {"nested": ["a", "b"]},
        text[:200],
    )
    check("a scalar beside it is intact", parsed.get("count") == 42, text[:200])
    check(
        "the hostile value is an empty array", parsed.get("hostile") == [], text[:200]
    )


def _check_an_honest_sequence_is_unaffected() -> None:
    """The clamp must not cost a subclass that CAN report its length."""

    class HonestList(list):
        pass

    text, error = _dumps(HonestList([1, "two", None, True]))
    check("an ordinary list subclass returns", text is not None, error)
    if text is not None:
        check(
            "an ordinary list subclass keeps every element",
            json.loads(text) == [1, "two", None, True],
            text[:120],
        )


def _parses(text: str) -> bool:
    try:
        json.loads(text)
    except ValueError:
        return False
    return True


def main() -> int:
    print(f"  native build under test: {build_mode}")
    _check_a_lying_sequence_serializes_to_an_empty_array()
    _check_neighbours_keep_their_values()
    _check_an_honest_sequence_is_unaffected()
    return finish()


if __name__ == "__main__":
    run_main(main)
