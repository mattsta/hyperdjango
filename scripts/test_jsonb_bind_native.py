"""A dict bound to a json/jsonb parameter is serialised in Zig, not by `json`.

# hyper-test: db_isolated

Run: uv run hyper-test jsonb_bind_native

The driver's parameter encoder reached for Python's `json` module every time a
dict went past it: `PyImport_ImportModule("json")` for the module, an attribute
lookup for `dumps`, and a reference count on each — per dict PARAMETER, and
again per dict INSIDE a list parameter. Every JSONB write in the platform goes
through that: every model with a dict field saved, every `update()` carrying a
dict, every array of dicts. On a free-threaded interpreter those two reference
counts are on objects every worker thread shares, so the cost is contention
that grows with the thread count, on the query path, by construction. The
extension already had a JSON writer of its own for response bodies; it just was
not reachable from db.zig. It is now (`json_writer.zig`), and the bind path
builds the document in Zig, into the parameter buffer, touching nothing shared.

The writer answers a parameter differently from a body in three places, because
PostgreSQL is not a browser. A non-finite float is refused by name instead of
written as `null` — `json.dumps` wrote the bare token `NaN` and the server
answered `invalid input syntax for type json`, naming neither the parameter nor
the key, and writing `null` instead would store a value the caller never
passed. Bytes are refused for the same reason: they would go out verbatim and
any non-UTF-8 byte makes the whole parameter unreadable to the server.
Recursion is bounded at 512 levels rather than 64, because a body has
`json.dumps` behind it and a parameter has nothing, and `json.dumps` accepted
everything inside the interpreter's own recursion limit.

Two deliberate differences from what `json.dumps` put on the wire, both
invisible to a jsonb column and asserted here: the document is compact (no
space after `:` or `,`) and non-ASCII is written as its own UTF-8 rather than
as `\\uXXXX` escapes. A jsonb column normalises both away — every parity row
below reads back the value that went in. A `json` column keeps the text it was
given, so its bytes differ while the value it parses to does not, which is what
the json-column checks assert.

A stored document is read back untyped, so a parameter takes JSON's own values
only — None, bool, and an int, float, str, list or dict of exactly that type.
The writer used to WIDEN the values JSON has no type for, the way a response
body does: an enum member to its value, a datetime or a date to ISO text, a
Decimal or a UUID to its text, a tuple or a frozenset to an array. Each of
those read back as a str or a list — a different value from the one bound — so
each is now refused, by name and with the path to it in the document
(`at ['a'][0]: ...`). An IntEnum or a StrEnum member is refused too even
though `json.dumps` writes its value: it reads back as a plain int or str.

What this proves: the dict and list shapes of JSON's own values bound and read
back identical through jsonb, the same shapes parsing equal through a json
column, every documented refusal — the widened shapes among them — refused by
name with the parameter's index and the value's place in the document, the bind path
importing nothing (`json` is removed from `sys.modules` and is still absent
after a dict is bound), the encoder's 64-byte inline buffer and its 512-byte
scratch answered exactly at their bound and one byte over, and 511 levels of
nesting accepted with 600 refused by name. Restoring `PyImport_ImportModule`
on the bind path fails the two import checks by name and the non-finite,
bytes, enum and deep-nesting rows; restoring the widening fails every
widened-shape refusal row.

Peak RSS from the run JSON: not sampled — the file finishes in about 300 ms,
under the sampler's first tick. Inputs are built one at a time and the largest
single one is a 256 KiB string value.
"""

import collections
import datetime
import decimal
import enum
import json
import pathlib
import sys
import uuid
from dataclasses import dataclass

from hyperdjango._hyperdjango_native import _db_execute, _db_query

from hyperdjango.db.pgzig_connection import Jsonb
from hyperdjango.native import build_mode, json_dumps_bind
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.memory import cap_own_data
from hyperdjango.testkit.nativepool import isolated_native_pool

#: Every input is built one at a time and released; the largest is a 256 KiB
#: string value inside a one-key dict. 512 MiB is far above that and far below
#: the host.
SELF_DATA_BUDGET_BYTES = 512 * 1024 * 1024

cap_own_data(SELF_DATA_BUDGET_BYTES)

h = isolated_native_pool(2)

#: The repository root, for the source checks below.
ROOT = pathlib.Path(__file__).resolve().parent.parent

