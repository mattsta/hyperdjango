#!/usr/bin/env python3
"""Binding an empty Python list to an array parameter.

An empty list carries no element to take a type from, so the extraction side
of the native driver could not spell it: `{}` is also the JSON form of an
empty dict, and `[]` is also an ordinary two-character string, and both
spellings reach the bind path as nothing but bytes. It chose `[]`, and then
un-chose it for eleven array OIDs written out by number — bool, int2, int4,
int8, float4, float8, numeric, text, varchar, timestamp, timestamptz. Every
other array type was left with the JSON spelling, so

    _db_execute(h, "INSERT INTO t (tags) VALUES ($1)", [[]])

against a `uuid[]`, a `bytea[]`, an `inet[]`, or a user's own enum array
failed with `malformed array literal: "[]"`, and `WHERE col = ANY($1)` with an
empty list failed the same way. A list of numbers worked and a list of UUIDs
did not, which reads as a bug in the caller's data rather than in the driver.

The fix stops spelling the empty sequence at the source at all. It is stored
as a marker the bind path recognises by pointer identity, and spelled there,
where the parameter OID the server described is in hand: the empty JSON array
for json and jsonb, and the empty array literal for everything else — which
`array_in` reads as an empty array of whatever element type the parameter
resolved to, including element types no table in the driver names.

This test binds `[]` through every shape the plan names — `= ANY($1)`, INSERT,
UPDATE — against int, text, uuid, bytea, inet, numeric, timestamptz and a user
enum array, and asserts the row that comes back holds an empty array of that
column's type rather than raising or holding something else. It also pins what
empty lists must keep doing at json and jsonb columns (an empty JSON array,
distinct from the empty JSON object an empty dict produces), what a nested
empty list does, and the hostile shapes the array binder already refuses.

Reverting the bind-path resolution puts `[]` back on the wire for the OIDs
outside the eleven, and the uuid, bytea, inet and enum cases fail with the
malformed-array-literal error again.

Peak RSS: 0.1 MB (single rows, one pool, no generated inputs).
"""

# hyper-test: db_isolated

from hyperdjango._hyperdjango_native import (
    _db_execute,
    _db_list_enums,
    _db_query,
)

from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.nativepool import isolated_native_pool

h = isolated_native_pool(2)

# Every array column shape the fix has to cover: the element types the old
# hardcoded OID list named, and the ones it did not.
ARRAY_COLUMNS: dict[str, str] = {
    "a_int": "INTEGER[]",
    "a_bigint": "BIGINT[]",
    "a_text": "TEXT[]",
    "a_varchar": "VARCHAR(20)[]",
    "a_bool": "BOOLEAN[]",
    "a_float": "DOUBLE PRECISION[]",
    "a_numeric": "NUMERIC(10, 2)[]",
    "a_uuid": "UUID[]",
    "a_bytea": "BYTEA[]",
    "a_inet": "INET[]",
    "a_cidr": "CIDR[]",
    "a_date": "DATE[]",
    "a_timestamptz": "TIMESTAMPTZ[]",
    "a_enum": "arr_mood[]",
}


def setup() -> None:
    _db_execute(h, "DROP TABLE IF EXISTS arr_param", [])
    _db_execute(h, "DROP TABLE IF EXISTS arr_any", [])
    _db_execute(h, "DROP TYPE IF EXISTS arr_mood", [])
    _db_execute(h, "CREATE TYPE arr_mood AS ENUM ('calm', 'loud')", [])
    _db_list_enums(h)
    columns = ",\n            ".join(
        f"{name} {sql_type}" for name, sql_type in ARRAY_COLUMNS.items()
    )
    _db_execute(
        h,
        f"""CREATE TABLE arr_param (
            id SERIAL PRIMARY KEY,
            {columns},
            a_json JSON,
            a_jsonb JSONB
        )""",
        [],
    )
    _db_execute(
        h,
        """CREATE TABLE arr_any (
            id SERIAL PRIMARY KEY,
            n INTEGER,
            label TEXT,
            ref UUID,
            mood arr_mood
        )""",
        [],
    )
    _db_execute(
        h,
        """INSERT INTO arr_any (n, label, ref, mood) VALUES
            (1, 'one', '550e8400-e29b-41d4-a716-446655440000', 'calm'),
            (2, 'two', '660e8400-e29b-41d4-a716-446655440000', 'loud')""",
        [],
    )


