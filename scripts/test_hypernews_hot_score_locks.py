"""HyperNews' hot-score refresh never waits on a post another writer holds.

What was wrong. ``refresh_hot_scores`` (the 60-second ranking tick) was one
set-based UPDATE over the week's posts, locking them in scan order. A bulk
delete of posts locks an overlapping set in its own order, and the two
deadlocked: PostgreSQL aborted one of them. It surfaced when a test's cleanup
deleted 50,000 posts with the server live and the ranking tick fired
mid-delete.

What this proves. With one recent post row-locked by an open transaction on
another connection (the shape of any writer mid-statement), the refresh runs
on a connection whose ``lock_timeout`` would raise if it waited even briefly:

- it completes, so it did not wait for the held row;
- it scored every other recent post;
- it left the held post as it was, and the next refresh, once the writer has
  committed, scores it.

A refresh that never waits on a lock cannot be one side of a deadlock.

# hyper-test: db_isolated
"""

import asyncio
import os

from hyperdjango.testkit import (
    check,
    finish,
    hyper_setup,
    isolated_database_url,
    run_main,
)

DB_URL = isolated_database_url()
os.environ["DATABASE_URL"] = DB_URL

from hyperdjango.database import Database, get_db  # noqa: E402 — after DATABASE_URL
from services.hypernews.voting import refresh_hot_scores  # noqa: E402

#: The score every recent post is set to before a refresh, so a post the
#: refresh scored is told from one it skipped.
_UNSCORED = -1.0

_RECENT = "NOT is_deleted AND created_at > NOW() - INTERVAL '7 days'"


async def _unscore_recent(db: Database) -> list[int]:
    rows = await db.query(
        f"UPDATE hn_posts SET hot_score = $1 WHERE {_RECENT} RETURNING id",
        _UNSCORED,
    )
    return sorted(row["id"] for row in rows)


async def _scores(db: Database) -> dict[int, float]:
    rows = await db.query(f"SELECT id, hot_score FROM hn_posts WHERE {_RECENT}")
    return {row["id"]: row["hot_score"] for row in rows}


async def test_refresh_skips_a_held_post(db: Database) -> None:
    print("\n── a post held by another writer ──")
    recent = await _unscore_recent(db)
    check("the seed has several recent posts", len(recent) >= 3, recent)
    held_id = recent[len(recent) // 2]

    # Separate pool sizes: pools of equal parameters are one pool, and each of
    # these must be its own backend.
    writer = Database(DB_URL, max_size=2)
    refresher = Database(DB_URL, max_size=3)
    await writer.connect()
    await refresher.connect()
    try:
        await refresher.execute("SET lock_timeout = '2s'")
        refused = ""
        async with writer.transaction():
            await writer.query(
                "SELECT id FROM hn_posts WHERE id = $1 FOR UPDATE", held_id
            )
            try:
                await refresh_hot_scores(refresher)
            except Exception as exc:  # the driver's lock-timeout refusal
                refused = f"{type(exc).__name__}: {exc}"
            during = await _scores(refresher)
        check(
            "the refresh completes while a writer holds a recent post",
            not refused,
            refused,
        )
        scored = [pid for pid in recent if pid != held_id and during[pid] != _UNSCORED]
        check(
            "every other recent post is scored",
            len(scored) == len(recent) - 1,
            f"{len(scored)} of {len(recent) - 1}",
        )
        check(
            "the held post is left for the next tick",
            during[held_id] == _UNSCORED,
            during[held_id],
        )

        await refresh_hot_scores(refresher)
        after = await _scores(refresher)
        check(
            "once the writer commits, the next refresh scores it",
            after[held_id] != _UNSCORED,
            after[held_id],
        )
    finally:
        await writer.disconnect()
        await refresher.disconnect()


async def run() -> None:
    hyper_setup("services.hypernews.app:app", seed="services.hypernews.seed:run")
    db = get_db()
    await db.connect()
    try:
        await test_refresh_skips_a_held_post(db)
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run())
    return finish()


if __name__ == "__main__":
    run_main(main)
