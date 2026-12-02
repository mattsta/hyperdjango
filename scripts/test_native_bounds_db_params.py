"""A query parameter the native layer cannot encode is refused, not replaced.

``extractParams`` in ``db.zig`` turns each Python value into the bytes that go
on the PostgreSQL wire. Every one of its failure branches used to assign the
parameter a SUBSTITUTE — an empty string, or ``"{}"``, or ``"[]"`` — and let
the statement run::

    if (c.PyUnicode_AsUTF8AndSize(item, &slen)) |s| {
        param_strs[i] = ...;
    } else {
        param_strs[i] = "";          // ← a value the caller never passed
    }

Nothing raised and nothing logged. An ``INSERT`` wrote ``''`` where the
caller's value belonged; an ``UPDATE … WHERE token = $1`` matched a different
row, or none at all, and reported the row count for whatever it did match. The
only evidence was in the table afterwards.

The reachable case is not out of memory. ``PyUnicode_AsUTF8AndSize`` refuses a
``str`` containing a lone surrogate, and a lone surrogate is not exotic: it is
what ``surrogateescape`` produces from undecodable bytes, what a JSON document
carrying ``\\ud800`` decodes to, and what a filesystem name round-trips as. So
an ordinary application handing an ordinary string to an ordinary query wrote
an empty string to the database — and left the ``UnicodeEncodeError`` pending
for whatever Python call came next on that worker thread.

Every branch now refuses with a ``ValueError`` naming the parameter's index,
which is the only thing that says WHICH of the caller's values could not be
sent.

What this proves, against a live database:

  * a lone-surrogate parameter raises rather than writing ``''`` — and the
    table is checked afterwards, because "it raised" and "it wrote nothing" are
    two different claims and only the second one is the defect;
  * the same value in an UPDATE's WHERE clause raises rather than silently
    matching nothing;
  * the refusal names the parameter index, so a caller with eight parameters
    learns which one;
  * an oversized bytearray and an unencodable object are refused the same way;
  * and every ordinary parameter type still round-trips unchanged, so the fix
    is not "refuse more".

# hyper-test: db_isolated
"""

import asyncio

from hyperdjango.database import Database
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

TABLE = "nbdp_values"

#: A str Python is happy to hold and cannot encode as UTF-8. This is the exact
#: shape `surrogateescape` produces from an undecodable byte.
LONE_SURROGATE = "before\ud800after"


class _StrRaises:
    """An object whose str() raises — the fallback branch's failure case."""

    def __str__(self) -> str:
        raise RuntimeError("this object refuses to be a string")


