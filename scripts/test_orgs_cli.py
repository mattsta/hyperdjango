# hyper-test: db_isolated
"""`hyper orgs` — the organizational layer is operable without a browser.

What was wrong
--------------
The platform ships ``hyper createsuperuser`` for the auth layer and shipped
nothing at all for this one: ``hyperdjango/cli.py`` had zero mentions of
organizations and ``hyperdjango/commands.py``'s ``@command`` decorator had zero
uses in ``hyperdjango/orgs/``. Listing organizations, reading a roster, moving
a plan and the organization kill switch all existed only behind a running admin
site and an authenticated staff session.

That leaves the two moments an operator most needs them uncovered: the admin
itself is what broke, and a headless incident response on a box with no
browser. The remaining route is raw SQL, which skips the seat check, the
last-owner refusal, the default-membership transition, the API-key revocation,
the session invalidation and the audit line all at once — and leaves a database
that is individually well-formed and collectively wrong.

What this proves
----------------
Every check drives the real ``hyper`` entry point as a subprocess against this
file's own database and then reads the rows, so nothing here passes because a
function returned something plausible:

* ``list`` reports the organizations with their member counts, plans and
  seats, in a table and as JSON;
* ``show`` reports one organization's roster WITH the roles each member holds
  inside it, which is the question the admin page answers;
* ``set-plan`` opens a subscription period, with the plan name validated
  against the registry ``--app`` bound;
* ``set-roles`` changes what a member may do, read back from RBAC;
* ``deactivate`` and ``reactivate`` move the lifecycle event, which is the kill
  switch;
* every mutation refuses without ``--actor``, naming it;
* a mutation by an actor the service does not authorize is refused with a
  non-zero exit code and the row is unchanged — so the CLI inherits the
  authority's rules rather than going around them;
* ``keys list`` reports which API keys authenticate against an organization —
  and never a secret or a hash — while ``keys revoke`` stops one, through the
  same authority the HTTP route uses, so the row is deactivated rather than
  deleted and the trail survives;
* an unknown slug and an unknown actor are refused by name, not by traceback.

Run: uv run hyper-test orgs_cli
"""

import asyncio
import json
import os
import subprocess
from pathlib import Path

from orgs_cli_fixture_app import CliKey

from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.metering import MeterEngine
from hyperdjango.models import create_table_for_model
from hyperdjango.orgs.lifecycle import in_service
from hyperdjango.orgs.models import (
    Organization,
    SubscriptionPeriod,
    drop_org_tables,
    ensure_org_tables,
)
from hyperdjango.orgs.plans import Plan, PlanRegistry
from hyperdjango.orgs.policy import OrgPolicy
from hyperdjango.orgs.roles import roles_in_org
from hyperdjango.orgs.service import OrgService, ensure_org_roles
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURE_APP = "scripts.orgs_cli_fixture_app:app"

OWNER = "cli-owner"
MEMBER = "cli-member"
OUTSIDER = "cli-outsider"
SLUG = "acme"


def run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    """Drive the real ``hyper`` entry point against this file's database."""
    env = dict(os.environ)
    env["DATABASE_URL"] = DB_URL
    return subprocess.run(
        ["uv", "run", "hyper", "orgs", *args],
        capture_output=True,
        stdin=subprocess.DEVNULL,  # a script: nobody at a terminal to answer
        text=True,
        timeout=300,
        cwd=REPO_ROOT,
        env=env,
    )


def _output(proc: subprocess.CompletedProcess[str]) -> str:
    return proc.stdout + proc.stderr


def _json_payload(proc: subprocess.CompletedProcess[str]) -> object:
    """The JSON document in the command's output, past any log lines."""
    text = proc.stdout
    start = min(
        (i for i in (text.find("["), text.find("{")) if i >= 0),
        default=-1,
    )
    if start < 0:
        raise ValueError(f"no JSON in output: {text!r}")
    return json.loads(text[start:])


# ── Fixture ──────────────────────────────────────────────────────────────


def _plans() -> PlanRegistry:
    """The same two plans the ``--app`` fixture module declares."""
    registry = PlanRegistry()
    registry.register(
        Plan(name="free", seats=3, entitlements=frozenset()), default=True
    )
    registry.register(Plan(name="pro", seats=50, entitlements=frozenset({"reports"})))
    return registry


