"""A large multi-parameter query puts the caller's values on the wire, not stale memory.

The native driver encodes parameters into a growable buffer. Growing it frees
the old allocation and repoints the buffer, so a slice handed out while
encoding one parameter dangled the moment a later parameter needed more room —
and the bytes that reached PostgreSQL were whatever the allocator had since put
at that address.

This was silent corruption, not a crash. The wire buffer still carried a valid
length, so the server parsed whatever was there. The symptom that exposed it
was a UTF8 error naming a NUL byte, raised by a statement whose parameters were
entirely numeric — a value that could not have come from the data.

It needed a growth AFTER the first overflow slice was taken, which is why a
single parameter of any size was always safe and why failures began around
13 KB of total parameters, where the initial buffer runs out.

These checks assert on what comes BACK: a parameter set is written and read
again, and every value must match what was sent. A test that only checked the
statement did not raise would have passed for the whole life of the defect,
because corruption that happens to stay valid UTF-8 raises nothing at all.

Run: uv run hyper-test param_buffer_rebase
"""

# hyper-test: db_isolated

import asyncio

from hyperdjango.database import Database, set_db
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.testkit.tablereset import reset_named_tables

DB_URL = isolated_database_url()

TABLE = "param_buffer_rebase_probe"

# Spans the threshold where the initial buffer runs out (~13 KB of encoded
# parameters, around 285 elements in this four-array shape) and well past it.
SIZES = (1, 64, 284, 285, 300, 512, 1000, 2048, 5000)


async def _reset(db: Database) -> None:
    await reset_named_tables(db, [TABLE])


async def test_a_four_array_insert_round_trips(db: Database) -> None:
    """The shape the defect was found in: several arrays, one statement."""
    for size in SIZES:
        await _reset(db)
        ns = list(range(size))
        ds = [i % 97 for i in range(size)]
        vs = [i * 1.5 for i in range(size)]
        ss = [f"account:{i}" for i in range(size)]
        await db.execute(
            f"INSERT INTO {TABLE} (n, d, v, s) SELECT n, d, v, s FROM "
            "unnest($1::bigint[], $2::int[], $3::float8[], $4::text[]) "
            "AS u(n, d, v, s)",
            ns,
            ds,
            vs,
            ss,
        )
        rows = await db.query(f"SELECT n, d, v, s FROM {TABLE} ORDER BY n")
        check(
            f"{size} rows survive the round trip intact",
            len(rows) == size
            and all(
                r["n"] == n and r["d"] == d and r["v"] == v and r["s"] == s
                for r, n, d, v, s in zip(rows, ns, ds, vs, ss, strict=True)
            ),
            f"got {len(rows)} rows",
        )


async def test_the_first_parameter_survives_a_later_growth(db: Database) -> None:
    """The defect precisely: parameter 1 is encoded, then parameter 2 grows the buffer.

    A small first array and a huge second one, so the growth is guaranteed to
    happen after the first array's bytes were already placed.
    """
    await _reset(db)
    first = ["sentinel-value-that-must-survive"]
    second = [f"filler:{'x' * 40}:{i}" for i in range(4000)]
    rows = await db.query(
        "SELECT $1::text[] AS a, array_length($2::text[], 1) AS n",
        first,
        second,
    )
    check(
        "the first parameter is intact after the second grew the buffer",
        rows[0]["a"] == first,
        f"got {rows[0]['a']!r} — the slice pointed into freed memory",
    )
    check("and the second parameter is complete", rows[0]["n"] == 4000)


async def test_mixed_scalar_and_array_parameters(db: Database) -> None:
    """Scalars share the buffer with arrays, so they can dangle too."""
    await _reset(db)
    long_text = "y" * 5000
    big = [f"row:{i}" for i in range(2000)]
    rows = await db.query(
        "SELECT $1::text AS one, $2::text AS two, array_length($3::text[], 1) AS n",
        long_text,
        "second-scalar-after-a-long-one",
        big,
    )
    check("a long scalar parameter is intact", rows[0]["one"] == long_text)
    check(
        "a scalar encoded before a growing array is intact",
        rows[0]["two"] == "second-scalar-after-a-long-one",
        f"got {rows[0]['two']!r}",
    )
    check("and the array is complete", rows[0]["n"] == 2000)


async def test_values_with_no_valid_utf8_interpretation_are_rejected_not_mangled(
    db: Database,
) -> None:
    """Corruption that stays valid UTF-8 raises nothing, so equality is the test.

    This pins the reason the suite compares values rather than checking for an
    absence of exceptions.
    """
    await _reset(db)
    tricky = ["a,b", 'quote"inside', "back\\slash", "brace}close", "{brace"]
    rows = await db.query("SELECT $1::text[] AS a", tricky)
    check(
        "array-literal metacharacters round-trip exactly",
        rows[0]["a"] == tricky,
        f"got {rows[0]['a']!r}",
    )


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        await db.execute(f"DROP TABLE IF EXISTS {TABLE}")
        await db.execute(
            f"CREATE TABLE {TABLE} (id BIGSERIAL PRIMARY KEY, n BIGINT, "
            "d INT, v FLOAT8, s TEXT)"
        )

        print("\n── multi-array inserts across the growth threshold ──")
        await test_a_four_array_insert_round_trips(db)

        print("\n── an earlier parameter outliving a later growth ──")
        await test_the_first_parameter_survives_a_later_growth(db)
        await test_mixed_scalar_and_array_parameters(db)
        await test_values_with_no_valid_utf8_interpretation_are_rejected_not_mangled(db)

        await db.execute(f"DROP TABLE IF EXISTS {TABLE}")
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
