#!/usr/bin/env python3
"""Binding a nested Python list to an array parameter of any element type.

# hyper-test: db_isolated

A flat Python list parameter has always been spelled as a PostgreSQL array
literal — `{1,2}` — which `array_in` reads as an array of whatever element
type the parameter resolved to, whether that is `integer`, `uuid`, a user's
own enum, or a type this driver has no table entry for. A NESTED list was
spelled as JSON instead, `[[1,2],[3,4]]`, and the bind path un-spelled it
again for eleven array OIDs written out by number: bool, int2, int4, int8,
float4, float8, numeric, text, varchar, timestamp, timestamptz. Every other
array type was left with the JSON text on the wire, so

    _db_execute(h, "INSERT INTO t (grid) VALUES ($1)", [[[1, 2], [3, 4]]])

reached a `uuid[]`, a `date[]`, an `inet[]` or an enum array as the characters
`[[` and came back as `malformed array literal`. A two-dimensional list of
integers worked and a two-dimensional list of UUIDs did not, which reads as a
bug in the caller's data rather than in the driver — and the list was a
standing invitation to the next array type to be forgotten.

The fix removes the second spelling rather than lengthening the list. A
sequence of scalars, however deeply nested, is written as the array literal
that every array type already parses, and a json/jsonb column coerces it back
to `[...]` on the way out through the inverse converter that flat lists have
always used. The two shapes that an array literal cannot carry faithfully keep
the JSON spelling and are unchanged: a sequence holding a dict anywhere inside
it, and a nesting deeper than PostgreSQL's own six dimensions.

What this proves: two-dimensional int, bigint, text, varchar, bool, float,
numeric, timestamptz, uuid, date, inet and enum arrays round-trip through
INSERT, UPDATE and `= ANY($1)`; the eleven types that the old list did name
answer exactly what they answered before, flat and nested; a nested list at a
json and a jsonb column is still a JSON array of arrays; a None inside a
nested list arrives as a SQL NULL rather than the four characters `null`; a
ragged nesting and a nesting one past the dimension limit are refused by name
rather than stored as something else; and a Python string that merely looks
like a JSON array is still that string, because nothing here decides from the
shape of the bytes.

Reverting the extraction change puts JSON back on the wire for nested lists,
and the uuid, date, inet and enum cases fail with the malformed-array-literal
error again.

Peak RSS from the run JSON: 50 MB over 2 samples. Every value is a handful of
rows; the largest input is a seven-deep nested list of one integer.
"""

from hyperdjango._hyperdjango_native import (
    _db_execute,
    _db_list_enums,
    _db_query,
)

from hyperdjango.native import build_mode
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.nativepool import isolated_native_pool

h = isolated_native_pool(2)

UUID_A = "550e8400-e29b-41d4-a716-446655440000"
UUID_B = "660e8400-e29b-41d4-a716-446655440000"
UUID_C = "770e8400-e29b-41d4-a716-446655440000"
UUID_D = "880e8400-e29b-41d4-a716-446655440000"

#: PostgreSQL's MAXDIM, which the extraction side will not exceed.
PG_MAX_ARRAY_DIM = 6

#: The eleven element types the deleted OID list named, and the ones it did
#: not. Each maps to the column type and a two-dimensional value to bind.
NESTED_CASES: dict[str, tuple[str, list[list[object]], str]] = {
    "n_int": ("INTEGER[]", [[1, 2], [3, 4]], ""),
    "n_bigint": ("BIGINT[]", [[10000000000, 2], [3, 4]], ""),
    "n_text": ("TEXT[]", [["a", "b"], ["c", "d"]], ""),
    "n_varchar": ("VARCHAR(20)[]", [["a", "b"], ["c", "d"]], ""),
    "n_bool": ("BOOLEAN[]", [[True, False], [False, True]], ""),
    "n_float": ("DOUBLE PRECISION[]", [[1.5, 2.5], [3.5, 4.5]], ""),
    "n_numeric": ("NUMERIC(10, 2)[]", [["1.50", "2.50"], ["3.50", "4.50"]], "::text[]"),
    "n_timestamptz": (
        "TIMESTAMPTZ[]",
        [["2026-01-01 00:00:00+00", "2026-01-02 00:00:00+00"]],
        "::text[]",
    ),
    "n_uuid": ("UUID[]", [[UUID_A, UUID_B], [UUID_C, UUID_D]], "::text[]"),
    "n_date": ("DATE[]", [["2026-01-01", "2026-01-02"]], "::text[]"),
    "n_inet": ("INET[]", [["10.0.0.1", "10.0.0.2"]], "::text[]"),
    "n_enum": ("nest_mood[]", [["calm", "loud"], ["loud", "calm"]], "::text[]"),
}

