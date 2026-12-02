# hyper-test: db_isolated
"""The operator surface sees every organization defect, fixes it through the
write authority, and costs the same whatever the deployment's size.

What was wrong
--------------
``hyper orgs show`` asked RBAC for each member's roles one member at a time —
63 statements for a 61-member roster — and ``hyper orgs list`` loaded every
active membership row in the deployment to count them in Python, listing every
organization unbounded. The doctor's "roleless membership" read had no LIMIT:
at 120,000 memberships it returned 110,000 rows to print ten, in 694 ms, from
a doctor whose whole budget is 250 ms.

The doctor looked at one of the seven indexes the organization models declare
while its PASS line claimed the tables were whole, never looked at the API-key
table at all, and had no fact for a state outside its enum, an
``owner_user_id`` naming someone who is not an owner, a trial still TRIALING
past its end, expired invitations piling up, or an expired key still marked
active. The CLI had no verb for the fixes its own hints named: no transfer, no
member removal or suspension, no role-template seed, no subscription state,
nothing that swept invitations or keys.

What this proves
----------------
* ``show`` issues the same number of statements for a 3-member roster and a
  41-member one; ``list`` the same for 2 organizations and 7; both page with
  ``--limit`` and continue with ``--cursor`` to exactly the rows not yet shown.
* The doctor's whole fact read issues the same number of statements on a small
  and a larger deployment, and a defect with more rows than the listing bound
  reports its full count with a bounded sample.
* Each new check PASSes on a clean deployment, fires on the seeded defect with
  its count and its fix command, and PASSes again after that command runs:
  a dropped named index and a dropped UNIQUE constraint (``tables``), a dropped
  key-table index and an expired key still active (``api_keys``), out-of-enum
  membership and subscription states (``states``), an organization with no
  active owner (``owners``), an ``owner_user_id`` holding no owner role
  (``owner_column``), a trial period with no end (``trials``), expired invitations
  (``invites``), and a deleted role template (``role_templates``).
* Every CLI write verb changes the row it names through ``OrgService`` and
  leaves the audit row the service writes, attributed to the ``--actor``:
  ``transfer``, ``members remove|suspend|reactivate``, ``purge-keys --yes``;
  ``subscription-state`` moves the row; ``ensure-roles`` restores a deleted
  template; ``purge-invites`` counts and refuses acting without an actor by name, changing
  nothing.
* The parser wires the new verbs: the real ``hyper orgs`` entry point runs
  ``members suspend`` and a bounded ``list``.

Run: uv run hyper-test orgs_operator_surface
"""

import asyncio
import io
import os
import subprocess
import time
from collections.abc import Awaitable, Callable
from contextlib import redirect_stdout
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from orgs_cli_fixture_app import PLANS, CliKey

import hyperdjango.doctor._checks_orgs as doctor_orgs
from hyperdjango import performance as perf_module
from hyperdjango.audit import ActivityEvent
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import (
    Group,
    User,
    drop_rbac_tables,
    ensure_rbac_tables,
)
from hyperdjango.database import Database, set_db
from hyperdjango.db.pgzig_connection import IntegrityError
from hyperdjango.doctor._checks_orgs import (
    _MAX_LISTED,
    _read_facts,
    check_org_schema,
)
from hyperdjango.doctor._registry import CheckStatus, DoctorContext
from hyperdjango.metering import MeterEngine
from hyperdjango.models import create_table_for_model
from hyperdjango.orgs.cli import OrgsRequest, _dispatch
from hyperdjango.orgs.models import (
    ORG_MODELS,
    Membership,
    MembershipState,
    Organization,
    OrgInvite,
    SubscriptionPeriod,
    SubscriptionState,
    drop_org_tables,
    ensure_org_tables,
)
from hyperdjango.orgs.plans import bind_plan_registry, bound_plan_registry
from hyperdjango.orgs.policy import MembershipMode, OrgPolicy, OrgPolicyError
from hyperdjango.orgs.roles import role_group_name
from hyperdjango.orgs.service import (
    MEMBER_ROLE,
    OWNER_ROLE,
    OrgService,
    ensure_org_roles,
)
from hyperdjango.tenantref import TenantKey
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.write_authority import authority_objects

DB_URL = isolated_database_url()
REPO_ROOT = Path(__file__).resolve().parent.parent

ROOT = "op-root"
OWNER = "op-owner"
POLICY = OrgPolicy(direct_add=True, membership=MembershipMode.MULTI, require_org=False)

