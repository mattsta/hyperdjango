# PostgreSQL → Python Type Support

Complete mapping of PostgreSQL types to Python native types via the pg.zig native wire protocol.

All conversions happen in Zig at the binary protocol level — no Python parsing overhead, no string intermediaries. Types are returned as native Python objects directly from the C API.

## Scalar Types

| PostgreSQL Type                                         | OID               | Python Type                                                 | Format    | Notes                                                |
| ------------------------------------------------------- | ----------------- | ----------------------------------------------------------- | --------- | ---------------------------------------------------- |
| `smallint` / `int2`                                     | 21                | `int`                                                       | Binary    | 2-byte big-endian                                    |
| `integer` / `int4`                                      | 23                | `int`                                                       | Binary    | 4-byte big-endian                                    |
| `bigint` / `int8`                                       | 20                | `int`                                                       | Binary    | 8-byte big-endian                                    |
| `real` / `float4`                                       | 700               | `float`                                                     | Binary    | IEEE 754 single                                      |
| `double precision` / `float8`                           | 701               | `float`                                                     | Binary    | IEEE 754 double                                      |
| `boolean`                                               | 16                | `bool`                                                      | Binary    | 1 byte (0/1)                                         |
| `text`                                                  | 25                | `str`                                                       | Direct    | UTF-8 passthrough                                    |
| `varchar` / `character varying`                         | 1043              | `str`                                                       | Direct    | UTF-8 passthrough                                    |
| `char` / `character`                                    | 1042              | `str`                                                       | Direct    | Padded with spaces                                   |
| `name`                                                  | 19                | `str`                                                       | Direct    | System identifier type                               |
| `"char"`                                                | 18                | `str`                                                       | Direct    | Single-byte internal type                            |
| `numeric` / `decimal`                                   | 1700              | `decimal.Decimal`                                           | Binary    | Base-10000 digit decoding                            |
| `uuid`                                                  | 2950              | `uuid.UUID`                                                 | Binary    | 16-byte → UUID object                                |
| `timestamp`                                             | 1114              | `datetime.datetime`                                         | Binary    | 8-byte microseconds from PG epoch                    |
| `timestamptz`                                           | 1184              | `datetime.datetime`                                         | Binary    | 8-byte microseconds from PG epoch                    |
| `date`                                                  | 1082              | `datetime.date`                                             | Binary    | 4-byte days from PG epoch                            |
| `time`                                                  | 1083              | `datetime.time`                                             | Binary    | 8-byte microseconds from midnight                    |
| `timetz`                                                | 1266              | `datetime.time` (with tzinfo)                               | Binary    | 8-byte usec + 4-byte tz offset                       |
| `interval`                                              | 1186              | `datetime.timedelta`                                        | Binary    | 8-byte usec + 4-byte days + 4-byte months            |
| `bytea`                                                 | 17                | `bytes`                                                     | Direct    | Raw binary data                                      |
| `json`                                                  | 114               | `dict` / `list` / `str` / `int` / `float` / `bool` / `None` | SIMD JSON | Native SIMD parser (2-10x faster than json.loads)    |
| `jsonb`                                                 | 3802              | `dict` / `list` / `str` / `int` / `float` / `bool` / `None` | SIMD JSON | Skip version byte, SIMD parse                        |
| `inet`                                                  | 869               | `ipaddress.IPv4Address` / `IPv6Address`                     | Binary    | 4/16-byte address + family                           |
| `cidr`                                                  | 650               | `ipaddress.IPv4Network` / `IPv6Network`                     | Binary    | Address + mask bits                                  |
| `money`                                                 | 790               | `decimal.Decimal` (e.g. `Decimal("1234.56")`)               | Binary    | 8-byte cents → exact Decimal (no float rounding)     |
| `bit`                                                   | 1560              | `int` (e.g. `179` for `B'10110011'`)                        | Binary    | Bit extraction → Python int (supports bitwise ops)   |
| `varbit` / `bit varying`                                | 1562              | `int` (e.g. `10` for `B'1010'`)                             | Binary    | Variable-length → Python int                         |
| `xml`                                                   | 142               | `str`                                                       | Direct    | XML text passthrough                                 |
| `pg_lsn`                                                | 3220              | `str` (e.g. `"16/B374D848"`)                                | Binary    | 8-byte → hex format                                  |
| `tsvector`                                              | 3614              | `list[tuple[str, list[int]]]`                               | Binary    | Native binary parse: `[("lexeme", [pos, ...]), ...]` |
| `tsquery`                                               | 3615              | `str` (e.g. `"'fat' & 'cat'"`)                              | Binary    | Native binary tree → text reconstruction             |
| `oid`, `xid`, `cid`                                     | 26, 28, 29        | `int`                                                       | Binary    | 4-byte unsigned                                      |
| `xid8`                                                  | 5069              | `int`                                                       | Binary    | 8-byte unsigned                                      |
| `tid`                                                   | 27                | `str` (e.g. `"(0,1)"`)                                      | Binary    | 4-byte block + 2-byte offset → `(block,offset)`      |
| `regclass`, `regtype`, `regproc`, … (every `reg*` type) | 2205, 2206, 24, … | `int` — the OID, not the name                               | Binary    | See below                                            |

