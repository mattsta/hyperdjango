"""A text parameter reaches its column as the text it is, and a refused bind says which value and why.

# hyper-test: db_isolated

Run: uv run hyper-test bind_text_contract

What was wrong
--------------
The native bind layer decided on its own what some text meant once the server
had described the parameter's type, and when it refused a value it could not
say which one.

* A str bound to a ``boolean`` column was compared, case-sensitively, with five
  spellings (``true``, ``t``, ``yes``, ``on``, ``1``); every other text was
  encoded as FALSE. ``'TRUE'`` and ``'Yes'`` stored false, and so did
  ``'garbage'`` — a row PostgreSQL itself would have refused.
* A str bound to ``json``/``jsonb`` that looked like a PostgreSQL array literal
  (``'{1,2}'``) was rewritten into the JSON array ``[1,2]``: the rewrite existed
  to turn a Python list's array literal back into JSON, and it could not tell a
  list from a caller's string. The list itself came back changed — ``1.0`` read
  back as ``1``, ``-0.0`` as ``0`` — and a NaN element was stored as the string
  ``"NaN"`` instead of being refused.
* An aware time (or its text, ``'12:00:00+05:30'``) bound to a ``time`` column
  lost its offset: PostgreSQL's time input drops it without a word.
* A value the encoder refused (the refusals above) surfaced as
  ``Query failed [SQL: …]`` — no parameter, no reason — because the Zig error
  was swallowed where the statement failed and only a server error had a
  message.
* A row COPY sent that the server refused surfaced as ``COPY: read error after
  CopyDone``, the server's message lost and the connection marked failed.

What this proves
----------------
Each case is asserted on what a caller gets: the value the row holds, or the
words of the error. Boolean text is read by PostgreSQL's own boolean input; a
str at a json column is sent as itself; a list at a json column is its own JSON
document (float sign and fraction kept, NaN refused by name, a tuple refused as
not a JSON value) while the same
list at a float8[] still carries NaN; an offset at a time column is refused by
name; a refused bind names the parameter as ``$N`` and the reason, on both the
unrolled (≤ 8 parameters) and the runtime (> 8) bind paths; COPY reports the
server's message and leaves the connection usable.

Peak RSS: under 120 MB — one pool of two connections, single-row statements.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import math
from collections.abc import Awaitable

from hyperdjango.database import Database
from hyperdjango.db.pgzig_connection import DatabaseError
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.testkit.tablereset import reset_named_tables

DB_URL = isolated_database_url()

_TABLE = "bind_contract"


async def _setup(db: Database) -> None:
    await db.execute(f"DROP TABLE IF EXISTS {_TABLE}")
    await db.execute(
        f"CREATE TABLE {_TABLE} (b boolean, j jsonb, js json, t time, "
        "f float8[], u uuid, i bigint)"
    )


async def _reset(db: Database) -> None:
    await reset_named_tables(db, [_TABLE])


async def _error_of(call: Awaitable[object]) -> str:
    """The message a refused statement raises with, or "" when it ran."""
    try:
        await call
    except DatabaseError as exc:
        return str(exc)
    return ""


async def _booleans(db: Database) -> None:
    for text, want in (
        ("TRUE", True),
        ("Yes", True),
        ("off", False),
        ("t", True),
        ("0", False),
        ("true", True),
        ("false", False),
    ):
        await _reset(db)
        await db.execute(f"INSERT INTO {_TABLE} (b) VALUES ($1)", text)
        got = await db.query_val(f"SELECT b FROM {_TABLE}")
        check(
            f"the text {text!r} at a boolean column reads back {want}",
            got is want,
            repr(got),
        )
    for value in (True, False):
        await _reset(db)
        await db.execute(f"INSERT INTO {_TABLE} (b) VALUES ($1)", value)
        got = await db.query_val(f"SELECT b FROM {_TABLE}")
        check(f"the bool {value} reads back as itself", got is value, repr(got))
    await _reset(db)
    message = await _error_of(
        db.execute(f"INSERT INTO {_TABLE} (b) VALUES ($1)", "garbage")
    )
    check(
        "the text 'garbage' at a boolean column is refused by PostgreSQL's boolean input",
        "invalid input syntax for type boolean" in message,
        message or "it ran",
    )
    count = await db.query_val(f"SELECT count(*) FROM {_TABLE}")
    check("and no row was stored for it", count == 0, repr(count))


async def _json_text(db: Database) -> None:
    await _reset(db)
    message = await _error_of(
        db.execute(f"INSERT INTO {_TABLE} (j) VALUES ($1)", "{1,2}")
    )
    check(
        "the str '{1,2}' at a jsonb column reaches PostgreSQL as the text it is, which is not JSON",
        "invalid input syntax for type json" in message,
        message or "it ran",
    )
    await db.execute(
        f"INSERT INTO {_TABLE} (j, js) VALUES ($1, $2)", "[1,2]", '{"a": 1}'
    )
    row = await db.query_one(f"SELECT j, js FROM {_TABLE}")
    check(
        "a str holding JSON is stored as that JSON", row["j"] == [1, 2], repr(row["j"])
    )
    check("at a json column too", row["js"] == {"a": 1}, repr(row["js"]))


async def _json_lists(db: Database) -> None:
    value = [1.0, -0.0, 2.5]
    await _reset(db)
    await db.execute(f"INSERT INTO {_TABLE} (j, js) VALUES ($1, $2)", value, value)
    row = await db.query_one(f"SELECT j, js FROM {_TABLE}")
    got = row["j"]
    # jsonb stores a number as numeric, which has no negative zero; json keeps
    # the document's text, so it is where the sign is observable.
    check(
        "a list of floats at jsonb reads back as floats, not the integers of an array literal",
        isinstance(got, list)
        and len(got) == 3
        and all(isinstance(x, float) for x in got)
        and got == value,
        repr(got),
    )
    got = row["js"]
    check(
        "the same list at a json column keeps the sign of zero",
        isinstance(got, list)
        and all(isinstance(x, float) for x in got)
        and got == value
        and math.copysign(1.0, got[1]) < 0,
        repr(got),
    )
    await _reset(db)
    # A tuple has no JSON form of its own: stored as an array it reads back
    # as a list, a different value, so the bind refuses it by name.
    message = await _error_of(
        db.execute(f"INSERT INTO {_TABLE} (js) VALUES ($1)", (1.0, "a"))
    )
    check(
        "a tuple at a json column is refused, naming the parameter, as not a JSON value",
        "parameter $1" in message and "not a JSON value" in message,
        message or "it ran",
    )
    await _reset(db)
    message = await _error_of(
        db.execute(f"INSERT INTO {_TABLE} (j) VALUES ($1)", [math.nan])
    )
    check(
        "a NaN inside a list at jsonb is refused, naming the parameter and the float",
        "parameter $1" in message and "NaN" in message and "no JSON form" in message,
        message or "it ran",
    )
    await db.execute(f"INSERT INTO {_TABLE} (f) VALUES ($1)", [math.nan, 1.5])
    got = await db.query_val(f"SELECT f FROM {_TABLE} WHERE f IS NOT NULL")
    check(
        "the same NaN list at a float8[] column is stored — only json has no NaN",
        isinstance(got, list) and math.isnan(got[0]) and got[1] == 1.5,
        repr(got),
    )
    ids = await db.query(f"SELECT i FROM {_TABLE} WHERE i = ANY($1)", [1, 2])
    check("a list at an = ANY parameter still binds as an array", ids == [], repr(ids))


async def _time_offsets(db: Database) -> None:
    aware = dt.time(12, 0, tzinfo=dt.timezone(dt.timedelta(hours=5, minutes=30)))
    for label, value in (
        ("an aware time", aware),
        ("the str '12:00:00+05:30'", "12:00:00+05:30"),
    ):
        await _reset(db)
        message = await _error_of(
            db.execute(f"INSERT INTO {_TABLE} (t) VALUES ($1)", value)
        )
        check(
            f"{label} at a time column is refused, naming the parameter and the offset",
            "parameter $1" in message and "UTC offset" in message,
            message or "it ran",
        )
    # Text PostgreSQL's time input would read only the clock part of: a full
    # timestamp's date, a zone name, a word.
    for label, value in (
        ("a full timestamp", "2003-04-12 04:05:06"),
        ("a zone name", "04:05 PST"),
        ("a word", "allballs"),
    ):
        await _reset(db)
        message = await _error_of(
            db.execute(f"INSERT INTO {_TABLE} (t) VALUES ($1)", value)
        )
        check(
            f"{label} at a time column is refused as not a clock time",
            "parameter $1" in message and "not a clock time" in message,
            message or "it ran",
        )
    await _reset(db)
    await db.execute(f"INSERT INTO {_TABLE} (t) VALUES ($1)", dt.time(12, 0, 30))
    got = await db.query_val(f"SELECT t FROM {_TABLE}")
    check("a naive time is stored as itself", got == dt.time(12, 0, 30), repr(got))


async def _refusal_messages(db: Database) -> None:
    # A refusal the client makes itself names the parameter: an offset at a
    # time column (PostgreSQL's time input would drop it) is refused before the
    # statement is sent, on the unrolled (<= 8) and the runtime (> 8) bind path.
    offset = "12:00:00+05:30"
    await _reset(db)
    message = await _error_of(
        db.execute(f"INSERT INTO {_TABLE} (i, t) VALUES ($1, $2)", 1, offset)
    )
    check(
        "a client-side refusal names parameter $2 and why, not a bare 'Query failed'",
        "parameter $2" in message and "UTC offset" in message,
        message or "it ran",
    )
    # Nine parameters take the runtime bind loop rather than the unrolled one.
    sql = f"INSERT INTO {_TABLE} (i, t) SELECT $1::bigint + $2 + $3 + $4 + $5 + $6 + $7 + $8, $9"
    message = await _error_of(db.execute(sql, 1, 2, 3, 4, 5, 6, 7, 8, offset))
    check(
        "past eight parameters the refusal names parameter $9",
        "parameter $9" in message and "UTC offset" in message,
        message or "it ran",
    )
    message = await _error_of(db.query(f"SELECT t FROM {_TABLE} WHERE t = $1", offset))
    check(
        "a read path names the refused parameter too",
        "parameter $1" in message and "UTC offset" in message,
        message or "it ran",
    )
    # A uuid parameter given text that is not the canonical form is read by
    # PostgreSQL's own uuid input (the driver no longer guesses at 16 bytes):
    # the server refuses it, naming the type and the value.
    message = await _error_of(
        db.execute(f"INSERT INTO {_TABLE} (i, u) VALUES ($1, $2)", 1, "not-a-uuid")
    )
    check(
        "a uuid parameter that is not a uuid is refused by the uuid input, naming the value",
        "invalid input syntax for type uuid" in message and "not-a-uuid" in message,
        message or "it ran",
    )
    count = await db.query_val(f"SELECT count(*) FROM {_TABLE}")
    check("and no row was stored by any refused statement", count == 0, repr(count))


async def _copy(db: Database) -> None:
    await _reset(db)
    await db.copy_from(_TABLE, ["i", "j"], [[1, [1.0, 2.5, "a"]], [2, {"k": [2]}]])
    rows = await db.query(f"SELECT i, j FROM {_TABLE} ORDER BY i")
    check(
        "COPY writes a list and a dict into jsonb as their JSON documents",
        [r["j"] for r in rows] == [[1.0, 2.5, "a"], {"k": [2]}],
        repr(rows),
    )
    await _reset(db)
    message = await _error_of(db.copy_from(_TABLE, ["i"], [["not a number"]]))
    check(
        "a row the server refuses raises with the server's own message",
        "invalid input syntax for type bigint" in message,
        message or "it ran",
    )
    count = await db.query_val(f"SELECT count(*) FROM {_TABLE}")
    check("and the pool's connections still answer afterwards", count == 0, repr(count))
    try:
        await db.copy_from(_TABLE, ["j"], [[[math.inf]]])
        message = ""
    except ValueError as exc:
        message = str(exc)
    check(
        "COPY refuses an infinity inside a list for jsonb by the bind-parameter rule",
        "Infinity" in message and "no JSON form" in message,
        message or "it ran",
    )


def main() -> bool:
    loop = asyncio.new_event_loop()
    db = Database(DB_URL, max_size=2)
    loop.run_until_complete(db.connect())
    try:
        loop.run_until_complete(_setup(db))
        loop.run_until_complete(_booleans(db))
        loop.run_until_complete(_json_text(db))
        loop.run_until_complete(_json_lists(db))
        loop.run_until_complete(_time_offsets(db))
        loop.run_until_complete(_refusal_messages(db))
        loop.run_until_complete(_copy(db))
    finally:
        loop.run_until_complete(db.disconnect())
        loop.close()
    return finish()


if __name__ == "__main__":
    run_main(main)