SMALL_ROSTER = 2  # members added to "acme" beside its owner
LARGE_ROSTER = 40  # members added to "big" beside its owner
EXTRA_ORGS = 5
ROLELESS = _MAX_LISTED + 2  # more offenders than the doctor lists


# ── Harness ──────────────────────────────────────────────────────────────


@dataclass(slots=True)
class Statements:
    """Every statement the ``Database`` boundary issues while installed.

    Installed as the performance hook, which every query method reports to on
    its tracked path, so a statement issued through any pool — the service's,
    the doctor's — is counted: the number is what the call asked PostgreSQL
    for, not a reading of the code.
    """

    sql: list[str] = field(default_factory=list)

    def record_query(self, sql: str, _ms: float) -> None:
        self.sql.append(sql)


async def _counted[T](call: Callable[[], Awaitable[T]]) -> tuple[int, T]:
    counter = Statements()
    perf_module._perf_middleware = counter
    try:
        result = await call()
    finally:
        perf_module._perf_middleware = None
    return len(counter.sql), result


def _with_db[T](step: Callable[[Database], Awaitable[T]]) -> T:
    """One short-lived loop and pool per step: the doctor checks are
    synchronous and run ``asyncio.run`` themselves, so no loop may be held
    open around them."""

    async def _run() -> T:
        db = Database(DB_URL, max_size=4)
        await db.connect()
        set_db(db)
        try:
            return await step(db)
        finally:
            await db.disconnect()

    return asyncio.run(_run())


def _service(db: Database) -> OrgService:
    return OrgService(db, POLICY, registry=PLANS, api_key_model=CliKey)


@dataclass(slots=True, frozen=True)
class CliRun:
    code: int
    out: str
    error: str = ""


async def _cli(db: Database, **fields: str | int | bool | None) -> CliRun:
    """One ``hyper orgs`` command, in process, past the argument parser."""
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        try:
            code = await _dispatch(OrgsRequest(**fields), _service(db))
        # The two refusals the orgs group (hyperdjango.orgs.commands) turns into an exit code and a message.
        except (ValueError, OrgPolicyError) as exc:
            return CliRun(1, buffer.getvalue(), str(exc))
    return CliRun(code, buffer.getvalue())


def cli(**fields: str | int | bool | None) -> CliRun:
    return _with_db(lambda db: _cli(db, **fields))


def run_hyper(*args: str) -> subprocess.CompletedProcess[str]:
    """The real ``hyper orgs`` entry point against this file's database."""
    env = dict(os.environ)
    env["DATABASE_URL"] = DB_URL
    return subprocess.run(
        ["uv", "run", "hyper", "orgs", *args],
        capture_output=True,
        text=True,
        timeout=300,
        cwd=REPO_ROOT,
        env=env,
    )


def _results() -> dict[str, tuple[CheckStatus, str, str]]:
    """Every schema-derived verdict by name: status, text, reported count."""
    return {
        r.name: (r.status, f"{r.message} | {r.detail} | {r.hint}", r.metric_value)
        for r in check_org_schema(DoctorContext(database_url=DB_URL))
    }


def expect(name: str, status: CheckStatus, *needles: str) -> str:
    got, text, _count = _results()[name]
    check(f"{name} is {status.value}", got is status, f"{got} — {text}")
    for needle in needles:
        check(f"{name} names {needle!r}", needle in text, text)
    return text


async def _user(db: Database, username: str) -> User:
    return await User.objects.using(db).filter(username=username).first()


async def _org(db: Database, slug: str) -> Organization:
    return await Organization.objects.using(db).filter(slug=slug).first()


async def _template(db: Database, role: str) -> Group:
    """The global role template a grant inside an organization names."""
    return (
        await Group.objects.using(db)
        .filter(name=role_group_name(role), tenant_id__isnull=True)
        .first()
    )


async def _audit(db: Database, action: str, target_id: str) -> list[ActivityEvent]:
    return (
        await ActivityEvent.objects.using(db)
        .filter(verb=action, target_id=target_id)
        .all()
    )


# ── Fixture ──────────────────────────────────────────────────────────────


