#!/usr/bin/env python3
# hyper-test: e2e
"""HyperTicket's ticket-opening API (``POST /api/tickets``, HyperPager row
C14's other end).

Against the running helpdesk, as Acme's owner and an organization key:

* a key without ``hyperticket.tickets.write`` is refused (403); a back-link
  that is not http(s) is a 400; a ticket type the organization lacks is a
  400;
* a key with the scope opens a ticket for an external reference (201): an
  API ticket of the incident type, its back-link at the end of its
  description, listed by ``GET /api/tickets``;
* the same reference again answers the same ticket (200, ``created``
  false) — a retried create opens no second ticket;
* another organization's key reaches none of it (its own reference space).

Usage:
    uv run hyper-test e2e_hyperticket_api
"""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import (  # noqa: E402
    SEED_PASSWORD,
    TEST_PORTS,
    AppRunner,
    HyperSetupError,
    Session,
    hyper_setup,
    is_unified,
)

from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.reads import field, obj, objs  # noqa: E402

PORT = TEST_PORTS["hyperticket_api"]
APP = "services.hyperticket.app:app"
SEED = "services.hyperticket.seed:run"

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

BACK_LINK = "https://pager.example/api/incidents/7"
OPEN = {
    "title": "db-1 is down",
    "description": "Opened from HyperPager incident #7.",
    "external_ref": "hyperpager:acme:incident:7",
    "external_url": BACK_LINK,
}


def owner_session(base: str, email: str, org: str) -> Session:
    session = Session(base)
    session.get("/auth/agent/login")
    csrf = session.cookie_jar.get("csrftoken", "")
    session.post(
        "/auth/agent/login",
        body=f"email={email}&password={SEED_PASSWORD}&org_slug={org}&_csrf_token={csrf}",
        content_type="application/x-www-form-urlencoded",
    )
    return session


def mint(session: Session, org: str, name: str, scopes: str) -> dict[str, str]:
    key = field(
        obj(
            session.post(
                f"/api/orgs/{org}/keys",
                {"name": name, "scopes": scopes},
            ).expect(201)
        ),
        "key",
        str,
    )
    return {"authorization": f"Bearer {key}"}


def tour(base: str) -> None:
    owner = owner_session(base, "admin@acme.com", "acme")
    writer = mint(owner, "acme", "writer", "hyperticket.tickets.write")
    reader = mint(owner, "acme", "reader", "hyperticket.tickets.read")
    machine = Session(base)
    check(
        "refused: a key without the scope (403), a back-link that is not http(s), "
        "a ticket type the organization lacks (400)",
        is_unified(machine.post("/api/tickets", OPEN, headers=reader), 403)
        and is_unified(
            machine.post(
                "/api/tickets",
                {**OPEN, "external_url": "javascript:alert(1)"},
                headers=writer,
            ),
            400,
        )
        and is_unified(
            machine.post(
                "/api/tickets", {**OPEN, "ticket_type": "nonesuch"}, headers=writer
            ),
            400,
        ),
    )
    opened = machine.post("/api/tickets", OPEN, headers=writer)
    first = obj(opened.expect(201))
    again = machine.post("/api/tickets", OPEN, headers=writer)
    listed = {
        field(t, "id", int): t
        for t in objs(owner.get("/api/tickets").expect(200), "tickets")
    }
    detail = owner.get(f"/tickets/{field(first, 'id', int)}")
    check(
        "opened for its reference (201), listed, its back-link in its "
        "description; the same reference again is the same ticket (200)",
        first["created"] is True
        and first["external_ref"] == OPEN["external_ref"]
        and field(first, "id", int) in listed
        and detail.status == 200
        and BACK_LINK in detail.body
        and again.status == 200
        and obj(again.expect(200))["id"] == first["id"]
        and obj(again.expect(200))["created"] is False,
        repr((first, again.body[:200])),
    )
    globex = owner_session(base, "admin@globex.com", "globex")
    other = mint(globex, "globex", "writer", "hyperticket.tickets.write")
    theirs = machine.post("/api/tickets", OPEN, headers=other)
    check(
        "another organization's key opens its own ticket for the same "
        "reference — never Acme's",
        theirs.status == 201
        and obj(theirs.expect(201))["id"] != first["id"]
        and obj(theirs.expect(201))["ticket_number"].startswith("GLOBEX-"),
        theirs.body[:300],
    )


def main() -> bool:
    print("=" * 64)
    print("hyperticket — the ticket-opening API")
    print("=" * 64)
    env = {
        "HYPER_DATABASE_URL": DB_URL,
        "HYPER_DEFAULT_FILE_STORAGE": "memory",
        "HYPER_EMAIL_BACKEND": "memory",
    }
    try:
        hyper_setup(APP, seed=SEED, drop=True, env={**os.environ, **env})
    except HyperSetupError as exc:
        print(exc)
        check("database set up and seeded", False, str(exc)[:500])
        return finish()
    with AppRunner(APP, port=PORT, readiness_path="/health", env=env) as runner:
        tour(runner.url())
    return finish()


if __name__ == "__main__":
    run_main(main)
