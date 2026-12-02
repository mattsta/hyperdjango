#!/usr/bin/env python3
# hyper-test: e2e
"""One-time acknowledge / resolve links end to end, on the native server (B9).

The links are minted in this process — as the server mints them into a
page's message (``paging.LINK_PURPOSE``), with the run's one ``SECRET_KEY``
both processes derive the signing key from — and followed over the wire with
no session:

* GET shows what the link will do and spends nothing (twice is still live);
* POST without the page's CSRF token is refused; with it, the incident is
  acknowledged as the person the link was sent to (``actor_via`` ``link``);
* the same link again is 410 (used); a forged one 404; an expired one 410;
* a resolve link resolves; an acknowledge link for an incident already past
  acknowledged is 409;
* a link for someone who is no longer an active member does nothing (403);
* the spend and the action are one transaction: an action refused (409)
  leaves the link live.

Usage:
    uv run hyper-test e2e_hyperpager_links
"""

import asyncio
import os
import re
import sys
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import (  # noqa: E402
    SEED_PASSWORD,
    TEST_PORTS,
    AppRunner,
    HyperSetupError,
    Session,
    hyper_setup,
    service_app,
    service_seed,
)

from hyperdjango.audit import EntityRef  # noqa: E402
from hyperdjango.clock import utc_now  # noqa: E402
from hyperdjango.database import Database, set_db  # noqa: E402
from hyperdjango.onetime import mint  # noqa: E402
from hyperdjango.orgs import org_context  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.reads import field, obj, objs  # noqa: E402
from services.hyperpager.paging import LINK_PURPOSE  # noqa: E402

PORT = TEST_PORTS["hyperpager_links"]
APP = service_app("hyperpager")
SEED = service_seed("hyperpager")

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

IN_ACME = {"x-org-id": "acme"}
_CSRF = re.compile(r'name="_csrf_token" value="([^"]+)"')
LOOP = asyncio.new_event_loop()


def setup_database() -> bool:
    env = dict(os.environ)
    env["HYPER_DATABASE_URL"] = DB_URL
    try:
        hyper_setup(APP, seed=SEED, drop=True, env=env)
    except HyperSetupError as exc:
        print(exc)
        return False
    return True


def login(base: str, username: str) -> Session | None:
    client = Session(base)
    client.get("/login")
    resp = client.post("/login", {"username": username, "password": SEED_PASSWORD})
    if not check(f"{username} signs in", resp.status == 200, resp.body[:200]):
        return None
    return client


def link(
    db: Database, org_id: int, incident_id: int, user_id: int, action: str, at=None
) -> str:
    async def go() -> str:
        with org_context(org_id):
            return await mint(
                LINK_PURPOSE,
                EntityRef("incident", incident_id),
                user_id=user_id,
                action=action,
                at=at,
                db=db,
            )

    return LOOP.run_until_complete(go())


def follow(base: str, token: str):
    """Open the link and submit its form, as a browser with no session."""
    browser = Session(base)
    shown = browser.get(f"/l/{token}")
    found = _CSRF.search(shown.body)
    if found is None:
        return shown, None
    return shown, browser.submit_form(f"/l/{token}", {"_csrf_token": found.group(1)})