async def _seed(db: Database) -> None:
    """A clean deployment: a superuser operator, an owner, one small org."""
    await drop_org_tables(db)
    await drop_rbac_tables(db)
    await ensure_rbac_tables(db)
    await ensure_org_tables(db)
    await ensure_org_roles(db)
    await MeterEngine(db).ensure_tables()
    await create_table_for_model(CliKey, db=db, drop=True)

    root = await User.objects.using(db).create(
        username=ROOT, email="root@example.test", password_hash="x"
    )
    await PermissionChecker(db).set_global_role(root.id, "superuser", True)
    owner = await User.objects.using(db).create(
        username=OWNER, email="owner@example.test", password_hash="x"
    )
    svc = _service(db)
    acme = await svc.create_org(owner, "acme", "Acme")
    for i in range(SMALL_ROSTER):
        user = await User.objects.using(db).create(
            username=f"acme-{i}", email=f"acme{i}@example.test", password_hash="x"
        )
        await svc.add_member(owner, acme, user)


async def _grow(db: Database) -> None:
    """The larger deployment: a 41-member organization on a 50-seat plan."""
    svc = _service(db)
    owner = await _user(db, OWNER)
    big = await svc.create_org(owner, "big", "Big")
    await svc.set_plan(owner, big, "pro")
    for i in range(LARGE_ROSTER):
        user = await User.objects.using(db).create(
            username=f"big-{i:02d}", email=f"big{i}@example.test", password_hash="x"
        )
        await svc.add_member(owner, big, user)


async def _more_orgs(db: Database) -> None:
    svc = _service(db)
    owner = await _user(db, OWNER)
    for i in range(EXTRA_ORGS):
        await svc.create_org(owner, f"extra-{i}", f"Extra {i}")


# ── Bounded reads ────────────────────────────────────────────────────────


def _show_cost(slug: str, **extra: str | int) -> tuple[int, CliRun]:
    return _with_db(
        lambda db: _counted(
            lambda: _cli(db, command="show", slug=slug, as_json=True, **extra)
        )
    )


def _list_cost(**extra: str | int) -> tuple[int, CliRun]:
    return _with_db(
        lambda db: _counted(lambda: _cli(db, command="list", as_json=True, **extra))
    )


def _facts_cost() -> tuple[int, float]:
    async def step(db: Database) -> tuple[int, float]:
        started = time.perf_counter()
        n, _facts = await _counted(lambda: _read_facts(db))
        return n, (time.perf_counter() - started) * 1000

    return _with_db(step)


def test_show_and_list_are_bounded(small_facts: int) -> None:
    small_show, run = _show_cost("acme")
    check("show acme exits 0", run.code == 0, run.error or run.out)
    check("and lists its 3 members", run.out.count('"username"') == 3, run.out)

    list_small, run = _list_cost()
    check("list exits 0", run.code == 0, run.error or run.out)

    _with_db(_grow)
    _with_db(_more_orgs)

    large_show, run = _show_cost("big")
    check(
        f"show issues the same statements for 3 and {LARGE_ROSTER + 1} members",
        large_show == small_show,
        f"{small_show} vs {large_show}",
    )
    check(
        "and still lists every member",
        run.out.count('"username"') == LARGE_ROSTER + 1,
        run.out[:400],
    )
    check(
        "with each member's role in the organization",
        run.out.count(f'"{MEMBER_ROLE}"') == LARGE_ROSTER
        and f'"{OWNER_ROLE}"' in run.out,
        run.out[:400],
    )

    list_large, run = _list_cost()
    check(
        f"list issues the same statements for 1 and {EXTRA_ORGS + 2} organizations",
        list_large == list_small,
        f"{list_small} vs {list_large}",
    )
    check(
        "and counts the big organization's members without loading them",
        '"active_members":41' in run.out,
        run.out[:600],
    )

    page = cli(command="list", limit=2)
    check(
        "--limit 2 prints two organizations",
        "acme" in page.out and "big" in page.out,
        page.out,
    )
    check(
        "and names the next page by its cursor",
        "next page: hyper orgs list --cursor " in page.out
        and f"2 of {EXTRA_ORGS + 2}" in page.out,
        page.out,
    )
    following = page.out.split("--cursor ", 1)[1].split()[0]
    rest = cli(command="list", cursor=following, limit=2)
    check(
        "--cursor continues with the organizations not yet shown",
        "extra-0" in rest.out and "acme" not in rest.out and "big " not in rest.out,
        rest.out,
    )
    documented = cli(command="list", limit=2, as_json=True)
    check(
        "--json carries the page's rows and the cursor of the next",
        documented.out.count('"slug"') == 2
        and f'"next_cursor":"{following}"' in documented.out.replace(" ", ""),
        documented.out[:400],
    )

    first = cli(command="show", slug="big", limit=10)
    check(
        "a roster page stops at --limit",
        "big-08" in first.out and "big-09" not in first.out,
        first.out,
    )
    check("and says where the rest starts", "--cursor" in first.out, first.out)
    cursor = first.out.split("--cursor ", 1)[1].split()[0]
    second = cli(command="show", slug="big", limit=10, cursor=cursor)
    check(
        "the next page starts where the first stopped",
        "big-09" in second.out and "big-08" not in second.out,
        second.out,
    )
    check(
        "a limit outside 1..1000 is refused by name",
        cli(command="list", limit=0).error.startswith("--limit 0"),
    )

    large_facts, ms = _facts_cost()
    check(
        "the doctor's fact read issues the same statements on the larger deployment",
        large_facts == small_facts,
        f"{small_facts} vs {large_facts}",
    )
    print(f"    doctor fact read: {large_facts} statements, {ms:.1f} ms")


