"""Semantic search end to end: the pgvector service, on the platform's identity.

The service used to keep its own ``vs_users`` table with a password column,
verify passwords itself, drive the lockout's synchronous verbs by hand, declare
a ``SessionPrincipal`` for that table (sessions with no RBAC grants), read form
bodies through a hand-written ``validate_form``, build every page's CSRF
context by hand, exempt its session-authenticated JSON API from CSRF, and
register a catch-all exception handler. Its accounts are now platform users,
its account pages the platform's routes rendering its templates.

What this proves, by outcome: the schema holds no ``vs_users`` table and no
password column outside ``hyper_users``, and an article's author is a foreign
key to ``hyper_users``; a registered account is a ``hyper_users`` row with the
platform's argon2id hash; a weak password is refused naming the reason and a
taken name is a 409; login, logout and a password change (a wrong current
password is a 400) work through the platform pages; removing an article needs
the RBAC ``staff`` role — the admin's session removes one, a plain account's
gets 403; an article page names its author through the ORM join and lists
the nearest article by vector; the JSON API refuses a cross-site post (no
CSRF token) and an anonymous one (401), and a bad body is the unified 400.
The pgvector
infrastructure (health, readiness, stats, pages) is exercised always; search,
submission and the JSON API's results only when EMBEDDINGS_API_KEY is set.

# hyper-test: e2e
"""

import asyncio
import json
import os
import time
from dataclasses import dataclass

from e2e_helper import (
    ADMIN_PASSWORD,
    SEED_PASSWORD,
    TEST_PORTS,
    AppRunner,
    Session,
    http_get,
    http_post,
    is_unified,
    service_app,
    service_seed,
)

