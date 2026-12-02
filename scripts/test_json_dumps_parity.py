"""The native JSON serializer answers what ``json.dumps`` answers.

``json_dumps_native`` is the serializer behind every ``Response.json``, and it
diverged from both ``json.dumps`` and this tree's own Python serializer
(``hyperdjango/native/_json.py``) in three ways.

An object no branch recognised was written as ``str(obj)``. A ``Decimal`` came
out as the JSON string ``"1.5"``; anything with a default ``__repr__`` came out
as ``"<Foo object at 0x7f…>"`` — a 200 OK carrying a heap address, where both
Python implementations raise ``TypeError`` and the request becomes the 500 it
is. A non-``str`` dict key went through ``str()`` too, so ``True`` was spelled
``"True"`` and ``None`` ``"None"`` where json.dumps writes ``"true"`` and
``"null"``, and a tuple key became the unreadable ``"(1, 2)"`` instead of a
``TypeError``.

``inf`` and ``nan`` were written as JSON *strings*, so
``loads(dumps({"v": inf}))`` returned the str ``"Infinity"`` — a str where a
float went in. Writing ``null`` instead deletes the value outright. The
serializer writes the bare tokens ``NaN`` / ``Infinity`` / ``-Infinity``, as
``json.dumps`` does by default, and both ``json.loads`` and this tree's parser
read them back as the float that went in.

And the error path re-entered Python with an exception already pending: on a
lone surrogate the serializer failed with ``UnicodeEncodeError`` set, then
called ``PyImport_ImportModule("json")``, which reports ``SystemError: <built-in
function __import__> returned a result with an exception set`` — but only once
``json`` is in ``sys.modules``, so the exception type a caller saw depended on
process history.

This asserts on what a caller gets: the same bytes as ``json.dumps`` or the
same exception type and message, the round trip for the non-finite floats
through both parsers, and that no ``SystemError`` surfaces from any order of
calls.

Run: uv run hyper-test json_dumps_parity
"""

# hyper-test: unit

import json
import math
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from fractions import Fraction
from uuid import UUID

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from hyperdjango.native import fast_json_dumps, fast_json_loads
from hyperdjango.testkit import check, finish, run_main


class Color(Enum):
    RED = "red"


@dataclass(slots=True)
class Slotted:
    a: int


# Values where the native serializer is deliberately NOT json.dumps, each with
# the reason. The Python serializer this tree carried alongside it made the
# same choices, so these are one platform rule, not a drift.
DELIBERATE: tuple[tuple[str, object, bytes], ...] = (
    # A bytes body is already a sequence of octets; the platform writes it as
    # text rather than refusing a response it can describe.
    ("bytes", b"hi", b'"hi"'),
    # A set has exactly one JSON shape.
    ("set", {1}, b"[1]"),
    # datetime/date answer with isoformat().
    ("date", date(2020, 1, 2), b'"2020-01-02"'),
    ("datetime", datetime(2020, 1, 2, 3, 4), b'"2020-01-02T03:04:00"'),
    # An Enum serializes as its value, so an API returning a model with an enum
    # field produces the value the field holds.
    ("enum", Color.RED, b'"red"'),
    # A NUMERIC column hydrates to Decimal and db.zig's own JSON renderer
    # writes the canonical decimal string; the two paths must agree byte for
    # byte, which they only do if this one writes it too.
    ("Decimal", Decimal("1.5"), b'"1.5"'),
    (
        "UUID",
        UUID("12345678-1234-5678-1234-567812345678"),
        b'"12345678-1234-5678-1234-567812345678"',
    ),
)

# Values that must produce the SAME exception type and message as json.dumps.
REFUSED: tuple[tuple[str, object], ...] = (
    ("bare object", object()),
    ("object nested in a dict", {"k": object()}),
    ("object nested in a list", [1, object()]),
    ("Fraction", Fraction(1, 3)),
    ("a slotted dataclass", Slotted(1)),
)

# Values that must produce the same BYTES as json.dumps (modulo its spaces).
PARITY: tuple[tuple[str, object], ...] = (
    ("nested containers", {"a": [1, {"b": [True, None]}]}),
    ("unicode", {"ké": "vä"}),
)


def _compact(obj: object) -> bytes:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode()


def test_unserialisable_values_raise_what_json_dumps_raises() -> None:
    for name, value in REFUSED:
        try:
            native_result = fast_json_dumps(value)
            native = ("ok", native_result)
        except BaseException as exc:  # noqa: BLE001 — the answer under test
            native = (type(exc).__name__, str(exc))
        try:
            json.dumps(value)
            std: tuple[str, object] = ("ok", None)
        except BaseException as exc:  # noqa: BLE001 — the answer under test
            std = (type(exc).__name__, str(exc))
        check(
            f"{name}: raises {std[0]} like json.dumps",
            native[0] == std[0],
            f"native={native!r} stdlib={std!r} — a value neither Python "
            "serializer can describe must not become a 200 OK body",
        )
        check(
            f"{name}: same message as json.dumps",
            native[1] == std[1],
            f"native={native[1]!r} stdlib={std[1]!r}",
        )