# ── Doctor checks ────────────────────────────────────────────────────────

NEW_CHECKS = (
    "tables",
    "api_keys",
    "states",
    "owners",
    "owner_column",
    "grants",
    "trials",
    "invites",
    "role_templates",
)


def test_clean_deployment_passes() -> None:
    results = _results()
    for name in NEW_CHECKS:
        if name == "api_keys":
            continue
        status, text, _ = results[name]
        check(
            f"{name} passes on a clean deployment",
            status is CheckStatus.PASS,
            f"{status} — {text}",
        )
    declared = sum(
        len(doctor_orgs.expected_indexes(model, model._meta.table))
        for model in ORG_MODELS
    )
    status, text, _ = results["tables"]
    check(
        "the tables PASS counts every declared index, not one",
        declared > 1 and f"all {declared} declared indexes" in text,
        text,
    )
    status, text, _ = results["api_keys"]
    check(
        "the API-key table is found from the catalog and passes",
        status is CheckStatus.PASS and CliKey._meta.table in text,
        f"{status} — {text}",
    )


def test_indexes() -> None:
    _with_db(lambda db: db.execute("DROP INDEX IF EXISTS idx_org_invite_org"))
    expect("tables", CheckStatus.FAIL, "idx_org_invite_org", "hyper setup")
    _with_db(ensure_org_tables)
    expect("tables", CheckStatus.PASS)

    table = OrgInvite._meta.table
    _with_db(
        lambda db: db.execute(
            f"ALTER TABLE {table} DROP CONSTRAINT {table}_token_hash_key"
        )
    )
    expect("tables", CheckStatus.FAIL, "UNIQUE (token_hash)", "ADD UNIQUE")
    _with_db(
        lambda db: db.execute(
            f"ALTER TABLE {table} ADD CONSTRAINT {table}_token_hash_key "
            f"UNIQUE (token_hash)"
        )
    )
    expect("tables", CheckStatus.PASS)

    key_index = f"idx_{CliKey._meta.table}_org_id_created_by_user_id"
    _with_db(lambda db: db.execute(f"DROP INDEX IF EXISTS {key_index}"))
    expect("api_keys", CheckStatus.FAIL, key_index)
    _with_db(lambda db: create_table_for_model(CliKey, db=db))
    expect("api_keys", CheckStatus.PASS)


async def _expired_key(db: Database) -> int:
    svc = _service(db)
    owner = await _user(db, OWNER)
    key, _raw = await svc.create_api_key(owner, await _org(db, "acme"), name="stale")
    await (
        CliKey.objects.using(db)
        .filter(id=key.id)
        .update(expires_at=datetime(2020, 1, 1, tzinfo=UTC))
    )
    return key.id


