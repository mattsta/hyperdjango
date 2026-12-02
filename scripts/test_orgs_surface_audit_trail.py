"""An organization's audit trail is an indexed read, over HTTP and the CLI.

What was wrong. ``hyper_rbac_audit`` had no organization column: the
organization appeared in ``target_id`` for some actions and inside the JSON
``detail`` for others, so an owner's "security log" page, an export or a SIEM
filter was a scan of every row's JSON with no index, and there was no route
or command that answered it at all.

What the fix is. The trail is the platform's one activity trail
(``ActivityEvent``, ``hyper_activity_events``): its ``tenant_kind`` /
``tenant_id`` (indexed with the id) are written by ``record_activity``;
``PermissionChecker.record_audit`` takes the tenant
explicitly or from the active tenant context, ``grant_role``/``revoke_role``/
``create_group`` from their own scope, and every write ``OrgService`` records
names its organization. ``OrgService.audit_trail`` pages it newest first under
the new ``organization.audit`` permission (owner, admin), served as ``GET
/orgs/{slug}/audit`` (scope ``orgs.audit``) and ``hyper orgs audit <slug>``.

What this proves: every write the service made in one organization — create,
join, role change, invitation, key mint and revoke, settings, plan and
subscription state — is in that organization's trail with its actor, the role
grants the checker wrote carry the tenant too, and nothing from another
organization is; a member without ``organization.audit`` is refused (403) and
an owner served; a cursor of another organization's trail, a tampered one
and garbage are each a 400 naming the reason, never a page; a read-scoped key
is refused; the page read costs the same
statements for a short trail and a long one; the CLI prints the same rows as
JSON; a refused read leaves no rows behind.

# hyper-test: db_isolated
"""

import asyncio
import base64
import contextlib
import io
import json
import sys
from pathlib import Path

from hyperdjango.audit import ActivityEvent
from hyperdjango.database import set_db
from hyperdjango.orgs.cli import OrgsRequest, run_orgs_command
from hyperdjango.orgs.models import SubscriptionState
from hyperdjango.orgs.plans import Plan, PlanRegistry
from hyperdjango.orgs.policy import OrgPolicy
from hyperdjango.orgs.service import OrgAuthorizationError
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _orgs_surface_app import (  # noqa: E402
    build_surface,
    close_database,
    counted,
    make_user,
    open_database,
)

DB_URL = isolated_database_url()
POLICY = OrgPolicy(require_org=False, direct_add=True)


def _plans() -> PlanRegistry:
    plans = PlanRegistry()
    plans.register(Plan(name="free", seats=0, entitlements=frozenset()), default=True)
    plans.register(Plan(name="team", seats=0, entitlements=frozenset()))
    return plans


