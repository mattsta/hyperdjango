#!/usr/bin/env python3
# hyper-test: e2e
"""The hyperpager service skeleton end to end, on the native server.

What this proves about the skeleton every later row builds on:

* it sets up and seeds from its models alone and serves its health probe;
* the pages are behind sign-in, and a browser signs in through the rendered
  form — the CSRF token travels as the form field, nothing script-added;
* the seeded team is real: Tom (joined by invitation) and Ines (added by the
  operator) act inside Acme under its team plan with the role they were given.
  Every seeded account's ACTIVE organization is its personal one, so acting in
  Acme is a claim (``x-org-id``) the resolver verifies — and the roles reported
  are the claimed organization's, not the session's;
* a stranger who registers acts in a personal organization of their own and is
  refused a claim on Acme;
* an organization key authenticates a machine caller and pins it to the
  organization that minted it, whatever header it sends;
* an anonymous API call is the unified 401, and the OpenAPI document names the
  service's routes.

Each phase states its own precondition and stops the tour when it fails, so a
failure names the phase that broke instead of cascading as noise.

Usage:
    uv run hyper-test e2e_hyperpager
"""

import os
import re
import sys
from dataclasses import dataclass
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
from hyperdjango.testkit.reads import field, obj, strs  # noqa: E402

PORT = TEST_PORTS["hyperpager"]
APP = service_app("hyperpager")
SEED = service_seed("hyperpager")

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

STRANGER = "quinn"
STRANGER_PASSWORD = "hyperpager-e2e-stranger-password"
ACME = "acme"

_CSRF_FIELD = re.compile(r'name="_csrf_token" value="([^"]+)"')


@dataclass(frozen=True, slots=True)
class Tour:
    """What one phase hands the next."""

    base: str
    acme_id: int


def setup_database() -> bool:
    env = dict(os.environ)
    env["HYPER_DATABASE_URL"] = DB_URL
    try:
        hyper_setup(APP, seed=SEED, drop=True, env=env)
    except HyperSetupError as exc:
        print(exc)
        return False
    return True


def json_login(base: str, username: str, password: str) -> Session | None:
    """A session signed in through the JSON login, or None when it was not."""
    client = Session(base)
    client.get("/login")
    resp = client.post("/login", {"username": username, "password": password})
    signed_in = check(
        f"{username} signs in through the JSON login",
        resp.status == 200,
        f"{resp.status} {resp.body[:200]}",
    )
    if not signed_in:
        return None
    check(
        f"…and the login names {username}",
        field(resp.expect(200), "username", str) == username,
    )
    return client


def phase_anonymous(base: str) -> bool:
    anon = Session(base)
    health = anon.get("/health")
    check("the health probe answers", health.status == 200, str(health.status))
    ready = anon.get("/ready")
    ready_checks = obj(ready.expect(200), "checks")
    check(
        "readiness reports each job queue and its two halves by name",
        # Readiness names hold dots: compared as keys, not field() paths.
        {
            f"{queue}{half}": "ok"
            for queue in (
                "hyperpager.messages",
                "hyperpager.maintenance",
                "hyperpager.outbound",
            )
            for half in ("", ".workers", ".housekeeping")
        }.items()
        <= ready_checks.items(),
        ready.body[:300],
    )
    home = anon.get("/")
    check(
        "the dashboard sends an anonymous browser to the login page",
        home.status in (302, 303)
        and home.headers.get("location", "").startswith("/login"),
        f"{home.status} {home.headers}",
    )
    me = anon.get("/api/me")
    return check(
        "an anonymous API call is the unified 401", is_unified(me, 401), me.body[:200]
    )


def phase_browser(base: str) -> bool:
    browser = Session(base)
    page = browser.get("/login")
    token = _CSRF_FIELD.search(page.body)
    if not check(
        "the login page renders a form carrying its CSRF token",
        page.status == 200 and token is not None,
        f"{page.status} {page.body[:200]}",
    ):
        return False
    signed_in = browser.submit_form(
        "/login",
        {"username": "maya", "password": SEED_PASSWORD, "_csrf_token": token.group(1)},
    )
    if not check(
        "the form sign-in redirects home",
        signed_in.status == 303 and signed_in.headers.get("location", "") == "/",
        f"{signed_in.status} {signed_in.headers}",
    ):
        return False
    dashboard = browser.get("/")
    return check(
        "the dashboard lists the organizations the lead belongs to",
        dashboard.status == 200 and "Acme Operations" in dashboard.body,
        f"{dashboard.status} {dashboard.body[:300]}",
    )


