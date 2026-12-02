#!/usr/bin/env python3
# hyper-test: e2e
# hyper-test-databases: helpdesk
"""HyperPager opens HyperTicket tickets (plan row C14) — two services, two
databases, no shared table (D2): the pager calls the helpdesk's API.

* configuring the helpdesk is an admin's (a member's PUT is 403); an address
  with a path is a 400; the lead configures it with an organization key the
  helpdesk minted (high-urgency incidents open one on their own); the
  configuration is answered without its key;
* a critical event opens a high-urgency incident, which opens a ticket: the
  pager records it (the helpdesk's number, its page at the helpdesk), the
  helpdesk lists it under the incident's title, and the ticket's page
  carries the back-link to the incident;
* opening it again is the same call and the same ticket — one ticket per
  incident at both ends;
* a low-urgency incident opens no ticket on its own (no call was placed in
  its transaction); a responder's open that the helpdesk refuses (a wrong
  key) dies, and the next open — configured right — is a new call that gets
  its ticket (row C30);
* a stranger's organization reaches neither the configuration nor the
  incident's ticket (404).

Usage:
    uv run hyper-test e2e_hyperpager_ticketing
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
    service_app,
    service_seed,
)

from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.determinism import wait_until  # noqa: E402
from hyperdjango.testkit.reads import field, obj, objs  # noqa: E402
from hyperdjango.testkit.webhook_receiver import LOOPBACK_NETWORK  # noqa: E402

PAGER_PORT = TEST_PORTS["hyperpager_ticketing"]
HELPDESK_PORT = TEST_PORTS["hyperpager_ticketing_helpdesk"]
PAGER_APP = service_app("hyperpager")
PAGER_SEED = service_seed("hyperpager")
HELPDESK_APP = service_app("hyperticket")
HELPDESK_SEED = service_seed("hyperticket")

# env-boundary: suite-local database locators — the pager's, and the
# helpdesk's own (two services, two databases).
DB_URL = isolated_database_url()
HELPDESK_DB_URL = isolated_database_url(alias="helpdesk")

IN_ACME = {"x-org-id": "acme"}
PUBLIC = f"http://127.0.0.1:{PAGER_PORT}"
HELPDESK = f"http://127.0.0.1:{HELPDESK_PORT}"
# timing-window: the longest a ticket may take through the outbound queue;
# each wait ends at the first read that shows it.
TICKET_WAIT_SECONDS = 30.0


def pager_sign_in(base: str, username: str) -> Session:
    client = Session(base)
    client.get("/login")
    client.post("/login", {"username": username, "password": SEED_PASSWORD}).expect(200)
    return client


def helpdesk_owner(base: str) -> Session:
    session = Session(base)
    session.get("/auth/agent/login")
    csrf = session.cookie_jar.get("csrftoken", "")
    session.post(
        "/auth/agent/login",
        body=f"email=admin@acme.com&password={SEED_PASSWORD}&org_slug=acme"
        f"&_csrf_token={csrf}",
        content_type="application/x-www-form-urlencoded",
    )
    return session


def tour(pager: str, helpdesk: str) -> None:
    owner = helpdesk_owner(helpdesk)
    helpdesk_key = field(
        obj(
            owner.post(
                "/api/orgs/acme/keys",
                {"name": "hyperpager", "scopes": "hyperticket.tickets.write"},
            ).expect(201)
        ),
        "key",
        str,
    )
    lead = pager_sign_in(pager, "maya")
    member = pager_sign_in(pager, "tom")
    config = {
        "base_url": HELPDESK,
        "api_key": helpdesk_key,
        "auto_urgency": "high",
    }
    check(
        "configuring is an admin's; an address with a path is a 400",
        is_unified(member.put("/api/ticketing", config, headers=IN_ACME), 403)
        and is_unified(
            lead.put(
                "/api/ticketing",
                {**config, "base_url": f"{HELPDESK}/x"},
                headers=IN_ACME,
            ),
            400,
        ),
    )
    saved = obj(lead.put("/api/ticketing", config, headers=IN_ACME).expect(200))
    shown = obj(lead.get("/api/ticketing", IN_ACME).expect(200))
    check(
        "configured, and answered without its key",
        saved == shown
        and shown["base_url"] == HELPDESK
        and shown["auto_urgency"] == "high"
        and "api_key" not in shown
        and helpdesk_key not in str(shown),
        repr(shown),
    )

    services = objs(lead.get("/api/services", IN_ACME).expect(200), "results")
    service_id = field(services[0], "id", int)
    key = field(
        obj(
            lead.post(
                f"/api/services/{service_id}/keys", {"name": "tix"}, headers=IN_ACME
            ).expect(201)
        ),
        "key",
        str,
    )
    source = Session(pager)

    def send(dedup: str, severity: str) -> int:
        source.post(
            "/v2/enqueue",
            {
                "routing_key": key,
                "event_action": "trigger",
                "dedup_key": dedup,
                "payload": {
                    "summary": f"{dedup} is failing",
                    "source": "db-1",
                    "severity": severity,
                },
            },
        ).expect(202)
        return objs(
            lead.get(f"/api/alerts?dedup_key={dedup}", IN_ACME).expect(200), "results"
        )[0]["incident_id"]

    def ticket(incident_id: int) -> dict:
        return obj(
            lead.get(f"/api/incidents/{incident_id}/ticket", IN_ACME).expect(200)
        )

    high = send("tix-high", "critical")
    wait_until(
        lambda: ticket(high)["ticket"] is not None,
        TICKET_WAIT_SECONDS,
        desc="the high-urgency incident's ticket",
    )
    opened = ticket(high)["ticket"]
    listed = {
        field(t, "id", int): t
        for t in objs(owner.get("/api/tickets").expect(200), "tickets")
    }
    page = owner.get(f"/tickets/{opened['ticket_id']}")
    check(
        "a high-urgency incident opens its ticket: recorded here, listed at the "
        "helpdesk under its title, the back-link on the ticket's page",
        opened["ticket_number"].startswith("ACME-")
        and opened["ticket_url"] == f"{HELPDESK}/tickets/{opened['ticket_id']}"
        and listed[opened["ticket_id"]]["title"] == f"[#{high}] tix-high is failing"
        and f"{PUBLIC}/api/incidents/{high}" in page.body,
        repr((opened, listed.get(opened["ticket_id"]))),
    )
    again = obj(lead.post(f"/api/incidents/{high}/ticket", headers=IN_ACME).expect(202))
    after = ticket(high)
    count = sum(
        1
        for t in objs(owner.get("/api/tickets").expect(200), "tickets")
        if t["title"] == f"[#{high}] tix-high is failing"
    )
    check(
        "opening it again is the same call and the same ticket",
        len(after["calls"]) == 1
        and after["calls"][0]["id"] == again["call_id"]
        and after["ticket"] == opened
        and count == 1,
        repr((again, after["calls"])),
    )

    low = send("tix-low", "warning")
    before = ticket(low)
    # A helpdesk key that is refused: the open's call dies at once (401) —
    # then, configured right, the next open is a NEW call (row C30).
    lead.put(
        "/api/ticketing", {**config, "api_key": "not-the-key"}, headers=IN_ACME
    ).expect(200)
    first_open = obj(
        member.post(f"/api/incidents/{low}/ticket", headers=IN_ACME).expect(202)
    )
    wait_until(
        lambda: (
            ticket(low)["calls"] and ticket(low)["calls"][0]["state"] == "dead_lettered"
        ),
        TICKET_WAIT_SECONDS,
        desc="the refused call is dead",
    )
    lead.put("/api/ticketing", config, headers=IN_ACME).expect(200)
    retry = obj(
        member.post(f"/api/incidents/{low}/ticket", headers=IN_ACME).expect(202)
    )
    wait_until(
        lambda: ticket(low)["ticket"] is not None,
        TICKET_WAIT_SECONDS,
        desc="the responder's ticket",
    )
    check(
        "a low-urgency incident opens none on its own; a responder's open "
        "refused by the helpdesk dies, and the next open is a new call that "
        "gets its ticket",
        before["ticket"] is None
        and before["calls"] == []
        and retry["call_id"] != first_open["call_id"]
        and ticket(low)["ticket"]["ticket_number"].startswith("ACME-"),
        repr((before, first_open, retry)),
    )

    stranger = Session(pager)
    stranger.get("/register")
    stranger.post(
        "/register", {"username": "zed", "password": "tickets-of-strangers-7"}
    )
    check(
        "a stranger reaches neither the configuration nor the incident's ticket",
        is_unified(stranger.get("/api/ticketing"), 404)
        and is_unified(stranger.post(f"/api/incidents/{high}/ticket"), 404)
        and is_unified(stranger.get(f"/api/incidents/{high}/ticket"), 404),
    )


def main() -> bool:
    print("=" * 64)
    print("hyperpager — tickets in HyperTicket")
    print("=" * 64)
    pager_env = {"HYPER_DATABASE_URL": DB_URL}
    helpdesk_env = {
        "HYPER_DATABASE_URL": HELPDESK_DB_URL,
        "HYPER_DEFAULT_FILE_STORAGE": "memory",
        "HYPER_EMAIL_BACKEND": "memory",
    }
    try:
        hyper_setup(
            PAGER_APP, seed=PAGER_SEED, drop=True, env={**os.environ, **pager_env}
        )
        hyper_setup(
            HELPDESK_APP,
            seed=HELPDESK_SEED,
            drop=True,
            env={**os.environ, **helpdesk_env},
        )
    except HyperSetupError as exc:
        print(exc)
        check("databases set up and seeded", False, str(exc)[:500])
        return finish()
    with (
        AppRunner(
            HELPDESK_APP, port=HELPDESK_PORT, readiness_path="/health", env=helpdesk_env
        ) as helpdesk,
        AppRunner(
            PAGER_APP,
            port=PAGER_PORT,
            readiness_path="/health",
            env={
                **pager_env,
                "HYPERPAGER_PUBLIC_URL": PUBLIC,
                # The deployment's own ticketing pair: the helpdesk is on loopback.
                "HYPER_PAGER_TICKET_ALLOW_HTTP": "1",
                "HYPER_PAGER_TICKET_ALLOWED_PRIVATE_NETWORKS": LOOPBACK_NETWORK,
            },
        ) as pager,
    ):
        tour(pager.url(), helpdesk.url())
    return finish()


if __name__ == "__main__":
    run_main(main)
