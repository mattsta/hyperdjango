"""A pinned connection's handle names that connection and nothing else.

What was wrong: ``_db_conn_acquire`` (``zig/src/db.zig``) returned the raw
index N of the pinned slot it claimed — 0, 1, 2, … — while every query entry
point (``_db_query``, ``_db_execute``, …) routed a pinned connection only as
``-(N + 2)`` and read a non-negative value as a pool-registry index. The raw
slot numbers and the pool handles were the same small integers, so a caller
that passed what ``_db_conn_acquire`` returned straight to ``_db_query`` ran
its statement on pool N — a different pool, possibly a different database —
with no error. Every Python caller had to remember to re-encode; the pinned
``_db_conn_*`` / ``_db_copy_*`` entry points took the raw index, cast a
negative value to an unsigned index (a safety trap under Debug, undefined
under ReleaseFast), and ``_db_conn_release`` of a value that named nothing
was silently accepted.

The fix: ``_db_conn_acquire`` returns the pinned handle itself (always below
-1, disjoint from the pool indices 0, 1, …); every pinned entry point decodes
it, and a value that names no live pinned connection — a pool index, -1, a
slot past the table, a slot already released — is refused as the platform's
``ValueError("db connection: invalid handle N")``.

What this proves, on two live pools of this file's database:

- every pinned handle is below -1 and is none of the live pool handles;
- the value ``_db_conn_acquire`` returned, passed unchanged to ``_db_query``,
  reaches the SAME connection ``_db_conn_execute`` configured (a session
  ``application_name`` set through one is read back through the other), for
  several connections pinned at once;
- a pool handle, -1, and a pinned-space value past the slot table are refused
  by name by ``_db_conn_execute``, ``_db_copy_to`` and ``_db_conn_release``;
- a released pinned handle is refused by name by the pinned entry points and
  refused (never rerouted to a pool) by ``_db_query``.

A slot is reused by the next acquire the moment it is released, and a handle
that named only the slot index would, once stale, name the slot's NEXT
occupant: a second release handed that caller's connection back to the pool,
and a COPY, execute or query arriving after the release ran on another
caller's pinned connection, possibly mid-transaction. The handle now carries
the slot's generation, bumped on every release:
``handle = -((generation << 10 | slot) + 2)``, generation modulo 2**52, so
every handle lies in ``[-(2**62 + 1), -2]``. What this proves: after A is
released and B is pinned into A's very slot (asserted from the layout), A's
handle is refused by name by ``_db_conn_execute``, ``_db_copy_to``,
``_db_copy_from`` and ``_db_conn_release``, and ``_db_query`` on it is
refused; B, inside an open transaction the whole time, sees none of A's
statements (its temp table holds only B's row and was not rolled back by A's
``ROLLBACK``), and B's connection is still pinned and usable after A's
refused release. A value below the encoding is refused by name too.

Peak RSS: ~80 MB; two small pools and one-row queries.

Run: uv run hyper-test pinned_handle_space
"""

# hyper-test: db_isolated

from __future__ import annotations

from hyperdjango._hyperdjango_native import (
    _db_close_pool,
    _db_conn_acquire,
    _db_conn_execute,
    _db_conn_release,
    _db_copy_from,
    _db_copy_to,
    _db_query,
)

from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.nativepool import isolated_native_pool

#: Connections pinned at once out of the first pool.
PINNED = 4
#: A value in the pinned space (< -1) naming a generation no slot has reached.
PAST_THE_TABLE = -(1 << 40)
#: A value below the pinned encoding (payload >= 2**62).
BELOW_THE_ENCODING = -(1 << 62) - 4
#: Low bits of a pinned handle's payload that name the slot.
SLOT_BITS = 10


def _slot_of(handle: int) -> int:
    return (-(handle + 2)) & ((1 << SLOT_BITS) - 1)


def _generation_of(handle: int) -> int:
    return (-(handle + 2)) >> SLOT_BITS


def _refused_by_name(name: str, handle: int, call) -> None:
    try:
        call()
        got = "<accepted>"
    except ValueError as exc:
        got = str(exc)
    except RuntimeError as exc:
        got = f"RuntimeError: {exc}"
    check(
        f"{name}: refused naming handle {handle}",
        got == f"db connection: invalid handle {handle}",
        got,
    )


def _app_name(handle: int) -> str:
    rows = _db_query(handle, "SELECT current_setting('application_name')", [])
    return str(rows[0][0])