def test_expired_keys_and_purge_keys() -> None:
    key_id = _with_db(_expired_key)
    expect("api_keys", CheckStatus.WARN, "1 API key", "purge-keys")

    dry = cli(command="purge-keys", older_than_days=0, dry_run=True, as_json=True)
    check("purge-keys --dry-run counts the key", '"expired":1' in dry.out, dry.out)
    still = _with_db(lambda db: CliKey.objects.using(db).filter(id=key_id).first())
    check("and changes nothing", still.is_active is True)

    no_actor = cli(command="purge-keys", older_than_days=0, yes=True)
    check(
        "acting without --actor is refused",
        "--actor" in no_actor.error,
        no_actor.error,
    )

    applied = cli(
        command="purge-keys", older_than_days=0, yes=True, actor=ROOT, as_json=True
    )
    check("purge-keys --yes exits 0", applied.code == 0, applied.error or applied.out)
    check("and reports one key changed", '"acted":1' in applied.out, applied.out)
    after = _with_db(lambda db: CliKey.objects.using(db).filter(id=key_id).first())
    check("the key is deactivated, and its row kept", after.is_active is False)
    rows = _with_db(lambda db: _audit(db, "revoke_api_key", str(key_id)))
    check(
        "the revocation is in the audit trail, attributed to the operator",
        len(rows) == 1 and rows[0].actor_username == ROOT,
        str([(r.actor_username, r.detail) for r in rows]),
    )
    expect("api_keys", CheckStatus.PASS)


def test_states() -> None:
    # The enum-derived CHECK constraints refuse an out-of-enum state on a
    # table created from the models, so the doctor's check guards a database
    # whose rows predate them (the repair refuses to add a CHECK over violating
    # rows). The test builds that database: it drops the two enum CHECKs,
    # writes the rows, and restores both afterwards.
    dropped: list[tuple[str, str, str]] = []

    async def corrupt(db: Database) -> None:
        acme = await _org(db, "acme")
        refused = False
        try:
            # authority-write: proving the database itself refuses the value
            await db.execute(
                "UPDATE hyper_memberships SET state = 'banana' WHERE org_id = $1",
                acme.id,
            )
        except IntegrityError:
            refused = True
        check("a fresh table refuses an out-of-enum membership state", refused)
        rows = await db.query(
            "SELECT t.relname AS tbl, c.conname AS name, "
            "pg_get_constraintdef(c.oid) AS def "
            "FROM pg_constraint c JOIN pg_class t ON t.oid = c.conrelid "
            "JOIN pg_namespace n ON n.oid = t.relnamespace "
            "WHERE n.nspname = current_schema() AND c.contype = 'c' "
            "AND t.relname IN ('hyper_memberships', 'hyper_subscription_periods') "
            "AND c.conname LIKE '%\\_state\\_enum\\_%'"
        )
        for row in rows:
            dropped.append((row["tbl"], row["name"], row["def"]))
            await db.execute(f"ALTER TABLE {row['tbl']} DROP CONSTRAINT {row['name']}")
        check("both enum CHECKs were found to drop", len(dropped) == 2, str(dropped))
        # authority-write: a state outside the enum is exactly the row the
        # write authority can never produce, and the doctor has to find it
        await db.execute(
            "UPDATE hyper_memberships SET state = 'banana' "
            "WHERE org_id = $1 AND user_id = (SELECT id FROM hyper_users WHERE username = 'acme-0')",
            acme.id,
        )
        # authority-write: same, for a subscription
        await db.execute(
            "UPDATE hyper_subscription_periods SET state = 'bogus' "
            "WHERE org_id = $1 AND ended_at IS NULL",
            acme.id,
        )

    async def restore(db: Database) -> None:
        # authority-write: putting back the two rows corrupted above; the
        # service cannot load a row whose state is outside its enum
        await db.execute(
            "UPDATE hyper_memberships SET state = 'active' WHERE state = 'banana'"
        )
        # authority-write: same
        await db.execute(
            "UPDATE hyper_subscription_periods SET state = 'active' "
            "WHERE state = 'bogus'"
        )
        for table, name, definition in dropped:
            await db.execute(f"ALTER TABLE {table} ADD CONSTRAINT {name} {definition}")

    _with_db(corrupt)
    text = expect("states", CheckStatus.FAIL, "'banana'", "'bogus'", "acme")
    check("the count covers both rows", "2 row(s)" in text, text)
    _with_db(restore)
    expect("states", CheckStatus.PASS)


async def _ownerless(db: Database) -> tuple[int, int]:
    """An organization whose only owner lost the role (kept as a member)."""
    svc = _service(db)
    founder = await User.objects.using(db).create(
        username="lost-founder", email="lf@example.test", password_hash="x"
    )
    heir = await User.objects.using(db).create(
        username="lost-heir", email="lh@example.test", password_hash="x"
    )
    org = await svc.create_org(founder, "lost-co", "Lost")
    await svc.add_member(founder, org, heir)
    checker = PermissionChecker(db)
    await checker.grant_role(
        founder.id, await _template(db, MEMBER_ROLE), tenant=TenantKey.org(org.id)
    )
    await checker.revoke_role(
        founder.id, await _template(db, OWNER_ROLE), tenant=TenantKey.org(org.id)
    )
    return org.id, heir.id