#: What the encoder may be handed as a parameter. Wider than JSON on purpose:
#: the shapes past the JSON types are exactly the ones whose handling this
#: file pins down.
type BindValue = (
    None
    | bool
    | int
    | float
    | str
    | bytes
    | enum.Enum
    | datetime.datetime
    | datetime.date
    | decimal.Decimal
    | uuid.UUID
    | list["BindValue"]
    | tuple["BindValue", ...]
    | frozenset[int]
    | set[int]
    | collections.OrderedDict[str, int]
    | dict["BindValue", "BindValue"]
)

#: What a jsonb column hands back: JSON's own types and nothing else.
type JsonValue = (
    None | bool | int | float | str | list["JsonValue"] | dict[str, "JsonValue"]
)


class Colour(enum.Enum):
    RED = "red"


class Size(enum.IntEnum):
    BIG = 3


class Tag(enum.StrEnum):
    FIRST = "first"


UUID_TEXT = "12345678-1234-5678-1234-567812345678"


@dataclass(frozen=True, slots=True)
class Shape:
    """One value bound, and the JSON value it must read back as."""

    name: str
    value: BindValue
    expected: JsonValue


def _same(value: BindValue) -> Shape:
    """A parity row: what `json.dumps` produced, read back through jsonb."""
    return Shape(name="", value=value, expected=json.loads(json.dumps(value)))


def _named(name: str, value: BindValue) -> Shape:
    row = _same(value)
    return Shape(name=name, value=value, expected=row.expected)


SHAPES: tuple[Shape, ...] = (
    _named("empty dict", {}),
    _named("one int", {"a": 1}),
    _named("six keys", {"a": 1, "b": "x", "c": True, "d": None, "e": 2.5, "f": []}),
    _named("nested dict", {"cfg": {"debug": True, "deep": {"n": 3}}}),
    _named("dict in list in dict", {"v": [{"k": [1, {"z": None}]}]}),
    _named("list of dicts", [{"i": 0}, {"i": 1}]),
    _named("list of lists of dicts", [[{"i": 0}], [{"i": 1}]]),
    _named("empty string value", {"a": ""}),
    _named("empty list value", {"a": []}),
    _named("empty nested dict", {"a": {}}),
    _named("false", {"a": False}),
    _named("true", {"a": True}),
    _named("null", {"a": None}),
    _named("zero", {"a": 0}),
    _named("negative int", {"a": -12345}),
    _named("int64 max", {"a": 2**63 - 1}),
    _named("int past int64", {"a": 2**70}),
    _named("negative int past int64", {"a": -(2**70)}),
    _named("float", {"a": 0.1 + 0.2}),
    _named("negative float", {"a": -1.5}),
    _named("float zero", {"a": 0.0}),
    _named("tiny float", {"a": 5e-324}),
    _named("float with an exponent", {"a": 1.25e-10}),
    _named("nested empty containers", {"a": [[], {}, [{}]]}),
    _named("unicode value", {"a": "日本語 🌍 مرحبا"}),
    _named("unicode key", {"日本語": "🌍"}),
    _named("escapes", {"a": 'quote " backslash \\ newline \n tab \t'}),
    _named("control character", {"a": "a\x01b"}),
    _named("del character", {"a": "a\x7fb"}),
    _named("slash and markup", {"a": "a/b</script>"}),
    _named("many keys", {f"k{i}": i for i in range(200)}),
    _named("long list", {"a": list(range(500))}),
)


@dataclass(frozen=True, slots=True)
class Refusal:
    """A value the bind path must refuse, and the words it must refuse it in."""

    name: str
    value: BindValue
    fragment: str