def test_insert_empty_list_into_every_array_type() -> None:
    """INSERT ... VALUES ($1) with [] stores an empty array of that type."""
    for name in ARRAY_COLUMNS:
        _db_execute(h, "DELETE FROM arr_param", [])
        failure = ""
        try:
            _db_execute(h, f"INSERT INTO arr_param ({name}) VALUES ($1)", [[]])
        except Exception as exc:  # blind-except: the refusal text is the assertion
            failure = f"{type(exc).__name__}: {exc}"
        check(
            f"INSERT [] into {ARRAY_COLUMNS[name]} is accepted", failure == "", failure
        )
        if failure:
            continue
        rows = _db_query(
            h,
            f"SELECT {name}, array_length({name}, 1) IS NULL, "
            f"cardinality({name}) FROM arr_param",
            [],
        )
        value, is_empty, cardinality = rows[0]
        check(
            f"{ARRAY_COLUMNS[name]} holds an empty array, not NULL and not one element",
            value == [] and is_empty is True and cardinality == 0,
            f"got value={value!r} empty={is_empty!r} cardinality={cardinality!r}",
        )


def test_update_set_array_to_empty_list() -> None:
    """UPDATE ... SET arr = $1 with [] empties the column."""
    _db_execute(h, "DELETE FROM arr_param", [])
    _db_execute(
        h,
        "INSERT INTO arr_param (a_int, a_uuid, a_enum) VALUES "
        "(ARRAY[1, 2], ARRAY['550e8400-e29b-41d4-a716-446655440000']::UUID[], "
        "ARRAY['calm']::arr_mood[])",
        [],
    )
    for name in ("a_int", "a_uuid", "a_enum"):
        failure = ""
        try:
            _db_execute(h, f"UPDATE arr_param SET {name} = $1", [[]])
        except Exception as exc:  # blind-except: the refusal text is the assertion
            failure = f"{type(exc).__name__}: {exc}"
        check(f"UPDATE {name} = [] is accepted", failure == "", failure)
        if failure:
            continue
        rows = _db_query(h, f"SELECT {name}, cardinality({name}) FROM arr_param", [])
        check(
            f"UPDATE left {name} an empty array",
            rows[0][0] == [] and rows[0][1] == 0,
            f"got {rows[0][0]!r} / {rows[0][1]!r}",
        )


def test_any_with_an_empty_list_matches_nothing() -> None:
    """= ANY($1) with [] is a legal, empty membership test."""
    for column, sql_type in (
        ("n", "integer"),
        ("label", "text"),
        ("ref", "uuid"),
        ("mood", "arr_mood"),
    ):
        failure = ""
        rows: list[tuple[object, ...]] = []
        try:
            rows = _db_query(
                h, f"SELECT id FROM arr_any WHERE {column} = ANY($1)", [[]]
            )
        except Exception as exc:  # blind-except: the refusal text is the assertion
            failure = f"{type(exc).__name__}: {exc}"
        check(f"{column} = ANY([]) on {sql_type} is accepted", failure == "", failure)
        if failure:
            continue
        check(f"{column} = ANY([]) matches no rows", rows == [], f"got {rows!r}")

    # And the non-empty form still matches, so the empty case has not been
    # bought with a broken ANY.
    rows = _db_query(
        h, "SELECT id FROM arr_any WHERE n = ANY($1) ORDER BY id", [[1, 2]]
    )
    check("n = ANY([1, 2]) still matches both rows", len(rows) == 2, f"got {rows!r}")
    rows = _db_query(
        h, "SELECT id FROM arr_any WHERE label = ANY($1) ORDER BY id", [["two"]]
    )
    check("label = ANY(['two']) still matches one row", len(rows) == 1, f"got {rows!r}")


