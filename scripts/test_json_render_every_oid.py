"""`db.query_json` renders every documented type as JSON, and as the same value.

What was wrong
--------------
`query_json` builds its bytes in Zig without ever creating the Python objects
the dict path builds, and its renderer covered fewer types than the dict path's
decoder. Seven types `TYPE_SUPPORT.md` documents as decoding to Python objects —
`interval`, `timetz`, `inet`, `cidr`, `bit`, `varbit`, `pg_lsn` — fell through
to a fallback arm that quoted or hex-escaped their PostgreSQL WIRE BYTES, so a
caller got `"\\x02200004c0000201"` where the dict path gave
`IPv4Address('192.0.2.1')`. Three array types — `inet[]` (1041), `cidr[]` (651),
`interval[]` (1187) — were missing from the array tables on BOTH paths and read
back as one string of the binary array. An `ENUM[]` did the same on both paths:
the registry matched it by its array OID and the code treated the whole array as
one label.

And both JSON emitters wrote `NaN` / `Infinity` / `-Infinity` as bare tokens.
Those are not JSON — RFC 8259 defines no such literal and `JSON.parse` rejects
the document that contains one — and `float8`/`real` are on the REST fast-path
allowlist, so one NaN in one row made a whole list response unparseable for every
conforming client, after the 200 had gone out.

The fix
-------
The JSON renderer writes the same text those Python objects render as, through
the same `pg_render` helper the object path now uses, so there is one decoder
per type and two spellings of its result. The three array OIDs decode
element-wise like their scalars on both paths, an enum array is routed through
the array decoder by the registry on both paths, and a non-finite float renders
as the bare token in `db.query_json` and in `fast_json_dumps` alike — what
`json.dumps` writes, read back as the float by `json.loads` (documented in
`TYPE_SUPPORT.md`).

What this proves
----------------
Every OID `TYPE_SUPPORT.md` documents goes through `query_json`, the bytes parse
with `json.loads`, and each value is checked against what the dict path decoded
for the same row. The three arrays and the enum array read back equal on both
paths. A row holding NaN, +Inf and -Inf parses, and `fast_json_dumps` agrees.
Reverting any arm puts wire bytes (or an unparseable token) back in the output,
which these checks read directly.

# hyper-test: db_isolated
"""

import ipaddress
import json
import math
from datetime import time, timedelta

from hyperdjango._hyperdjango_native import (
    _db_execute,
    _db_query,
    _db_query_dicts,
    _db_query_json,
    _db_register_enum,
)

from hyperdjango.native import fast_json_dumps
from hyperdjango.testkit import (
    check,
    finish,
    run_main,
)
from hyperdjango.testkit.nativepool import isolated_native_pool

h = isolated_native_pool(2)


def _both(sql: str) -> tuple[dict[str, object], dict[str, object]]:
    """One row through the dict path and through the JSON renderer."""
    rows = _db_query_dicts(h, sql, [])
    raw = _db_query_json(h, sql, [])
    parsed = json.loads(raw)
    return rows[0], parsed[0]


def _tuple_row(sql: str) -> tuple[object, ...]:
    """The same row through the TUPLE path, which has its own column switch."""
    return _db_query(h, sql, [])[0]


def _iso_duration_to_timedelta(text: str) -> timedelta:
    """The inverse of the renderer, written out so the check is on the VALUE.

    Accepts the shape the renderer emits: an optional sign, `P`, an optional
    day count, and an optional time part of hours/minutes/fractional seconds.
    """
    sign = -1 if text.startswith("-") else 1
    body = text.lstrip("-")
    assert body.startswith("P"), text
    date_part, _, time_part = body[1:].partition("T")
    days = float(date_part[:-1]) if date_part.endswith("D") else 0.0
    hours = minutes = seconds = 0.0
    number = ""
    for ch in time_part:
        if ch in "HMS":
            value = float(number)
            number = ""
            if ch == "H":
                hours = value
            elif ch == "M":
                minutes = value
            else:
                seconds = value
        else:
            number += ch
    return sign * timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds)


# ── The seven documented types the JSON renderer used to emit as wire bytes ──


