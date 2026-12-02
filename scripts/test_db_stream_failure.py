"""A result that fails while it is being read is a failure, not a short answer.

A PostgreSQL result arrives as a stream: RowDescription, then DataRow after
DataRow, then CommandComplete. A statement can therefore fail AFTER some of its
rows have already been delivered — a row the executor cannot compute, a
statement timeout, a cancelled backend, a connection that dies mid-result. Four
places in the native layer read that stream with ``result.next() catch null``,
which is the same expression the stream uses to say "there are no more rows".
Failure and completion were spelled identically, and the caller was told the
happy one.

What that produced, per site. The native auto-CRUD route's multi-row custom
query answered **200 with the rows it had managed to read** — a JSON array,
well-formed, silently short, indistinguishable to any client from the complete
answer. Its single-row sibling answered 404, and ``select_one`` the same: a read
that BROKE was reported as a primary key that does not exist. The insert
answered 201 Created when its RETURNING row could not be read, which is the one
answer a client acts on irreversibly. And ``db_register_enum`` /
``db_list_enums`` built their registries out of whatever prefix of the label
stream arrived: the registry maps a wire value to a label BY POSITION, so an
enum registered from a truncated set decodes every value after the gap as the
WRONG label, for the life of the process, with nothing reporting it.

The route's list path was already correct and is what the others now look like:
the body is assembled in a buffer and written once at the end, so a failure
discovered mid-stream has nothing to un-send and the refusal is a complete
answer with the platform's unified ``{"detail", "status"}`` body. Nothing
partial is cached.

These checks drive a live native server. A custom query over
``generate_series`` whose fifth row divides by zero must come back 500 with the
unified body — never 200 with four rows — through both the multi-row and the
single-row route; the same query shape without the failing row must come back
200 with all ten rows, or the refusals prove nothing; and the ORM must still
work on that connection afterwards, because a route that reports its failure
honestly and then leaves the connection wedged has traded one defect for a
worse one. The enum half proves the label sets are complete and round-trip, and
asserts directly that the swallowing expression is gone from the three
functions, because a mid-stream failure inside a fixed catalogue query is not
something a test can arrange on demand.

Reverting the propagation puts ``catch null`` back and the stream checks fail
with a 200 carrying fewer rows than the query has.

Run: uv run hyper-test db_stream_failure
"""

# hyper-test: e2e

import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import TEST_PORTS, AppRunner  # noqa: E402
from hyperdjango._hyperdjango_native import (  # noqa: E402
    _db_close_pool,
    _db_execute,
    _db_list_enums,
    _db_query,
    _db_register_enum,
)

from hyperdjango import HyperApp  # noqa: E402
from hyperdjango.database import get_db  # noqa: E402
from hyperdjango.response import Response  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.e2e import E2EResponse, http_get  # noqa: E402
from hyperdjango.testkit.nativepool import isolated_native_pool  # noqa: E402
from hyperdjango.testkit.reads import field  # noqa: E402

PORT = TEST_PORTS["db_route_stream_failure"]
DB_URL = isolated_database_url()
DB_ZIG = Path(__file__).resolve().parent.parent / "zig" / "src" / "db.zig"

TABLE = "dbsf_items"

#: Ten rows the server computes one at a time. The fifth divides by zero, so
#: the statement fails only once four rows have been produced — which is the
#: mid-stream failure these checks are about, rather than a statement that
#: fails before it returns anything.
FAILING_SQL = "SELECT i AS v, 1 / (5 - i) AS bad FROM generate_series(1, 10) i"
#: The same failure on the FIRST row, which is what a single-row route has to
#: survive: it reads once, so a query that only breaks at row five is a query
#: it answers correctly, and the read that must not come back 404 is this one.
FIRST_ROW_FAILING_SQL = (
    "SELECT i AS v, 1 / (1 - i) AS bad FROM generate_series(1, 10) i"
)
#: The same shape with nothing wrong: the answer the failing one must not be
#: confused with.
WORKING_SQL = "SELECT i AS v FROM generate_series(1, 10) i"

app = HyperApp(title="DbStreamFailureFixture", database=DB_URL)


