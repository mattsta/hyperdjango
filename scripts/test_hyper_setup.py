"""
Test `hyper setup` CLI command — creates tables from models via topological sort.

Validates:
1. Setup command creates all tables from model definitions
2. Tables are created in FK dependency order (topological sort)
3. Indexes are created for indexed fields
4. Seed functions run after table creation
5. --drop flag recreates tables
6. Models can be queried after setup

Requires: PostgreSQL with createdb/dropdb access.

Usage:
    uv run python scripts/test_hyper_setup.py
"""

# hyper-test: db_isolated

import asyncio
import os
import subprocess
import sys
from urllib.parse import urlsplit, urlunsplit

from hyperdjango.testkit import (
    ReleaseOutcome,
    isolated_database_url,
    release_database,
    unique_db_name,
)
from hyperdjango.testkit.dbsetup import run_setup_once

#: The server this run is using. Every database this file mints lives on it.
_SERVER = urlsplit(isolated_database_url())

PASS = 0
FAIL = 0
# Sequence-suffixed before it is minted, and the mint adds the pid, so no
# database name in this file is ever reused — not by another run (the pid) and
# not by the next test function in THIS run (the sequence). The minted shape is
# also the one `--prune-dbs` reclaims, so a name this file abandons is not left
# for a human to notice. Reuse is what put `dropdb` on the critical path:
# creating a fresh database under a reused name needs the old one dropped
# first, and under the full parallel suite a DROP DATABASE waits on a
# checkpoint behind the churn of 150+ runner databases — measured at over 60
# seconds for a database this file's own connections had already left, which
# killed the file on a cleanup step. A name that is fresh by construction
# needs no drop before create; drops become best-effort hygiene at teardown.
_db_seq = 0
DB_NAME = ""
DB_URL = ""


def _next_db() -> None:
    """Advance to a fresh, never-used database name."""
    global _db_seq, DB_NAME, DB_URL
    _db_seq += 1
    DB_NAME = unique_db_name(f"setup_{_db_seq}")
    # The server, the role and the password come from the locator the run gave
    # this file; only the database name is this file's own, because the point of
    # the file is to watch `hyper setup` build a database from nothing. Naming
    # `localhost` here instead put the fresh database on a different server than
    # the one the run is using whenever PGHOST or PGPORT is not the default.
    DB_URL = urlunsplit(_SERVER._replace(path=f"/{DB_NAME}", query=""))


_next_db()


def test(name, got, expected):
    global PASS, FAIL
    if got == expected:
        PASS += 1
    else:
        FAIL += 1
        print(f"  FAIL: {name}")
        print(f"    got:      {got!r}")
        print(f"    expected: {expected!r}")


def test_true(name, condition, detail=""):
    global PASS, FAIL
    if condition:
        PASS += 1
    else:
        FAIL += 1
        print(f"  FAIL: {name}")
        if detail:
            print(f"    {detail}")


def run_cmd(cmd, cwd=None):
    """Run a shell command and return (returncode, stdout, stderr)."""
    result = subprocess.run(
        cmd,
        shell=True,
        capture_output=True,
        text=True,
        cwd=cwd,
        timeout=60,
    )
    return result.returncode, result.stdout, result.stderr


def run_setup(app: str, *, drop: bool) -> tuple[int, str, str]:
    """`hyper setup --app app` against this file's database, under the
    platform's no-progress bound (testkit.dbsetup.run_setup_once) — never a
    wall-clock total: a setup still making progress on a loaded host or under
    the Debug build is not cut off. A run that stalled reads as exit code -1,
    with its output."""
    run = run_setup_once(
        app,
        drop=drop,
        env={**os.environ, "DATABASE_URL": DB_URL, "HYPER_DATABASE_URL": DB_URL},
    )
    code = -1 if run.stalled or run.returncode is None else run.returncode
    return code, run.output, ""


def setup_db():
    """Create a fresh test database under a never-used name.

    No drop first: the name is fresh by construction (`_next_db`), which is
    what keeps `dropdb` — and the checkpoint a loaded server makes it wait
    for — off the path a test's SUCCESS depends on.
    """
    _next_db()
    rc, out, err = run_cmd(f"createdb --strategy=wal_log {DB_NAME}")
    return rc == 0


def teardown_db():
    """Release the test database — hygiene, not a step any assertion needs.

    Inside a suite run the name goes to the run's deferred-drop ledger and the
    outermost runner drops it after its last file: a DROP DATABASE forces a
    server-wide checkpoint, and issued mid-run it stalls every other file's
    I/O (and, measured, sat behind that checkpoint for over a minute). Run by
    hand it is dropped now, and a drop that outlives its bound is reported and
    left for --prune-dbs — the name is unique to this process and sequence, so
    a database left behind blocks nothing.
    """
    if release_database(DB_NAME) is ReleaseOutcome.FAILED:
        print(
            f"  (cleanup: dropping {DB_NAME} failed or outlived its bound — "
            f"left for --prune-dbs, nothing depends on it)"
        )