### The `reg*` types render their OID

`regclass`, `regtype`, `regproc`, `regprocedure`, `regoper`, `regoperator`,
`regnamespace`, `regrole`, `regcollation`, `regconfig` and `regdictionary` are
OIDs with a name-printing text form: `SELECT 'pg_class'::regclass` prints
`pg_class`. In the binary format the driver reads, the server sends the OID
alone, and the driver renders that number on every path — `db.query`,
`db.query_json` and native auto-CRUD routes all answer `1259`, never a name.
Select `x::text` when you want the name.

## Array Types

All arrays use PostgreSQL binary array format: header (ndim, has_null, element_oid, dimensions) followed by element data with per-element length prefix.

| PostgreSQL Type      | OID  | Python Type           | Element Conversion          |
| -------------------- | ---- | --------------------- | --------------------------- |
| `smallint[]`         | 1005 | `list[int]`           | Binary int2                 |
| `integer[]`          | 1007 | `list[int]`           | Binary int4                 |
| `bigint[]`           | 1016 | `list[int]`           | Binary int8                 |
| `real[]`             | 1021 | `list[float]`         | Binary float4, as a `real`  |
| `double precision[]` | 1022 | `list[float]`         | Binary float8               |
| `boolean[]`          | 1000 | `list[bool]`          | Binary 1-byte               |
| `text[]`             | 1009 | `list[str]`           | Direct UTF-8                |
| `varchar[]`          | 1015 | `list[str]`           | Direct UTF-8                |
| `name[]`             | 1003 | `list[str]`           | Direct UTF-8                |
| `timestamp[]`        | 1115 | `list[datetime]`      | Binary 8-byte usec          |
| `timestamptz[]`      | 1185 | `list[datetime]`      | Binary 8-byte usec          |
| `date[]`             | 1182 | `list[date]`          | Binary 4-byte days          |
| `time[]`             | 1183 | `list[time]`          | Binary 8-byte usec          |
| `numeric[]`          | 1231 | `list[Decimal]`       | Binary base-10000           |
| `uuid[]`             | 2951 | `list[UUID]`          | Binary 16-byte              |
| `bytea[]`            | 1001 | `list[bytes]`         | Direct binary               |
| `jsonb[]`            | 3807 | `list[dict/list/...]` | SIMD JSON parse per element |
| `json[]`             | 199  | `list[dict/list/...]` | SIMD JSON parse per element |
| `oid[]`              | 1028 | `list[int]`           | Binary unsigned 4-byte      |
| `inet[]`             | 1041 | `list[IPv4Address/…]` | Binary inet per element     |
| `cidr[]`             | 651  | `list[IPv4Network/…]` | Binary cidr per element     |
| `interval[]`         | 1187 | `list[timedelta]`     | Binary interval per element |