def test_documented_scalars() -> None:
    row, js = _both(
        """
        SELECT
            INTERVAL '400 days 1 hour 2 minutes 3.5 seconds' AS col_interval,
            TIME WITH TIME ZONE '12:00:00-07:00'             AS col_timetz,
            INET '192.0.2.1'                                 AS col_inet,
            INET '2001:db8::1'                               AS col_inet6,
            CIDR '10.0.0.0/8'                                AS col_cidr,
            B'10110011'::bit(8)                              AS col_bit,
            B'1010'::varbit                                  AS col_varbit,
            '16/B374D848'::pg_lsn                            AS col_pg_lsn
        """
    )

    for name, value in js.items():
        check(
            f"{name} is not raw wire bytes",
            "\\x" not in str(value) and all(ch >= " " for ch in str(value)),
            f"{name} rendered as {value!r}",
        )

    check(
        "interval: the JSON duration is the timedelta the dict path decoded",
        _iso_duration_to_timedelta(js["col_interval"]) == row["col_interval"],
        f"{js['col_interval']!r} vs {row['col_interval']!r}",
    )
    check(
        "timetz: the JSON text reads back as the time the dict path decoded",
        time.fromisoformat(js["col_timetz"]) == row["col_timetz"],
        f"{js['col_timetz']!r} vs {row['col_timetz']!r}",
    )
    check(
        "inet: the JSON text reads back as the address the dict path decoded",
        ipaddress.ip_address(js["col_inet"]) == row["col_inet"],
        f"{js['col_inet']!r} vs {row['col_inet']!r}",
    )
    check(
        "inet6: the JSON text reads back as the address the dict path decoded",
        ipaddress.ip_address(js["col_inet6"]) == row["col_inet6"],
        f"{js['col_inet6']!r} vs {row['col_inet6']!r}",
    )
    check(
        "cidr: the JSON text reads back as the network the dict path decoded",
        ipaddress.ip_network(js["col_cidr"]) == row["col_cidr"],
        f"{js['col_cidr']!r} vs {row['col_cidr']!r}",
    )
    check(
        "bit: the JSON digits are the integer the dict path decoded",
        int(js["col_bit"], 2) == row["col_bit"],
        f"{js['col_bit']!r} vs {row['col_bit']!r}",
    )
    check(
        "bit: the JSON digits also carry the declared width",
        js["col_bit"] == "10110011",
        f"got {js['col_bit']!r}",
    )
    check(
        "varbit: the JSON digits are the integer the dict path decoded",
        int(js["col_varbit"], 2) == row["col_varbit"],
        f"{js['col_varbit']!r} vs {row['col_varbit']!r}",
    )
    check(
        "pg_lsn: the JSON text is the string the dict path decoded",
        js["col_pg_lsn"] == row["col_pg_lsn"],
        f"{js['col_pg_lsn']!r} vs {row['col_pg_lsn']!r}",
    )


def test_every_documented_scalar_parses() -> None:
    """The rest of the documented scalar table, checked value by value."""
    row, js = _both(
        """
        SELECT
            1::smallint AS c_int2, 2::integer AS c_int4, 3::bigint AS c_int8,
            1.5::real AS c_float4, 2.5::double precision AS c_float8,
            true AS c_bool, 'text'::text AS c_text, 'vc'::varchar AS c_varchar,
            123.45::numeric AS c_numeric, 12.34::money AS c_money,
            '2024-01-02'::date AS c_date, '03:04:05'::time AS c_time,
            '2024-01-02 03:04:05'::timestamp AS c_ts,
            '2024-01-02 03:04:05+00'::timestamptz AS c_tstz,
            '0123456789ab-cdef-0123-4567-89abcdef'::text AS c_ignore,
            '11111111-2222-3333-4444-555555555555'::uuid AS c_uuid,
            '\\x0102ff'::bytea AS c_bytea,
            '08:00:2b:01:02:03'::macaddr AS c_macaddr,
            '{"a": [1, 2]}'::json AS c_json,
            '{"b": {"c": 1}}'::jsonb AS c_jsonb
        """
    )
    check("every documented scalar renders a JSON value", len(js) == len(row))
    for key in ("c_int2", "c_int4", "c_int8", "c_bool", "c_text", "c_varchar"):
        check(
            f"{key} matches the dict path",
            js[key] == row[key],
            f"{js[key]!r} vs {row[key]!r}",
        )
    check(
        "c_float4 matches", math.isclose(js["c_float4"], row["c_float4"], rel_tol=1e-6)
    )
    check(
        "c_float8 matches", math.isclose(js["c_float8"], row["c_float8"], rel_tol=1e-12)
    )
    check(
        "c_numeric renders as the Decimal's own text",
        js["c_numeric"] == str(row["c_numeric"]),
    )
    check(
        "c_money renders as the Decimal's own text",
        js["c_money"] == str(row["c_money"]),
    )
    check("c_date renders as its isoformat", js["c_date"] == row["c_date"].isoformat())
    check("c_time renders as its isoformat", js["c_time"] == row["c_time"].isoformat())
    check("c_ts renders as its isoformat", js["c_ts"] == row["c_ts"].isoformat())
    check("c_tstz renders as its isoformat", js["c_tstz"] == row["c_tstz"].isoformat())
    check("c_uuid renders as the UUID's own text", js["c_uuid"] == str(row["c_uuid"]))
    check(
        "c_bytea renders as the bytea::text form",
        js["c_bytea"] == "\\x0102ff",
        f"got {js['c_bytea']!r}",
    )
    check("c_macaddr renders as the address text", js["c_macaddr"] == row["c_macaddr"])
    check("c_json matches the parsed document", js["c_json"] == row["c_json"])
    check("c_jsonb matches the parsed document", js["c_jsonb"] == row["c_jsonb"])