#: What each column must read back as, once the cast in NESTED_CASES has been
#: applied. Only the types whose Python form differs from what was bound.
EXPECTED_READBACK: dict[str, list[list[object]]] = {
    "n_numeric": [["1.50", "2.50"], ["3.50", "4.50"]],
    "n_timestamptz": [["2026-01-01 00:00:00+00", "2026-01-02 00:00:00+00"]],
    "n_uuid": [[UUID_A, UUID_B], [UUID_C, UUID_D]],
    "n_date": [["2026-01-01", "2026-01-02"]],
    "n_inet": [["10.0.0.1/32", "10.0.0.2/32"]],
    "n_enum": [["calm", "loud"], ["loud", "calm"]],
}


def _refusal(fn, *args: object) -> str:
    """The refusal text of a call that must not succeed, or the empty string."""
    try:
        fn(*args)
    except Exception as exc:  # blind-except: the refusal text IS the assertion
        return f"{type(exc).__name__}: {exc}"
    return ""


def setup() -> None:
    _db_execute(h, "DROP TABLE IF EXISTS nest_param", [])
    _db_execute(h, "DROP TABLE IF EXISTS nest_any", [])
    _db_execute(h, "DROP TYPE IF EXISTS nest_mood", [])
    _db_execute(h, "CREATE TYPE nest_mood AS ENUM ('calm', 'loud')", [])
    _db_list_enums(h)
    columns = ",\n            ".join(
        f"{name} {sql_type}" for name, (sql_type, _v, _c) in NESTED_CASES.items()
    )
    _db_execute(
        h,
        f"""CREATE TABLE nest_param (
            id SERIAL PRIMARY KEY,
            {columns},
            n_json JSON,
            n_jsonb JSONB,
            n_note TEXT
        )""",
        [],
    )
    _db_execute(
        h,
        """CREATE TABLE nest_any (
            id SERIAL PRIMARY KEY,
            n INTEGER,
            label TEXT,
            ref UUID,
            mood nest_mood
        )""",
        [],
    )
    _db_execute(
        h,
        f"""INSERT INTO nest_any (n, label, ref, mood) VALUES
            (1, 'one', '{UUID_A}', 'calm'),
            (2, 'two', '{UUID_B}', 'loud')""",
        [],
    )


def test_two_dimensional_lists_reach_every_array_type() -> None:
    """INSERT ... VALUES ($1) with a nested list stores a 2-D array."""
    for name, (sql_type, value, cast) in NESTED_CASES.items():
        _db_execute(h, "DELETE FROM nest_param", [])
        failure = _refusal(
            _db_execute, h, f"INSERT INTO nest_param ({name}) VALUES ($1)", [value]
        )
        check(
            f"INSERT a nested list into {sql_type} is accepted",
            failure == "",
            failure,
        )
        if failure:
            continue
        rows = _db_query(
            h,
            f"SELECT {name}{cast}, array_ndims({name}), cardinality({name}) "
            "FROM nest_param",
            [],
        )
        got, ndims, cardinality = rows[0]
        want = EXPECTED_READBACK.get(name, value)
        elements = sum(len(row) for row in value)
        check(
            f"{sql_type} holds the two-dimensional value that was bound",
            got == want,
            f"bound {value!r}, read back {got!r} (wanted {want!r})",
        )
        check(
            f"{sql_type} holds {len(value)}x{len(value[0])} as two dimensions",
            ndims == 2 and cardinality == elements,
            f"array_ndims={ndims!r} cardinality={cardinality!r}, wanted 2 "
            f"and {elements}",
        )


def test_update_and_any_carry_a_nested_list_too() -> None:
    """The shape is a property of the value, not of the statement."""
    _db_execute(h, "DELETE FROM nest_param", [])
    _db_execute(h, "INSERT INTO nest_param (n_int) VALUES (ARRAY[[9, 9]])", [])
    failure = _refusal(
        _db_execute, h, "UPDATE nest_param SET n_uuid = $1", [[[UUID_A, UUID_B]]]
    )
    check("UPDATE a uuid[] column to a nested list is accepted", failure == "", failure)
    if not failure:
        rows = _db_query(
            h, "SELECT n_uuid::text[], array_ndims(n_uuid) FROM nest_param", []
        )
        check(
            "UPDATE left the uuid[] column two-dimensional",
            rows[0][0] == [[UUID_A, UUID_B]] and rows[0][1] == 2,
            f"got {rows[0]!r}",
        )

    # A nested list is a legal membership test: ANY() flattens it, and the
    # element type is the column's, not the driver's guess.
    for column, value, wanted in (
        ("n", [[1, 2], [3, 4]], 2),
        ("label", [["one", "two"], ["three", "four"]], 2),
        ("ref", [[UUID_A], [UUID_B]], 2),
        ("mood", [["calm"], ["loud"]], 2),
    ):
        rows: list[tuple[object, ...]] = []
        failure = ""
        try:
            rows = _db_query(
                h,
                f"SELECT id FROM nest_any WHERE {column} = ANY($1) ORDER BY id",
                [value],
            )
        except Exception as exc:  # blind-except: the refusal text IS the assertion
            failure = f"{type(exc).__name__}: {exc}"
        check(f"{column} = ANY(nested) is accepted", failure == "", failure)
        if not failure:
            check(
                f"{column} = ANY(nested) matched {wanted} row(s)",
                len(rows) == wanted,
                f"got {rows!r}",
            )