A PostgreSQL `ENUM[]` decodes to `list[str]` of labels once the enum type is
registered (`_db_register_enum`, or the automatic discovery at connection init);
the array OID is assigned by the database, so it cannot appear in the table
above.

### Writing an array

The table above is the READ side. On the write side a Python `list` or `tuple`
bound as a parameter becomes a PostgreSQL array literal, and each element is
encoded by the rule its type names:

| Python element                                                                 | Rendered as                                                                                       |
| ------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------- |
| `None`                                                                         | `NULL`                                                                                            |
| `str`                                                                          | double-quoted, inner quotes and backslashes escaped                                               |
| `bytes` / `bytearray`                                                          | the quoted `bytea` hex literal `"\\x0102"`                                                        |
| `bool` / `int` / `float`                                                       | the bare token (`true`, `-5`, `NaN`, `Infinity`)                                                  |
| `dict`                                                                         | quoted JSON                                                                                       |
| `list` / `tuple`                                                               | a nested literal, up to PostgreSQL's six dimensions                                               |
| an `enum` member                                                               | its `.value`, encoded by these same rules                                                         |
| `Decimal`, `date`/`time`/`datetime`/`timedelta`, `UUID`, IP address or network | its PostgreSQL text form, quoted when that text carries a comma, brace, quote, backslash or space |

Any other element type is refused with a `TypeError` naming the element's index
and its type. It is never substituted by `str()`: an object's `str()` is its
`repr`, so `b"\x01\x02"` would reach a `bytea[]` column as the seven characters
`b'\x01\x02'`, from which the original bytes cannot be recovered.

A list whose elements are themselves containers, and an empty list, are JSON
documents rather than array literals — that is how they bind to a `json`/`jsonb`
column.

## Extension Types

| PostgreSQL Type | OID     | Python Type            | Format | Notes                                                                                                                                |
| --------------- | ------- | ---------------------- | ------ | ------------------------------------------------------------------------------------------------------------------------------------ |
| `hstore`        | Dynamic | `dict[str, str\|None]` | Binary | OID auto-detected via `pg_type` at connection init. Binary: num_pairs + key_len/key/val_len/val per pair. NULL values become `None`. |

Register hstore at connection time: `_db_register_hstore(pool_handle)` queries `pg_type` for the hstore OID and registers it for native dict conversion. Called automatically in `init_connection_state`.

## How `db.query_json` renders these types

`db.query_json` returns JSON bytes built in Zig, without ever creating the
Python objects the table above describes. For a type whose Python form is not a
JSON value it writes the SAME text that form renders as, through the same
decoder — so a caller can reconstruct the object from the JSON:

| PostgreSQL type  | dict/tuple path                | `query_json`                                    | Reconstructed with                                                 |
| ---------------- | ------------------------------ | ----------------------------------------------- | ------------------------------------------------------------------ |
| `interval`       | `datetime.timedelta`           | ISO 8601 duration, e.g. `"P400DT1H2M3.500000S"` | months folded at 30 days, as the timedelta is                      |
| `timetz`         | `datetime.time` with tzinfo    | `"12:00:00-07:00"`                              | `time.fromisoformat`                                               |
| `inet` / `cidr`  | `ipaddress` address or network | `"192.0.2.1"` / `"10.0.0.0/8"`                  | `ipaddress.ip_address` / `ip_network`                              |
| `bit` / `varbit` | `int`                          | the digit string, e.g. `"10110011"`             | `int(s, 2)` — the string also keeps the WIDTH, which the int drops |
| `pg_lsn`         | `str`                          | the same string                                 | —                                                                  |
| `bytea`          | `bytes`                        | `"\\x0102"`, the `bytea::text` form             | —                                                                  |
| `numeric`        | `Decimal`                      | the decimal string                              | `Decimal(s)`                                                       |
| `ENUM[]`         | `list[str]`                    | array of label strings                          | —                                                                  |

### Non-finite floats