REFUSALS: tuple[Refusal, ...] = (
    Refusal("NaN value", {"a": float("nan")}, "NaN"),
    Refusal("Infinity value", {"a": float("inf")}, "Infinity"),
    Refusal("-Infinity value", {"a": float("-inf")}, "-Infinity"),
    Refusal("NaN nested three deep", {"a": {"b": [{"c": float("nan")}]}}, "NaN"),
    Refusal("NaN inside a list parameter", [{"a": float("nan")}], "NaN"),
    Refusal("bytes value", {"a": b"\x01\xff"}, "bytes"),
    Refusal("bytes inside a list parameter", [{"a": b"ok"}], "bytes"),
    # A key that is not a str would be stored as its text and read back as
    # that text — {7: "a"} reads {"7": "a"} — so every one is refused.
    Refusal("tuple key", {(1, 2): "a"}, "must be str"),
    Refusal("int key", {7: "a"}, "must be str"),
    Refusal("bool key", {True: "a"}, "must be str"),
    Refusal("none key", {None: "a"}, "must be str"),
    Refusal("float key", {1.5: "a"}, "must be str"),
    Refusal("non-finite float key", {float("nan"): 1}, "must be str"),
    Refusal("keys that would collide as text", {"7": "str", 7: "int"}, "must be str"),
    Refusal("object with no JSON form", {"a": object()}, "is not a JSON value"),
    # Values JSON has no type for. Each used to be widened — written as its
    # text or as an array — and read back as a str or a list.
    Refusal("tuple value", {"a": (1, 2)}, "(1, 2) (tuple) is not a JSON value"),
    Refusal("str enum value", {"a": Tag.FIRST}, "(Tag) is not a JSON value"),
    Refusal("int enum value", {"a": Size.BIG}, "(Size) is not a JSON value"),
    Refusal("plain enum value", {"a": Colour.RED}, "(Colour) is not a JSON value"),
    Refusal("enum inside a list", [{"a": Colour.RED}], "at [0]['a']: "),
    Refusal(
        "datetime value",
        {"a": datetime.datetime(2020, 1, 2, 3, 4, 5, 60)},
        "(datetime) is not a JSON value",
    ),
    Refusal(
        "date value", {"a": datetime.date(2020, 1, 2)}, "(date) is not a JSON value"
    ),
    Refusal(
        "decimal value",
        {"a": decimal.Decimal("1.50")},
        "Decimal('1.50') (Decimal) is not a JSON value",
    ),
    Refusal("uuid value", {"a": uuid.UUID(UUID_TEXT)}, "(UUID) is not a JSON value"),
    Refusal(
        "frozenset value", {"a": frozenset({1})}, "(frozenset) is not a JSON value"
    ),
    Refusal("set value", {"a": {1}}, "(set) is not a JSON value"),
    Refusal("dict subclass value", {"a": collections.OrderedDict()}, "(OrderedDict)"),
    Refusal(
        "a tuple as the whole parameter", ({"a": 1},), "(tuple) is not a JSON value"
    ),
    # Where the refused value sits is part of the refusal.
    Refusal(
        "the location of a value three levels down",
        {"a": {"b": [{"c": decimal.Decimal(1)}]}},
        "at ['a']['b'][0]['c']: Decimal('1')",
    ),
    Refusal(
        "the location of a NaN three levels down",
        {"a": {"b": [{"c": float("nan")}]}},
        "at ['a']['b'][0]['c']: ",
    ),
    Refusal("the location of a bad key", {"a": [{1: "x"}]}, "at ['a'][0]: "),
)


def _refusal(value: BindValue) -> str:
    """The refusal text of a bind that must not succeed, or the empty string."""
    try:
        _db_execute(h, "INSERT INTO jb_bind (jb) VALUES ($1)", [value])
    except Exception as exc:  # blind-except: the refusal text IS the assertion
        return f"{type(exc).__name__}: {exc}"
    return ""


def _nest(depth: int) -> dict[str, JsonValue]:
    """A dict nested ``depth`` levels deep, built one level at a time."""
    node: JsonValue = {"leaf": 1}
    for _ in range(depth):
        node = {"n": node}
    return node


def _document_of_length(total: int) -> dict[str, str]:
    """A one-key dict whose compact JSON document is exactly ``total`` bytes.

    ``{"a":"<pad>"}`` is eight bytes of punctuation and key around the padding.
    """
    return {"a": "p" * (total - 8)}


def setup() -> None:
    _db_execute(h, "DROP TABLE IF EXISTS jb_bind", [])
    _db_execute(
        h,
        "CREATE TABLE jb_bind (id SERIAL PRIMARY KEY, jb JSONB, js JSON, txt TEXT)",
        [],
    )


@dataclass(frozen=True, slots=True)
class Readback:
    """What the two columns held after a bind, or why the bind did not happen.

    A refused bind is recorded rather than raised so that one shape the
    encoder cannot handle fails its own checks by name and the rest of the
    table still runs — which is what tells a reader WHICH shapes moved.
    """

    jb: JsonValue = None
    js_text: str = ""
    error: str = ""


def _bind_and_read(value: BindValue) -> Readback:
    """Bind ``value`` at a jsonb and a json column; return what each holds."""
    try:
        _db_execute(h, "DELETE FROM jb_bind", [])
        _db_execute(h, "INSERT INTO jb_bind (jb) VALUES ($1)", [value])
        _db_execute(h, "INSERT INTO jb_bind (js) VALUES ($1)", [value])
    except Exception as exc:  # blind-except: a refusal here IS a failed check
        return Readback(error=f"{type(exc).__name__}: {exc}")
    rows = _db_query(h, "SELECT jb, js::text FROM jb_bind ORDER BY id", [])
    return Readback(jb=rows[0][0], js_text=rows[1][1])