async def _seed(db: Database) -> None:
    await drop_org_tables(db)
    await drop_rbac_tables(db)
    await ensure_rbac_tables(db)
    await ensure_org_tables(db)
    await ensure_org_roles(db)
    # Creating an organization opens its meter account, so the metering tables
    # have to be there even though these plans meter nothing.
    await MeterEngine(db).ensure_tables()

    owner = await User.objects.using(db).create(
        username=OWNER, email="owner@example.test", password_hash="x"
    )
    member = await User.objects.using(db).create(
        username=MEMBER, email="member@example.test", password_hash="x"
    )
    await User.objects.using(db).create(
        username=OUTSIDER, email="outsider@example.test", password_hash="x"
    )

    await create_table_for_model(CliKey, db=db)

    service = OrgService(
        db,
        OrgPolicy(direct_add=True, require_org=False),
        registry=_plans(),
        api_key_model=CliKey,
    )
    org = await service.create_org(owner, SLUG, "Acme Corp")
    await service.add_member(owner, org, member, roles=("member",))
    # Two keys, so revoking one is visibly not revoking the other.
    await service.create_api_key(owner, org, name="ci", scopes="*")
    await service.create_api_key(owner, org, name="reporting", scopes="read")


async def _read_org(db: Database) -> Organization:
    return await Organization.objects.using(db).filter(slug=SLUG).first()


async def _org_in_service(db: Database) -> bool:
    return await in_service(db, (await _read_org(db)).id)


async def _read_subscription(db: Database) -> SubscriptionPeriod:
    org = await _read_org(db)
    return (
        await SubscriptionPeriod.objects.using(db)
        .filter(org_id=org.id)
        .current()
        .first()
    )


async def _owner_id(db: Database) -> int:
    return (await User.objects.using(db).filter(username=OWNER).first()).id


async def _read_roles(db: Database, username: str) -> frozenset[str]:
    org = await _read_org(db)
    user = await User.objects.using(db).filter(username=username).first()
    checker = PermissionChecker(db)
    checker.clear_cache(user)
    return await roles_in_org(checker, user.id, org.id)


def _with_db[T](step) -> T:
    async def _run() -> T:
        db = Database(DB_URL, max_size=4)
        await db.connect()
        set_db(db)
        try:
            return await step(db)
        finally:
            await db.disconnect()

    return asyncio.run(_run())


# ── Checks ───────────────────────────────────────────────────────────────


def test_list() -> None:
    proc = run_cli("list")
    text = _output(proc)
    check("hyper orgs list exits 0", proc.returncode == 0, text)
    check("it names the organization", SLUG in text, text)
    check("it shows the plan it is on", "free" in text, text)
    check("it counts the members", " 2 " in text or "2" in text, text)

    proc = run_cli("list", "--json")
    check("hyper orgs list --json exits 0", proc.returncode == 0, _output(proc))
    payload = _json_payload(proc)
    check(
        "the JSON is one page: its organizations under results, and next_cursor "
        "null on the last",
        isinstance(payload, dict)
        and isinstance(payload["results"], list)
        and payload["next_cursor"] is None,
        str(payload),
    )
    row = payload["results"][0]
    check(
        "the row carries the facts an operator asked for",
        row["slug"] == SLUG
        and row["active_members"] == 2
        and row["subscription"]["plan"] == "free"
        and row["subscription"]["state"] == "active"
        and row["state"] == "active",
        str(row),
    )


def test_show() -> None:
    proc = run_cli("show", SLUG)
    text = _output(proc)
    check("hyper orgs show exits 0", proc.returncode == 0, text)
    check("it names both members", OWNER in text and MEMBER in text, text)
    check("it shows the role each holds IN the organization", "owner" in text, text)

    proc = run_cli("show", SLUG, "--json")
    payload = _json_payload(proc)
    members = {m["username"]: m for m in payload["results"]}
    check(
        "the JSON roster carries each member's roles",
        "owner" in members[OWNER]["roles"] and "member" in members[MEMBER]["roles"],
        str(members),
    )
    check(
        "and the organization's plan",
        payload["organization"]["subscription"]["plan"] == "free",
        str(payload["organization"]),
    )

    proc = run_cli("show", "nosuchorg")
    check("an unknown slug exits non-zero", proc.returncode != 0, _output(proc))
    check(
        "and says so by name, with no traceback",
        "nosuchorg" in _output(proc) and "Traceback" not in _output(proc),
        _output(proc),
    )


