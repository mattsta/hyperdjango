"""
Plan tests for HyperNews front page queries with 50K+ posts.

# hyper-test: e2e

Uses the native db.explain() API to prove, by the plan PostgreSQL chose, that
every sort tab of the front page reads through the index its model declares
(``Post.Meta.indexes`` — ``hyper setup`` creates them, nothing here does):
no sequential scan of ``hn_posts``, an index scan on the expected index, and
the scan stopping early — the index node returns fewer rows than the table
holds, because the index hands the rows over in the tab's order and the
LIMIT stops it. That is the claim a plan can make on any host; how many
milliseconds the query took is a claim about the host, and the latency
regression check lives in ``hyper benchmark`` (``hyperdjango/benchmark.py``,
baseline comparison of the same front-page sorts).

Runs against a live HyperNews server via AppRunner.
Seeds 50K posts via generate_series (fast bulk insert).
"""

import asyncio
import time
from datetime import UTC, datetime, timedelta

from e2e_helper import TEST_PORTS, AppRunner, http_get

from hyperdjango.database import Database, ExplainResult
from hyperdjango.testkit import hyper_setup, isolated_database_url

DB_URL = isolated_database_url()

PASS = 0
FAIL = 0
ERRORS: list[str] = []

POSTS = 50_000
PAGE = 30

# The model's partial indexes on Post (services/hypernews/models.py), by the
# name ``hyper setup`` gives them.
HOT = "idx_hn_posts_hot_score_id"
NEW = "idx_hn_posts_created_at_id"
TOP = "idx_hn_posts_score_created_at_id"
CONTROVERSY = "idx_hn_posts_controversy_id"
VELOCITY = "idx_hn_posts_velocity_id"
COMMENTS = "idx_hn_comments_post_id_created_at"


def ok(name: str, cond: bool, detail: str = "") -> bool:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
        return True
    FAIL += 1
    msg = f"  FAIL  {name}" + (f" — {detail}" if detail else "")
    print(msg)
    ERRORS.append(msg)
    return False


def plan_reads_index(
    tab: str,
    result: ExplainResult,
    table: str,
    wanted: frozenset[str],
    rows_in_table: int,
    page: int | None,
) -> None:
    """The plan of ``tab`` reads ``table`` through one of ``wanted`` and
    never sequentially; and, when ``page`` is given (an ordered LIMIT), the
    index node stops early (fewer rows than the table holds) and the LIMIT
    returned a whole page."""
    print(f"  Plan:\n{result.text}")
    ok(
        f"{tab}: no sequential scan of {table}",
        table not in result.seq_scan_tables,
        f"seq scan on: {result.seq_scan_tables}",
    )
    used = [n for n in result.index_scans if n.index_name in wanted]
    ok(
        f"{tab}: read through {' or '.join(sorted(wanted))}",
        bool(used),
        f"index scans: {[n.index_name for n in result.index_scans]}",
    )
    if page is not None:
        ok(
            f"{tab}: the index scan stops early (fewer rows than the table's "
            f"{rows_in_table})",
            bool(used) and all(n.actual_rows < rows_in_table for n in used),
            f"rows: {[n.actual_rows for n in used]}",
        )
        root = result.plan
        ok(
            f"{tab}: the page is whole ({page} rows)",
            root is not None and root.actual_rows == page,
            f"rows: {None if root is None else root.actual_rows}",
        )


_COLUMNS = """id, title, slug, url, text, author_id, score, comment_count,
              is_ask, is_show, is_deleted, created_at"""