async def run_tests() -> None:
    db = await open_database(DB_URL)
    try:
        surface = build_surface(db, POLICY, plans=_plans())
        service = surface.service
        owner = await make_user("aud-owner")
        member = await make_user("aud-member")
        root = await make_user("aud-root", superuser=True)
        other_owner = await make_user("aud-other")
        org = await service.create_org(owner, "audited", "Audited")
        other = await service.create_org(other_owner, "unrelated", "Unrelated")

        await service.add_member(owner, org, member)
        # member → billing: one grant and one revocation.
        await service.set_roles(owner, org, member, ["billing"])
        await service.invite(owner, org, "newcomer@example.test")
        key, _raw = await service.create_api_key(owner, org, name="ci")
        await service.revoke_api_key(owner, org, key.id)
        await service.update_settings(owner, org, {"theme": "dark"})
        await service.set_plan(owner, org, "team")
        await service.set_subscription_state(root, org, SubscriptionState.PAST_DUE)
        await service.invite(other_owner, other, "someone@example.test")

        print("\n── Every write of the organization is in its trail ──")
        trail = (await service.audit_trail(owner, org, limit=200)).items
        actions = [entry.verb for entry in trail]
        for expected in (
            "create_org",
            "add_member",
            "grant_role",
            "revoke_role",
            "invite",
            "create_api_key",
            "revoke_api_key",
            "update_settings",
            "set_plan",
            "set_subscription_state",
        ):
            check(f"{expected} is in the trail", expected in actions, str(actions))
        check(
            "the trail is newest first",
            [entry.id for entry in trail]
            == sorted((e.id for e in trail), reverse=True),
        )
        check(
            "rows name their actor",
            all(entry.actor_id in (owner.id, root.id) for entry in trail),
            str({(e.verb, e.actor_id) for e in trail}),
        )
        check(
            "nothing from another organization is in it",
            all(entry.tenant_id == org.id for entry in trail)
            and not any(
                entry.detail.get("email") == "someone@example.test" for entry in trail
            ),
        )
        other_rows = (
            await ActivityEvent.objects.using(db).filter(tenant_id=other.id).count()
        )
        check("the other organization's writes carry its own id", other_rows >= 2)

        print("\n── Who may read it ──")
        refused = False
        before = await ActivityEvent.objects.using(db).count()
        try:
            await service.audit_trail(member, org)
        except OrgAuthorizationError:
            refused = True
        check("a member without organization.audit is refused", refused)
        check(
            "a refused read writes nothing",
            await ActivityEvent.objects.using(db).count() == before,
        )
        resp = surface.client(member.username).get("/api/orgs/audited/audit")
        check("the route refuses the member", resp.status == 403, str(resp.status))
        owner_client = surface.client(owner.username)
        resp = owner_client.get("/api/orgs/audited/audit?limit=5")
        body = resp.json()
        check(
            "the route serves the owner one page, newest first",
            resp.status == 200
            and len(body["results"]) == 5
            and body["results"][0]["id"] == trail[0].id
            and isinstance(body["next_cursor"], str)
            and body["lifecycle"] is not None,
            resp.text()[:300],
        )
        resp = owner_client.get(
            f"/api/orgs/audited/audit?limit=5&cursor={body['next_cursor']}"
        )
        check(
            "?cursor= continues with older rows",
            resp.status == 200 and resp.json()["results"][0]["id"] == trail[5].id,
        )
        resp = surface.client(other_owner.username).get(
            f"/api/orgs/unrelated/audit?limit=5&cursor={body['next_cursor']}"
        )
        check(
            "a cursor minted on one organization's trail is refused on another's "
            "(400, signature) — never its first page, never a seek into it",
            resp.status == 400
            and resp.json()["status"] == 400
            and "cursor signature" in resp.json()["detail"],
            resp.text()[:300],
        )
        frame = base64.urlsafe_b64decode(body["next_cursor"]).decode()
        tampered = base64.urlsafe_b64encode(
            frame.replace("next:", "prev:", 1).encode()
        ).decode()
        for raw, reason in ((tampered, "signature"), ("garbage", "malformed")):
            resp = owner_client.get(f"/api/orgs/audited/audit?limit=5&cursor={raw}")
            check(
                f"a {reason} cursor on the organization's own trail is a 400 "
                f"naming it, never a page",
                resp.status == 400 and f"cursor {reason}" in resp.json()["detail"],
                resp.text()[:300],
            )
        _k, read_key = await service.create_api_key(
            owner, org, name="dash", scopes="orgs.read"
        )
        resp = surface.key_client(read_key).get("/api/orgs/audited/audit")
        check("a read-scoped key is refused", resp.status == 403, str(resp.status))

        print("\n── The page read does not grow with the trail ──")
        short_n, short = await counted(
            lambda: service.audit_trail(other_owner, other, limit=10)
        )
        for n in range(40):
            await service.update_settings(owner, org, {f"k{n}": n})
        long_n, long_page = await counted(
            lambda: service.audit_trail(owner, org, limit=10)
        )
        check(
            "a short trail and a 60-row trail cost the same statements",
            short_n == long_n and len(long_page.items) == 10 and len(short.items) >= 2,
            f"{short_n} vs {long_n}",
        )

        print("\n── hyper orgs audit ──")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = await run_orgs_command(
                OrgsRequest(
                    command="audit",
                    slug="audited",
                    actor=owner.username,
                    as_json=True,
                    limit=3,
                ),
                db.url,
            )
        set_db(db)
        printed = json.loads(out.getvalue())
        latest = (await service.audit_trail(owner, org, limit=3)).items
        check(
            "the CLI prints the same three newest rows as JSON",
            code == 0
            and [row["id"] for row in printed["results"]] == [e.id for e in latest]
            and printed["next_cursor"] is not None,
            out.getvalue()[:300],
        )
        surface.close()
    finally:
        await close_database(db)


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