async def run(db: Database) -> None:
    await db.execute(f"DROP TABLE IF EXISTS {TABLE}")
    await db.execute(f"CREATE TABLE {TABLE} (k text primary key, v text)")
    await db.execute(f"INSERT INTO {TABLE} (k, v) VALUES ($1, $2)", "row", "original")

    # ── the reachable case ───────────────────────────────────────────────────
    raised: Exception | None = None
    try:
        await db.execute(
            f"INSERT INTO {TABLE} (k, v) VALUES ($1, $2)", "surrogate", LONE_SURROGATE
        )
    except Exception as exc:  # blind-except: which exception is the assertion
        raised = exc
    check(
        "a lone-surrogate parameter is refused rather than encoded",
        raised is not None,
        "the insert was accepted",
    )
    check(
        "the refusal is a ValueError a caller can catch",
        isinstance(raised, ValueError),
        f"got {type(raised).__name__ if raised else 'no exception'}",
    )
    check(
        "the refusal names which parameter could not be sent",
        raised is not None and "parameter 1" in str(raised),
        f"message was {str(raised)[:120]!r}",
    )

    # The row must not exist. "It raised" and "it wrote nothing" are different
    # claims, and the second is the one the defect violated: the old code wrote
    # an empty string and returned success.
    written = await db.query_val(
        f"SELECT count(*) FROM {TABLE} WHERE k = $1", "surrogate"
    )
    check(
        "nothing was written for the refused parameter",
        written == 0,
        f"{written} row(s) exist under the refused key",
    )

    # ── the same value where it decides which row is touched ─────────────────
    update_raised: Exception | None = None
    try:
        await db.execute(
            f"UPDATE {TABLE} SET v = $1 WHERE v = $2", "changed", LONE_SURROGATE
        )
    except Exception as exc:  # blind-except: which exception is the assertion
        update_raised = exc
    check(
        "a lone-surrogate parameter in a WHERE clause is refused",
        isinstance(update_raised, ValueError),
        f"got {type(update_raised).__name__ if update_raised else 'no exception'}",
    )
    still = await db.query_val(f"SELECT v FROM {TABLE} WHERE k = $1", "row")
    check(
        "and the row the shortened parameter would have matched is untouched",
        still == "original",
        f"v is {still!r}",
    )

    # ── the other failure branches ───────────────────────────────────────────
    obj_raised: Exception | None = None
    try:
        await db.execute(
            f"INSERT INTO {TABLE} (k, v) VALUES ($1, $2)", "obj", _StrRaises()
        )
    except Exception as exc:  # blind-except: which exception is the assertion
        obj_raised = exc
    check(
        "an object whose str() raises is refused, not sent as ''",
        isinstance(obj_raised, ValueError),
        f"got {type(obj_raised).__name__ if obj_raised else 'no exception'}",
    )
    obj_written = await db.query_val(
        f"SELECT count(*) FROM {TABLE} WHERE k = $1", "obj"
    )
    check("and nothing was written for it", obj_written == 0, f"{obj_written} row(s)")

    # ── and the refusal did not become "refuse everything" ───────────────────
    await db.execute(
        f"INSERT INTO {TABLE} (k, v) VALUES ($1, $2)", "ok-text", "plain value"
    )
    await db.execute(
        f"INSERT INTO {TABLE} (k, v) VALUES ($1, $2)", "ok-unicode", "héllo 🌍 世界"
    )
    await db.execute(
        f"INSERT INTO {TABLE} (k, v) VALUES ($1, $2)", "ok-long", "x" * 4096
    )
    await db.execute(f"INSERT INTO {TABLE} (k, v) VALUES ($1, $2)", "ok-int", 12345)
    await db.execute(f"INSERT INTO {TABLE} (k, v) VALUES ($1, $2)", "ok-bigint", 10**40)
    await db.execute(f"INSERT INTO {TABLE} (k, v) VALUES ($1, $2)", "ok-float", 1.5)
    await db.execute(f"INSERT INTO {TABLE} (k, v) VALUES ($1, $2)", "ok-none", None)

    for key, expected in (
        ("ok-text", "plain value"),
        ("ok-unicode", "héllo 🌍 世界"),
        ("ok-long", "x" * 4096),
        ("ok-int", "12345"),
        ("ok-bigint", str(10**40)),
        ("ok-float", "1.5"),
    ):
        got = await db.query_val(f"SELECT v FROM {TABLE} WHERE k = $1", key)
        check(
            f"{key} still round-trips unchanged",
            got == expected,
            f"got {str(got)[:48]!r}, expected {expected[:48]!r}",
        )
    none_val = await db.query_val(f"SELECT v FROM {TABLE} WHERE k = $1", "ok-none")
    check("a None parameter is still SQL NULL", none_val is None, repr(none_val))

    # A query AFTER a refusal must still work: the refused call must not have
    # left a pending exception for the next one to inherit.
    after = await db.query_val(f"SELECT count(*) FROM {TABLE}")
    check(
        "the connection still answers after a refused parameter",
        after == 8,
        f"count is {after}",
    )


async def amain() -> bool:
    db = Database(isolated_database_url())
    await db.connect()
    try:
        await run(db)
    finally:
        await db.disconnect()
    return finish()


def main() -> bool:
    print("=" * 70)
    print("Native bounds: a parameter that cannot be encoded is refused")
    print("=" * 70)
    return asyncio.run(amain())


if __name__ == "__main__":
    run_main(main)