def phase_members(base: str) -> int | None:
    """Tom and Ines act in Acme by claim; returns Acme's id as they saw it."""
    seen: set[int] = set()
    for username in ("tom", "ines"):
        member = json_login(base, username, SEED_PASSWORD)
        if member is None:
            return None
        own = member.get("/api/me")
        own_body = own.expect(200)
        scoped = member.get("/api/me", {"x-org-id": ACME})
        body = scoped.expect(200)
        acme_id = field(body, "org_id", int)
        check(
            f"{username}'s session acts in a personal organization, not Acme",
            field(own_body, "org_id", int) != acme_id
            and "owner" in strs(own_body, "org_roles"),
            own.body[:200],
        )
        check(
            f"{username} claims Acme and acts there under the team plan as a member",
            field(body, "plan", str) == "team"
            and strs(body, "org_roles") == ["member"],
            scoped.body[:200],
        )
        seen.add(acme_id)
    if not check("both members resolved the same Acme", len(seen) == 1, str(seen)):
        return None
    return seen.pop()


def phase_stranger(tour: Tour) -> None:
    stranger = Session(tour.base)
    stranger.get("/register")
    created = stranger.post(
        "/register", {"username": STRANGER, "password": STRANGER_PASSWORD}
    )
    if not check(
        "a stranger registers through the JSON register",
        created.status == 201,
        f"{created.status} {created.body[:200]}",
    ):
        return
    own = stranger.get("/api/me")
    check(
        "…and acts in a personal organization of their own",
        field(own.expect(200), "org_id", int) != tour.acme_id,
        own.body[:200],
    )
    claim = stranger.get("/api/me", {"x-org-id": ACME})
    check(
        "…and is refused a claim on Acme",
        is_unified(claim, 403),
        f"{claim.status} {claim.body[:200]}",
    )


def phase_keys(tour: Tour) -> None:
    lead = json_login(tour.base, "maya", SEED_PASSWORD)
    if lead is None:
        return
    minted = lead.post(
        f"/api/orgs/{ACME}/keys", {"name": "alertmanager", "scopes": "*"}
    )
    if not check(
        "the lead mints an Acme key",
        minted.status == 201,
        f"{minted.status} {minted.body[:200]}",
    ):
        return
    raw_key = field(minted.expect(201), "key", str)
    machine = Session(tour.base)
    bearer = {"authorization": f"Bearer {raw_key}"}
    who = machine.get("/api/me", bearer)
    check(
        "the key authenticates and acts in Acme",
        field(who.expect(200), "org_id", int) == tour.acme_id,
        who.body[:200],
    )
    moved = machine.get("/api/me", {**bearer, "x-org-id": STRANGER})
    check(
        "a header cannot move the key to another organization",
        field(moved.expect(200), "org_id", int) == tour.acme_id,
        moved.body[:200],
    )


def phase_docs(base: str) -> None:
    spec = Session(base).get("/openapi.json")
    paths = obj(spec.expect(200), "paths")
    check(
        "the OpenAPI document names the service's routes",
        "/api/me" in paths,
        str(sorted(paths)[:20]),
    )


def tour(base: str) -> None:
    if not phase_anonymous(base) or not phase_browser(base):
        return
    acme_id = phase_members(base)
    if acme_id is None:
        return
    state = Tour(base=base, acme_id=acme_id)
    phase_stranger(state)
    phase_keys(state)
    phase_docs(base)


def main() -> bool:
    print("=" * 64)
    print("hyperpager — the service skeleton")
    print("=" * 64)
    if not check("database set up and seeded", setup_database()):
        return finish()
    with AppRunner(APP, port=PORT, readiness_path="/health") as runner:
        tour(runner.url())
    return finish()


if __name__ == "__main__":
    run_main(main)