def test_set_plan() -> None:
    proc = run_cli("set-plan", SLUG, "pro", "--app", FIXTURE_APP, "--actor", OWNER)
    text = _output(proc)
    check("hyper orgs set-plan exits 0", proc.returncode == 0, text)
    subscription = _with_db(_read_subscription)
    check(
        "the holding subscription period is on the new plan",
        subscription.plan == "pro",
        f"plan={subscription.plan}",
    )
    check(
        "and took the plan's seat count with it",
        subscription.seats == 50,
        f"seats={subscription.seats}",
    )
    check("the output attributes the change", OWNER in text, text)

    proc = run_cli(
        "set-plan", SLUG, "does-not-exist", "--app", FIXTURE_APP, "--actor", OWNER
    )
    check(
        "a plan the registry does not declare is refused",
        proc.returncode != 0,
        _output(proc),
    )
    check(
        "and the subscription is unchanged",
        _with_db(_read_subscription).plan == "pro",
    )

    proc = run_cli("set-plan", SLUG, "pro", "--actor", OWNER)
    check(
        "set-plan without --app refuses rather than guessing",
        proc.returncode != 0,
        _output(proc),
    )
    check("and names --app", "--app" in _output(proc), _output(proc))


def test_set_roles() -> None:
    before = _with_db(lambda db: _read_roles(db, MEMBER))
    check(
        "the member starts with the member role",
        before == frozenset({"member"}),
        str(before),
    )

    proc = run_cli("set-roles", SLUG, MEMBER, "admin,billing", "--actor", OWNER)
    check("hyper orgs set-roles exits 0", proc.returncode == 0, _output(proc))
    after = _with_db(lambda db: _read_roles(db, MEMBER))
    check(
        "the member now holds exactly the roles asked for",
        after == frozenset({"admin", "billing"}),
        str(after),
    )

    proc = run_cli("set-roles", SLUG, MEMBER, "member", "--actor", OWNER)
    check("putting them back exits 0", proc.returncode == 0, _output(proc))
    check(
        "and the roles follow",
        _with_db(lambda db: _read_roles(db, MEMBER)) == frozenset({"member"}),
    )


def test_deactivate_and_reactivate() -> None:
    proc = run_cli("deactivate", SLUG, "--actor", OWNER)
    check(
        "with nobody to answer and no --yes, deactivate is refused (exit 2)",
        proc.returncode == 2 and "--yes" in _output(proc),
        _output(proc),
    )
    check("and the organization is still in service", _with_db(_org_in_service))

    proc = run_cli("deactivate", SLUG, "--actor", OWNER, "--yes")
    check("hyper orgs deactivate --yes exits 0", proc.returncode == 0, _output(proc))
    check(
        "the organization is out of service in the database",
        not _with_db(_org_in_service),
    )

    proc = run_cli("reactivate", SLUG, "--actor", OWNER)
    check("hyper orgs reactivate exits 0", proc.returncode == 0, _output(proc))
    check(
        "the organization is back in service",
        _with_db(_org_in_service),
    )


def _keys_cli(*args: str) -> subprocess.CompletedProcess[str]:
    """``hyper orgs keys ...`` as the owner, against the fixture application.

    Both are load-bearing: the API-key model comes from what the application
    installed, and the service authorizes the read against a member.
    """
    return run_cli("keys", *args, "--app", FIXTURE_APP, "--actor", OWNER)


async def _read_keys(db: Database) -> list[CliKey]:
    org = await _read_org(db)
    return await CliKey.objects.using(db).filter(org_id=org.id).order_by("id").all()