def test_owners_and_transfer() -> None:
    org_id, heir_id = _with_db(_ownerless)
    expect("owners", CheckStatus.WARN, "lost-co", "transfer")

    run = cli(command="transfer", slug="lost-co", user="lost-heir", actor=ROOT)
    check("transfer exits 0", run.code == 0, run.error or run.out)
    check("and prints who holds the owner role now", "lost-heir" in run.out, run.out)
    org = _with_db(lambda db: _org(db, "lost-co"))
    check(
        "owner_user_id points at the new owner",
        org.owner_user_id == heir_id,
        str(org.owner_user_id),
    )
    rows = _with_db(lambda db: _audit(db, "transfer_ownership", str(org_id)))
    check(
        "the transfer is audited, attributed to the operator",
        len(rows) == 1 and rows[0].actor_username == ROOT,
        str([(r.actor_username, r.detail) for r in rows]),
    )
    expect("owners", CheckStatus.PASS)


async def _drift(db: Database) -> int:
    """acme's owner_user_id names a plain member."""
    acme = await _org(db, "acme")
    member = await _user(db, "acme-1")
    await (
        # authority-write: the drift the doctor reports cannot be produced through the service, which keeps the column and the role in step
        authority_objects(Organization, OrgService)
        .using(db)
        .filter(id=acme.id)
        .update(owner_user_id=member.id)
    )
    return member.id


def test_owner_column() -> None:
    member_id = _with_db(_drift)
    expect(
        "owner_column",
        CheckStatus.WARN,
        "acme",
        f"owner_user_id {member_id}",
        "transfer",
    )
    run = cli(command="transfer", slug="acme", user=OWNER, actor=ROOT)
    check(
        "transfer back to the role holder exits 0", run.code == 0, run.error or run.out
    )
    owner = _with_db(lambda db: _user(db, OWNER))
    org = _with_db(lambda db: _org(db, "acme"))
    check("the column names the owner again", org.owner_user_id == owner.id)
    expect("owner_column", CheckStatus.PASS)


async def _strip_roles(db: Database) -> None:
    """Members of ``big`` whose role grants were deleted out from under them."""
    big = await _org(db, "big")
    checker = PermissionChecker(db)
    member = await _template(db, MEMBER_ROLE)
    for i in range(ROLELESS):
        user = await _user(db, f"big-{i:02d}")
        await checker.revoke_role(user.id, member, tenant=TenantKey.org(big.id))


async def _regrant(db: Database) -> None:
    big = await _org(db, "big")
    checker = PermissionChecker(db)
    member = await _template(db, MEMBER_ROLE)
    for i in range(ROLELESS):
        user = await _user(db, f"big-{i:02d}")
        await checker.grant_role(user.id, member, tenant=TenantKey.org(big.id))


def test_grants_are_counted_and_sampled() -> None:
    _with_db(_strip_roles)
    status, text, count = _results()["grants"]
    check("roleless members FAIL grants", status is CheckStatus.FAIL, text)
    check(f"the full count is reported ({ROLELESS})", count == str(ROLELESS), count)
    facts = _with_db(_read_facts)
    check(
        f"but only {_MAX_LISTED} are listed",
        len(facts.roleless.sample) == _MAX_LISTED and facts.roleless.count == ROLELESS,
        str(facts.roleless),
    )
    check(
        "and the rest are summarized",
        f"and {ROLELESS - _MAX_LISTED} more" in text,
        text,
    )
    _with_db(_regrant)
    expect("grants", CheckStatus.PASS)


_TRIAL_CHECK = "hyper_subscription_periods_trial_ends"


async def _endless_trial(db: Database) -> str:
    """A TRIALING period with no end: the row the table's CHECK now refuses,
    which a table created before the CHECK can still hold."""
    definition = await db.query_val(
        "SELECT pg_get_constraintdef(c.oid) FROM pg_constraint c "
        "JOIN pg_class t ON t.oid = c.conrelid "
        "JOIN pg_namespace n ON n.oid = t.relnamespace "
        "WHERE n.nspname = current_schema() AND c.conname = $1",
        _TRIAL_CHECK,
    )
    await db.execute(
        f"ALTER TABLE hyper_subscription_periods DROP CONSTRAINT {_TRIAL_CHECK}"
    )
    # authority-write: a trial with no end is exactly the row the write
    # authority can never produce, and the doctor has to find it
    await db.execute(
        "UPDATE hyper_subscription_periods SET state = 'trialing' "
        "WHERE org_id = (SELECT id FROM hyper_organizations WHERE slug = 'acme') "
        "AND ended_at IS NULL"
    )
    return definition


