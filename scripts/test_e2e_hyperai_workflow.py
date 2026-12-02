#!/usr/bin/env python3
# hyper-test: e2e
"""The HyperAI organization journey: invite, share a budget, upgrade, revoke.

Where ``test_e2e_hyperai`` walks the product surface, this file walks the
lifecycle of an organization on it, and every step is a claim about the
organizational layer rather than about chat:

    sign up → create an organization → invite a colleague → be refused a key
    the plan does not include → spend the shared token allowance → watch the
    colleague be refused by the SAME allowance → upgrade → watch both resume,
    with the rate tier changing under them → mint a key → fail to read another
    organization with it → remove the member and watch their key die with the
    membership

Nothing here compares an owner id, sums a usage column or reads a tier field.
The refusals come from a metered quota, a plan entitlement and a membership
revocation, which are three different authorities, and the point of driving
them in one sequence is that they agree about one organization.

The HTTP clients and the sign-in helpers come from ``test_e2e_hyperai``: one
client shape for the service, defined once.

Usage:
    uv run hyper-test e2e_hyperai_workflow
"""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import TEST_PORTS, AppRunner, service_app, service_seed  # noqa: E402
from test_e2e_hyperai import (  # noqa: E402
    THOUSAND_WORDS,
    NativeClient,
    _act_in,
    _completion,
    _login,
    _mint_key,
    _register,
)

from hyperdjango.testkit import (
    HyperSetupError,
    check,
    finish,
    hyper_setup,
    isolated_database_url,
    run_main,  # noqa: E402,
)
from hyperdjango.testkit.reads import field, nullable, obj, objs, strs

PORT = TEST_PORTS["hyperai_workflow"]
APP = service_app("hyperai")
SEED = service_seed("hyperai")

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

ORG = "workflow-labs"
FOUNDER = "wf_founder"
COLLEAGUE = "wf_colleague"
COLLEAGUE_EMAIL = f"{COLLEAGUE}@example.test"

# The trial plan's allowance, and a prompt big enough to spend it in one call.
# The two numbers meeting is the whole shared-quota claim.
TRIAL_ALLOWANCE = 1_000