async def run_perf_tests(base: str) -> None:
    """Run the plan tests using native db.explain()."""
    db = Database(DB_URL)
    await db.connect()

    # ── Seed 50K posts ────────────────────────────────────────────
    print(f"\n--- Seeding {POSTS:,} posts ---")
    t0 = time.time()

    admin_rows = await db.query_tuples(
        "SELECT id FROM hyper_users WHERE username = 'admin'"
    )
    if not admin_rows:
        print("  ERROR: admin user not found")
        return
    admin_id = admin_rows[0][0]

    count_rows = await db.query_tuples("SELECT COUNT(*) FROM hn_posts")
    existing = count_rows[0][0]
    needed = POSTS - existing
    print(f"  Existing: {existing}, need: {needed}")

    if needed > 0:
        await db.execute(
            """INSERT INTO hn_posts (title, slug, url, text, author_id, score,
                    weighted_score, upvotes, downvotes, hot_score,
                    controversy, velocity, comment_count,
                    is_ask, is_show, is_deleted, created_at)
               SELECT
                   'Perf Test Post ' || i,
                   'perf-test-post-' || i,
                   'https://example.com/perf/' || i,
                   'Performance test post body ' || i,
                   $1,
                   (random() * 200)::int,
                   (random() * 200)::float,
                   (random() * 100)::int,
                   (random() * 30)::int,
                   random() * 100,
                   random() * 5,
                   random() * 10,
                   (random() * 50)::int,
                   (i % 10 = 0),
                   (i % 15 = 0),
                   false,
                   NOW() - ((random() * 30)::int || ' days')::interval
               FROM generate_series(1, $2) AS i""",
            admin_id,
            needed,
        )
        elapsed = time.time() - t0
        print(f"  Seeded {needed} posts in {elapsed:.1f}s")

    count_rows = await db.query_tuples(
        "SELECT COUNT(*) FROM hn_posts WHERE NOT is_deleted"
    )
    total = count_rows[0][0]
    ok(f"{POSTS:,}+ posts seeded", total >= POSTS, f"got {total}")

    # Seed comments so hn_comments is large enough for index scans
    comment_count = await db.query_tuples("SELECT COUNT(*) FROM hn_comments")
    existing_comments = comment_count[0][0]
    if existing_comments < 10000:
        print(f"\n--- Seeding comments ({existing_comments} existing) ---")
        t0 = time.time()
        first_post = await db.query_tuples(
            "SELECT id FROM hn_posts WHERE comment_count > 0 LIMIT 1"
        )
        target_post_id = first_post[0][0] if first_post else 1
        await db.execute(
            """INSERT INTO hn_comments (post_id, author_id, text, parent_id,
                    score, upvotes, downvotes, weighted_score,
                    agree_count, disagree_count, is_deleted, created_at)
               SELECT
                   $1,
                   $2,
                   'Performance test comment ' || i,
                   NULL,  -- top-level: parent_id is a foreign key, NULL for none
                   (random() * 20)::int,
                   (random() * 10)::int,
                   (random() * 5)::int,
                   random() * 20,
                   (random() * 5)::int,
                   (random() * 2)::int,
                   false,
                   NOW() - ((random() * 30)::int || ' days')::interval
               FROM generate_series(1, $3) AS i""",
            target_post_id,
            admin_id,
            10000 - existing_comments,
        )
        print(
            f"  Seeded {10000 - existing_comments} comments in {time.time() - t0:.1f}s"
        )
    comment_rows = (await db.query_tuples("SELECT COUNT(*) FROM hn_comments"))[0][0]

    # Update stats for accurate planner decisions
    print("\n--- Running ANALYZE ---")
    await db.execute("ANALYZE hn_posts")
    await db.execute("ANALYZE hn_comments")
    print("  ANALYZE complete")

    # ── The model's indexes are there (hyper setup made them) ─────
    print("\n--- Verifying indexes ---")
    idx_rows = await db.query_tuples(
        "SELECT indexname FROM pg_indexes WHERE schemaname = current_schema() "
        "AND tablename IN ('hn_posts', 'hn_comments')"
    )
    idx_names = {r[0] for r in idx_rows}
    for name in (HOT, NEW, TOP, CONTROVERSY, VELOCITY, COMMENTS):
        ok(f"{name} exists", name in idx_names, f"found: {sorted(idx_names)}")

    # ── EXPLAIN ANALYZE: the 6 sort tabs ──────────────────────────
    print("\n--- Hot (default): ORDER BY hot_score DESC ---")
    result = await db.explain(
        f"""SELECT {_COLUMNS}
           FROM hn_posts WHERE is_deleted = false
           ORDER BY hot_score DESC, id DESC LIMIT $1 OFFSET $2""",
        PAGE,
        0,
        analyze=True,
        buffers=True,
    )
    plan_reads_index("Hot", result, "hn_posts", frozenset({HOT}), total, PAGE)

    print("\n--- New: ORDER BY created_at DESC ---")
    result = await db.explain(
        f"""SELECT {_COLUMNS}
           FROM hn_posts WHERE is_deleted = false
           ORDER BY created_at DESC, id DESC LIMIT $1""",
        PAGE,
        analyze=True,
        buffers=True,
    )
    plan_reads_index("New", result, "hn_posts", frozenset({NEW}), total, PAGE)

    print("\n--- Top: ORDER BY score DESC ---")
    result = await db.explain(
        f"""SELECT {_COLUMNS}
           FROM hn_posts WHERE is_deleted = false
           ORDER BY score DESC, created_at DESC, id DESC LIMIT $1""",
        PAGE,
        analyze=True,
        buffers=True,
    )
    plan_reads_index("Top", result, "hn_posts", frozenset({TOP}), total, PAGE)

    print("\n--- Controversial: ORDER BY controversy DESC ---")
    result = await db.explain(
        f"""SELECT {_COLUMNS}
           FROM hn_posts WHERE is_deleted = false AND (upvotes + downvotes) >= 2
           ORDER BY controversy DESC, id DESC LIMIT $1 OFFSET $2""",
        PAGE,
        0,
        analyze=True,
        buffers=True,
    )
    plan_reads_index(
        "Controversial", result, "hn_posts", frozenset({CONTROVERSY}), total, PAGE
    )

    print("\n--- Rising: ORDER BY velocity DESC (last 24h) ---")
    result = await db.explain(
        f"""SELECT {_COLUMNS}
           FROM hn_posts WHERE is_deleted = false
             AND created_at > NOW() - INTERVAL '24 hours'
           ORDER BY velocity DESC, id DESC LIMIT $1 OFFSET $2""",
        PAGE,
        0,
        analyze=True,
        buffers=True,
    )
    # Either index serves it: velocity read in order with the recency filter
    # rechecked, or the last day's range read by created_at and sorted.
    plan_reads_index(
        "Rising", result, "hn_posts", frozenset({VELOCITY, NEW}), total, PAGE
    )

    print("\n--- Ask: is_ask = true ORDER BY created_at DESC ---")
    result = await db.explain(
        f"""SELECT {_COLUMNS}
           FROM hn_posts WHERE is_deleted = false AND is_ask = true
           ORDER BY created_at DESC, id DESC LIMIT $1""",
        PAGE,
        analyze=True,
        buffers=True,
    )
    plan_reads_index("Ask", result, "hn_posts", frozenset({NEW}), total, PAGE)

    # ── Keyset pagination (cursor-based) ──────────────────────────
    # A cursor inside the seeded range (posts span the last 30 days).
    cursor_at = (datetime.now(UTC) - timedelta(days=15)).isoformat()
    print("\n--- New with keyset cursor ---")
    result = await db.explain(
        f"""SELECT {_COLUMNS}
           FROM hn_posts WHERE is_deleted = false
             AND (created_at, id) < ($1::timestamptz, $2::int)
           ORDER BY created_at DESC, id DESC LIMIT $3""",
        cursor_at,
        total,
        PAGE,
        analyze=True,
        buffers=True,
    )
    plan_reads_index("New keyset", result, "hn_posts", frozenset({NEW}), total, PAGE)

    print("\n--- Top with keyset cursor ---")
    result = await db.explain(
        f"""SELECT {_COLUMNS}
           FROM hn_posts WHERE is_deleted = false
             AND (score, created_at, id) < ($1::int, $2::timestamptz, $3::int)
           ORDER BY score DESC, created_at DESC, id DESC LIMIT $4""",
        100,
        cursor_at,
        total,
        PAGE,
        analyze=True,
        buffers=True,
    )
    plan_reads_index("Top keyset", result, "hn_posts", frozenset({TOP}), total, PAGE)

    # ── Comment detail query ──────────────────────────────────────
    print("\n--- Post detail (comments by post_id) ---")
    post_rows = await db.query_tuples(
        "SELECT id FROM hn_posts WHERE comment_count > 0 LIMIT 1"
    )
    if post_rows:
        pid = post_rows[0][0]
        result = await db.explain(
            """SELECT id, post_id, author_id, text, parent_id, score,
                      upvotes, downvotes, weighted_score,
                      agree_count, disagree_count,
                      is_deleted, created_at
               FROM hn_comments WHERE post_id = $1
               ORDER BY created_at ASC""",
            pid,
            analyze=True,
            buffers=True,
        )
        plan_reads_index(
            "Comments",
            result,
            "hn_comments",
            frozenset({COMMENTS}),
            comment_rows,
            None,
        )
    else:
        print("  SKIP: no posts with comments")

    # ── Structured plan inspection ────────────────────────────────
    print("\n--- Structured plan inspection (hot query) ---")
    result = await db.explain(
        f"""SELECT {_COLUMNS}
           FROM hn_posts WHERE is_deleted = false
           ORDER BY hot_score DESC, id DESC LIMIT $1 OFFSET $2""",
        PAGE,
        0,
        analyze=True,
    )
    ok("Plan node parsed", result.plan is not None)
    if result.plan:
        all_nodes = result.all_nodes
        # The index serves the whole ORDER BY (tie-breaker included), so the
        # plan is a Limit over it with no sort anywhere. The planner's row
        # ESTIMATE is not asserted: it follows the statistics of the moment,
        # not the code.
        ok(
            "the plan is a Limit over the hot index with no sort node",
            result.plan.node_type == "Limit"
            and any(n.index_name == HOT for n in result.index_scans)
            and not any("Sort" in n.node_type for n in all_nodes),
            f"nodes: {[(n.node_type, n.index_name, n.plan_rows) for n in all_nodes]}",
        )

    # ── HTTP endpoint latency ─────────────────────────────────────
    # Each tab is served (a 200 over the 50K posts); the latency is printed for
    # the reader. Whether it came back under a number is a claim about the host
    # under a parallel suite — the plans above are what say the tab is cheap.
    print("\n--- HTTP Endpoint Latency (front page with 50K posts) ---")
    for tab in ["hot", "new", "top", "controversial", "rising", "ask"]:
        t0 = time.time()
        url = f"{base}/?tab={tab}" if tab != "hot" else base
        r = http_get(url)
        print(f"  /{tab}: {(time.time() - t0) * 1000:.0f}ms")
        ok(f"/{tab} HTTP is served", r.status == 200, f"status={r.status}")

    # No row cleanup: the runner resets this file's schema. A DELETE of the
    # 50K posts here ran while the server was live and raced HyperNews's
    # 60-second `refresh_rankings` UPDATE of the same recent posts — two
    # multi-row writers locking overlapping rows in different orders, a
    # deadlock whenever the run crossed the tick.
    await db.disconnect()


def main() -> None:
    global PASS, FAIL

    print("=" * 60)
    print("HyperNews front-page plans (db.explain, 50K posts)")
    print("=" * 60)

    hyper_setup("services.hypernews.app:app", seed="services.hypernews.seed:run")

    with AppRunner(
        "services.hypernews.app:app", host="127.0.0.1", port=TEST_PORTS["performance"]
    ) as runner:
        base = runner.url()
        asyncio.run(run_perf_tests(base))

    print("\n" + "=" * 60)
    print(f"Results: {PASS}/{PASS + FAIL} passed, {FAIL} failed")
    if ERRORS:
        print("\nFailures:")
        for err in ERRORS:
            print(err)
    print("=" * 60)

    raise SystemExit(FAIL)


if __name__ == "__main__":
    main()