def test_empty_list_into_json_columns_stays_a_json_array() -> None:
    """json and jsonb are the two types where `[]` is the right spelling."""
    _db_execute(h, "DELETE FROM arr_param", [])
    failure = ""
    try:
        _db_execute(
            h, "INSERT INTO arr_param (a_json, a_jsonb) VALUES ($1, $2)", [[], []]
        )
    except Exception as exc:  # blind-except: the refusal text is the assertion
        failure = f"{type(exc).__name__}: {exc}"
    check("an empty list at json and jsonb columns is accepted", failure == "", failure)
    if failure:
        return
    rows = _db_query(
        h,
        "SELECT a_json, a_jsonb, json_typeof(a_json), jsonb_typeof(a_jsonb) "
        "FROM arr_param",
        [],
    )
    a_json, a_jsonb, json_kind, jsonb_kind = rows[0]
    check(
        "an empty list at a json column is a JSON array",
        json_kind == "array",
        json_kind,
    )
    check(
        "an empty list at a jsonb column is a JSON array",
        jsonb_kind == "array",
        jsonb_kind,
    )
    check("the json column decodes to []", a_json == [], f"got {a_json!r}")
    check("the jsonb column decodes to []", a_jsonb == [], f"got {a_jsonb!r}")

    # The other empty container must still be an object, so the two cases have
    # not been collapsed into one.
    _db_execute(h, "DELETE FROM arr_param", [])
    _db_execute(h, "INSERT INTO arr_param (a_jsonb) VALUES ($1)", [{}])
    rows = _db_query(h, "SELECT a_jsonb, jsonb_typeof(a_jsonb) FROM arr_param", [])
    check(
        "an empty dict at a jsonb column is still a JSON object",
        rows[0][0] == {} and rows[0][1] == "object",
        f"got {rows[0][0]!r} / {rows[0][1]!r}",
    )


def test_an_empty_tuple_binds_the_same_as_an_empty_list() -> None:
    _db_execute(h, "DELETE FROM arr_param", [])
    failure = ""
    try:
        _db_execute(h, "INSERT INTO arr_param (a_uuid) VALUES ($1)", [()])
    except Exception as exc:  # blind-except: the refusal text is the assertion
        failure = f"{type(exc).__name__}: {exc}"
    check("an empty tuple at a uuid[] column is accepted", failure == "", failure)
    if failure:
        return
    rows = _db_query(h, "SELECT a_uuid, cardinality(a_uuid) FROM arr_param", [])
    check(
        "an empty tuple binds as an empty array too",
        rows[0][0] == [] and rows[0][1] == 0,
        f"got {rows[0][0]!r} / {rows[0][1]!r}",
    )


def test_a_non_empty_list_is_unchanged() -> None:
    """The marker must not have moved anything the driver already did."""
    _db_execute(h, "DELETE FROM arr_param", [])
    _db_execute(
        h,
        "INSERT INTO arr_param (a_int, a_text, a_uuid, a_enum, a_jsonb) "
        "VALUES ($1, $2, $3, $4, $5)",
        [
            [1, 2, 3],
            ["a,b", 'c "d"', ""],
            ["550e8400-e29b-41d4-a716-446655440000"],
            ["calm", "loud"],
            [{"k": 1}, {"k": 2}],
        ],
    )
    rows = _db_query(
        h,
        "SELECT a_int, a_text, a_uuid::text[], a_enum::text[], a_jsonb FROM arr_param",
        [],
    )
    check(
        "a non-empty int array round-trips",
        rows[0][0] == [1, 2, 3],
        f"got {rows[0][0]!r}",
    )
    check(
        "a non-empty text array with quoting round-trips",
        rows[0][1] == ["a,b", 'c "d"', ""],
        f"got {rows[0][1]!r}",
    )
    check(
        "a non-empty uuid array round-trips",
        rows[0][2] == ["550e8400-e29b-41d4-a716-446655440000"],
        f"got {rows[0][2]!r}",
    )
    check(
        "a non-empty enum array round-trips",
        rows[0][3] == ["calm", "loud"],
        f"got {rows[0][3]!r}",
    )
    check(
        "a list of dicts still reaches jsonb as a JSON array of objects",
        rows[0][4] == [{"k": 1}, {"k": 2}],
        f"got {rows[0][4]!r}",
    )