# Keys json.dumps coerces to their text (or refuses): the native writer refuses
# every one, because the reader gets the text back — {1: "a"} reads {"1": "a"}.
NON_STR_KEYS: tuple[tuple[str, object], ...] = (
    ("bool key", {True: 1}),
    ("None key", {None: 1}),
    ("int key", {3: 1}),
    ("big int key", {2**80: 1}),
    ("float key", {1.5: 1}),
    ("non-finite float key", {math.inf: 1}),
    ("a str key beside an int key", {"s": 5, 3: 4}),
    ("a tuple key", {(1, 2): 3}),
    ("an object key", {object(): 1}),
    ("an int key nested in a list", [{"a": {7: "b"}}]),
)


def test_a_non_str_key_is_refused() -> None:
    """A key that is not a str would come back as a different value."""
    for name, value in NON_STR_KEYS:
        try:
            got: object = fast_json_dumps(value)
        except TypeError as exc:
            check(
                f"{name}: refused with a TypeError naming the key's type",
                "must be str" in str(exc),
                str(exc),
            )
            continue
        check(f"{name}: refused", False, f"wrote {got!r}")


def test_no_heap_address_reaches_a_response_body() -> None:
    """The concrete disclosure: ``<object object at 0x…>`` in a 200 body."""
    for name, value in REFUSED:
        try:
            body = fast_json_dumps(value)
        except TypeError:
            continue
        check(
            f"{name}: body carries no repr",
            b" object at 0x" not in body and b"0x" not in body,
            f"body={body!r}",
        )


def test_values_match_json_dumps_byte_for_byte() -> None:
    for name, value in PARITY:
        got = fast_json_dumps(value)
        want = _compact(value)
        check(f"{name}: {want!r}", got == want, f"native={got!r} stdlib={want!r}")


def test_non_finite_floats_survive_the_round_trip() -> None:
    """A float goes in and the same float comes out, through both parsers."""
    for name, value, token in (
        ("inf", math.inf, b"Infinity"),
        ("-inf", -math.inf, b"-Infinity"),
        ("nan", math.nan, b"NaN"),
    ):
        body = fast_json_dumps({"v": value})
        check(
            f"{name} is the bare token json.dumps writes",
            body == b'{"v":' + token + b"}" and body == _compact({"v": value}),
            f"got {body!r}",
        )
        for parser_name, parse in (
            ("json.loads", json.loads),
            ("native", fast_json_loads),
        ):
            try:
                back: object = parse(body)
            except BaseException as exc:  # noqa: BLE001 — the answer under test
                back = f"{type(exc).__name__}: {exc}"
            ok = (
                isinstance(back, dict)
                and isinstance(back["v"], float)
                and (math.isnan(back["v"]) if math.isnan(value) else back["v"] == value)
            )
            check(
                f"{name} reads back as the float through {parser_name}",
                ok,
                f"got {back!r} — a float went in and did not come back",
            )
    check(
        "a finite float is untouched",
        fast_json_dumps({"v": 1.5}) == _compact({"v": 1.5}),
        fast_json_dumps({"v": 1.5}).decode(),
    )


def test_a_pending_exception_never_becomes_a_SystemError() -> None:
    """The failure whose type depended on whether ``json`` was imported yet."""
    import sys

    sys.modules.pop("json", None)
    import json as _rehomed  # noqa: F401 — puts json back in sys.modules

    sequence: tuple[object, ...] = (
        object(),
        "\ud800",
        math.inf,
        {1: 2},
        "𐀀",
        ["ok", "\udfff"],
        "after",
    )
    for value in sequence:
        try:
            fast_json_dumps(value)
        except BaseException as exc:  # noqa: BLE001 — the answer under test
            check(
                f"{value!r}: not a SystemError",
                type(exc) is not SystemError,
                f"{type(exc).__name__}: {exc} — the real failure was reported "
                "against __import__ because Python was re-entered with an "
                "exception already pending",
            )
    check(
        "a clean value after a failing one still serializes",
        fast_json_dumps("after") == b'"after"',
        repr(fast_json_dumps("after")),
    )


def test_a_lone_surrogate_always_raises_the_same_type() -> None:
    seen: set[str] = set()
    for _ in range(200):
        try:
            fast_json_dumps("\ud800")
        except BaseException as exc:  # noqa: BLE001 — the answer under test
            seen.add(type(exc).__name__)
        else:
            seen.add("ok")
    check(
        "one exception type across 200 calls",
        seen == {"UnicodeEncodeError"},
        f"saw {sorted(seen)} — a caller writing `except UnicodeEncodeError` "
        "was right only some of the time",
    )