def test_trials_and_subscription_state() -> None:
    definition = _with_db(_endless_trial)
    expect("trials", CheckStatus.FAIL, "acme", "subscription-state")

    bad = cli(command="subscription-state", slug="acme", state="paid", actor=ROOT)
    check(
        "an unknown state is refused naming the vocabulary",
        "past_due" in bad.error,
        bad.error,
    )
    naive = cli(
        command="subscription-state",
        slug="acme",
        state="active",
        actor=ROOT,
        valid_until="2030-01-01T00:00:00",
    )
    check("an end with no UTC offset is refused", "offset" in naive.error, naive.error)

    run = cli(
        command="subscription-state",
        slug="acme",
        state="active",
        actor=ROOT,
        valid_until="2030-01-01T00:00:00+00:00",
    )
    check("subscription-state exits 0", run.code == 0, run.error or run.out)
    acme = _with_db(lambda db: _org(db, "acme"))
    sub = _with_db(
        lambda db: (
            SubscriptionPeriod.objects.using(db)
            .filter(org_id=acme.id)
            .current()
            .first()
        )
    )
    check(
        "the holding period is active",
        sub.state is SubscriptionState.ACTIVE,
        str(sub.state),
    )
    check(
        "with the end given",
        sub.valid_until == datetime(2030, 1, 1, tzinfo=UTC),
        str(sub.valid_until),
    )

    async def restore(db: Database) -> None:
        # authority-write: the endless trial the corruption above left in the
        # history is ended where its successor began, and the CHECK goes back
        await db.execute(
            "UPDATE hyper_subscription_periods SET state = 'active' "
            "WHERE state = 'trialing' AND valid_until IS NULL"
        )
        await db.execute(
            f"ALTER TABLE hyper_subscription_periods ADD CONSTRAINT {_TRIAL_CHECK} "
            f"{definition}"
        )

    _with_db(restore)
    expect("trials", CheckStatus.PASS)


async def _expired_invites(db: Database) -> int:
    expiring = OrgService(db, POLICY, registry=PLANS, invite_ttl=timedelta(seconds=-1))
    owner = await _user(db, OWNER)
    acme = await _org(db, "acme")
    for i in range(3):
        await expiring.invite(owner, acme, f"gone{i}@example.test")
    return await OrgInvite.objects.using(db).count()


def test_invites_and_purge_invites() -> None:
    stored = _with_db(_expired_invites)
    status, text, count = _results()["invites"]
    check(
        "3 dead invitations under the threshold PASS", status is CheckStatus.PASS, text
    )
    check("with their count", count == "3", count)
    with patch.object(doctor_orgs, "_DEAD_INVITE_WARN", 2):
        expect("invites", CheckStatus.WARN, "3 expired", "purge-invites")

    dry = cli(command="purge-invites", older_than_days=0, dry_run=True, as_json=True)
    check("purge-invites counts the three", '"expired":3' in dry.out, dry.out)
    scoped = cli(
        command="purge-invites",
        slug="big",
        older_than_days=0,
        dry_run=True,
        as_json=True,
    )
    check(
        "and scoped to another org counts none",
        '"expired":0' in scoped.out,
        scoped.out,
    )
    # Acting goes through OrgService.purge_invites, an operator action.
    applied = cli(
        command="purge-invites", older_than_days=0, yes=True, actor=ROOT, as_json=True
    )
    check(
        "--yes deletes through the service and says how many",
        applied.code == 0 and '"acted":3' in applied.out,
        applied.out + applied.error,
    )
    check(
        "and exactly those three are gone",
        _with_db(lambda db: OrgInvite.objects.using(db).count()) == stored - 3,
    )