def _stale_handle_never_reaches_the_next_occupant(
    pool: int, stale: int, handles: list[int]
) -> None:
    """``stale`` was released; pin B into its slot and aim every entry point at
    ``stale`` while B holds an open transaction. ``handles`` takes B so the
    caller's cleanup releases it if a check below raises."""
    b = _db_conn_acquire(pool)
    handles.append(b)
    check(
        "the next acquire reuses the released handle's slot",
        _slot_of(b) == _slot_of(stale),
        (_slot_of(b), _slot_of(stale)),
    )
    check(
        "the reused slot is issued under a later generation, as a new handle",
        _generation_of(b) == _generation_of(stale) + 1 and b != stale,
        (b, stale),
    )

    _db_conn_execute(b, "BEGIN", [])
    _db_conn_execute(b, "CREATE TEMP TABLE b_mark (x integer) ON COMMIT DROP", [])
    _db_conn_execute(b, "INSERT INTO b_mark VALUES (1)", [])

    _refused_by_name(
        "_db_conn_execute(stale) while the slot's next occupant is in a transaction",
        stale,
        lambda: _db_conn_execute(stale, "INSERT INTO b_mark VALUES (2)", []),
    )
    _refused_by_name(
        "_db_copy_from(stale)",
        stale,
        lambda: _db_copy_from(stale, "COPY b_mark FROM STDIN", ["3\n"]),
    )
    _refused_by_name(
        "_db_copy_to(stale)",
        stale,
        lambda: _db_copy_to(stale, "COPY b_mark TO STDOUT"),
    )
    _refused_by_name(
        "_db_conn_execute(stale, ROLLBACK)",
        stale,
        lambda: _db_conn_execute(stale, "ROLLBACK", []),
    )
    _refused_by_name(
        "_db_conn_release(stale) after its slot was reused",
        stale,
        lambda: _db_conn_release(stale),
    )
    try:
        got = repr(_db_query(stale, "INSERT INTO b_mark VALUES (4) RETURNING x", []))
    except RuntimeError as exc:
        got = f"refused: {exc}"
    check(
        "_db_query(stale) after its slot was reused is refused",
        got.startswith("refused:"),
        got,
    )

    rows = _db_query(b, "SELECT array_agg(x ORDER BY x) FROM b_mark", [])
    check(
        "the next occupant's transaction holds only its own row and was not rolled back",
        rows[0][0] == [1],
        rows,
    )
    _db_conn_execute(b, "COMMIT", [])
    rows = _db_query(b, "SELECT to_regclass('pg_temp.b_mark') IS NULL", [])
    check(
        "the next occupant is still pinned and commits its own transaction",
        rows[0][0] is True,
        rows,
    )


def main() -> int:
    pool_a = isolated_native_pool(PINNED + 2)
    pool_b = isolated_native_pool(2)
    pools = {pool_a, pool_b}
    handles: list[int] = []
    try:
        for _ in range(PINNED):
            handles.append(_db_conn_acquire(pool_a))
        check(
            "every pinned handle is below -1",
            all(h < -1 for h in handles),
            handles,
        )
        check(
            "no pinned handle is a live pool handle",
            not (set(handles) & pools),
            (handles, pools),
        )
        check("the pinned handles are distinct", len(set(handles)) == PINNED, handles)

        for i, h in enumerate(handles):
            _db_conn_execute(h, f"SET application_name = 'pinned_{i}'", [])
        seen = [_app_name(h) for h in handles]
        check(
            "the handle _db_conn_acquire returned reaches the connection it pinned",
            seen == [f"pinned_{i}" for i in range(PINNED)],
            seen,
        )

        for name, call_for in (
            ("_db_conn_execute", lambda h: lambda: _db_conn_execute(h, "SELECT 1", [])),
            (
                "_db_copy_to",
                lambda h: lambda: _db_copy_to(h, "COPY (SELECT 1) TO STDOUT"),
            ),
            ("_db_conn_release", lambda h: lambda: _db_conn_release(h)),
        ):
            for bad in (pool_a, pool_b, -1, PAST_THE_TABLE, BELOW_THE_ENCODING):
                _refused_by_name(f"{name}({bad})", bad, call_for(bad))

        released = handles.pop()
        _db_conn_release(released)
        _refused_by_name(
            "_db_conn_execute on a released handle",
            released,
            lambda: _db_conn_execute(released, "SELECT 1", []),
        )
        _refused_by_name(
            "_db_conn_release twice",
            released,
            lambda: _db_conn_release(released),
        )
        try:
            got = repr(_db_query(released, "SELECT 1", []))
        except RuntimeError as exc:
            got = f"refused: {exc}"
        check(
            "_db_query on a released handle is refused, not run on a pool",
            got.startswith("refused:"),
            got,
        )
        _stale_handle_never_reaches_the_next_occupant(pool_a, released, handles)
    finally:
        for h in handles:
            _db_conn_release(h)
        _db_close_pool(pool_a)
        _db_close_pool(pool_b)
    return finish()


if __name__ == "__main__":
    run_main(main)
