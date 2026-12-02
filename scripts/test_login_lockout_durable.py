# hyper-test: db_isolated
"""The login lockout counts every server process's failures in one place.

What was wrong. ``SessionAuth``'s brute-force lockout kept its failed-login
timestamps in ``InProcessLoginLockout`` — a dict in the process's own memory.
Under N server processes each counted only the guesses it served, so the
configured ``max_login_attempts`` admitted N times as many guesses; the doctor
refused the configuration and there was nothing to switch to. Within one
process, ``is_login_blocked`` and ``record_failed_login`` straddle an awaited
password verify, so N concurrent guesses all pass a check none of them has
counted yet.

What the fix is. ``DatabaseLoginLockout`` keeps the count in
``hyper_login_attempts`` (``LoginAttemptWindow``: UNLOGGED, TimestampMixin,
DDL from the model) and declares ``is_process_shared``. Counting is one
atomic upsert that also starts a new window when the old one is over;
``SessionAuth.aadmit_login_attempt`` counts the attempt BEFORE the password is
verified in the same statement that decides whether it is admitted, so
concurrent guesses see distinct counts. It has only asynchronous verbs, and
``SessionAuth``'s synchronous ones refuse it by name. The in-process lockout
stays the default for a single process.

What this proves: failures recorded through two ``SessionAuth`` instances (two
processes) lock the address out in both, where two in-process lockouts each
see only their own; twelve concurrent admits from twelve threads against a
limit of three admit exactly three; a counted failure is audited without being
counted twice; a cleared address is admitted again; an expired window starts
over at one; the synchronous verbs refuse the database lockout; the authority
is recorded as process-shared; the table is UNLOGGED; a hostile-length key is
stored as a bounded digest and still counts.
"""

import asyncio
from concurrent.futures import ThreadPoolExecutor

from hyperdjango.auth.db_sessions import (
    LOGIN_LOCKOUT_KEY_MAX_LENGTH,
    DatabaseLoginLockout,
    ensure_session_tables,
)
from hyperdjango.auth.sessions import InProcessLoginLockout, SessionAuth
from hyperdjango.database import Database, set_db
from hyperdjango.process_scope import AuthorityRole, installed_authorities
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()
SECRET = "login-lockout-durable-secret-0123456789"
LIMIT = 3


def auth_with(lockout) -> SessionAuth:
    return SessionAuth(
        secret=SECRET,
        max_login_attempts=LIMIT,
        login_lockout_seconds=300,
        login_lockout=lockout,
    )


async def failures(db: Database, key: str) -> int | None:
    return await db.query_val(
        "SELECT failures FROM hyper_login_attempts WHERE key = $1", key
    )


async def run_tests() -> None:
    db = Database(DB_URL, max_size=16)
    await db.connect()
    set_db(db)
    try:
        await ensure_session_tables(db, drop=True)
        process_a = auth_with(DatabaseLoginLockout(db))
        process_b = auth_with(DatabaseLoginLockout(db))

        print("\n── two processes count one address together ──")
        ip = "203.0.113.7"
        await process_a.arecord_failed_login(ip)
        await process_b.arecord_failed_login(ip)
        check(
            "two failures across two processes do not lock out yet",
            not await process_a.ais_login_blocked(ip),
        )
        await process_a.arecord_failed_login(ip)
        check("the third locks it out in A", await process_a.ais_login_blocked(ip))
        check("…and in B", await process_b.ais_login_blocked(ip))
        local_a = auth_with(InProcessLoginLockout())
        local_b = auth_with(InProcessLoginLockout())
        for owner in (local_a, local_b, local_a):
            owner.record_failed_login(ip)
        check(
            "two in-process lockouts each see only their own failures",
            not local_b.is_login_blocked(ip),
        )

        print("\n── concurrent admits are counted one at a time ──")
        racer = "198.51.100.9"

        def admit_once(_i: int) -> bool:
            return asyncio.run(process_a.aadmit_login_attempt(racer))

        with ThreadPoolExecutor(max_workers=12) as pool:
            admitted = list(pool.map(admit_once, range(12)))
        check(
            "twelve concurrent guesses against a limit of three admit three",
            admitted.count(True) == LIMIT,
            str(admitted),
        )
        check("the count stops at the limit", await failures(db, racer) == LIMIT)
        await process_b.arecord_failed_login(racer, counted=True)
        check(
            "a failure already counted by the admit is not counted again",
            await failures(db, racer) == LIMIT,
        )

        print("\n── clearing and the window ──")
        await process_b.aclear_login_attempts(racer)
        check(
            "a cleared address is admitted", await process_a.aadmit_login_attempt(racer)
        )
        check("…with a count of one", await failures(db, racer) == 1)
        await db.execute(
            "UPDATE hyper_login_attempts SET window_started_at = "
            "NOW() - interval '1 hour' WHERE key = $1",
            ip,
        )
        check(
            "an expired window no longer locks out",
            not await process_b.ais_login_blocked(ip),
        )
        check("the next attempt is admitted", await process_b.aadmit_login_attempt(ip))
        check("…and starts the window over at one", await failures(db, ip) == 1)

        print("\n── the synchronous verbs refuse the database lockout ──")
        for verb, call in (
            ("is_login_blocked", lambda: process_a.is_login_blocked(ip)),
            ("record_failed_login", lambda: process_a.record_failed_login(ip)),
            ("clear_login_attempts", lambda: process_a.clear_login_attempts(ip)),
        ):
            try:
                call()
                check(f"{verb} refuses", False)
            except RuntimeError as exc:
                check(f"{verb} refuses, naming a{verb}", f"a{verb}" in str(exc))

        print("\n── where the state lives ──")
        entries = [
            e
            for e in installed_authorities()
            if e.role is AuthorityRole.LOGIN_LOCKOUT
            and e.implementation.endswith("DatabaseLoginLockout")
        ]
        check(
            "the lockout is recorded as process-shared",
            len(entries) == 1 and entries[0].process_shared,
            str(entries),
        )
        persistence = await db.query_val(
            "SELECT relpersistence FROM pg_class "
            "WHERE oid = to_regclass('hyper_login_attempts')"
        )
        check("the table is UNLOGGED", persistence == "u", repr(persistence))

        print("\n── a hostile-length key ──")
        hostile = "x" * 10_000
        for _ in range(LIMIT):
            await process_a.arecord_failed_login(hostile)
        check(
            "a 10 000-character key still locks out",
            await process_b.ais_login_blocked(hostile),
        )
        longest = await db.query_val(
            "SELECT max(length(key)) FROM hyper_login_attempts"
        )
        check(
            "…stored as a bounded digest",
            longest is not None and longest <= LOGIN_LOCKOUT_KEY_MAX_LENGTH,
            repr(longest),
        )
    finally:
        await db.execute("DROP TABLE IF EXISTS hyper_login_attempts")
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