def test_every_shape_reads_back_what_went_in() -> None:
    for shape in SHAPES:
        read = _bind_and_read(shape.value)
        check(
            f"{shape.name}: the jsonb column holds the value that was bound",
            not read.error and read.jb == shape.expected,
            read.error or f"got {read.jb!r}, wanted {shape.expected!r}",
        )
        check(
            f"{shape.name}: the json column parses to the same value",
            not read.error and json.loads(read.js_text) == shape.expected,
            read.error or f"got {read.js_text!r}",
        )
        check(
            f"{shape.name}: and that is what json.dumps produced too",
            json.loads(json.dumps(shape.value)) == shape.expected,
        )


def test_the_documents_are_compact_and_carry_their_own_utf8() -> None:
    """The two deliberate differences from `json.dumps`, stated as values."""
    js_text = _bind_and_read({"a": 1, "b": [2, 3]}).js_text
    check(
        "the document has no separator whitespace",
        js_text == '{"a":1,"b":[2,3]}',
        f"got {js_text!r}",
    )
    js_text = _bind_and_read({"a": "日本語"}).js_text
    check(
        "non-ASCII goes out as its own UTF-8, not as escapes",
        js_text == '{"a":"日本語"}',
        f"got {js_text!r}",
    )
    jb_value = _bind_and_read({"a": "日本語"}).jb
    check(
        "and the jsonb column is unaffected by either",
        jb_value == {"a": "日本語"},
        f"got {jb_value!r}",
    )


def test_refusals_name_the_parameter_and_the_value() -> None:
    _db_execute(h, "DELETE FROM jb_bind", [])
    for refusal in REFUSALS:
        text = _refusal(refusal.value)
        check(f"{refusal.name}: is refused", bool(text))
        check(
            f"{refusal.name}: names the parameter",
            text.startswith("ValueError: parameter 0:"),
            f"got {text!r}",
        )
        check(
            f"{refusal.name}: says what was wrong with it",
            refusal.fragment in text,
            f"got {text!r}",
        )
    count = _db_query(h, "SELECT count(*) FROM jb_bind", [])[0][0]
    check(
        "and nothing a refusal touched reached the table",
        count == 0,
        f"{count} rows",
    )


def test_the_bind_writer_refuses_with_one_type() -> None:
    """``json_dumps_bind`` and ``Jsonb.of`` refuse every value with no JSON
    form with ValueError -- a key that is not a str too. The key used to be a
    TypeError on these two while every other refusal was a ValueError, so a
    caller handling "this cannot be stored" (the job engine dead-lettering a
    result it cannot store) caught one and retried the other."""
    for refusal in REFUSALS:
        for label, write in (
            ("json_dumps_bind", json_dumps_bind),
            ("Jsonb.of", Jsonb.of),
        ):
            try:
                write(refusal.value)
                raised = "nothing"
            except Exception as exc:  # noqa: BLE001 -- the type IS the assertion
                raised = type(exc).__name__
            check(
                f"{refusal.name}: {label} refuses with ValueError",
                raised == "ValueError",
                raised,
            )


def test_a_refused_bind_leaves_no_exception_behind() -> None:
    """The next bind on the same thread must not inherit the last one's error."""
    _refusal({"a": float("nan")})
    jb_value = _bind_and_read({"a": 1}).jb
    check(
        "a bind after a refusal answers normally",
        jb_value == {"a": 1},
        f"got {jb_value!r}",
    )


def test_the_bind_path_imports_nothing() -> None:
    """The finding itself, asserted as behaviour rather than as source.

    `json` is taken out of `sys.modules` and a dict is bound. An import on the
    bind path would put it straight back.
    """
    module = sys.modules.pop("json", None)
    try:
        _db_execute(h, "DELETE FROM jb_bind", [])
        _db_execute(h, "INSERT INTO jb_bind (jb) VALUES ($1)", [{"a": [1, {"b": 2}]}])
        _db_execute(h, "INSERT INTO jb_bind (jb) VALUES ($1)", [[{"a": 1}, {"b": 2}]])
        reimported = "json" in sys.modules
    finally:
        if module is not None:
            sys.modules["json"] = module
    check(
        "binding a dict does not import the json module",
        not reimported,
        "PyImport_ImportModule is back on the parameter path",
    )
    rows = _db_query(h, "SELECT jb FROM jb_bind ORDER BY id", [])
    check(
        "and both documents are still correct",
        rows[0][0] == {"a": [1, {"b": 2}]} and rows[1][0] == [{"a": 1}, {"b": 2}],
        f"got {rows!r}",
    )