def test_a_nested_empty_list() -> None:
    """[[]] is BOUND, not refused, and an array column stores the empty array.

    A list whose only element is an empty list is a nested container, so it
    takes the json.dumps path and arrives as `[[]]`; jsonb stores exactly
    that. At an SQL array column the same value is coerced to the array
    literal `{{}}`, which PostgreSQL itself reads as the empty array — an
    empty inner dimension is no dimension — so the column ends up holding `{}`
    with cardinality 0 and no dimensions. Nothing raises; this is what the
    caller gets, and it is what the empty list at the outer level gets too.
    """
    _db_execute(h, "DELETE FROM arr_param", [])
    _db_execute(h, "INSERT INTO arr_param (a_jsonb) VALUES ($1)", [[[]]])
    rows = _db_query(h, "SELECT a_jsonb FROM arr_param", [])
    check(
        "[[]] at a jsonb column stores [[]]", rows[0][0] == [[]], f"got {rows[0][0]!r}"
    )

    _db_execute(h, "DELETE FROM arr_param", [])
    failure = ""
    try:
        _db_execute(h, "INSERT INTO arr_param (a_int) VALUES ($1)", [[[]]])
    except Exception as exc:  # blind-except: the refusal text is the assertion
        failure = f"{type(exc).__name__}: {exc}"
    check(
        "[[]] at an int[] column is bound rather than refused", failure == "", failure
    )
    if not failure:
        rows = _db_query(
            h,
            "SELECT a_int, cardinality(a_int), array_ndims(a_int) FROM arr_param",
            [],
        )
        check(
            "PostgreSQL reads the bound [[]] as the empty array",
            rows[0][0] == [] and rows[0][1] == 0 and rows[0][2] is None,
            f"got {rows[0]!r}",
        )

    # A nested NON-empty list still reaches a multi-dimensional array column.
    _db_execute(h, "DELETE FROM arr_param", [])
    _db_execute(h, "INSERT INTO arr_param (a_int) VALUES ($1)", [[[1, 2], [3, 4]]])
    rows = _db_query(h, "SELECT a_int FROM arr_param", [])
    check(
        "a nested non-empty list still reaches a multi-dimensional array column",
        rows[0][0] == [[1, 2], [3, 4]],
        f"got {rows[0][0]!r}",
    )


def test_hostile_element_shapes_are_still_refused_by_the_binder() -> None:
    """The array binder's own refusals, one over each of its guards."""
    # An element type the binder has no rule for is named, not substituted.
    refusal = ""
    try:
        _db_execute(h, "INSERT INTO arr_param (a_text) VALUES ($1)", [[object()]])
    except Exception as exc:  # blind-except: the refusal text is the assertion
        refusal = str(exc)
    check("an element with no encoding rule is refused", refusal != "", refusal)

    # One dimension past the six PostgreSQL arrays have.
    deep: object = []
    for _ in range(8):
        deep = [deep]
    refusal = ""
    try:
        _db_execute(h, "INSERT INTO arr_param (a_int) VALUES ($1)", [deep])
    except Exception as exc:  # blind-except: the refusal text is the assertion
        refusal = str(exc)
    check(
        "a list nested past the array dimension limit is refused",
        refusal != "",
        refusal,
    )

    # An empty list among other parameters keeps its position: the marker is
    # one parameter's value, not a property of the statement.
    _db_execute(h, "DELETE FROM arr_param", [])
    failure = ""
    try:
        _db_execute(
            h,
            "INSERT INTO arr_param (a_int, a_text, a_uuid) VALUES ($1, $2, $3)",
            [[7, 8], [], ["550e8400-e29b-41d4-a716-446655440000"]],
        )
    except Exception as exc:  # blind-except: the refusal text is the assertion
        failure = f"{type(exc).__name__}: {exc}"
    check("an empty list beside non-empty ones is accepted", failure == "", failure)
    if not failure:
        rows = _db_query(h, "SELECT a_int, a_text, a_uuid::text[] FROM arr_param", [])
        check(
            "an empty list beside non-empty ones binds to its own parameter",
            rows[0][0] == [7, 8]
            and rows[0][1] == []
            and rows[0][2] == ["550e8400-e29b-41d4-a716-446655440000"],
            f"got {rows[0]!r}",
        )

    # The two-character string "[]" is a string, not an empty sequence: the
    # marker is recognised by identity, so a caller's bytes cannot imitate it.
    rows = _db_query(h, "SELECT $1::text", ["[]"])
    check(
        "the string '[]' is still the string '[]'",
        rows[0][0] == "[]",
        f"got {rows[0][0]!r}",
    )
    rows = _db_query(h, "SELECT $1::text", ["{}"])
    check(
        "the string '{}' is still the string '{}'",
        rows[0][0] == "{}",
        f"got {rows[0][0]!r}",
    )


def main() -> bool:
    setup()
    test_insert_empty_list_into_every_array_type()
    test_update_set_array_to_empty_list()
    test_any_with_an_empty_list_matches_nothing()
    test_empty_list_into_json_columns_stays_a_json_array()
    test_an_empty_tuple_binds_the_same_as_an_empty_list()
    test_a_non_empty_list_is_unchanged()
    test_a_nested_empty_list()
    test_hostile_element_shapes_are_still_refused_by_the_binder()
    return finish()


if __name__ == "__main__":
    run_main(main)