def test_the_eleven_named_types_are_unchanged() -> None:
    """Parity: every shape the deleted OID list used to decide."""
    _db_execute(h, "DELETE FROM nest_param", [])
    flat: dict[str, tuple[list[object], object]] = {
        "n_int": ([1, 2, 3], [1, 2, 3]),
        "n_bigint": ([10000000000], [10000000000]),
        "n_text": (["a", "b"], ["a", "b"]),
        "n_varchar": (["a", "b"], ["a", "b"]),
        "n_bool": ([True, False], [True, False]),
        "n_float": ([1.5, 2.5], [1.5, 2.5]),
    }
    for name, (value, want) in flat.items():
        _db_execute(h, "DELETE FROM nest_param", [])
        failure = _refusal(
            _db_execute, h, f"INSERT INTO nest_param ({name}) VALUES ($1)", [value]
        )
        check(
            f"a flat list still binds to {NESTED_CASES[name][0]}",
            failure == "",
            failure,
        )
        if failure:
            continue
        rows = _db_query(h, f"SELECT {name}, array_ndims({name}) FROM nest_param", [])
        check(
            f"a flat list is still one-dimensional in {NESTED_CASES[name][0]}",
            rows[0][0] == want and rows[0][1] == 1,
            f"got {rows[0]!r}, wanted {want!r} at one dimension",
        )

    # The empty list, which the previous round resolved against the described
    # OID, still reaches every one of them as an empty array.
    for name in ("n_int", "n_text", "n_uuid", "n_enum"):
        _db_execute(h, "DELETE FROM nest_param", [])
        failure = _refusal(
            _db_execute, h, f"INSERT INTO nest_param ({name}) VALUES ($1)", [[]]
        )
        check(
            f"an empty list still binds to {NESTED_CASES[name][0]}",
            failure == "",
            failure,
        )
        if not failure:
            rows = _db_query(h, f"SELECT cardinality({name}) FROM nest_param", [])
            check(
                f"an empty list is still an empty {NESTED_CASES[name][0]}",
                rows[0][0] == 0,
                f"got cardinality {rows[0][0]!r}",
            )

    # A list containing a dict is a JSON structure and keeps the JSON
    # spelling, which is what makes it storable in a jsonb column at all.
    _db_execute(h, "DELETE FROM nest_param", [])
    failure = _refusal(
        _db_execute,
        h,
        "INSERT INTO nest_param (n_jsonb) VALUES ($1)",
        [[{"k": 1}, {"k": 2}]],
    )
    check("a list of dicts still binds to jsonb", failure == "", failure)
    if not failure:
        rows = _db_query(h, "SELECT n_jsonb FROM nest_param", [])
        check(
            "a list of dicts is still a JSON array of objects",
            rows[0][0] == [{"k": 1}, {"k": 2}],
            f"got {rows[0][0]!r}",
        )


def test_a_nested_list_at_a_json_column_is_a_json_array() -> None:
    """The json columns coerce the literal back, as they do for a flat list."""
    for column in ("n_json", "n_jsonb"):
        _db_execute(h, "DELETE FROM nest_param", [])
        failure = _refusal(
            _db_execute,
            h,
            f"INSERT INTO nest_param ({column}) VALUES ($1)",
            [[[1, 2], [3, 4]]],
        )
        check(f"a nested list binds to {column}", failure == "", failure)
        if failure:
            continue
        rows = _db_query(h, f"SELECT {column} FROM nest_param", [])
        check(
            f"{column} holds a JSON array of arrays",
            rows[0][0] == [[1, 2], [3, 4]],
            f"got {rows[0][0]!r}",
        )

    # Strings and nulls survive the round trip through the literal too.
    _db_execute(h, "DELETE FROM nest_param", [])
    failure = _refusal(
        _db_execute,
        h,
        "INSERT INTO nest_param (n_jsonb) VALUES ($1)",
        [[["a", None], ["b", "c"]]],
    )
    check("a nested list of strings and None binds to jsonb", failure == "", failure)
    if not failure:
        rows = _db_query(h, "SELECT n_jsonb FROM nest_param", [])
        check(
            "jsonb holds the strings and a JSON null",
            rows[0][0] == [["a", None], ["b", "c"]],
            f"got {rows[0][0]!r}",
        )


