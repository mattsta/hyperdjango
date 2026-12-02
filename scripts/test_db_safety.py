"""The native driver's key caches, TIMETZ, auto-CRUD lists, encodings, extension OIDs and text search.

# hyper-test: e2e
# hyper-test-isolation: database  # installs pgvector and hstore; a second database holds another pgvector
# hyper-test-databases: second

Run: uv run hyper-test db_safety
     uv run hyper-test db_safety --build=debug

What was wrong
--------------
Eight things in ``zig/src/db.zig`` and ``zig/src/pg/``.

**Key arrays were freed under readers.** ``_db_query_json`` looks the
statement's JSON key fragments up under the column-cache mutex and renders every
row from them after releasing it; ``_db_query_dicts`` without a registry handle
does the same with its interned-key array. Another thread emptying the full
cache, replacing a stale entry or dropping one after a cached-plan error freed
the entry there and then, while the first thread was still writing keys out of
it. The prepared-statement name every query path took from the shared name
cache was the same shape: a slice into the cache, freed when the cache filled,
and sent as the statement name in Bind afterwards.

**TIMETZ narrowed before it checked.** ``pgTimetzToPython`` cast the hour of an
arbitrary i64 of wire microseconds to a C int BEFORE testing it was 0..23: a
panic in a safe build, a garbage hour in ReleaseFast.

**Auto-CRUD list routes answered a short page.** The body was a fixed 64 KB
buffer; the row loop stopped at the first row that did not fit and answered 200
with the rows before it — and cached that under the page's key.

**The JSON path copied text in any encoding.** Under a ``client_encoding`` that
is not UTF8 the server sends text in that encoding and ``_db_query_json`` copied
the bytes into a document that must be UTF-8.

**Auto-CRUD rows copied column names raw.** ``writeJsonRow`` wrote a column
named ``a"b`` as ``"a"b"`` — the row was not JSON.

**pgvector's and hstore's OIDs were process-wide.** One variable each, set by
whichever pool registered last, while each database assigns its own OIDs: every
other pool's vector columns fell through to the fallback.

**A LISTEN that could not be queued was swallowed.** The channel was registered
and reported as listening, and never LISTENed on a healthy connection.

**The JSON paths rendered hstore, tsvector and tsquery as opaque strings**
where the object path gives a dict, a list of ``(lexeme, positions)`` and a str.

What this proves
----------------
Against real PostgreSQL through native pools and a native server, under
whichever build the run selected:

* **Key caches** — four threads render the same statements through the JSON
  path and the shared-cache dict path while four more run the caches' bound
  plus a margin in distinct statements through both, emptying both key caches
  and the prepared-name cache with the readers' entries in them. The readers
  wait until the churn is a margin short of the bound and render from there to
  its end, so every emptying lands while they are rendering: every document is
  exactly its statement's rows, and the name cache's own counters show nothing
  emptied before that window, a full emptying by the end, and every name
  minted accounted for. The column caches have no counters; they share the
  name cache's bound (read from ``db.zig`` and checked) and take one entry per
  distinct statement, so the same churn empties them in the same window. It
  used to be 24 readers rendering 200-row documents throughout twice the bound
  in churn: a fixed volume that proved no more and, inside a full suite, ran
  past the file's budget while still working. What forces the free deterministically is a Zig test in
  ``db.zig`` run under ``-Dheap-safety=true -Doptimize=debug`` (the
  SafeAllocator poisons a freed block and never hands it out again): a reader inside its window keeps its
  fragments through an eviction and through a cached-plan invalidation. With
  retirement replaced by an immediate free the reader reads the poisoned fragment and its checks fail.
* **TIMETZ** — a Zig unit test drives ``timetzFields`` with the hostile wire
  values (``maxInt(i64)``, ``minInt(i64)``, an offset of ``minInt(i32)``) no
  server sends and no test can forge through PostgreSQL; here, the values a
  server does send — ``24:00:00`` and a far offset — decode on both paths.
* **Auto-CRUD lists** — a page of 120 one-kilobyte rows (about 125 KB) answers
  all 120 rows, twice (the second from the route cache). The 32 MB ceiling is
  not driven: a body that size is past what a test may build.
* **Encodings** — under LATIN1 a non-ASCII text value fails ``_db_query_json``
  naming the column, as the object path fails; ASCII text still renders; after
  RESET the same value renders as UTF-8.
* **Column names** — a table whose columns are named ``a"b`` and ``c\\d``
  answers parseable JSON with those keys through a select_one and a list route.
* **Extension OIDs** — two pools on two databases whose pgvector types have
  different OIDs, both registered: each pool's vectors decode as floats on the
  object path and the JSON path.
* **LISTEN** — a SOURCE-SHAPE assertion, stated as such: an allocation failure
  cannot be arranged against a real server, so ``db_listen`` is read for the
  swallowing append and for the reservation that replaces it.
* **Text search** — hstore, tsvector and tsquery through ``_db_query_json`` and
  through an auto-CRUD custom query equal the object path's values.

Measured peak RSS: 219 MB from the run summary — one interpreter, three native
pools of at most 9 connections, and a native server; the largest input built is
the 120-row page, about 125 KB.
"""