@app.on_startup
async def _seed() -> None:
    db = get_db()
    await db.execute(f"DROP TABLE IF EXISTS {TABLE}")
    await db.execute(f"CREATE TABLE {TABLE} (id int primary key, label text)")
    await db.execute(f"INSERT INTO {TABLE} (id, label) VALUES ($1, $2)", 1, "widget")


@app.get("/orm")
async def orm_still_works(request):
    """A query through Python, on the same pool the native route borrows from."""
    db = get_db()
    rows = await db.query(f"SELECT id, label FROM {TABLE} ORDER BY id")
    return Response.json({"rows": rows})


app.add_db_route(
    "GET", "/rows", table=WORKING_SQL, op="custom_query", pk_column="", pk_param=""
)
app.add_db_route(
    "GET", "/rows/boom", table=FAILING_SQL, op="custom_query", pk_column="", pk_param=""
)
app.add_db_route(
    "GET",
    "/row",
    table=WORKING_SQL,
    op="custom_query_single",
    pk_column="",
    pk_param="",
)
app.add_db_route(
    "GET",
    "/row/boom",
    table=FIRST_ROW_FAILING_SQL,
    op="custom_query_single",
    pk_column="",
    pk_param="",
)
app.add_db_route(
    "GET",
    "/row/late-boom",
    table=FAILING_SQL,
    op="custom_query_single",
    pk_column="",
    pk_param="",
)


def url(path: str) -> str:
    return f"http://127.0.0.1:{PORT}{path}"


def check_unified(label: str, response: E2EResponse, status: int) -> None:
    """One refusal, judged the way a client would have to parse it."""
    check(
        f"{label} answers {status}",
        response.status == status,
        f"got {response.status}: {response.body[:200]!r}",
    )
    check(
        f"{label} is served as JSON",
        "application/json" in response.headers.get("content-type", ""),
        f"got {response.headers.get('content-type')!r}",
    )
    # A truncated answer is a JSON ARRAY of the rows that arrived, where the
    # unified refusal object should be: the read refuses it, naming the list.
    body = response.object()
    check(
        f"{label} carries a detail string",
        field(body, "detail", str) != "",
        f"got {body!r}",
    )
    check(
        f"{label} carries the status as an integer matching the status line",
        field(body, "status", int) == status,
        f"got {body!r}",
    )
    check(f"{label} carries no bespoke error key", "error" not in body, f"got {body!r}")


def run_route_checks() -> None:
    # The control first: the route shape answers correctly, completely, when
    # nothing goes wrong.
    ok = http_get(url("/rows"))
    check("a working multi-row query answers 200", ok.status == 200, f"{ok.status}")
    rows = json.loads(ok.body) if ok.status == 200 else []
    check(
        "and returns every row the query has",
        isinstance(rows, list) and len(rows) == 10,
        f"got {len(rows) if isinstance(rows, list) else rows!r} rows",
    )

    # The defect: four rows, then a failure. The old code sent those four with
    # a 200 — a well-formed array a client cannot tell from the whole answer.
    boom = http_get(url("/rows/boom"))
    check(
        "a query that fails mid-stream is never answered 200",
        boom.status != 200,
        f"got 200 with body {boom.body[:200]!r}",
    )
    check_unified("a multi-row query that fails mid-stream", boom, 500)

    single_ok = http_get(url("/row"))
    check(
        "a working single-row query answers 200",
        single_ok.status == 200,
        f"{single_ok.status}",
    )
    single_boom = http_get(url("/row/boom"))
    check(
        "a failed single-row read is not reported as a missing row",
        single_boom.status != 404,
        "the broken read came back 404, as though the row did not exist",
    )
    check_unified("a single-row query that fails", single_boom, 500)

    # A single-row route reads once. A query that only breaks at its fifth row
    # has already given that route its answer, and answering it is correct —
    # the drain that follows meets the error and returns the connection, which
    # the ORM check below is what proves.
    late = http_get(url("/row/late-boom"))
    check(
        "a single-row route still answers from a query that breaks after it",
        late.status == 200 and '"v"' in late.body,
        f"got {late.status}: {late.body[:200]!r}",
    )

    # Reporting the failure honestly is only half of it: the connection the
    # failed result was read on has to come back usable, or the route has
    # traded a silent truncation for a dead pool.
    after = http_get(url("/orm"))
    check(
        "the ORM still answers on that pool afterwards",
        after.status == 200,
        f"got {after.status}: {after.body[:200]!r}",
    )
    check(
        "and returns the row it has",
        '"widget"' in after.body,
        f"got {after.body[:200]!r}",
    )
    again = http_get(url("/rows"))
    check(
        "and the native route still serves its complete answer",
        again.status == 200 and len(json.loads(again.body)) == 10,
        f"got {again.status}: {again.body[:200]!r}",
    )