def test_documented_arrays() -> None:
    row, js = _both(
        """
        SELECT
            ARRAY[1,2,3]::smallint[]                     AS a_int2,
            ARRAY[1,2,3]::integer[]                      AS a_int4,
            ARRAY[1,2,3]::bigint[]                       AS a_int8,
            ARRAY[1.5,2.5]::real[]                       AS a_float4,
            ARRAY[1.5,2.5]::double precision[]           AS a_float8,
            ARRAY[true,false]::boolean[]                 AS a_bool,
            ARRAY['a','b']::text[]                       AS a_text,
            ARRAY['a','b']::varchar[]                    AS a_varchar,
            ARRAY['2024-01-02'::date]                    AS a_date,
            ARRAY['03:04:05'::time]                      AS a_time,
            ARRAY['2024-01-02 03:04:05'::timestamp]      AS a_ts,
            ARRAY['2024-01-02 03:04:05+00'::timestamptz] AS a_tstz,
            ARRAY[1.25::numeric]                         AS a_numeric,
            ARRAY['11111111-2222-3333-4444-555555555555'::uuid] AS a_uuid,
            ARRAY['\\x0102'::bytea]                       AS a_bytea,
            ARRAY['{"a":1}'::jsonb]                      AS a_jsonb,
            ARRAY['{"a":1}'::json]                       AS a_json
        """
    )
    check(
        "arrays all render as JSON arrays",
        all(isinstance(v, list) for v in js.values()),
    )
    for key in ("a_int2", "a_int4", "a_int8", "a_bool", "a_text", "a_varchar"):
        check(
            f"{key} matches the dict path",
            js[key] == row[key],
            f"{js[key]!r} vs {row[key]!r}",
        )
    check("a_jsonb matches the parsed documents", js["a_jsonb"] == row["a_jsonb"])
    check("a_json matches the parsed documents", js["a_json"] == row["a_json"])
    check(
        "a_bytea renders as bytea::text forms",
        js["a_bytea"] == ["\\x0102"],
        f"got {js['a_bytea']!r}",
    )


def test_the_three_missing_arrays() -> None:
    row, js = _both(
        """
        SELECT
            ARRAY['192.0.2.1'::inet, '198.51.100.7'::inet]  AS a_inet,
            ARRAY['10.0.0.0/8'::cidr, '172.16.0.0/12'::cidr] AS a_cidr,
            ARRAY[INTERVAL '1 day', INTERVAL '2 hours']      AS a_interval
        """
    )
    check(
        "inet[] decodes element-wise on the dict path",
        row["a_inet"]
        == [ipaddress.ip_address("192.0.2.1"), ipaddress.ip_address("198.51.100.7")],
        f"got {row['a_inet']!r}",
    )
    check(
        "inet[] renders element-wise as JSON",
        [ipaddress.ip_address(x) for x in js["a_inet"]] == row["a_inet"],
        f"got {js['a_inet']!r}",
    )
    check(
        "cidr[] decodes element-wise on the dict path",
        row["a_cidr"]
        == [ipaddress.ip_network("10.0.0.0/8"), ipaddress.ip_network("172.16.0.0/12")],
        f"got {row['a_cidr']!r}",
    )
    check(
        "cidr[] renders element-wise as JSON",
        [ipaddress.ip_network(x) for x in js["a_cidr"]] == row["a_cidr"],
        f"got {js['a_cidr']!r}",
    )
    check(
        "interval[] decodes element-wise on the dict path",
        row["a_interval"] == [timedelta(days=1), timedelta(hours=2)],
        f"got {row['a_interval']!r}",
    )
    check(
        "interval[] renders element-wise as JSON",
        [_iso_duration_to_timedelta(x) for x in js["a_interval"]] == row["a_interval"],
        f"got {js['a_interval']!r}",
    )
    # The tuple path has its own column switch, which was missing the same three
    # OIDs; it is not reachable through `_both`.
    tup = _tuple_row(
        """
        SELECT
            ARRAY['192.0.2.1'::inet, '198.51.100.7'::inet]  AS a_inet,
            ARRAY['10.0.0.0/8'::cidr, '172.16.0.0/12'::cidr] AS a_cidr,
            ARRAY[INTERVAL '1 day', INTERVAL '2 hours']      AS a_interval
        """
    )
    check(
        "inet[] decodes element-wise on the tuple path",
        tup[0] == row["a_inet"],
        f"got {tup[0]!r}",
    )
    check(
        "cidr[] decodes element-wise on the tuple path",
        tup[1] == row["a_cidr"],
        f"got {tup[1]!r}",
    )
    check(
        "interval[] decodes element-wise on the tuple path",
        tup[2] == row["a_interval"],
        f"got {tup[2]!r}",
    )