from __future__ import annotations

import datetime
import json
import os
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import TEST_PORTS, AppRunner  # noqa: E402
from hyperdjango._hyperdjango_native import (  # noqa: E402
    _db_close_pool,
    _db_query,
    _db_query_dicts,
    _db_query_json,
    _db_register_hstore,
    _db_register_vector,
    _db_release_thread_conn,
    _db_stmt_cache_stats,
)

from hyperdjango import HyperApp  # noqa: E402
from hyperdjango.database import get_db  # noqa: E402
from hyperdjango.native import build_mode  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.e2e import http_get  # noqa: E402
from hyperdjango.testkit.nativepool import isolated_native_pool  # noqa: E402
from hyperdjango.testkit.reads import field as read_field  # noqa: E402
from hyperdjango.testkit.reads import obj  # noqa: E402

PORT = TEST_PORTS["db_safety"]
DB_URL = isolated_database_url()

#: The driver source the LISTEN source-shape check reads.
DB_ZIG = Path(__file__).resolve().parent.parent / "zig" / "src" / "db.zig"

#: Reader threads. Enough that several windows are open at once when the churn
#: empties a cache; each more multiplies the work without proving more.
READERS = 4

#: Distinct statements either side of the caches' bound across which the
#: readers render. The churn runs the bound plus this many — past the bound by
#: one already empties each cache once — and the readers render from this many
#: statements BEFORE the bound to the churn's end, so every emptying lands while
#: they are rendering, and the caches are refilling, the readers' own entries
#: among them, when it ends. Before the window the readers wait: the churn's
#: first statements only fill the caches, and rendering against them would be
#: work that proves nothing.
CHURN_MARGIN = 64

#: Connections the churn runs its statements across. The churn is a fixed
#: count of round trips, each as slow as the server is loaded; spreading them
#: over a few connections divides that wait without adding any work, and the
#: caches see several evicting threads instead of one.
CHURN_LANES = 4

#: Rows per reader document: several rows rendered from one looked-up key array,
#: so an eviction can land between the first and the last.
READ_ROWS = 32

#: Long column names, so each key fragment is its own heap block.
READ_COLUMNS = (
    "alpha_column_whose_name_is_long_enough",
    "beta_column_whose_name_is_long_enough",
    "gamma_column_whose_name_is_long_enough",
)
READ_SQL = (
    f"SELECT g AS {READ_COLUMNS[0]}, 'v' || g::text AS {READ_COLUMNS[1]}, "
    f"g % 2 = 0 AS {READ_COLUMNS[2]} FROM generate_series(1, {READ_ROWS}) AS g"
)
#: The same shape under a second text, for the shared-cache dict path.
READ_SQL_DICT = READ_SQL + " ORDER BY 1"

WIDE_TABLE = "dbs_wide"
WIDE_ROWS = 120
WIDE_BODY = 1000
NAMES_TABLE = "dbs_names"
QUOTED_COLUMN = 'a"b'
BACKSLASH_COLUMN = "c\\d"

TSEARCH_SQL = (
    "SELECT 'a=>1, b=>NULL'::hstore AS h, "
    "to_tsvector('simple', 'cat cat dog') AS v, "
    "to_tsquery('simple', 'cat & !dog | fish:*') AS q"
)


# ── the served fixture ───────────────────────────────────────────────────────

app = HyperApp(title="DbSafetyFixture", database=DB_URL)


