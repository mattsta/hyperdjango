"""Deployment service end to end: the production reference, on the platform's identity.

The service used to keep its own ``deploy_users`` table with a password column,
verify passwords itself in a hand-written login handler and declare a
``SessionPrincipal`` for that table — a second identity authority beside
``hyper_users``, and one whose sessions carried no RBAC grants. Its accounts are
now platform users and its account endpoints the platform's
(``mount_account_routes``: login, logout, password; registration off, the
operator provisions accounts).

What this proves, by outcome: the schema holds no service user table and no
password column outside ``hyper_users``; the seeded accounts are ``hyper_users``
rows with the platform's argon2id hash; health and readiness answer; items list
with a cursor; creating one needs a session and a valid body (401 / 400);
archiving needs the RBAC ``staff`` role — the admin's session archives, the
plain operator's gets 403; there is no open registration; a wrong current
password is the platform's 400 naming ``current_password``; a wrong password
does not sign in and an empty body is the unified 400; logout ends the session.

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
from hyperdjango.testkit.reads import field, obj, objs


@dataclass(frozen=True, slots=True)
class Catalog:
    """What the schema the service was set up in actually holds."""

    own_user_table: bool
    password_tables: tuple[str, ...]
    hashes: dict[str, str]


async def _read_catalog() -> Catalog:
    db = Database(isolated_database_url())
    await db.connect()
    try:
        # to_regclass resolves in the connection's search_path — this file's schema.
        own = await db.query_val("SELECT to_regclass('deploy_users') IS NOT NULL")
        password_tables = await db.query(
            "SELECT table_name AS name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND column_name = 'password_hash' "
            "ORDER BY 1"
        )
        users = await db.query(
            "SELECT username, password_hash FROM hyper_users "
            "WHERE username IN ('admin', 'operator')"
        )
    finally:
        await db.disconnect()
    return Catalog(
        own_user_table=bool(own),
        password_tables=tuple(row["name"] for row in password_tables),
        hashes={row["username"]: str(row["password_hash"]) for row in users},
    )


def _signed_in(base: str, username: str, password: str) -> Session:
    session = Session(base)
    r = session.post("/auth/login", body={"username": username, "password": password})
    check(f"{username} logs in", r.status == 200, f"{r.status} {r.body[:200]}")
    return session


def main() -> bool:
    port = TEST_PORTS["deployment"]
    hyper_setup(service_app("deployment"), seed=service_seed("deployment"))

    # ── One identity authority ──
    catalog = asyncio.run(_read_catalog())
    check("no deploy_users table exists", not catalog.own_user_table)
    check(
        "no password column outside hyper_users",
        catalog.password_tables == ("hyper_users",),
        str(catalog.password_tables),
    )
    check(
        "the seeded accounts are hyper_users rows",
        set(catalog.hashes) == {"admin", "operator"},
        str(sorted(catalog.hashes)),
    )
    check(
        "their passwords are the platform's argon2id hashes",
        all(h.startswith("$argon2id$") for h in catalog.hashes.values()),
    )

    with AppRunner(
        service_app("deployment"),
        host="127.0.0.1",
        port=port,
        readiness_path="/health",
    ) as runner:
        base = runner.url()

        # ── Health probes ──
        r = http_get(f"{base}/health")
        check("liveness probe 200", r.status == 200, str(r.status))
        check(
            "health status ok",
            r.status == 200 and field(r.expect(200), "status", str) == "ok",
        )
        r = http_get(f"{base}/ready")
        check("readiness probe 200", r.status == 200, str(r.status))
        check(
            "ready reports its checks",
            r.status == 200
            and field(r.expect(200), "status", str) == "ok"
            and field(r.expect(200), "checks.database", str) == "ok",
            r.body[:200],
        )

        # ── Items, cursor-paginated ──
        r = http_get(f"{base}/api/items/")
        check("list items 200", r.status == 200, str(r.status))
        results = objs(r.expect(200), "results")
        check("seeded items listed", len(results) == 10, str(len(results)))
        check(
            "every item carries id, name and an active state",
            len(results) == 10
            and all(
                field(row, "id", int) > 0
                and field(row, "name", str) != ""
                and field(row, "state", str) == "active"
                for row in results
            ),
        )

        # ── Creating needs a session and a valid body ──
        r = http_post(f"{base}/api/items/", body={"name": "anonymous"})
        check("create without a session 401", r.status == 401, str(r.status))

        operator = _signed_in(base, "operator", SEED_PASSWORD)
        name = f"E2E Item {time.time_ns()}"
        r = operator.post("/api/items/", body={"name": name})
        check("create item 201", r.status == 201, r.body[:200])
        created = r.expect(201)
        item_id = field(created, "id", int)
        check("the created item echoes its name", field(created, "name", str) == name)
        r = operator.post("/api/items/", body={"name": ""})
        check(
            "an empty name is the unified 400 naming the field",
            is_unified(r, 400) and "name" in obj(r.object(), "errors"),
            r.body[:200],
        )

        # ── Operator actions need the RBAC staff role ──
        r = operator.post(f"/api/items/{item_id}/archive")
        check("a plain account's session cannot archive (403)", r.status == 403)
        admin = _signed_in(base, "admin", ADMIN_PASSWORD)
        r = admin.post(f"/api/items/{item_id}/archive")
        check(
            "the staff role archives",
            r.status == 200
            and field(r.expect(200), "id", int) == item_id
            and field(r.expect(200), "state", str) == "archived",
            r.body[:200],
        )
        r = admin.post("/api/items/999999/archive")
        check("archiving a missing item 404", r.status == 404, str(r.status))

        # ── Accounts are the platform's; no open registration ──
        r = http_post(
            f"{base}/auth/register",
            body={"username": "walk-in", "password": SEED_PASSWORD},
        )
        check("there is no open registration", r.status in (404, 405), str(r.status))
        r = operator.post(
            "/auth/password",
            body={"current_password": "wrong", "new_password": "quartz-lantern-83"},
        )
        check(
            "a wrong current password is the 400 naming current_password",
            is_unified(r, 400) and "current_password" in obj(r.object(), "errors"),
            r.body[:200],
        )
        r = http_post(
            f"{base}/auth/login", body={"username": "admin", "password": "wrong"}
        )
        check("a wrong password does not sign in (401)", r.status == 401)
        r = http_post(f"{base}/auth/login", body={})
        check("an empty login body is the unified 400", is_unified(r, 400))

        r = operator.post("/auth/logout")
        check("logout 200", r.status == 200, str(r.status))
        r = operator.post("/api/items/", body={"name": "after logout"})
        check("the logged-out session is anonymous", r.status == 401, str(r.status))

    return finish()


if __name__ == "__main__":
    run_main(main)