`NaN`, `Infinity` and `-Infinity` have no JSON number. `db.query_json`, the
native auto-CRUD routes, `fast_json_dumps`, `Response.json` and
`model_dump_json` all write them as the bare tokens `NaN` / `Infinity` /
`-Infinity` — what `json.dumps` writes by default (`allow_nan=True`), and what
`json.loads` and the platform's parser read back as the float that went in, so
the value survives its round trip with its type. `null` would delete the value
(a NaN measurement would read as a missing one) and a quoted `"NaN"` would come
back a str where the object path holds a float; both are data loss. A pgvector
element and a `float4[]` element render the same way at f32 width.

A json/jsonb **parameter** holding a non-finite float is refused with a
ValueError naming the value: PostgreSQL's json types cannot store the tokens,
and writing anything else would store a value the caller never passed.

### Finite floats and json/jsonb

A finite `float4`/`float8` is written by both native JSON paths as the
shortest decimal that reads back to the value at its own width, in the
notation `repr(float)` — and so `fast_json_dumps` — uses: `1.0`, `-0.0`,
`0.0001`, `1e-05`, `1e+16`. A `float4` is printed as the 32-bit value it is,
so `0.1::float4` is `0.1`, and the object path decodes it to the double
nearest that text (`0.1`), as the text protocol does — never the widened
`0.10000000149011612`. A `json` or `jsonb` value is written compact (no
whitespace outside strings) by both native paths, the form `fast_json_dumps`
gives for the parsed value.

### Enum members and time zones in JSON

The untyped JSON writers (`fast_json_dumps`, `Response.json`, the template
`tojson` filter, and a model's writer for a value under a bare `dict`/`list`)
write an enum member as its `.value`: that is its documented value space, and
it reads back as the value, not the member. As a dict key, a `StrEnum` member
is its value's text and any other enum member is refused, like every non-str
key. A typed model field restores the member: `x: MyEnum` coerces the value
back, and a `dict[MyEnum, V]` field's JSON form spells each key as its
member's value (digits for an `IntEnum`), which the field reads back as the
member. (An enum whose members' values do not each have one distinct key
text gets no key coercion, and its non-str keys are refused.)

A `datetime` in a `zoneinfo.ZoneInfo` zone is written with its RFC 9557 zone
name after the offset (`2024-11-03T01:30:00-05:00[America/New_York]`) and read
back as that zone. A zone ISO text cannot carry is refused by every writer
with a `ValueError`, never written as a fixed offset: a `datetime` or `time`
whose tzinfo is neither `datetime.timezone` nor `ZoneInfo` (pytz, dateutil —
convert it to `ZoneInfo`), and a `time` in a `ZoneInfo` zone, which has no
UTC offset without a date.

### Numbers inside jsonb

`jsonb` stores every JSON number as PostgreSQL `numeric`, and the platform
reads a number back by its text — digits alone are an `int`, a fraction or an
exponent a `float`. That is the column's value space, and it is kept as it is:

- `-0.0` reads back `0.0` (numeric has no negative zero);
- an integral float the writer spells with an exponent (`1e+16`) reads back as
  the `int` numeric prints (`10000000000000000`);
- a `float` with a fraction reads back as the same `float`.

A `json` column keeps the document's text and none of this applies. A value
JSON has no type for — a `Decimal`, a `datetime`, a `UUID`, an enum member, a
tuple, bytes — is refused by `JSONField` rather than written as text; store its
JSON form explicitly, or use a column of its own type.

## NULL Handling

All types return `None` for SQL `NULL` values. Array elements that are NULL also return `None` within the list.

## Fallback

Any OID not listed above falls through to pg.zig's `writeJsonValue` text serialization, which produces a string representation. This covers custom types, range types, composite types, and any future PostgreSQL types.

## Validation

Run the comprehensive OID test:

```bash
uv run hyper-test all_oids
```

This creates a table with every type, inserts test data, queries it back, and verifies Python types and values are correct. Covers 30+ scalar types and 19 array types.