@app.on_startup
async def _seed() -> None:
    db = get_db()
    # Registers hstore on the app's pool as it runs (Database.execute).
    await db.execute("CREATE EXTENSION IF NOT EXISTS hstore")
    await db.execute(f"DROP TABLE IF EXISTS {WIDE_TABLE}")
    await db.execute(f"CREATE TABLE {WIDE_TABLE} (id int primary key, body text)")
    await db.execute(
        f"INSERT INTO {WIDE_TABLE} (id, body) "
        f"SELECT g, repeat('x', {WIDE_BODY}) FROM generate_series(1, {WIDE_ROWS}) AS g"
    )
    await db.execute(f"DROP TABLE IF EXISTS {NAMES_TABLE}")
    await db.execute(
        f'CREATE TABLE {NAMES_TABLE} (id int primary key, "a""b" int, "c\\d" text)'
    )
    await db.execute(
        f'INSERT INTO {NAMES_TABLE} (id, "a""b", "c\\d") VALUES (1, 7, $1)', "x"
    )


app.add_db_route("GET", "/wide", table=WIDE_TABLE, op="select_list")
app.add_db_route(
    "GET",
    "/names/{id}",
    table=NAMES_TABLE,
    op="select_one",
    pk_column="id",
    pk_param="id",
)
app.add_db_route("GET", "/names", table=NAMES_TABLE, op="select_list")
app.add_db_route(
    "GET", "/tsearch", table=TSEARCH_SQL, op="custom_query", pk_column="", pk_param=""
)


def url(path: str) -> str:
    return f"http://127.0.0.1:{PORT}{path}"


def check_list_page() -> None:
    """A page past 64 KB answers every row, from the database and from the cache."""
    for attempt in ("first", "cached"):
        response = http_get(url(f"/wide?limit={WIDE_ROWS}&offset=0"))
        check(
            f"list page ({attempt}): 200", response.status == 200, str(response.status)
        )
        try:
            rows = json.loads(response.body)
        except json.JSONDecodeError as exc:
            check(f"list page ({attempt}): JSON", False, str(exc))
            continue
        check(
            f"list page ({attempt}): all {WIDE_ROWS} rows, not a short page",
            len(rows) == WIDE_ROWS,
            f"got {len(rows)} rows in {len(response.body)} bytes",
        )
        check(
            f"list page ({attempt}): the body is past the old 64 KB buffer",
            len(response.body) > 65536,
            str(len(response.body)),
        )


def check_column_names_escaped() -> None:
    """Column names holding a quote and a backslash are JSON keys."""
    expected = {"id", QUOTED_COLUMN, BACKSLASH_COLUMN}
    # The detail route answers the row; the listing answers a list of rows.
    for path, listing in (("/names/1", False), ("/names?limit=5&offset=0", True)):
        response = http_get(url(path))
        check(f"{path}: 200", response.status == 200, str(response.status))
        row = obj(response.expect_list(200), "0") if listing else response.expect(200)
        check(f"{path}: the keys are the column names", set(row) == expected, repr(row))
        check(
            f"{path}: the values are the row's",
            read_field(row, QUOTED_COLUMN, int) == 7,
            repr(row),
        )


def check_served_tsearch(expected: object) -> None:
    """The auto-CRUD path renders hstore, tsvector and tsquery as the object path does."""
    response = http_get(url("/tsearch"))
    check("tsearch route: 200", response.status == 200, str(response.status))
    body = response.expect_list(200)
    check("tsearch route: equals the object path", body == [expected], repr(body))


# ── key caches under eviction ────────────────────────────────────────────────


#: The rows every reader document must be, key for key and value for value.
EXPECTED_READ_ROWS = [
    {READ_COLUMNS[0]: g, READ_COLUMNS[1]: f"v{g}", READ_COLUMNS[2]: g % 2 == 0}
    for g in range(1, READ_ROWS + 1)
]


def column_cache_bound() -> int:
    """The column caches' bound, as ``db.zig`` declares it."""
    source = DB_ZIG.read_text(encoding="utf-8")
    marker = "const COLUMN_CACHE_MAX: usize = "
    start = source.index(marker) + len(marker)
    return int(source[start : source.index(";", start)])


@dataclass(slots=True)
class StressTally:
    """What the reader and churn threads saw."""

    #: Documents each reader rendered inside the window around the bound.
    in_window: list[int] = field(default_factory=lambda: [0] * READERS)
    #: Distinct statements the churn ran to completion.
    churned: int = 0
    #: The name cache's counters as the window opened.
    at_window: dict[str, int] = field(default_factory=dict)
    bad: list[str] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def note(self, problem: str) -> None:
        with self.lock:
            if len(self.bad) < 5:
                self.bad.append(problem)