def test_keys() -> None:
    proc = run_cli("keys", "list", SLUG, "--app", FIXTURE_APP, "--actor", OWNER)
    text = _output(proc)
    check("hyper orgs keys list exits 0", proc.returncode == 0, text)
    check("it names each integration", "ci" in text and "reporting" in text, text)
    check("and what each may do", "read" in text, text)
    stored = _with_db(_read_keys)
    check("the fixture has two live keys", len(stored) == 2, str(len(stored)))
    for key in stored:
        check(
            f"key {key.id} carries a hash the listing never prints",
            key.key_hash and key.key_hash not in text,
            key.key_hash[:12],
        )

    proc = _keys_cli("list", SLUG, "--json")
    page = _json_payload(proc)
    check(
        "the JSON is one page of keys under results",
        isinstance(page, dict) and isinstance(page["results"], list),
        str(page),
    )
    payload = page["results"]
    check(
        "and carries no secret and no hash",
        all("key" not in row and "key_hash" not in row for row in payload),
        str(payload),
    )
    owner_id = _with_db(_owner_id)
    check(
        "while saying who set each one up, by id, as the HTTP route does",
        all(row["created_by_user_id"] == owner_id for row in payload),
        str(payload),
    )

    target = stored[0]
    proc = _keys_cli("revoke", SLUG, str(target.id))
    text = _output(proc)
    check("hyper orgs keys revoke exits 0", proc.returncode == 0, text)
    check("and names the key it revoked", str(target.id) in text, text)

    after = {key.id: key.is_active for key in _with_db(_read_keys)}
    check(
        "the revoked key is deactivated and the other is untouched",
        after[target.id] is False and after[stored[1].id] is True,
        str(after),
    )
    check(
        "the row is kept, so the trail of a key that existed survives",
        len(after) == 2,
        str(after),
    )

    listed = _json_payload(_keys_cli("list", SLUG, "--json"))["results"]
    check(
        "the default listing shows only what still authenticates",
        [row["id"] for row in listed] == [stored[1].id],
        str(listed),
    )
    listed = _json_payload(_keys_cli("list", SLUG, "--include-revoked", "--json"))[
        "results"
    ]
    check(
        "--include-revoked shows the one that no longer does",
        {row["id"] for row in listed} == {target.id, stored[1].id},
        str(listed),
    )

    proc = _keys_cli("revoke", SLUG, str(target.id))
    text = _output(proc)
    check("revoking it twice is refused", proc.returncode != 0, text)
    check("with no traceback", "Traceback" not in text, text)

    # The authority's rules, inherited rather than routed around.
    proc = run_cli(
        "keys",
        "revoke",
        SLUG,
        str(stored[1].id),
        "--app",
        FIXTURE_APP,
        "--actor",
        OUTSIDER,
    )
    text = _output(proc)
    check("a non-member may not revoke a key", proc.returncode != 0, text)
    check(
        "and the key still authenticates",
        {key.id: key.is_active for key in _with_db(_read_keys)}[stored[1].id] is True,
    )

    proc = run_cli("keys", "list", SLUG, "--app", FIXTURE_APP)
    text = _output(proc)
    check("listing keys without --actor is refused", proc.returncode != 0, text)
    check("and names --actor", "--actor" in text, text)


def test_refusals() -> None:
    proc = run_cli("deactivate", SLUG)
    text = _output(proc)
    check("a mutation without --actor exits non-zero", proc.returncode != 0, text)
    check("and names --actor", "--actor" in text, text)
    check(
        "and the organization is untouched",
        _with_db(_org_in_service),
    )

    proc = run_cli("deactivate", SLUG, "--actor", "nobody-at-all")
    text = _output(proc)
    check("an unknown actor exits non-zero", proc.returncode != 0, text)
    check("and is named", "nobody-at-all" in text, text)

    # The authority's own rule: deactivating is owner-only by ROLE. The CLI
    # must inherit that rather than route around it.
    proc = run_cli("deactivate", SLUG, "--actor", OUTSIDER)
    text = _output(proc)
    check(
        "a mutation by an unauthorized actor is refused",
        proc.returncode != 0,
        text,
    )
    check("with no traceback", "Traceback" not in text, text)
    check(
        "and the organization is still in service",
        _with_db(_org_in_service),
    )

    proc = run_cli()
    check(
        "hyper orgs with no subcommand lists them (a group's listing, as hyper jobs)",
        proc.returncode == 0 and "set-plan" in _output(proc),
        _output(proc),
    )


def main() -> bool:
    _with_db(_seed)

    print("\n── reading ──")
    test_list()
    test_show()

    print("\n── writing, through the write authority ──")
    test_set_plan()
    test_set_roles()
    test_deactivate_and_reactivate()

    print("\n── keys ──")
    test_keys()

    print("\n── and refusing ──")
    test_refusals()
    return finish()


if __name__ == "__main__":
    run_main(main)