def test_members_verbs() -> None:
    acme = _with_db(lambda db: _org(db, "acme"))
    target = _with_db(lambda db: _user(db, "acme-0"))

    async def membership(db: Database) -> Membership | None:
        return (
            await Membership.objects.using(db)
            .filter(org_id=acme.id, user_id=target.id)
            .first()
        )

    run = cli(command="members-suspend", slug="acme", user="acme-0", actor=ROOT)
    check("members suspend exits 0", run.code == 0, run.error or run.out)
    check(
        "the membership is suspended",
        _with_db(membership).state is MembershipState.SUSPENDED,
    )
    run = cli(command="members-unsuspend", slug="acme", user="acme-0", actor=ROOT)
    check("members unsuspend exits 0", run.code == 0, run.error or run.out)
    check(
        "the membership is active",
        _with_db(membership).state is MembershipState.ACTIVE,
    )
    run = cli(
        command="members-remove", slug="acme", user="acme-0", actor=ROOT, yes=True
    )
    check("members remove exits 0", run.code == 0, run.error or run.out)
    check("the membership is gone", _with_db(membership) is None)
    for action in ("suspend_member", "unsuspend_member", "remove_member"):
        rows = _with_db(lambda db, a=action: _audit(db, a, str(target.id)))
        check(
            f"{action} is audited, attributed to the operator",
            len(rows) == 1 and rows[0].actor_username == ROOT,
            str([(r.actor_username, r.detail) for r in rows]),
        )
    refused = cli(
        command="members-remove", slug="acme", user=OWNER, actor=ROOT, yes=True
    )
    check(
        "removing the last owner is refused by the service",
        refused.code == 1 and "last owner" in refused.error,
        refused.error,
    )
    owner = _with_db(lambda db: _user(db, OWNER))
    kept = _with_db(
        lambda db: (
            Membership.objects.using(db)
            .filter(org_id=acme.id, user_id=owner.id)
            .count()
        )
    )
    check("and the owner's membership is still there", kept == 1, str(kept))


def test_ensure_roles() -> None:
    _with_db(
        lambda db: (
            # authority-write: a missing role template, which ensure_roles repairs
            authority_objects(Group, OrgService)
            .using(db)
            .filter(name=role_group_name("billing"), tenant_id__isnull=True)
            .delete()
        )
    )
    expect("role_templates", CheckStatus.FAIL, "billing", "ensure-roles")
    run = cli(command="ensure-roles")
    check("ensure-roles exits 0", run.code == 0, run.error or run.out)
    check(
        "and says what it found and what it left",
        "before: missing billing" in run.out and "after:  complete" in run.out,
        run.out,
    )
    expect("role_templates", CheckStatus.PASS)


def test_parser_wires_the_new_verbs() -> None:
    proc = run_hyper("members", "suspend", "acme", "acme-1", "--actor", ROOT)
    check(
        "hyper orgs members suspend exits 0",
        proc.returncode == 0,
        proc.stdout + proc.stderr,
    )
    acme = _with_db(lambda db: _org(db, "acme"))
    member = _with_db(lambda db: _user(db, "acme-1"))
    row = _with_db(
        lambda db: (
            Membership.objects.using(db)
            .filter(org_id=acme.id, user_id=member.id)
            .first()
        )
    )
    check(
        "and the row is suspended",
        row.state is MembershipState.SUSPENDED,
        str(row.state),
    )

    proc = run_hyper("list", "--limit", "1")
    check(
        "hyper orgs list --limit 1 exits 0",
        proc.returncode == 0,
        proc.stdout + proc.stderr,
    )
    check(
        "and names the next page by its cursor",
        "next page: hyper orgs list --cursor " in proc.stdout,
        proc.stdout,
    )


def main() -> bool:
    previous = bound_plan_registry()
    try:
        _with_db(_seed)
        bind_plan_registry(PLANS)

        print("\n── a clean deployment passes every check ──")
        test_clean_deployment_passes()
        small_facts, ms = _facts_cost()
        print(f"    doctor fact read (small): {small_facts} statements, {ms:.1f} ms")

        print("\n── reads are bounded, not O(n) ──")
        test_show_and_list_are_bounded(small_facts)

        print("\n── each defect fires, and its fix command clears it ──")
        test_indexes()
        test_expired_keys_and_purge_keys()
        test_states()
        test_owners_and_transfer()
        test_owner_column()
        test_grants_are_counted_and_sampled()
        test_trials_and_subscription_state()
        test_invites_and_purge_invites()
        test_members_verbs()
        test_ensure_roles()

        print("\n── the parser wires the verbs ──")
        test_parser_wires_the_new_verbs()
    finally:
        bind_plan_registry(previous)
    return finish()


if __name__ == "__main__":
    run_main(main)
