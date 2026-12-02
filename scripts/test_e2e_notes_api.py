"""Notes API end to end: the intermediate example, built on the platform's identity.

The service used to keep its own ``notes_users`` table, hash passwords itself
and declare a ``SessionPrincipal`` for it — a second identity authority beside
``hyper_users``. Its accounts are now platform users: registration through
``PermissionChecker.create_user``, login through ``authenticate`` + the
``SessionAuth`` lockout, password changes through ``change_password``, the
moderator role an RBAC group holding a permission, request bodies validated by
the engine.

What this proves, by outcome: the database holds no service user table and no
password column outside ``hyper_users``, and a note's author is a foreign key to
``hyper_users``; a registered account is a ``hyper_users`` row that can log in;
a weak password, a duplicate name, a missing title and a bad body are refused
with the unified 400/409; notes are created and deleted with the category count
kept by F() updates; a writer cannot delete someone else's note but a member of
the moderator group can; a password change keeps the changing session, ends the
account's other session, and moves the credential from the old password to the
new; search returns exactly the notes that match (it used to rank every note
and return the top 20 whether they matched or not) through the GIN index
``hyper setup`` created from ``Meta.search``; pagination, docs, health and the
admin login answer.

# hyper-test: e2e
"""

import asyncio
import time
from dataclasses import dataclass