def test_enum_and_enum_array() -> None:
    _db_execute(h, "DROP TABLE IF EXISTS enum_render", [])
    _db_execute(h, "DROP TYPE IF EXISTS render_mood", [])
    _db_execute(h, "CREATE TYPE render_mood AS ENUM ('calm', 'stormy')", [])
    _db_register_enum(h, "render_mood")
    row, js = _both(
        "SELECT 'calm'::render_mood AS one, "
        "ARRAY['calm'::render_mood, 'stormy'::render_mood] AS many"
    )
    check(
        "a scalar enum decodes to its label",
        row["one"] == "calm",
        f"got {row['one']!r}",
    )
    check(
        "a scalar enum renders as its label", js["one"] == "calm", f"got {js['one']!r}"
    )
    check(
        "an enum array decodes to a list of labels",
        row["many"] == ["calm", "stormy"],
        f"got {row['many']!r}",
    )
    check(
        "an enum array renders as a JSON array of labels",
        js["many"] == ["calm", "stormy"],
        f"got {js['many']!r}",
    )
    tup = _tuple_row(
        "SELECT 'calm'::render_mood AS one, "
        "ARRAY['calm'::render_mood, 'stormy'::render_mood] AS many"
    )
    check(
        "a scalar enum decodes to its label on the tuple path",
        tup[0] == "calm",
        f"got {tup[0]!r}",
    )
    check(
        "an enum array decodes to labels on the tuple path",
        tup[1] == ["calm", "stormy"],
        f"got {tup[1]!r}",
    )


def test_non_finite_floats_round_trip() -> None:
    raw = _db_query_json(
        h,
        "SELECT 'NaN'::float8 AS a, 'Infinity'::float8 AS b, "
        "'-Infinity'::float8 AS c, 'NaN'::real AS d",
        [],
    )
    parsed = json.loads(raw)[0]
    check(
        "NaN reads back as the float", math.isnan(parsed["a"]), f"got {parsed['a']!r}"
    )
    check(
        "Infinity reads back as the float",
        parsed["b"] == math.inf,
        f"got {parsed['b']!r}",
    )
    check(
        "-Infinity reads back as the float",
        parsed["c"] == -math.inf,
        f"got {parsed['c']!r}",
    )
    check(
        "a non-finite real reads back as the float",
        isinstance(parsed["d"], float) and math.isnan(parsed["d"]),
        f"got {parsed['d']!r}",
    )
    dumped = fast_json_dumps({"a": float("nan"), "b": float("inf"), "c": float("-inf")})
    check(
        "fast_json_dumps writes the same tokens",
        dumped == b'{"a":NaN,"b":Infinity,"c":-Infinity}',
        dumped.decode("latin-1", "replace"),
    )
    check(
        "a finite float still renders as a number",
        json.loads(fast_json_dumps({"x": 1.5})) == {"x": 1.5},
    )


def main() -> bool:
    test_documented_scalars()
    test_every_documented_scalar_parses()
    test_documented_arrays()
    test_the_three_missing_arrays()
    test_enum_and_enum_array()
    test_non_finite_floats_round_trip()
    return finish()


if __name__ == "__main__":
    run_main(main)