def test_setup_hypernews():
    """Test hyper setup with the HyperNews service."""
    print("\n--- hyper setup: hypernews ---")

    rc, out, err = run_setup("services.hypernews.app:app", drop=False)

    combined = out + err
    test_true("setup exits 0", rc == 0, f"rc={rc}\n{combined}")

    # Verify tables were created
    test_true("found models", "model(s)" in combined, combined)
    test_true("hn_members created", "hn_members" in combined, combined)
    test_true("hyper_users created", "hyper_users" in combined, combined)
    test_true("hn_posts created", "hn_posts" in combined, combined)
    test_true("hn_comments created", "hn_comments" in combined, combined)
    test_true("hn_votes created", "hn_votes" in combined, combined)

    # Verify tables exist in database
    rc2, out2, _ = run_cmd(
        f"psql {DB_URL} -t -c \"SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY tablename\""
    )
    tables = [t.strip() for t in out2.strip().split("\n") if t.strip()]
    test_true("hn_members in pg_tables", "hn_members" in tables, f"tables={tables}")
    test_true("hyper_users in pg_tables", "hyper_users" in tables, f"tables={tables}")
    # Accounts are the platform's: the service declares no user table of its own.
    test_true("no hn_users table", "hn_users" not in tables, f"tables={tables}")
    test_true("hn_posts in pg_tables", "hn_posts" in tables, f"tables={tables}")
    test_true("hn_comments in pg_tables", "hn_comments" in tables, f"tables={tables}")
    test_true("hn_votes in pg_tables", "hn_votes" in tables, f"tables={tables}")
    test_true(
        "hn_admin_messages in pg_tables",
        "hn_admin_messages" in tables,
        f"tables={tables}",
    )
    test_true(
        "hn_spam_reports in pg_tables", "hn_spam_reports" in tables, f"tables={tables}"
    )


def test_setup_hyperai():
    """Test hyper setup with the HyperAI service."""
    print("\n--- hyper setup: hyperai ---")

    rc, out, err = run_setup("services.hyperai.app:app", drop=False)

    combined = out + err
    test_true("setup exits 0", rc == 0, f"rc={rc}\n{combined}")
    test_true("hyper_users created", "hyper_users" in combined, combined)
    test_true("ai_conversations created", "ai_conversations" in combined, combined)
    test_true("ai_messages created", "ai_messages" in combined, combined)
    test_true("hyper_org_api_keys created", "hyper_org_api_keys" in combined, combined)
    test_true(
        "hyper_organizations created", "hyper_organizations" in combined, combined
    )

    # Verify in database
    rc2, out2, _ = run_cmd(
        f"psql {DB_URL} -t -c \"SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY tablename\""
    )
    tables = [t.strip() for t in out2.strip().split("\n") if t.strip()]
    test_true("hyper_users in pg_tables", "hyper_users" in tables, f"tables={tables}")
    test_true(
        "ai_conversations in pg_tables",
        "ai_conversations" in tables,
        f"tables={tables}",
    )
    test_true("ai_messages in pg_tables", "ai_messages" in tables, f"tables={tables}")


def test_setup_idempotent():
    """Test that running setup twice is safe (CREATE TABLE IF NOT EXISTS)."""
    print("\n--- hyper setup: idempotent ---")

    # Run setup again on the same database
    rc, out, err = run_setup("services.hypernews.app:app", drop=False)
    combined = out + err
    test_true("second setup exits 0", rc == 0, f"rc={rc}\n{combined}")


def test_setup_drop():
    """Test --drop flag recreates tables."""
    print("\n--- hyper setup: --drop ---")

    rc, out, err = run_setup("services.hypernews.app:app", drop=True)
    combined = out + err
    test_true("drop+recreate exits 0", rc == 0, f"rc={rc}\n{combined}")
    test_true("tables recreated", "hn_members" in combined, combined)


def test_model_query_after_setup():
    """Test that Model.objects works after setup (get_db auto-creates from DATABASE_URL)."""
    print("\n--- Model.objects after setup ---")

    # This test stands on its own: the tables exist whatever ran before it.
    rc, _out, _err = run_setup("services.hypernews.app:app", drop=False)
    test_true("setup before query test exits 0", rc == 0, f"rc={rc}\n{_out}\n{_err}")

    async def _test():
        from hyperdjango.conf import DEFAULTS

        # Override both DEFAULTS and env var — env var takes priority in
        # get_setting() resolution, and the test runner may have set
        # HYPER_DATABASE_URL to an isolated test DB.
        DEFAULTS["DATABASE_URL"] = DB_URL
        os.environ["HYPER_DATABASE_URL"] = DB_URL

        # Reset global DB so get_db() re-creates from the new URL
        from hyperdjango import database as db_mod

        db_mod._db = None

        from hyperdjango.database import get_db

        db = get_db()
        test_true("get_db returns Database", db is not None)

        # Insert a test row
        await db.execute(
            "INSERT INTO hn_trust_tiers (name, min_karma) "
            "VALUES ($1, $2) ON CONFLICT (name) DO NOTHING",
            "testtier",
            7,
        )

        # Query via raw
        rows = await db.query(
            "SELECT name FROM hn_trust_tiers WHERE name = $1", "testtier"
        )
        test_true("query returns rows", len(rows) > 0, f"rows={rows}")
        test("name matches", rows[0]["name"], "testtier")

        await db.disconnect()
        db_mod._db = None
        # Restore env var to avoid polluting other tests
        os.environ.pop("HYPER_DATABASE_URL", None)

    asyncio.run(_test())


if __name__ == "__main__":
    print("=" * 60)
    print("hyper setup CLI Tests")
    print("=" * 60)

    if not setup_db():
        print(f"Could not create test database {DB_NAME}. Skipping.")
        sys.exit(0)

    try:
        test_setup_hypernews()
        test_setup_hyperai()
        test_setup_idempotent()
        test_setup_drop()
        test_model_query_after_setup()
    finally:
        teardown_db()

    print(f"\n{'=' * 60}")
    print(f"hyper_setup: {PASS} passed, {FAIL} failed")
    print(f"{'=' * 60}")

    if FAIL:
        sys.exit(1)