from e2e_helper import (
    ADMIN_PASSWORD,
    SEED_PASSWORD,
    TEST_PORTS,
    AppRunner,
    E2EResponse,
    Session,
    http_get,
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
from hyperdjango.testkit.reads import JSONObject, field, obj, objs

NEW_PASSWORD = "quartz-meadow-lantern-83"


@dataclass(frozen=True, slots=True)
class Catalog:
    """What the schema the service was set up in actually holds."""

    service_tables: tuple[str, ...]
    password_tables: tuple[str, ...]
    author_fk_target: str
    user_ids: dict[str, int]
    note_indexes: tuple[str, ...]


async def _read_catalog() -> Catalog:
    db = Database(isolated_database_url())
    await db.connect()
    try:
        tables = await db.query(
            "SELECT c.relname AS name FROM pg_class c "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = current_schema() AND c.relkind IN ('r', 'p') "
            "AND c.relname LIKE 'notes%' ORDER BY 1"
        )
        password_tables = await db.query(
            "SELECT table_name AS name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND column_name = 'password_hash' "
            "ORDER BY 1"
        )
        target = await db.query_val(
            "SELECT con.confrelid::regclass::text FROM pg_constraint con "
            "JOIN pg_attribute a ON a.attrelid = con.conrelid "
            "AND a.attnum = con.conkey[1] "
            "WHERE con.conrelid = to_regclass('notes_notes') "
            "AND con.contype = 'f' AND a.attname = 'author_id'"
        )
        users = await db.query(
            "SELECT id, username FROM hyper_users "
            "WHERE username IN ('admin', 'alice', 'morgan')"
        )
        indexes = await db.query(
            "SELECT indexname AS name FROM pg_indexes "
            "WHERE schemaname = current_schema() AND tablename = 'notes_notes' "
            "ORDER BY 1"
        )
    finally:
        await db.disconnect()
    return Catalog(
        service_tables=tuple(row["name"] for row in tables),
        password_tables=tuple(row["name"] for row in password_tables),
        author_fk_target=str(target),
        user_ids={row["username"]: row["id"] for row in users},
        note_indexes=tuple(row["name"] for row in indexes),
    )


def _signed_in(base: str, username: str, password: str) -> Session:
    session = Session(base)
    r = session.post("/auth/login", body={"username": username, "password": password})
    check(f"{username} logs in", r.status == 200, f"{r.status} {r.body[:200]}")
    return session


def _category(base: str, name: str) -> JSONObject:
    """The one category row named ``name`` in the category listing."""
    rows = [
        c
        for c in objs(http_get(f"{base}/api/categories/").expect_list(200))
        if field(c, "name", str) == name
    ]
    if len(rows) != 1:
        raise AssertionError(f"expected one category {name!r}, found {len(rows)}")
    return rows[0]


def _refuses_field(r: E2EResponse, name: str) -> bool:
    """Whether ``r`` is the unified 400 whose ``errors`` map names ``name``
    with a non-empty reason."""
    if not is_unified(r, 400):
        return False
    errors = obj(r.object(), "errors")
    return name in errors and bool(errors[name])


def main() -> bool:
    port = TEST_PORTS["notes_api"]
    hyper_setup(service_app("notes_api"), seed=service_seed("notes_api"))

    # ── One identity authority ──
    catalog = asyncio.run(_read_catalog())
    check(
        "only the service's own content tables",
        catalog.service_tables == ("notes_categories", "notes_notes"),
        str(catalog.service_tables),
    )
    check(
        "no password column outside hyper_users",
        catalog.password_tables == ("hyper_users",),
        str(catalog.password_tables),
    )
    check(
        "a note's author is a hyper_users row",
        catalog.author_fk_target == "hyper_users",
        catalog.author_fk_target,
    )
    check(
        "seed created admin, alice and morgan as platform users",
        set(catalog.user_ids) == {"admin", "alice", "morgan"},
        str(catalog.user_ids),
    )
    check(
        "hyper setup created the notes search index from Meta.search",
        "idx_notes_notes_search" in catalog.note_indexes,
        str(catalog.note_indexes),
    )
    admin_id = catalog.user_ids["admin"]
    alice_id = catalog.user_ids["alice"]

    with AppRunner(service_app("notes_api"), host="127.0.0.1", port=port) as runner:
        base = runner.url()

        r = http_get(f"{base}/health")
        check("health 200", r.status == 200, str(r.status))

        # ── Categories + seeded counts ──
        r = http_get(f"{base}/api/categories/")
        cats = objs(r.expect_list(200))
        check("5 categories", len(cats) == 5, r.body[:200])
        work = _category(base, "Work")
        work_id = field(work, "id", int)
        check("Work note_count = 2", field(work, "note_count", int) == 2, str(work))

        # ── Search ──
        r = http_get(f"{base}/api/notes/search?q=CI+pipeline")
        check("search 200", r.status == 200, str(r.status))
        check(
            "search returns exactly the matching note",
            r.status == 200
            and [field(n, "title", str) for n in objs(r.expect_list(200))]
            == ["Set up CI pipeline"],
            r.body[:200],
        )
        r = http_get(f"{base}/api/notes/search?q=pipeline+-GitHub")
        check(
            "websearch syntax: an excluded word removes the note",
            r.status == 200 and r.expect_list(200) == [],
            r.body[:200],
        )
        r = http_get(f"{base}/api/notes/search?q=x")
        check(
            "one-letter search refused with errors.q",
            _refuses_field(r, "q"),
            r.body[:200],
        )
        r = http_get(f"{base}/api/notes/search?q=" + "a" * 201)
        check(
            "a search past 200 characters refused with errors.q",
            _refuses_field(r, "q"),
            r.body[:200],
        )

        # ── Listing ──
        r = http_get(f"{base}/api/notes/")
        results = objs(r.expect(200), "results")
        check("10 seeded notes, cursor-paginated", len(results) == 10, r.body[:200])
        admin_notes = [
            field(n, "id", int)
            for n in results
            if field(n, "author_id", int) == admin_id
        ]
        alice_notes = [
            field(n, "id", int)
            for n in results
            if field(n, "author_id", int) == alice_id
        ]
        check("notes authored by platform users", len(admin_notes) == 5, str(results))
        check("alice authored seeded notes", len(alice_notes) > 0, str(results))

        # ── Registration ──
        name = f"writer_{int(time.time()) % 100000}"
        s = Session(base)
        r = s.post("/auth/register", body={"username": name, "password": SEED_PASSWORD})
        check("register 201", r.status == 201, r.body[:200])
        registered = r.expect(201)
        user_id = field(registered, "id", int)
        check("register names the account", field(registered, "username", str) == name)

        r = Session(base).post(
            "/auth/register", body={"username": name, "password": SEED_PASSWORD}
        )
        check("duplicate username 409", r.status == 409, str(r.status))

        weak = f"weak_{name}"
        r = Session(base).post(
            "/auth/register", body={"username": weak, "password": "password123"}
        )
        check(
            "weak password refused with errors.password",
            _refuses_field(r, "password"),
            r.body[:200],
        )
        r = Session(base).post(
            "/auth/login", body={"username": weak, "password": "password123"}
        )
        check("refused registration left no account", r.status == 401, str(r.status))

        r = Session(base).post("/auth/register", body={"password": SEED_PASSWORD})
        check(
            "registration without a username refused with errors.username",
            _refuses_field(r, "username"),
            r.body[:200],
        )

        r = Session(base).post("/auth/login", body={"username": name, "password": "x"})
        check("bad login 401", r.status == 401, str(r.status))

        # ── Notes CRUD ──
        r = s.post(
            "/api/notes/",
            body={"title": "E2E note", "body": "by test", "category_id": work_id},
        )
        check("create note 201", r.status == 201, r.body[:200])
        note = r.expect(201)
        note_id = field(note, "id", int)
        check(
            "note's author is the session's account",
            field(note, "author_id", int) == user_id,
        )

        count = field(_category(base, "Work"), "note_count", int)
        check("note_count incremented", count == 3, str(count))

        r = http_get(f"{base}/api/notes/{note_id}")
        check(
            "get note",
            r.status == 200 and field(r.expect(200), "title", str) == "E2E note",
        )
        check("missing note 404", http_get(f"{base}/api/notes/99999").status == 404)

        r = Session(base).post(
            "/api/notes/", body={"title": "anon", "category_id": work_id}
        )
        check("anonymous create 401", r.status == 401, str(r.status))
        r = s.post("/api/notes/", body={"category_id": work_id})
        check(
            "missing title refused with errors.title",
            _refuses_field(r, "title"),
            r.body[:200],
        )
        # The route is guarded, so the caller is decided before the body is
        # read: the native pre-pass runs before the middleware that sets
        # request.user and would answer an anonymous caller 400, not 401.
        # A guarded route's body is therefore validated in Python after the
        # guard admits the caller — the response passed through the chain
        # (TimingMiddleware stamps every response that does).
        check(
            "a guarded body is validated after the guard admits the caller",
            "x-response-time" in r.headers,
            str(r.headers),
        )
        r = Session(base).post("/api/notes/", body={"category_id": work_id})
        check(
            "an anonymous caller with a malformed body is refused 401, not 400",
            r.status == 401,
            str(r.status),
        )
        r = s.post(
            "/api/notes/",
            body=f"title=From+a+form&category_id={work_id}",
            content_type="application/x-www-form-urlencoded",
        )
        check(
            "the same body model reads a form post",
            r.status == 201 and field(r.expect(201), "title", str) == "From a form",
            r.body[:200],
        )
        form_note_id = field(r.expect(201), "id", int)
        r = s.delete(f"/api/notes/{form_note_id}")
        check("the form-posted note deletes", r.status == 200, str(r.status))
        spec = http_get(f"{base}/openapi.json").expect(200)
        note_body = obj(spec, "paths./api/notes/.post.requestBody")
        check(
            "OpenAPI documents the declared body",
            obj(note_body, "content.application/json.schema")
            == {"$ref": "#/components/schemas/NoteIn"}
            and "title" in obj(spec, "components.schemas.NoteIn.properties"),
            str(note_body),
        )
        r = s.post("/api/notes/", body={"title": "t", "category_id": "work"})
        check("non-integer category 400", r.status == 400, r.body[:200])
        r = s.post("/api/notes/", body={"title": "t", "category_id": 99999})
        check("unknown category 404", r.status == 404, str(r.status))

        r = s.delete(f"/api/notes/{note_id}")
        check(
            "author deletes own note",
            r.status == 200 and field(r.expect(200), "deleted", bool),
        )
        count = field(_category(base, "Work"), "note_count", int)
        check("note_count decremented", count == 2, str(count))
        r = s.delete(f"/api/notes/{note_id}")
        check("re-delete 404", r.status == 404, str(r.status))

        # ── RBAC: only the author or a moderator deletes ──
        alice = _signed_in(base, "alice", SEED_PASSWORD)
        r = alice.delete(f"/api/notes/{admin_notes[0]}")
        check("writer cannot delete another's note", r.status == 404, str(r.status))
        check(
            "the note is still there",
            http_get(f"{base}/api/notes/{admin_notes[0]}").status == 200,
        )
        r = alice.delete(f"/api/notes/{alice_notes[0]}")
        check("writer deletes own seeded note", r.status == 200, str(r.status))
        morgan = _signed_in(base, "morgan", SEED_PASSWORD)
        r = morgan.delete(f"/api/notes/{admin_notes[0]}")
        check("moderator deletes another's note", r.status == 200, r.body[:200])
        check(
            "the moderated note is gone",
            http_get(f"{base}/api/notes/{admin_notes[0]}").status == 404,
        )

        # ── Password change: one verb, other sessions end ──
        other = _signed_in(base, name, SEED_PASSWORD)
        r = s.post(
            "/auth/password",
            body={"current_password": "wrong", "new_password": NEW_PASSWORD},
        )
        check("wrong current password 400", r.status == 400, str(r.status))
        r = s.post(
            "/auth/password",
            body={"current_password": SEED_PASSWORD, "new_password": "password123"},
        )
        check(
            "weak new password refused with errors.password",
            _refuses_field(r, "password"),
            r.body[:200],
        )
        r = s.post(
            "/auth/password",
            body={"current_password": SEED_PASSWORD, "new_password": NEW_PASSWORD},
        )
        check("password change 200", r.status == 200, r.body[:200])
        r = s.post(
            "/api/notes/", body={"title": "after change", "category_id": work_id}
        )
        check("the changing session is kept", r.status == 201, str(r.status))
        r = other.post("/api/notes/", body={"title": "stale", "category_id": work_id})
        check("the account's other session ended", r.status == 401, str(r.status))
        r = Session(base).post(
            "/auth/login", body={"username": name, "password": SEED_PASSWORD}
        )
        check("old password no longer logs in", r.status == 401, str(r.status))
        _signed_in(base, name, NEW_PASSWORD)
        r = Session(base).post(
            "/auth/password",
            body={"current_password": NEW_PASSWORD, "new_password": SEED_PASSWORD},
        )
        check("anonymous password change 401", r.status == 401, str(r.status))

        r = s.post("/auth/logout")
        check("logout 200", r.status == 200, str(r.status))
        r = s.post("/api/notes/", body={"title": "gone", "category_id": work_id})
        check("logged-out session is anonymous", r.status == 401, str(r.status))

        # ── Admin + docs ──
        r = http_get(f"{base}/admin/login/")
        check("admin login page", r.status == 200 and "username" in r.body)
        admin = Session(base)
        admin.post(
            "/admin/login/",
            body=f"username=admin&password={ADMIN_PASSWORD}",
            content_type="application/x-www-form-urlencoded",
        )
        r = admin.get("/admin/")
        check(
            "platform admin reaches the panel listing notes",
            r.status == 200 and "note" in r.body.lower(),
            f"{r.status} {r.body[:200]}",
        )
        r = http_get(f"{base}/openapi.json")
        check("OpenAPI spec lists the notes API", "/api/notes/" in r.body)

    return finish()


if __name__ == "__main__":
    run_main(main)