def test_the_source_reaches_the_native_writer() -> None:
    source = (ROOT / "zig" / "src" / "db.zig").read_text(encoding="utf-8")
    check(
        "db.zig imports the json module nowhere",
        'PyImport_ImportModule("json")' not in source,
        "the parameter path is reaching back into Python for json.dumps",
    )
    check(
        # A dict parameter, a sequence holding a dict, a dict inside an array
        # literal, and a scalar sequence at a json/jsonb parameter (written at
        # bind time, `SequenceJson`).
        "the four parameter sites build their document in Zig",
        source.count("JsonParamText = .{}") == 4,
        f"{source.count('JsonParamText = .{}')} sites",
    )


def test_the_buffers_answer_at_their_bound_and_one_over() -> None:
    """The two fixed buffers a JSON parameter passes through.

    64 bytes is the per-parameter inline buffer a short document is copied
    into; 512 is the writer's own stack scratch. A document at each length, and
    one byte past each, must read back identically — the one over is where a
    buffer sized for the expected input shows itself.
    """
    for total in (63, 64, 65, 511, 512, 513, 4095, 4096, 4097):
        document = _document_of_length(total)
        encoded = json.dumps(document, separators=(",", ":"))
        check(
            f"a {total}-byte document is {total} bytes",
            len(encoded.encode()) == total,
            f"built {len(encoded.encode())}",
        )
        jb_value = _bind_and_read(document).jb
        check(
            f"a {total}-byte document round-trips",
            jb_value == document,
            f"got {type(jb_value).__name__} of {len(str(jb_value))}",
        )


def test_a_quarter_megabyte_string_value_round_trips() -> None:
    """One large input, built here and released at the end of the call."""
    document = {"a": "x" * (256 * 1024)}
    jb_value = _bind_and_read(document).jb
    check(
        "a 256 KiB string value round-trips",
        jb_value == document,
        f"got {len(jb_value['a']) if isinstance(jb_value, dict) else jb_value!r}",
    )


def test_nesting_is_bounded_by_name() -> None:
    accepted = _nest(64)
    jb_value = _bind_and_read(accepted).jb
    check("64 levels of nesting round-trip", jb_value == accepted)

    accepted = _nest(511)
    jb_value = _bind_and_read(accepted).jb
    check("511 levels of nesting round-trip", jb_value == accepted)

    text = _refusal(_nest(600))
    check("600 levels are refused", bool(text))
    check(
        "the refusal names the depth and the parameter",
        text.startswith("ValueError: parameter 0:") and "512" in text,
        f"got {text!r}",
    )

    cycle: dict[str, JsonValue] = {}
    cycle["me"] = cycle
    text = _refusal(cycle)
    check(
        "a self-referential dict is refused rather than walked forever",
        text.startswith("ValueError: parameter 0:"),
        f"got {text!r}",
    )


def test_a_dict_inside_an_array_parameter_is_still_a_document() -> None:
    """The third site: a dict as an element of a PostgreSQL array literal."""
    _db_execute(h, "DELETE FROM jb_bind", [])
    _db_execute(
        h,
        "INSERT INTO jb_bind (jb) VALUES ($1)",
        [[{"v": "日本語"}, {"v": "red"}, {"v": [1, 2]}]],
    )
    rows = _db_query(h, "SELECT jb FROM jb_bind", [])
    check(
        "a list of dicts binds as a JSON array of objects",
        rows[0][0] == [{"v": "日本語"}, {"v": "red"}, {"v": [1, 2]}],
        f"got {rows[0][0]!r}",
    )
    text = _refusal([{"v": "red"}, {"v": Colour.RED}])
    check(
        "an enum member inside one of those dicts is refused where it sits",
        text.startswith("ValueError: parameter 0:") and "at [1]['v']: " in text,
        f"got {text!r}",
    )


def main() -> bool:
    print(f"  native build under test: {build_mode}")
    setup()
    test_every_shape_reads_back_what_went_in()
    test_the_documents_are_compact_and_carry_their_own_utf8()
    test_refusals_name_the_parameter_and_the_value()
    test_the_bind_writer_refuses_with_one_type()
    test_a_refused_bind_leaves_no_exception_behind()
    test_the_bind_path_imports_nothing()
    test_the_source_reaches_the_native_writer()
    test_the_buffers_answer_at_their_bound_and_one_over()
    test_a_quarter_megabyte_string_value_round_trips()
    test_nesting_is_bounded_by_name()
    test_a_dict_inside_an_array_parameter_is_still_a_document()
    _db_execute(h, "DROP TABLE IF EXISTS jb_bind", [])
    return finish()


if __name__ == "__main__":
    run_main(main)
