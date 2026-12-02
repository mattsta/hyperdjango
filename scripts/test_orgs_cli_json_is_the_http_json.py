"""``hyper orgs --json`` prints what the HTTP route answers for the same read.

What was wrong. The orgs routes answer through the orgs serializers: absent is
``null``, the creator of a key is ``created_by_user_id``, a subscription's
lifecycle is ``state``. ``hyper orgs --json`` built its own payloads: absent as
``""`` (a key's ``expires_at``, an organization's ``plan`` and
``subscription_until``), the creator as a username or ``"the organization"``
or ``"<deleted>"``, the lifecycle as ``subscription_status``, an audit row's
time as ``at``. A script written against the route (``expires_at is None``
means never) read every non-expiring key as expiring at ``""`` from the CLI.

What the fix is. Each CLI read prints the route's serializer's ``.data``:
``invites list`` → ``InviteListSerializer``, ``keys list`` →
``APIKeyListSerializer``, ``audit`` → ``AuditPageSerializer``, ``show`` →
``OrgOperatorDetailSerializer`` (the roster page ``GET /orgs/{slug}/members``
answers, plus the organization), and an organization row (``list``,
``show``'s ``organization``) → ``OrgOperatorSerializer`` (``GET
/orgs/{slug}``'s fields plus the operator's, its ``subscription`` in ``PUT
/orgs/{slug}/plan``'s shape).

What this proves: for each read verb, the CLI document and the route's answer,
read by the same actor over the same rows, are EQUAL (keys, values and nulls);
the organization row carries every field of ``GET /orgs/{slug}`` with the same
values and its subscription has exactly the keys ``PUT /orgs/{slug}/plan``
answers; a key that never expires is ``null`` on both.

# hyper-test: db_isolated
"""

import asyncio
import contextlib
import io
import json
import sys
from pathlib import Path

from hyperdjango.database import Database, set_db
from hyperdjango.orgs.cli import OrgsRequest, run_orgs_command
from hyperdjango.orgs.plans import Plan, PlanRegistry
from hyperdjango.orgs.policy import OrgPolicy
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.types import JSONValue

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _orgs_surface_app import (  # noqa: E402
    SurfaceKey,
    build_surface,
    close_database,
    make_user,
    open_database,
)

DB_URL = isolated_database_url()
POLICY = OrgPolicy(require_org=False, direct_add=True)
SLUG = "jsonshape"


def _plans() -> PlanRegistry:
    plans = PlanRegistry()
    plans.register(Plan(name="free", seats=0, entitlements=frozenset()), default=True)
    plans.register(Plan(name="team", seats=0, entitlements=frozenset()))
    return plans


async def _cli(db: Database, **fields: str | bool | int) -> JSONValue:
    """One ``hyper orgs --json`` read, in process, its document parsed."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = await run_orgs_command(
            OrgsRequest(as_json=True, **fields), db.url, api_key_model=SurfaceKey
        )
    set_db(db)
    if code != 0:
        raise AssertionError(f"hyper orgs {fields} exited {code}: {out.getvalue()}")
    return json.loads(out.getvalue())


def _same(name: str, cli: JSONValue, http: JSONValue) -> None:
    check(
        f"{name}: the CLI document equals the route's answer",
        cli == http,
        f"cli={cli}\nhttp={http}",
    )


async def run_tests() -> None:
    db = await open_database(DB_URL)
    try:
        surface = build_surface(db, POLICY, plans=_plans())
        service = surface.service
        owner = await make_user("shape-owner")
        member = await make_user("shape-member")
        org = await service.create_org(owner, SLUG, "JSON Shape")
        await service.add_member(owner, org, member)
        await service.invite(owner, org, "newcomer@example.test")
        await service.create_api_key(owner, org, name="ci")
        client = surface.client(owner.username)
        actor = owner.username

        print("\n── A subscription period, through the route ──")
        put = client.put(f"/api/orgs/{SLUG}/plan", json={"plan": "team"})
        check("PUT /plan answers 200", put.status == 200, put.text())
        put_keys = set(put.json())

        print("\n── invites list ──")
        _same(
            "invites list",
            await _cli(db, command="invites-list", slug=SLUG, actor=actor),
            client.get(f"/api/orgs/{SLUG}/invites").json(),
        )

        print("\n── keys list ──")
        cli_keys = await _cli(db, command="keys-list", slug=SLUG, actor=actor)
        _same("keys list", cli_keys, client.get(f"/api/orgs/{SLUG}/keys").json())
        row = cli_keys["results"][0]
        check(
            "a key that never expires is null, and its creator is an id",
            row["expires_at"] is None and row["created_by_user_id"] == owner.id,
            str(row),
        )

        print("\n── audit ──")
        _same(
            "audit",
            await _cli(db, command="audit", slug=SLUG, actor=actor),
            client.get(f"/api/orgs/{SLUG}/audit").json(),
        )

        print("\n── show ──")
        shown = await _cli(db, command="show", slug=SLUG)
        roster = client.get(f"/api/orgs/{SLUG}/members").json()
        organization = shown.pop("organization")
        members_total = shown.pop("members_total")
        _same("show (the roster page)", shown, roster)
        check("show counts the memberships", members_total == 2, str(members_total))
        detail = client.get(f"/api/orgs/{SLUG}").json()
        check(
            "show's organization carries GET /orgs/{slug}, value for value",
            {key: organization[key] for key in detail} == detail,
            f"{organization} vs {detail}",
        )
        check(
            "and its subscription is PUT /orgs/{slug}/plan's shape",
            set(organization["subscription"]) == put_keys
            and organization["subscription"]["plan"] == "team",
            str(organization["subscription"]),
        )
        check(
            "the operator's own fields are the only additions",
            set(organization) - set(detail)
            == {"state", "active_members", "subscription"},
            str(sorted(organization)),
        )

        print("\n── list ──")
        listed = await _cli(db, command="list")
        check(
            "list is {results, next_cursor}",
            set(listed) == {"results", "next_cursor"},
            str(sorted(listed)),
        )
        check(
            "and its row for the organization is show's",
            [r for r in listed["results"] if r["slug"] == SLUG] == [organization],
            str(listed["results"]),
        )
        surface.close()
    finally:
        await close_database(db)


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