def render_once(handle: int, tally: StressTally) -> None:
    """One document through each cached path, checked row for row."""
    try:
        rows = json.loads(_db_query_json(handle, READ_SQL, ()).decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        tally.note(f"json path: {exc}")
        rows = []
    if rows != EXPECTED_READ_ROWS:
        tally.note(f"json path rows: {rows[:1]!r} ({len(rows)} rows)")
    dicts = _db_query_dicts(handle, READ_SQL_DICT, ())
    if dicts != EXPECTED_READ_ROWS:
        tally.note(f"dict path rows: {dicts[:1]!r} ({len(dicts)} rows)")


@dataclass(slots=True)
class ChurnSignals:
    """How the churn tells the readers where it is."""

    #: Every reader has its entries in the caches; the churn may begin.
    started: threading.Barrier = field(
        default_factory=lambda: threading.Barrier(READERS + 1)
    )
    #: The churn is CHURN_MARGIN statements short of the bound and goes on
    #: only once every reader is rendering.
    window: threading.Barrier = field(
        default_factory=lambda: threading.Barrier(READERS + 1)
    )
    #: The churn has ended: stop rendering.
    stop: threading.Event = field(default_factory=threading.Event)

    def abort(self) -> None:
        """Release every thread waiting on a barrier: one of them failed."""
        self.started.abort()
        self.window.abort()


def reader(index: int, handle: int, signals: ChurnSignals, tally: StressTally) -> None:
    """Render across the window: this reader's entries are in the caches it empties."""
    count = 0
    try:
        # The first document puts this reader's entries in the caches before
        # the churn begins, so the churn's emptying retires entries in use.
        render_once(handle, tally)
        signals.started.wait()
        signals.window.wait()
        # Render until the churn has ended — at least once, so every reader
        # is inside a document while the churn crosses the bound.
        while True:
            render_once(handle, tally)
            count += 1
            if signals.stop.is_set():
                break
    except threading.BrokenBarrierError:
        tally.note(f"reader {index}: another thread failed before the window")
    # blind-except: whatever the native layer raises is the failure this check reports
    except Exception as exc:
        tally.note(f"reader {index}: {type(exc).__name__}: {exc}")
        signals.abort()
    finally:
        tally.in_window[index] = count
        _db_release_thread_conn(handle)


def churn_lane(handle: int, indices: range, tally: StressTally) -> None:
    """One lane of the churn: its distinct statements through both cached paths."""
    done = 0
    try:
        for i in indices:
            sql = f"SELECT {i} AS churn_{i}"
            doc = json.loads(_db_query_json(handle, sql, ()).decode("utf-8"))
            dicts = _db_query_dicts(handle, sql, ())
            if doc != [{f"churn_{i}": i}] or dicts != doc:
                tally.note(f"churn {i}: {doc!r} / {dicts!r}")
            done += 1
    # blind-except: whatever the native layer raises is the failure this check reports
    except Exception as exc:
        tally.note(f"churn: {type(exc).__name__}: {exc}")
    finally:
        with tally.lock:
            tally.churned += done
        _db_release_thread_conn(handle)


def churn(handle: int, first: int, last: int, tally: StressTally) -> None:
    """Statements ``first`` to ``last`` across CHURN_LANES connections, to the end."""
    lanes = [
        threading.Thread(
            target=churn_lane,
            args=(handle, range(first + lane, last, CHURN_LANES), tally),
        )
        for lane in range(CHURN_LANES)
    ]
    for t in lanes:
        t.start()
    for t in lanes:
        t.join()


def check_key_caches() -> None:
    """Readers render from cached key arrays while the churn empties every cache.

    Sized to the proof, not to a volume: the churn runs the caches' bound plus
    a margin in distinct statements, so each cache is emptied at least once
    with the readers' entries in it, and the readers render across a window
    from a margin short of the bound to the end — where every emptying lands,
    which the prepared-name cache's own counters show: nothing emptied before
    the window opened, a full emptying by the end. The column caches have no
    counters of their own; they share the name cache's bound (the first check
    holds that to the source), take one entry per distinct statement, and hold
    no more than the name cache does, so they empty inside the same window.
    """
    bound = _db_stmt_cache_stats()["max_entries"]
    check(
        "key caches: the column caches evict at the name cache's bound",
        column_cache_bound() == bound,
        f"COLUMN_CACHE_MAX {column_cache_bound()}, name cache {bound}",
    )
    statements = bound + CHURN_MARGIN
    window_open = bound - CHURN_MARGIN
    handle = isolated_native_pool(READERS + CHURN_LANES + 1)
    before = _db_stmt_cache_stats()
    tally = StressTally()
    signals = ChurnSignals()
    readers = [
        threading.Thread(target=reader, args=(i, handle, signals, tally))
        for i in range(READERS)
    ]
    try:
        for t in readers:
            t.start()
        try:
            # Fill: every reader's entries are in; the churn runs to a margin
            # short of the bound, with the readers waiting.
            signals.started.wait()
            churn(handle, 0, window_open, tally)
            tally.at_window = _db_stmt_cache_stats()
            # Cross: every reader is rendering; the churn runs past the bound.
            signals.window.wait()
            churn(handle, window_open, statements, tally)
        except threading.BrokenBarrierError:
            tally.note("churn: a reader failed before the window")
        finally:
            signals.stop.set()
            for t in readers:
                t.join()
    finally:
        _db_close_pool(handle)
    after = _db_stmt_cache_stats()
    minted = after["misses"] - before["misses"]
    evicted = after["evictions"] - before["evictions"]
    evicted_before_window = tally.at_window.get("evictions", -1) - before["evictions"]
    print(
        f"  key caches: {tally.churned} distinct statements against a bound of "
        f"{bound} ({before['entries']} names held before); {minted} names minted, "
        f"{evicted} evicted, {evicted_before_window} of them before the window; "
        f"reader documents in the window {tally.in_window}"
    )
    check(
        "key caches: no cache was emptied before the readers' window opened",
        evicted_before_window == 0,
        f"{evicted_before_window} evicted before the window, "
        f"{before['entries']} names held before the churn",
    )
    check(
        "key caches: every document rendered under eviction is its statement's rows",
        tally.bad == [],
        repr(tally.bad),
    )
    check(
        f"key caches: the churn ran all {statements} distinct statements",
        tally.churned == statements,
        str(tally.churned),
    )
    check(
        "key caches: every distinct churn statement minted a name",
        minted >= statements,
        f"{minted} minted for {statements}",
    )
    check(
        "key caches: the name cache was emptied at least once, full",
        evicted >= bound,
        f"{evicted} evicted",
    )
    check(
        "key caches: every name minted is still held or was evicted",
        before["entries"] + minted == after["entries"] + evicted,
        f"{before['entries']} + {minted} != {after['entries']} + {evicted}",
    )
    check(
        "key caches: every reader entered the window and rendered in it",
        all(n >= 1 for n in tally.in_window),
        str(tally.in_window),
    )


# ── TIMETZ, encodings, extension OIDs and text search, in process ───────────


def json_rows(handle: int, sql: str) -> object:
    return json.loads(_db_query_json(handle, sql, ()).decode("utf-8"))


def check_timetz(handle: int) -> None:
    """The values a server does send decode on both paths."""
    rows = _db_query(handle, "SELECT '24:00:00+00'::timetz AS t", ())
    check("timetz 24:00:00: the ISO string", rows == [("24:00:00+00:00",)], repr(rows))
    rows = _db_query(handle, "SELECT '13:14:15.5-15:59'::timetz AS t", ())
    tz = datetime.timezone(-datetime.timedelta(hours=15, minutes=59))
    expected = datetime.time(13, 14, 15, 500000, tzinfo=tz)
    check("timetz far offset: a time", rows == [(expected,)], repr(rows))
    doc = json_rows(handle, "SELECT '13:14:15.5-15:59'::timetz AS t")
    check(
        "timetz far offset: the JSON path agrees",
        doc == [{"t": expected.isoformat()}],
        repr(doc),
    )


def check_encoding(handle: int) -> None:
    """Under LATIN1 non-ASCII text fails the JSON path; ASCII and UTF8 do not."""
    _db_query(handle, "SET client_encoding TO 'LATIN1'", ())
    try:
        sql = "SELECT U&'caf\\00E9' AS t"
        try:
            raw = _db_query_json(handle, sql, ())
            outcome = f"answered {raw!r}"
        # blind-except: the refusal IS the outcome this check reads, whatever type the native layer raises it as
        except Exception as exc:
            outcome = f"{type(exc).__name__}: {exc}"
        check(
            "LATIN1: non-UTF-8 text fails the JSON path naming the column",
            "column 0 (t)" in outcome,
            outcome,
        )
        doc = json_rows(handle, "SELECT 'plain' AS t")
        check("LATIN1: ASCII text still renders", doc == [{"t": "plain"}], repr(doc))
    finally:
        _db_query(handle, "RESET client_encoding", ())
    doc = json_rows(handle, "SELECT U&'caf\\00E9' AS t")
    check("UTF8: the same value renders", doc == [{"t": "café"}], repr(doc))


def check_extension_oids(first: int, second: int) -> None:
    """Two databases, two pgvector OIDs: each pool decodes its own vectors."""
    for handle in (first, second):
        _db_query(handle, "CREATE EXTENSION IF NOT EXISTS vector", ())
    oid_first = _db_register_vector(first)
    oid_second = _db_register_vector(second)
    check(
        "the two databases gave pgvector different OIDs (forcing route in place)",
        oid_first != 0 and oid_second != 0 and oid_first != oid_second,
        f"{oid_first} / {oid_second}",
    )
    for name, handle in (("first", first), ("second", second)):
        rows = _db_query(handle, "SELECT '[1,2]'::vector AS v", ())
        check(
            f"{name} pool: a vector decodes as floats",
            rows == [([1.0, 2.0],)],
            repr(rows),
        )
        doc = json_rows(handle, "SELECT '[1,2]'::vector AS v")
        check(
            f"{name} pool: the JSON path renders it",
            doc == [{"v": [1.0, 2.0]}],
            repr(doc),
        )


def object_tsearch(handle: int) -> dict[str, object]:
    """The object path's values, in the shape JSON gives them."""
    (row,) = _db_query_dicts(handle, TSEARCH_SQL, ())
    return {
        "h": row["h"],
        "v": [[lexeme, positions] for lexeme, positions in row["v"]],
        "q": row["q"],
    }


def check_tsearch(handle: int) -> dict[str, object]:
    _db_query(handle, "CREATE EXTENSION IF NOT EXISTS hstore", ())
    _db_register_hstore(handle)
    expected = object_tsearch(handle)
    check(
        "object path: hstore is a dict, tsvector a list of (lexeme, positions)",
        expected["h"] == {"a": "1", "b": None}
        and expected["v"] == [["cat", [1, 2]], ["dog", [3]]],
        repr(expected),
    )
    q = expected["q"]
    check(
        "object path: tsquery is the server's own text",
        q == "'cat' & !'dog' | 'fish':*",
        repr(q),
    )
    doc = json_rows(handle, TSEARCH_SQL)
    check("JSON path: equals the object path", doc == [expected], repr(doc))
    return expected


def check_listen_source() -> None:
    """SOURCE-SHAPE: an allocation failure cannot be arranged against a real server."""
    source = DB_ZIG.read_text(encoding="utf-8")
    check(
        "source: no LISTEN queue append swallows its failure",
        "ml.pending.append(allocator, chan_owned) catch {}" not in source,
    )
    body = source[source.index("pub fn db_listen(") :]
    body = body[: body.index("\nfn ")]
    reserve = body.find("ml.dirty.ensureTotalCapacity(")
    register = body.find("ml.channels.put(")
    check(
        "source: room in the queue is reserved before the channel is registered",
        0 <= reserve < register,
        f"reserve at {reserve}, register at {register}",
    )


def main() -> bool:
    print(f"native build: {build_mode}")
    check_listen_source()
    check_key_caches()
    first = isolated_native_pool(4)
    second = isolated_native_pool(4, alias="second")
    try:
        check_timetz(first)
        check_encoding(first)
        check_extension_oids(first, second)
        expected = check_tsearch(first)
    finally:
        _db_close_pool(first)
        _db_close_pool(second)

    scripts_dir = str(Path(__file__).resolve().parent)
    existing = os.environ.get("PYTHONPATH", "")
    pythonpath = scripts_dir + (os.pathsep + existing if existing else "")
    module = Path(__file__).stem
    env = {"PYTHONPATH": pythonpath, "DATABASE_URL": DB_URL}
    with AppRunner(f"{module}:app", port=PORT, env=env):
        check_list_page()
        check_column_names_escaped()
        check_served_tsearch(expected)
    return finish()


if __name__ == "__main__":
    run_main(main)