def tour(base: str, db: Database) -> None:
    lead = login(base, "maya")
    ines = login(base, "ines")
    if lead is None or ines is None:
        return
    me = obj(lead.get("/api/me", IN_ACME).expect(200))
    org_id = field(me, "org_id", int)
    ines_id = field(ines.get("/api/me", IN_ACME).expect(200), "id", int)
    services = objs(lead.get("/api/services", IN_ACME).expect(200), "results")
    payments = field(services[0], "id", int)
    key = field(
        lead.post(
            f"/api/services/{payments}/keys", {"name": "links"}, headers=IN_ACME
        ).expect(201),
        "key",
        str,
    )

    def incident(dedup: str) -> int:
        Session(base).post(
            "/v2/enqueue",
            {
                "routing_key": key,
                "event_action": "trigger",
                "dedup_key": dedup,
                "payload": {"summary": dedup, "source": "probe", "severity": "error"},
            },
        ).expect(202)
        listed = objs(lead.get("/api/incidents", IN_ACME).expect(200), "results")
        return next(
            field(i, "id", int) for i in listed if field(i, "title", str) == dedup
        )

    def detail(incident_id: int):
        return obj(lead.get(f"/api/incidents/{incident_id}", IN_ACME).expect(200))

    print("\n── Acknowledge by link ──")
    first = incident("disk-full")
    ack = link(db, org_id, first, ines_id, "ack")
    shown = Session(base).get(f"/l/{ack}")
    again = Session(base).get(f"/l/{ack}")
    check(
        "the page is made for a phone (row D5): the title, urgency, service, "
        "alert count and state, and one full-width button",
        shown.status == 200
        and "high urgency" in shown.body
        and "alert(s)" in shown.body
        and "btn-tap" in shown.body
        and 'name="viewport"' in shown.body,
        shown.body[:500],
    )
    check(
        "GET shows what it will do, and spends nothing",
        shown.status == 200
        and "Acknowledge" in shown.body
        and again.status == 200
        and field(detail(first), "state", str) == "triggered",
        f"{shown.status} {again.status}",
    )
    bare = Session(base).submit_form(f"/l/{ack}", {})
    check(
        "POST without the page's CSRF token is refused",
        bare.status == 403 and field(detail(first), "state", str) == "triggered",
        f"{bare.status}",
    )
    _shown, done = follow(base, ack)
    moved = detail(first)
    last = objs(moved, "transitions")[-1]
    check(
        "with it: acknowledged, as ines, through the link",
        done is not None
        and done.status == 200
        and field(moved, "state", str) == "acknowledged"
        and field(last, "actor_id", int) == ines_id
        and field(last, "actor_via", str) == "link",
        f"{None if done is None else done.status} {moved}",
    )
    _shown, replay = follow(base, ack)
    replay_get = Session(base).get(f"/l/{ack}")
    check(
        "the same link again: 410",
        replay_get.status == 410 and (replay is None or replay.status == 410),
        f"{replay_get.status}",
    )
    forged = Session(base).get(f"/l/{ack[:-3]}xyz")
    check("a forged link: 404", forged.status == 404, f"{forged.status}")
    old = link(
        db, org_id, first, ines_id, "resolve", at=utc_now() - timedelta(hours=25)
    )
    check("an expired link: 410", Session(base).get(f"/l/{old}").status == 410)

    print("\n── Resolve, and links that no longer apply ──")
    late_ack = link(db, org_id, first, ines_id, "ack")
    _shown, conflict = follow(base, late_ack)
    check(
        "an acknowledge link for an incident already acknowledged: 409",
        conflict is not None and conflict.status == 409,
        f"{None if conflict is None else conflict.status}",
    )
    check(
        "…and the refused action spent nothing: the link is still live (B18)",
        Session(base).get(f"/l/{late_ack}").status == 200,
    )
    fix = link(db, org_id, first, ines_id, "resolve")
    _shown, resolved = follow(base, fix)
    check(
        "a resolve link resolves it",
        resolved is not None
        and resolved.status == 200
        and field(detail(first), "state", str) == "resolved",
    )
    second = incident("cpu-hot")
    gone = link(db, org_id, second, ines_id, "ack")
    lead.post(f"/api/orgs/acme/members/{ines_id}/suspend", {}).expect(200)
    _shown, stranger = follow(base, gone)
    check(
        "a link for someone no longer an active member does nothing: 403",
        stranger is not None
        and stranger.status == 403
        and field(detail(second), "state", str) == "triggered",
        f"{None if stranger is None else stranger.status}",
    )
    lead.post(f"/api/orgs/acme/members/{ines_id}/unsuspend", {}).expect(200)


def main() -> bool:
    print("=" * 64)
    print("hyperpager — one-time links")
    print("=" * 64)
    if not check("database set up and seeded", setup_database()):
        return finish()
    db = Database(DB_URL, max_size=2)
    LOOP.run_until_complete(db.connect())
    set_db(db)
    with AppRunner(
        APP, port=PORT, readiness_path="/health", env={"HYPER_EMAIL_BACKEND": "memory"}
    ) as runner:
        tour(runner.url(), db)
    return finish()


if __name__ == "__main__":
    run_main(main)