# ── The enum registries ─────────────────────────────────────────────────────


LABELS = ("alpha", "beta", "gamma", "delta", "epsilon", "zeta", "eta", "theta")


def run_enum_checks() -> None:
    """A registry built from a stream must be complete or must raise."""
    pool = isolated_native_pool(2)
    try:
        labels_sql = ", ".join(f"'{label}'" for label in LABELS)
        _db_execute(pool, "DROP TYPE IF EXISTS dbsf_mood CASCADE", ())
        _db_execute(pool, f"CREATE TYPE dbsf_mood AS ENUM ({labels_sql})", ())
        oid = _db_register_enum(pool, "dbsf_mood")
        check("the enum type registers", oid > 0, f"oid {oid}")

        # The outcome a truncated label set corrupts: a value decoded BY
        # POSITION. If the registry is short, the last labels come back as the
        # wrong string (or as bytes), and nothing else in the system notices.
        decoded = [
            row[0]
            for row in _db_query(
                pool,
                "SELECT v::dbsf_mood FROM unnest(ARRAY["
                + labels_sql
                + "]::dbsf_mood[]) AS v",
                (),
            )
        ]
        check(
            "every label round-trips to itself",
            decoded == list(LABELS),
            f"got {decoded!r}",
        )

        discovered = _db_list_enums(pool)
        check(
            "discovery names the type",
            "dbsf_mood" in discovered,
            f"got {sorted(discovered)!r}",
        )
        check(
            "and carries its complete label set",
            discovered.get("dbsf_mood") == list(LABELS),
            f"got {discovered.get('dbsf_mood')!r}",
        )
    finally:
        _db_close_pool(pool)


def _function_body(source: str, name: str) -> str:
    """The text of one top-level function, up to the next one."""
    start = source.index(f"fn {name}(")
    rest = source[start + 1 :]
    end = re.search(r"\n(?:pub )?fn ", rest)
    return rest if end is None else rest[: end.start()]


def run_source_checks() -> None:
    """The swallowing expression is gone from the readers that were wrong.

    A mid-stream failure inside a fixed catalogue query is not something a test
    can arrange on demand — there is no parameter to poison and no row to make
    fail — so what the enum readers promise is asserted where it is decidable.
    ``next() catch null`` says "treat a failure as the end of the rows", and in
    a loop that builds a registry it can only ever be wrong.
    """
    source = DB_ZIG.read_text()
    for fn in (
        "db_register_enum",
        "db_list_enums",
        "db_register_hstore",
        "db_register_vector",
        "handleDbRoute",
        "execDmlDynamic",
    ):
        body = _function_body(source, fn)
        swallowed = re.findall(r"next\(\)\s*catch\s*null", body)
        check(
            f"{fn} does not read a result stream with `next() catch null`",
            not swallowed,
            f"{len(swallowed)} occurrence(s) remain",
        )


def main() -> bool:
    scripts_dir = str(Path(__file__).resolve().parent)
    existing = os.environ.get("PYTHONPATH", "")
    pythonpath = scripts_dir + (os.pathsep + existing if existing else "")
    module = Path(__file__).stem
    env = {"PYTHONPATH": pythonpath, "DATABASE_URL": DB_URL}
    with AppRunner(f"{module}:app", port=PORT, env=env):
        run_route_checks()
    run_enum_checks()
    run_source_checks()
    return finish()


if __name__ == "__main__":
    run_main(main)