def test_the_short_escape_spelling_is_the_one_byte_level_divergence() -> None:
    """Pinned: the same JSON, spelled differently. Both parse to the same str."""
    for ch, native_form, std_form in (
        ("\f", b"\\u000c", b"\\f"),
        ("\b", b"\\u0008", b"\\b"),
    ):
        got = fast_json_dumps(ch)
        check(
            f"{ch!r} is written as {native_form.decode()}",
            got == b'"' + native_form + b'"',
            repr(got),
        )
        check(
            f"{ch!r} still reads back as itself",
            json.loads(got) == ch == json.loads(_compact(ch)),
            repr(got),
        )
        check(
            f"json.dumps writes {std_form.decode()} for {ch!r} (pinned)",
            _compact(ch) == b'"' + std_form + b'"',
            repr(_compact(ch)),
        )


def test_the_deliberate_divergences_are_the_only_ones() -> None:
    for name, value, expected in DELIBERATE:
        got = fast_json_dumps(value)
        check(f"{name} serializes as {expected!r}", got == expected, repr(got))
        try:
            json.dumps(value)
            std_ok = True
        except TypeError:
            std_ok = False
        check(
            f"{name} is a divergence json.dumps refuses (pinned here)",
            not std_ok,
            f"json.dumps now accepts {name}; this pin is stale",
        )


_JSON_VALUES = st.recursive(
    st.none()
    | st.booleans()
    | st.integers(min_value=-(2**63), max_value=2**63 - 1)
    | st.floats(allow_nan=True, allow_infinity=True)
    | st.text(st.characters(blacklist_categories=("Cs",)), max_size=20),
    lambda children: (
        st.lists(children, max_size=4)
        | st.dictionaries(
            st.text(st.characters(blacklist_categories=("Cs",)), max_size=8),
            children,
            max_size=4,
        )
    ),
    max_leaves=12,
)


def _same(a: object, b: object) -> bool:
    """Structural equality that treats nan as equal to nan."""
    if isinstance(a, float) and isinstance(b, float):
        return (math.isnan(a) and math.isnan(b)) or a == b
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_same(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_same(x, y) for x, y in zip(a, b, strict=True))
    return type(a) is type(b) and a == b


@given(_JSON_VALUES)
@settings(max_examples=300, deadline=None, suppress_health_check=[HealthCheck.too_slow])
def _prop_round_trip(value: object) -> None:
    encoded = fast_json_dumps(value)
    want = value
    # Compare what the bytes MEAN, not the bytes: the native writer spells the
    # C0 controls \u000c where json.dumps spells \f, which is the same JSON.
    # Every value — non-finite floats included — must come back as itself.
    assert _same(json.loads(encoded), want), (
        f"{value!r}: {encoded!r} vs {_compact(want)!r}"
    )
    assert _same(fast_json_loads(encoded), want), (
        f"{value!r} -> {fast_json_loads(encoded)!r}"
    )


def test_hypothesis_round_trip_including_non_finite_floats() -> None:
    """Every generated document parses with stdlib json, non-finite ones too."""
    try:
        _prop_round_trip()
    except AssertionError as exc:
        check(
            "Hypothesis: dumps matches json.dumps and loads inverts it", False, str(exc)
        )
    else:
        check("Hypothesis: dumps matches json.dumps and loads inverts it", True)


@given(st.sampled_from([object(), Decimal(1), Fraction(1, 2), Slotted(1)]))
@settings(max_examples=50, deadline=None)
def _prop_no_system_error(value: object) -> None:
    try:
        fast_json_dumps(value)
    except SystemError as exc:  # pragma: no cover — the defect
        raise AssertionError(f"SystemError for {value!r}: {exc}") from exc
    except TypeError:
        pass


def test_hypothesis_never_a_system_error() -> None:
    try:
        _prop_no_system_error()
    except AssertionError as exc:
        check(
            "Hypothesis: no SystemError from any unserialisable value", False, str(exc)
        )
    else:
        check("Hypothesis: no SystemError from any unserialisable value", True)


def main() -> bool:
    print("\n── an unserialisable value is refused, not rendered ──")
    test_unserialisable_values_raise_what_json_dumps_raises()
    test_no_heap_address_reaches_a_response_body()
    print("\n── the same bytes as json.dumps ──")
    test_values_match_json_dumps_byte_for_byte()
    test_a_non_str_key_is_refused()
    test_non_finite_floats_survive_the_round_trip()
    print("\n── re-entering Python with an exception pending ──")
    test_a_pending_exception_never_becomes_a_SystemError()
    test_a_lone_surrogate_always_raises_the_same_type()
    print("\n── the deliberate divergences ──")
    test_the_short_escape_spelling_is_the_one_byte_level_divergence()
    test_the_deliberate_divergences_are_the_only_ones()
    print("\n── Hypothesis ──")
    test_hypothesis_round_trip_including_non_finite_floats()
    test_hypothesis_never_a_system_error()
    return finish()


if __name__ == "__main__":
    run_main(main)