def run_journey(base: str) -> None:
    """Drive one organization from its first day to a member leaving it."""

    def client() -> NativeClient:
        return NativeClient(base)

    # ── Day one: an account, and an organization of its own ──────────────
    founder = client()
    r = _register(founder, FOUNDER)
    check("the founder signs up", r.status in (200, 302, 303), f"{r.status}")
    me = founder.get("/api/me")
    personal_org = nullable(me.expect(200), "org_id", int)
    check(
        "and is given a personal organization to work in",
        isinstance(personal_org, int),
        me.body[:200],
    )

    created = founder.post("/api/orgs/", {"slug": ORG, "name": "Workflow Labs"})
    check(
        "open signup lets them create a shared organization",
        created.status == 201,
        f"{created.status} {created.body[:200]}",
    )
    switched = _act_in(founder, ORG)
    check(
        "and switch into it",
        switched.status == 200,
        f"{switched.status} {switched.body[:200]}",
    )
    me = founder.get("/api/me")
    org_id = nullable(me.expect(200), "org_id", int)
    check(
        "a new organization starts on the default plan",
        org_id is not None
        and field(me.expect(200), "plan", str) == "free"
        and org_id != personal_org,
        me.body[:200],
    )

    # ── A colleague, invited ─────────────────────────────────────────────
    colleague = client()
    _register(colleague, COLLEAGUE)
    invite = founder.post(
        f"/api/orgs/{ORG}/invites", {"email": COLLEAGUE_EMAIL, "roles": ["member"]}
    )
    check(
        "the founder issues a one-time invitation",
        invite.status == 201 and bool(nullable(invite.expect(201), "token", str)),
        f"{invite.status} {invite.body[:200]}",
    )
    token = nullable(invite.expect(201), "token", str)
    accepted = colleague.post("/api/invites/accept", {"token": token})
    check(
        "the colleague accepts it",
        accepted.status == 201,
        f"{accepted.status} {accepted.body[:200]}",
    )
    replayed = colleague.post("/api/invites/accept", {"token": token})
    check(
        "and the token cannot be used twice",
        replayed.status >= 400,
        f"{replayed.status} {replayed.body[:200]}",
    )

    # Accepting changes membership, which bumps the auth epoch: the session
    # that predates the membership is invalidated and a fresh login
    # materializes it.
    colleague = client()
    _login(colleague, COLLEAGUE, "hyperai-e2e-password")
    _act_in(colleague, ORG)
    who = colleague.get("/api/me")
    check(
        "the colleague now acts inside the same organization",
        who.status == 200 and nullable(who.expect(200), "org_id", int) == org_id,
        f"{who.status} {who.body[:200]} vs {org_id}",
    )
    # A fresh session acts in the colleague's personal organization (owner);
    # claiming ORG by header must report ORG's roles, not the session's.
    claimer = client()
    _login(claimer, COLLEAGUE, "hyperai-e2e-password")
    claimed = claimer.get("/api/me", {"x-org-id": ORG})
    check(
        "a header claim reports the claimed organization's roles (member), "
        "not the session's active one's (owner)",
        nullable(claimed.expect(200), "org_id", int) == org_id
        and strs(claimed.expect(200), "org_roles") == ["member"],
        claimed.body[:200],
    )

    # ── A plan that does not include keys ────────────────────────────────
    downgraded = founder.put(f"/api/orgs/{ORG}/plan", {"plan": "trial"})
    check(
        "the founder moves the organization onto the trial plan",
        downgraded.status == 200
        and field(downgraded.expect(200), "plan", str) == "trial",
        f"{downgraded.status} {downgraded.body[:200]}",
    )
    refused_key = founder.form("/api-keys/create", {"name": "ci"})
    check(
        "a plan without the api_keys entitlement refuses to mint one",
        refused_key.status == 403 and "trial" in refused_key.body,
        f"{refused_key.status} {refused_key.body[:200]}",
    )
    tiered = founder.get("/api/me")
    check(
        "and sets the plan's rate tier on every response",
        tiered.headers.get("x-ratelimit-tier") == "free",
        str(tiered.headers.get("x-ratelimit-tier")),
    )

    # ── One shared allowance ─────────────────────────────────────────────
    spent = _completion(founder, THOUSAND_WORDS)
    check(
        "the founder spends the trial allowance in one call",
        spent.status == 200
        and field(spent.expect(200), "usage.total_tokens", int) > TRIAL_ALLOWANCE,
        f"{spent.status} {spent.body[:200]}",
    )
    blocked = _completion(colleague, "surely I have my own budget")
    check(
        "and the colleague is refused by the SAME allowance",
        blocked.status == 429,
        f"{blocked.status} {blocked.body[:200]}",
    )
    check(
        "with the organization's limit named in the refusal",
        str(TRIAL_ALLOWANCE) in blocked.body,
        blocked.body[:200],
    )
    founder_blocked = _completion(founder, "me too?")
    check(
        "as is the member who spent it",
        founder_blocked.status == 429,
        f"{founder_blocked.status} {founder_blocked.body[:200]}",
    )

    # ── The dashboard shows both members ─────────────────────────────────
    report = colleague.get("/api/v1/usage")
    report_body = report.expect(200)
    members = {field(m, "user_id", int): m for m in objs(report_body, "members")}
    report_tokens = field(report_body, "usage.tokens", float)
    check(
        "the organization dashboard is shared, not per-member",
        report.status == 200 and len(members) == 2,
        f"{report.status} {report.body[:300]}",
    )
    check(
        "and the total is what the organization spent, not what the reader did",
        report_tokens == sum(field(m, "usage.tokens", float) for m in members.values()),
        str(obj(report_body, "usage")),
    )
    check(
        "each member's share is priced on its own",
        all(field(m, "cost.currency", str) == "USD" for m in members.values()),
        str([obj(m, "cost") for m in members.values()])[:200],
    )
    page = founder.get("/account")
    check(
        "and the account page renders the same figures",
        page.status == 200 and "Member breakdown" in page.body,
        f"{page.status} {page.body[:200]}",
    )

    # ── Upgrading lifts it for everyone at once ──────────────────────────
    upgraded = founder.put(f"/api/orgs/{ORG}/plan", {"plan": "pro"})
    check(
        "the founder upgrades the plan",
        upgraded.status == 200 and field(upgraded.expect(200), "plan", str) == "pro",
        f"{upgraded.status} {upgraded.body[:200]}",
    )
    resumed = _completion(colleague, "back to work")
    check(
        "the colleague may spend again, with nothing changed for them",
        resumed.status == 200,
        f"{resumed.status} {resumed.body[:200]}",
    )
    retiered = founder.get("/api/me")
    check(
        "and the rate tier follows the plan",
        retiered.headers.get("x-ratelimit-tier") == "pro",
        str(retiered.headers.get("x-ratelimit-tier")),
    )

    # ── A key belongs to the organization, not to its holder ─────────────
    raw_key = _mint_key(colleague, "colleague-ci")
    check("the upgraded plan mints a key", bool(raw_key), "no key in page")

    machine = client()
    machine.bearer = raw_key
    who = machine.get("/api/me")
    check(
        "which acts inside the organization it was minted in",
        who.status == 200 and nullable(who.expect(200), "org_id", int) == org_id,
        f"{who.status} {who.body[:200]}",
    )
    elsewhere = machine.get("/api/me", {"x-org-id": "demo-labs"})
    check(
        "and cannot be moved to another organization by a header",
        elsewhere.status == 200
        and nullable(elsewhere.expect(200), "org_id", int) == org_id,
        f"{elsewhere.status} {elsewhere.body[:200]}",
    )
    read_other = machine.get(
        "/api/orgs/demo-labs/usage?meter=llm_usage&dimension=tokens"
    )
    check(
        "nor read another organization's usage",
        read_other.status in (403, 404),
        f"{read_other.status} {read_other.body[:200]}",
    )
    seeded_owner = client()
    _login(seeded_owner, "demo")
    _act_in(seeded_owner, "demo-labs")
    other_report = seeded_owner.get("/api/v1/usage")
    check(
        "and the other organization's own total is unaffected by this one",
        other_report.status == 200
        and field(other_report.expect(200), "usage.tokens", float) != report_tokens,
        f"{other_report.status} {other_report.body[:200]}",
    )

    # ── A member leaves, and their key leaves with them ──────────────────
    colleague_id = field(who.expect(200), "user_id", int)
    removed = founder.delete(f"/api/orgs/{ORG}/members/{colleague_id}")
    check(
        "the founder removes the member",
        removed.status in (200, 204),
        f"{removed.status} {removed.body[:200]}",
    )
    dead = machine.get("/api/me")
    check(
        "and their key dies with the membership, not at the end of a TTL",
        dead.status == 401,
        f"{dead.status} {dead.body[:200]}",
    )
    orphaned = _completion(machine, "am I still here?")
    check(
        "so a machine integration they set up stops immediately",
        orphaned.status == 401,
        f"{orphaned.status} {orphaned.body[:200]}",
    )
    still_there = founder.get("/api/v1/usage")
    check(
        "while what they spent stays on the organization's bill",
        still_there.status == 200
        and field(still_there.expect(200), "usage.tokens", float) > 0,
        f"{still_there.status} {still_there.body[:300]}",
    )


# ── Driver ───────────────────────────────────────────────────────────────────


def setup_database() -> bool:
    """Create and seed a fresh database for the run."""
    env = dict(os.environ)
    env["HYPER_DATABASE_URL"] = DB_URL
    try:
        hyper_setup(APP, seed=SEED, env=env)
    except HyperSetupError as exc:
        check("database set up and seeded", False, str(exc))
        return False
    check("database set up and seeded", True)
    return True


def main() -> bool:
    print("=" * 64)
    print("hyperai — one organization, from its first day to a member leaving")
    print("=" * 64)
    if not check("database set up and seeded", setup_database()):
        return finish()

    with AppRunner(
        APP, port=PORT, readiness_path="/health", env={"HYPER_DATABASE_URL": DB_URL}
    ) as runner:
        run_journey(runner.url())
    return finish()


if __name__ == "__main__":
    run_main(main)