from hyperdjango.database import Database
from hyperdjango.testkit import (
    check,
    finish,
    hyper_setup,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.reads import arr, field, obj, objs

HAS_API_KEY = bool(os.environ.get("EMBEDDINGS_API_KEY", ""))
FORM = "application/x-www-form-urlencoded"
NEW_PASSWORD = "quartz-meadow-lantern-83"


@dataclass(frozen=True, slots=True)
class Catalog:
    """What the schema the service was set up in actually holds."""

    own_user_table: bool
    password_tables: tuple[str, ...]
    author_fk_target: str


async def _read_catalog() -> Catalog:
    db = Database(isolated_database_url())
    await db.connect()
    try:
        # to_regclass resolves in the connection's search_path — this file's schema.
        own = await db.query_val("SELECT to_regclass('vs_users') IS NOT NULL")
        password_tables = await db.query(
            "SELECT table_name AS name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND column_name = 'password_hash' "
            "ORDER BY 1"
        )
        target = await db.query_val(
            "SELECT con.confrelid::regclass::text FROM pg_constraint con "
            "JOIN pg_attribute a ON a.attrelid = con.conrelid "
            "AND a.attnum = con.conkey[1] "
            "WHERE con.conrelid = to_regclass('vs_articles') "
            "AND con.contype = 'f' AND a.attname = 'author_id'"
        )
    finally:
        await db.disconnect()
    return Catalog(
        own_user_table=bool(own),
        password_tables=tuple(row["name"] for row in password_tables),
        author_fk_target=str(target),
    )


async def _password_hash(username: str) -> str:
    db = Database(isolated_database_url())
    await db.connect()
    try:
        value = await db.query_val(
            "SELECT password_hash FROM hyper_users WHERE username = $1", username
        )
    finally:
        await db.disconnect()
    return "" if value is None else str(value)


async def _plant_articles(author: str) -> tuple[int, int]:
    """Two articles with fixed vectors, written by ``author``, for the pages
    that need rows without an embeddings provider (detail, similar, removal).
    A test fixture, so it writes the rows directly; the dimension is read from
    the column the service declared."""
    db = Database(isolated_database_url())
    await db.connect()
    try:
        dim = await db.query_val(
            "SELECT atttypmod FROM pg_attribute "
            "WHERE attrelid = to_regclass('vs_articles') AND attname = 'embedding'"
        )
        author_id = await db.query_val(
            "SELECT id FROM hyper_users WHERE username = $1", author
        )
        ids: list[int] = []
        for title, head in (("Planted one", 1.0), ("Planted two", 0.5)):
            vector = "[" + ",".join([str(head)] + ["1.0"] * (int(dim) - 1)) + "]"
            ids.append(
                await db.query_val(
                    "INSERT INTO vs_articles (title, body, category, author_id, "
                    "embedding, created_at, updated_at) "
                    "VALUES ($1, 'planted', 'general', $2, $3::vector, now(), now()) "
                    "RETURNING id",
                    title,
                    author_id,
                    vector,
                )
            )
    finally:
        await db.disconnect()
    return ids[0], ids[1]


def _signed_in(base: str, username: str, password: str) -> Session:
    session = Session(base)
    session.get("/login")  # the CSRF cookie the form echoes
    r = session.post("/login", f"username={username}&password={password}", FORM)
    check(f"{username} signs in (303)", r.status == 303, f"{r.status} {r.body[:200]}")
    return session


def _with_api_key(s: Session, base: str, ts: str) -> None:
    """Search, submission and the JSON API's results — need real embeddings."""
    r = s.get("/search?q=machine+learning+neural+network")
    check("ML search 200", r.status == 200, str(r.status))
    check("ML search has results", "% match" in r.body)
    r = s.get("/search?q=database&category=database")
    check("category search has results", r.status == 200 and "% match" in r.body)

    r = s.get("/submit")
    check("submit page 200", r.status == 200, str(r.status))
    r = s.post(
        "/submit",
        f"title=Test+Article+{ts}&body=Python+web+framework+performance&category=python",
        FORM,
    )
    check("submit redirects", r.status == 303, str(r.status))

    r = s.get("/article/1")
    check("detail page 200", r.status == 200, str(r.status))
    check("detail has similar articles", "Similar" in r.body)

    r = s.post("/api/search", body={"text": "python async web framework"})
    check("API search 200", r.status == 200, r.body[:200])
    check(
        "API has results", r.status == 200 and len(objs(r.expect(200), "results")) > 0
    )
    r = s.post(
        "/api/search", body={"text": "database", "category": "database", "limit": 3}
    )
    check(
        "API limit respected",
        r.status == 200 and 0 < len(objs(r.expect(200), "results")) <= 3,
    )
    r = s.post("/api/embed", body={"text": "machine learning"})
    check(
        "embed returns a vector",
        r.status == 200 and len(arr(r.expect(200), "vector")) > 0,
        r.body[:200],
    )


def main() -> bool:
    port = TEST_PORTS["semantic_search"]
    ts = str(time.time_ns())
    # The database this run gave the file, normalized back into the environment
    # that `hyper setup` and the server subprocess both read.
    os.environ["DATABASE_URL"] = isolated_database_url()
    hyper_setup(service_app("semantic_search"), seed=service_seed("semantic_search"))

    # ── One identity authority ──
    catalog = asyncio.run(_read_catalog())
    check("no vs_users table exists", not catalog.own_user_table)
    check(
        "no password column outside hyper_users",
        catalog.password_tables == ("hyper_users",),
        str(catalog.password_tables),
    )
    check(
        "an article's author is a hyper_users row",
        catalog.author_fk_target == "hyper_users",
        catalog.author_fk_target,
    )

    with AppRunner(
        service_app("semantic_search"),
        host="127.0.0.1",
        port=port,
        readiness_path="/health",
    ) as runner:
        base = runner.url()
        s = Session(base)

        # ── Health, readiness, stats ──
        r = s.get("/health")
        check(
            "health 200",
            r.status == 200 and field(r.expect(200), "status", str) == "ok",
        )
        r = s.get("/ready")
        check(
            "ready reports the database",
            r.status == 200 and field(r.expect(200), "checks.database", str) == "ok",
            r.body[:200],
        )
        r = s.get("/stats")
        check(
            "stats describe the index",
            r.status == 200 and field(r.expect(200), "index_type", str) == "hnsw",
            r.body[:200],
        )

        # ── Pages ──
        r = s.get("/")
        check("home 200", r.status == 200, str(r.status))
        check("home has the search form", "Search articles" in r.body)
        check("anonymous home offers login", 'href="/login"' in r.body)

        # ── Registration through the platform route ──
        r = s.get("/register")
        check("register page 200", r.status == 200 and "username" in r.body)
        r = s.post("/register", f"username=weak_{ts}&password=password123", FORM)
        check("a weak password is refused (400)", r.status == 400, str(r.status))
        check("the refusal names the reason", "too common" in r.body, r.body[:300])
        name = f"tester_{ts}"
        r = s.post("/register", f"username={name}&password={SEED_PASSWORD}", FORM)
        check("register redirects (303)", r.status == 303, f"{r.status} {r.body[:200]}")
        check(
            "the new account is a hyper_users row with an argon2id hash",
            asyncio.run(_password_hash(name)).startswith("$argon2id$"),
        )
        r = s.get("/")
        check("signed in after registering", name in r.body, r.body[:200])
        check("the submit link is shown", "/submit" in r.body)
        taken = Session(base)
        taken.get("/register")
        r = taken.post("/register", f"username={name}&password={SEED_PASSWORD}", FORM)
        check("a taken name is a 409", r.status == 409, str(r.status))

        # ── Password change through the platform page ──
        r = s.post(
            "/password",
            f"current_password=wrong&new_password={NEW_PASSWORD}",
            FORM,
        )
        check("a wrong current password is a 400", r.status == 400, str(r.status))
        r = s.post(
            "/password",
            f"current_password={SEED_PASSWORD}&new_password={NEW_PASSWORD}",
            FORM,
        )
        check(
            "the password changes (303)", r.status == 303, f"{r.status} {r.body[:200]}"
        )

        # ── Logout, then login with the new password ──
        r = s.post("/logout", "", FORM)
        check("logout redirects", r.status == 303, str(r.status))
        r = s.get("/")
        check("after logout the login link is back", 'href="/login"' in r.body)
        r = s.post("/login", f"username={name}&password={SEED_PASSWORD}", FORM)
        check("the old password no longer signs in", r.status == 401, str(r.status))
        _signed_in(base, name, NEW_PASSWORD)

        # ── Article pages: the author through the ORM join, similar by vector ──
        first, second = asyncio.run(_plant_articles("demo"))
        r = s.get(f"/article/{first}")
        check("detail page 200", r.status == 200, f"{r.status} {r.body[:200]}")
        check("detail names the author account", "by demo" in r.body)
        check("detail lists the similar article", f"/article/{second}" in r.body)
        check(
            "a plain session is offered no removal", "Remove from index" not in r.body
        )

        # ── Removing an article is the staff role's ──
        demo = _signed_in(base, "demo", SEED_PASSWORD)
        r = demo.post(f"/article/{first}/delete", "", FORM)
        check("a plain account's session cannot remove (403)", r.status == 403)
        admin = _signed_in(base, "admin", ADMIN_PASSWORD)
        r = admin.get(f"/article/{first}")
        check("the staff page offers removal", "Remove from index" in r.body)
        r = admin.post(f"/article/{first}/delete", "", FORM)
        check("the staff role removes (303)", r.status == 303, str(r.status))
        r = admin.get(f"/article/{first}")
        check("the removed article is gone", r.status == 404, str(r.status))
        r = admin.post("/article/999999/delete", "", FORM)
        check("removing a missing article is a 404", r.status == 404, str(r.status))

        # ── JSON API: CSRF, authentication, bodies ──
        r = http_post(f"{base}/api/embed", body=json.dumps({"text": "test"}))
        check("a post without a CSRF token is refused (403)", r.status == 403)
        anonymous = Session(base)
        anonymous.get("/")
        r = anonymous.post("/api/embed", body={"text": "test"})
        check("an anonymous API call is 401", r.status == 401, str(r.status))
        r = demo.post("/api/search", body={"limit": 500})
        check(
            "a bad body is the unified 400 naming the field",
            is_unified(r, 400) and "limit" in obj(r.object(), "errors"),
            r.body[:200],
        )
        r = demo.post("/api/search", body={})
        check("neither text nor vector is a 400", is_unified(r, 400), r.body[:200])

        r = demo.get("/article/999999")
        check("a missing article is a 404", r.status == 404, str(r.status))
        r = demo.get("/search?q=")
        check("an empty search goes home", r.status == 302, str(r.status))

        if HAS_API_KEY:
            _with_api_key(demo, base, ts)
        else:
            print("  SKIP  search, submit and API results (no EMBEDDINGS_API_KEY)")

        # ── HyperAdmin ──
        r = http_get(f"{base}/admin/login/")
        check("admin login page", r.status == 200 and "username" in r.body)
        r = http_get(f"{base}/admin/")
        check(
            "admin requires a session",
            r.status in (302, 303) or "login" in r.body.lower(),
            str(r.status),
        )

    return finish()


if __name__ == "__main__":
    run_main(main)
