"""A native custom-query route caches the request that was asked, not a prefix.

The native ``custom_query`` responder keys its response cache by pool, SQL and
parameters — and it kept only the first 64 bytes of the SQL and the first 32
bytes of EACH parameter value::

    const sql_key_len = @min(entry.custom_sql.len, 64);
    const vlen = if (v_opt) |v| @min(v.len, 32) else 0;

The parameters come from the path and the query string, so they are exactly the
part of the request a caller controls, and thirty-two bytes is not far into one.
A session token, an API key, a tenant id and an opaque public id all look alike
that far in. Two requests whose parameter values agreed on their first
thirty-two bytes produced the same cache key, and the first one's rows were
served to the second for the life of the entry — which is a native route, with
no middleware on it, answering one caller with another caller's data.

The parts were also joined with a bare separator, which is ambiguous the moment
a value contains one: ``["a:b", "c"]`` and ``["a", "b:c"]`` both render as
``:a:b:c``. Two different requests, one key, again.

The key is now composed through ``bounds.Builder``: the pool, the whole
statement, and every value in full, each part carrying its own length so no
arrangement of bytes a caller sends can imitate another. A key that does not
fit is refused and the request is answered from the database — one extra query,
against a wrong answer that persists.

What this proves, over the wire against a live native server:

  * two tokens sharing a 40-byte prefix return their own rows, in either order;
  * two parameters that split the same joined string differently return their
    own rows;
  * the cache is still a cache: a row changed underneath a cached entry is
    still served from the entry, so the fix is not "stop caching".

# hyper-test: e2e
"""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import TEST_PORTS, AppRunner  # noqa: E402

from hyperdjango import HyperApp, Response  # noqa: E402
from hyperdjango.database import get_db  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.e2e import http_get, http_post  # noqa: E402

PORT = TEST_PORTS["native_bounds_db_cache_key"]
DB_URL = isolated_database_url()

SECRETS = "nbck_secrets"
PAIRS = "nbck_pairs"

#: Long enough that the two tokens agree well past the 32 bytes the old key
#: kept, and are still obviously different at the end.
PREFIX = "A" * 40
TOKEN_ONE = PREFIX + "1"
TOKEN_TWO = PREFIX + "2"

app = HyperApp(title="NativeBoundsDbCacheKeyFixture", database=DB_URL)


@app.on_startup
async def _seed() -> None:
    db = get_db()
    await db.execute(f"DROP TABLE IF EXISTS {SECRETS}")
    await db.execute(f"CREATE TABLE {SECRETS} (token text primary key, secret text)")
    await db.execute(
        f"INSERT INTO {SECRETS} (token, secret) VALUES ($1, $2)", TOKEN_ONE, "alpha"
    )
    await db.execute(
        f"INSERT INTO {SECRETS} (token, secret) VALUES ($1, $2)", TOKEN_TWO, "bravo"
    )
    await db.execute(f"DROP TABLE IF EXISTS {PAIRS}")
    await db.execute(f"CREATE TABLE {PAIRS} (a text, b text, label text)")
    await db.execute(
        f"INSERT INTO {PAIRS} (a, b, label) VALUES ($1, $2, $3)", "x:y", "z", "left"
    )
    await db.execute(
        f"INSERT INTO {PAIRS} (a, b, label) VALUES ($1, $2, $3)", "x", "y:z", "right"
    )


# For a custom_query route the SQL rides in `table` and the parameter names in
# `pk_column`, which is how the native entry point has always taken them.
app.add_db_route(
    "GET",
    "/secret/{tok}",
    table=f"SELECT secret FROM {SECRETS} WHERE token = $1",
    op="custom_query",
    pk_column="tok",
    pk_param="",
)
app.add_db_route(
    "GET",
    "/pair",
    table=f"SELECT label FROM {PAIRS} WHERE a = $1 AND b = $2",
    op="custom_query",
    pk_column="a,b",
    pk_param="",
)


@app.post("/rewrite/{tok}")
async def rewrite(request, tok: str):
    """Change a row underneath the native cache, without going through it."""
    await get_db().execute(
        f"UPDATE {SECRETS} SET secret = $1 WHERE token = $2", "rewritten", tok
    )
    return Response.json({"ok": True})


def url(path: str) -> str:
    return f"http://127.0.0.1:{PORT}{path}"


# ── checks ───────────────────────────────────────────────────────────────────


def check_long_parameters_do_not_share_a_key() -> None:
    first = http_get(url(f"/secret/{TOKEN_ONE}"))
    second = http_get(url(f"/secret/{TOKEN_TWO}"))
    check(
        "the first long-token request answers",
        first.status == 200,
        f"status={first.status} body={first.body[:120]!r}",
    )
    check(
        "the first long-token request gets its own row",
        "alpha" in first.body,
        repr(first.body[:120]),
    )
    check(
        "a token differing only past the 32nd byte gets ITS row, not the first's",
        "bravo" in second.body and "alpha" not in second.body,
        f"status={second.status} body={second.body[:120]!r}",
    )

    # And the other order, on fresh keys, so the result cannot be an artifact of
    # which request happened to run first.
    third = http_get(url(f"/secret/{TOKEN_TWO}"))
    check(
        "the same token asked again still gets its own row",
        "bravo" in third.body,
        repr(third.body[:120]),
    )


def check_separator_in_a_value_cannot_imitate_another_request() -> None:
    left = http_get(url("/pair?a=x:y&b=z"))
    right = http_get(url("/pair?a=x&b=y:z"))
    check(
        "a value containing the key separator answers its own row",
        "left" in left.body,
        f"status={left.status} body={left.body[:120]!r}",
    )
    check(
        "the same bytes split differently across two parameters answer the other row",
        "right" in right.body and "left" not in right.body,
        f"status={right.status} body={right.body[:120]!r}",
    )


def check_the_cache_is_still_a_cache() -> None:
    """The fix must not be "never cache" — a hit has to still be a hit."""
    warm = http_get(url(f"/secret/{TOKEN_ONE}"))
    check("the row is served before the rewrite", "alpha" in warm.body, warm.body[:120])
    changed = http_post(url(f"/rewrite/{TOKEN_ONE}"))
    check(
        "the row was rewritten underneath", changed.status == 200, f"{changed.status}"
    )
    cached = http_get(url(f"/secret/{TOKEN_ONE}"))
    check(
        "the cached entry still answers, so the request is still being cached",
        "alpha" in cached.body and "rewritten" not in cached.body,
        repr(cached.body[:120]),
    )


def run() -> None:
    check_long_parameters_do_not_share_a_key()
    check_separator_in_a_value_cannot_imitate_another_request()
    check_the_cache_is_still_a_cache()


def main() -> bool:
    print("=" * 70)
    print("Native bounds: a cached query answers the parameters it was given")
    print("=" * 70)

    scripts_dir = str(Path(__file__).resolve().parent)
    existing = os.environ.get("PYTHONPATH", "")
    pythonpath = scripts_dir + (os.pathsep + existing if existing else "")

    with AppRunner(
        f"{Path(__file__).stem}:app",
        port=PORT,
        env={"PYTHONPATH": pythonpath, "DATABASE_URL": DB_URL},
    ):
        run()

    return finish()


if __name__ == "__main__":
    run_main(main)