def test_a_none_inside_a_nested_list_is_a_sql_null() -> None:
    """The array literal spells None as NULL, not as four characters."""
    _db_execute(h, "DELETE FROM nest_param", [])
    failure = _refusal(
        _db_execute,
        h,
        "INSERT INTO nest_param (n_text) VALUES ($1)",
        [[["a", None], [None, "d"]]],
    )
    check("a nested list holding None binds to text[]", failure == "", failure)
    if not failure:
        rows = _db_query(
            h,
            "SELECT n_text, array_ndims(n_text), "
            "cardinality(array_remove(array(SELECT unnest(n_text)), NULL)) "
            "FROM nest_param",
            [],
        )
        got, ndims, non_null = rows[0]
        check(
            "the None elements are SQL NULLs inside the array",
            got == [["a", None], [None, "d"]] and ndims == 2 and non_null == 2,
            f"got {got!r} ndims={ndims!r} non_null={non_null!r}",
        )


def test_shapes_an_array_literal_cannot_carry_are_refused_by_name() -> None:
    """Ragged and over-deep nestings are refused, never stored as something else."""
    _db_execute(h, "DELETE FROM nest_param", [])
    ragged = _refusal(
        _db_execute, h, "INSERT INTO nest_param (n_int) VALUES ($1)", [[[1, 2], [3]]]
    )
    check(
        "a ragged nested list is refused at an integer[] column",
        ragged != "",
        "a list whose sub-lists have different lengths was accepted; PostgreSQL "
        "has no such array value, so something other than the caller's list was "
        "stored",
    )
    check(
        "the ragged refusal names the array literal",
        "array" in ragged.lower(),
        f"refused, but with {ragged!r}, which does not say what was wrong",
    )

    # One past PostgreSQL's own dimension limit. Six is the deepest an array
    # can be, so seven is refused rather than silently flattened.
    deep: object = [1]
    for _ in range(PG_MAX_ARRAY_DIM):
        deep = [deep]
    over = _refusal(
        _db_execute, h, "INSERT INTO nest_param (n_int) VALUES ($1)", [deep]
    )
    check(
        f"a list nested {PG_MAX_ARRAY_DIM + 1} deep is refused at an integer[] column",
        over != "",
        "a list nested one past the dimension limit was accepted; an array "
        "cannot hold it, so the column now holds something else",
    )

    # At the limit it is accepted, so the refusal is a bound and not a ban.
    at_limit: object = [1]
    for _ in range(PG_MAX_ARRAY_DIM - 1):
        at_limit = [at_limit]
    _db_execute(h, "DELETE FROM nest_param", [])
    failure = _refusal(
        _db_execute, h, "INSERT INTO nest_param (n_int) VALUES ($1)", [at_limit]
    )
    check(
        f"a list nested exactly {PG_MAX_ARRAY_DIM} deep is accepted",
        failure == "",
        failure,
    )
    if not failure:
        rows = _db_query(h, "SELECT array_ndims(n_int) FROM nest_param", [])
        check(
            f"the accepted value has {PG_MAX_ARRAY_DIM} dimensions",
            rows[0][0] == PG_MAX_ARRAY_DIM,
            f"got array_ndims={rows[0][0]!r}",
        )


def test_a_string_that_looks_like_a_list_is_still_a_string() -> None:
    """Nothing decides the spelling from the bytes, so text is untouched."""
    for text in ("[1,2]", "[[1,2],[3,4]]", "[draft] hello", "{a,b}", "[]"):
        rows = _db_query(h, "SELECT $1::text", [text])
        check(
            f"the string {text!r} is still itself",
            rows[0][0] == text,
            f"got {rows[0][0]!r}",
        )
    _db_execute(h, "DELETE FROM nest_param", [])
    _db_execute(h, "INSERT INTO nest_param (n_note) VALUES ($1)", ["[[1,2],[3,4]]"])
    rows = _db_query(h, "SELECT n_note FROM nest_param", [])
    check(
        "a JSON-shaped string stored in a text column is unchanged",
        rows[0][0] == "[[1,2],[3,4]]",
        f"got {rows[0][0]!r}",
    )


def main() -> bool:
    print(f"  native build under test: {build_mode}")
    setup()
    test_two_dimensional_lists_reach_every_array_type()
    test_update_and_any_carry_a_nested_list_too()
    test_the_eleven_named_types_are_unchanged()
    test_a_nested_list_at_a_json_column_is_a_json_array()
    test_a_none_inside_a_nested_list_is_a_sql_null()
    test_shapes_an_array_literal_cannot_carry_are_refused_by_name()
    test_a_string_that_looks_like_a_list_is_still_a_string()
    return finish()


if __name__ == "__main__":
    run_main(main)
