"""Doctor checks: is the organizational layer actually operable here?

`hyper doctor` had thirty-odd checks in seven categories and not one of them
knew the organizations layer existed. A deployment could have it installed and
be half-broken in ways a catalog query answers in milliseconds — an index the
models declare silently absent, the role templates never seeded so every
membership write fails, a subscription naming a plan the code no longer
declares, a seat count below the members already using it — and the doctor
reported all green.

These checks read the deployment's own facts rather than its intentions: the
tables and indexes from the PostgreSQL catalogs, the role templates and the
rows from the tables themselves, the policy and the cache window from the
settings. Nothing is inferred from the fact that a module imports.

Every row-level question is asked the same way: one ``count(*)`` for the total,
all of them folded into a single statement, and a ``LIMIT``-ed sample read only
for a question whose count is not zero. A healthy deployment therefore costs a
fixed handful of statements however large it is, and an unhealthy one costs one
more bounded read per kind of problem — never a result set the size of the
membership table.

A database with no organization tables is not a failure: it is an application
that never installed the layer, which is the common case. Every database-backed
check reports SKIP with that reason, so `hyper doctor` on a plain application
stays quiet, and so does an offline run with no database configured.
"""

import asyncio
from dataclasses import dataclass, field

from hyperdjango.auth.user import Group, User, UserGroup
from hyperdjango.clock import utc_now
from hyperdjango.conf import SETTING_DEFINITIONS, get_setting
from hyperdjango.constraints import render_sql_literal
from hyperdjango.database import Database
from hyperdjango.doctor._registry import (
    CheckResult,
    CheckStatus,
    DoctorContext,
    doctor_check,
)
from hyperdjango.keybuilder import injective_join
from hyperdjango.metering import Meter, MeterDimension, MeterQuota, QuotaSource
from hyperdjango.models import _index_ddl_name
from hyperdjango.orgs.api_keys import OrgAPIKeyMixin
from hyperdjango.orgs.lifecycle import in_service_sql
from hyperdjango.orgs.models import (
    LIFECYCLE,
    ORG_ENTITY,
    ORG_MODELS,
    ORG_SHARED_MODELS,
    PENDING_DELETION,
    Membership,
    MembershipState,
    Organization,
    OrgInvite,
    OrgSlugAlias,
    SubscriptionPeriod,
    SubscriptionState,
)
from hyperdjango.orgs.operator_reads import (
    KeyTable,
    discover_api_key_tables,
    key_expired_sql,
    read_role_templates,
)
from hyperdjango.orgs.plans import Enforcement, bound_plan_registry
from hyperdjango.orgs.policy import OrgPolicy, OrgPolicyError, SignupMode
from hyperdjango.orgs.roles import role_group_name
from hyperdjango.orgs.service import ORG_ROLE_PERMISSIONS, OWNER_ROLE
from hyperdjango.tenantref import TenantKind
from hyperdjango.timeline import StatusEvent

CATEGORY = "orgs"

#: The index the "at most one default membership per user" invariant rests on.
#: ``ensure_org_tables`` creates it with the table, but an index creation that
#: failed once — a duplicate left by an older build, a permission problem — is
#: not retried, so the table can exist without it and every write still
#: succeeds. Then two defaults appear and the session materializer picks one at
#: random.
_DEFAULT_MEMBERSHIP_INDEX = "idx_membership_default"

#: How many offending rows a check names before it stops listing them. The
#: point of the detail line is to start an investigation, not to hold the whole
#: result set; the total is always reported beside it.
_MAX_LISTED = 10

#: Expired, never-accepted invitations are harmless one at a time — the token
#: is refused — and a table that keeps collecting them is a table nobody
#: sweeps. Above this many the check says so.
_DEAD_INVITE_WARN = 1000

#: Above this many seconds, a revoked organization API key keeps authenticating
#: on other worker processes long enough to be worth saying out loud. The
#: setting's own maximum is higher: this is the line between "a few seconds of
#: convergence" and "a window someone should have chosen deliberately".
_API_KEY_TTL_WARN_SECONDS = 60

_TTL_SETTING = "ORG_API_KEY_CACHE_TTL_SECONDS"

#: How an operator reaches a superuser actor for the fix commands below.
_ACTOR = "--actor <superuser>"


@dataclass(slots=True, frozen=True)
class Finding:
    """How many rows have one problem, and the first few of them by name."""

    count: int = 0
    sample: tuple[str, ...] = ()

    def detail(self) -> str:
        listed = " | ".join(self.sample)
        more = self.count - len(self.sample)
        return listed + (f" | … and {more} more" if more > 0 else "")


@dataclass(slots=True, frozen=True)
class ExpectedIndex:
    """One index a model declares, as the catalog must show it.

    ``name`` is empty for a UNIQUE constraint declared inline on the column or
    through ``unique_together``: PostgreSQL names those itself, so they are
    matched by their column set instead.
    """

    table: str
    name: str
    columns: tuple[str, ...]
    unique: bool

    def describe(self) -> str:
        what = "UNIQUE " if self.unique else ""
        label = self.name or f"{what}({', '.join(self.columns)})"
        return f"{self.table}.{label}"


@dataclass(slots=True, frozen=True)
class CatalogIndex:
    """One index the catalog holds on a table the checks care about."""

    table: str
    name: str
    columns: frozenset[str]
    unique: bool
    partial: bool


@dataclass(slots=True, frozen=True)
class KeyTableFacts:
    """What one organization API-key table looks like."""

    table: str
    missing_indexes: tuple[str, ...] = ()
    #: Keys past their ``expires_at`` that still say ``is_active``. The
    #: verifier refuses them, so they do not authenticate — but every listing
    #: and every count of "live integrations" includes them.
    expired_active: Finding = field(default_factory=Finding)
    #: Set when ``expires_at`` has a type the expiry comparison cannot read.
    unreadable_type: str = ""


@dataclass(slots=True, frozen=True)
class OrgFacts:
    """Everything the database can say about this deployment's organizations.

    Gathered in one connection by one pass, because several checks asking the
    same database over several connections is that much more latency for the
    same answers — and because a fact read at a different instant from the fact
    it is compared against is not a comparison.

    ``installed`` is False when none of the layer's tables exist, which is what
    an application that never installed it looks like; ``error`` carries the
    reason when the catalogs could not be read at all.
    """

    installed: bool = False
    error: str = ""
    #: True when the row-level reads actually ran. They cannot when a table is
    #: missing — every one of them joins something that is not there — so the
    #: checks that depend on them report SKIP rather than a PASS they did not
    #: earn.
    derived_read: bool = False
    missing_tables: tuple[str, ...] = ()
    default_index_present: bool = False
    missing_indexes: tuple[str, ...] = ()
    #: Users holding more than one default membership. Asked only when the
    #: partial unique index that forbids it is absent.
    duplicate_defaults: Finding = field(default_factory=Finding)
    key_tables: tuple[KeyTableFacts, ...] = ()
    missing_roles: tuple[str, ...] = ()
    role_permission_gaps: tuple[str, ...] = ()
    ownerless: Finding = field(default_factory=Finding)
    owner_drift: Finding = field(default_factory=Finding)
    orphans: Finding = field(default_factory=Finding)
    active_memberships: int = 0
    roleless: Finding = field(default_factory=Finding)
    bad_membership_state: Finding = field(default_factory=Finding)
    bad_subscription_state: Finding = field(default_factory=Finding)
    endless_trials: Finding = field(default_factory=Finding)
    dead_invites: int = 0
    oversubscribed: Finding = field(default_factory=Finding)
    #: Organizations whose deletion is scheduled, and those whose grace ran
    #: out more than a day ago — which only a purge job not running leaves.
    pending_deletions: int = 0
    #: Live slug aliases, and those naming a slug another organization now
    #: holds — which the rename's slug lock makes impossible to write.
    live_aliases: int = 0
    alias_conflicts: Finding = field(default_factory=Finding)
    overdue_deletions: Finding = field(default_factory=Finding)
    subscription_plans: frozenset[str] = frozenset()
    declared_meters: frozenset[str] = field(default_factory=frozenset)
    declared_dimensions: frozenset[str] = field(default_factory=frozenset)


def expected_indexes(model_cls: type, table: str) -> list[ExpectedIndex]:
    """Every index ``generate_ddl_for_model`` creates for a model on ``table``.

    Derived from the model's metadata by the same rules the DDL generator
    applies, so a model that gains or loses an index changes what is checked
    without this module being edited. ``table`` is passed separately because an
    abstract model — the API-key mixin — declares indexes for a table that only
    the application names.
    """
    meta = model_cls._meta
    found: list[ExpectedIndex] = []
    for name, column in meta.fields.items():
        if column.primary_key:
            continue
        if column.unique:
            found.append(ExpectedIndex(table, "", (name,), True))
        if column.index:
            found.append(ExpectedIndex(table, f"idx_{table}_{name}", (name,), False))
    for columns in meta.unique_together:
        found.append(ExpectedIndex(table, "", tuple(columns), True))
    for idx in meta.indexes:
        found.append(
            ExpectedIndex(
                table,
                _index_ddl_name(table, idx),
                tuple(f.lstrip("-") for f in idx.fields),
                idx.unique,
            )
        )
    return found


def _missing(
    expected: list[ExpectedIndex], present: list[CatalogIndex]
) -> tuple[str, ...]:
    """The expected indexes the catalog does not hold, each described."""
    by_name = {(ix.table, ix.name): ix for ix in present}
    absent: list[str] = []
    for want in expected:
        if want.name:
            have = by_name.get((want.table, want.name))
            if have is None:
                absent.append(want.describe())
            elif have.unique != want.unique:
                absent.append(
                    f"{want.describe()} (present but "
                    f"{'not ' if want.unique else ''}unique)"
                )
            continue
        cols = frozenset(want.columns)
        if not any(
            ix.table == want.table
            and ix.unique
            and not ix.partial
            and ix.columns == cols
            for ix in present
        ):
            absent.append(want.describe())
    return tuple(absent)


async def _gather(database_url: str) -> OrgFacts:
    """Read every organization fact this doctor run needs, in one connection."""
    db = Database(database_url, min_size=1, max_size=2)
    await db.connect()
    try:
        return await _read_facts(db)
    finally:
        await db.disconnect()


async def _absent_tables(db: Database, tables: list[str]) -> set[str]:
    rows = await db.query(
        "SELECT t FROM unnest($1::text[]) AS t WHERE to_regclass(t) IS NULL",
        tables,
    )
    return {str(row["t"]) for row in rows}


async def _catalog_indexes(db: Database, tables: list[str]) -> list[CatalogIndex]:
    """Every index on ``tables`` in the current schema, with its column set."""
    rows = await db.query(
        "SELECT c.relname AS tbl, i.relname AS idx, x.indisunique AS uniq, "
        "x.indpred IS NOT NULL AS partial, "
        "array_to_string(ARRAY("
        "  SELECT a.attname::text FROM unnest(x.indkey::int2[]) AS k(attnum) "
        "  JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = k.attnum"
        "), ',') AS cols "
        "FROM pg_index x "
        "JOIN pg_class c ON c.oid = x.indrelid "
        "JOIN pg_class i ON i.oid = x.indexrelid "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = current_schema() AND c.relname = ANY($1::text[])",
        tables,
    )
    return [
        CatalogIndex(
            table=str(row["tbl"]),
            name=str(row["idx"]),
            columns=frozenset(c for c in str(row["cols"]).split(",") if c),
            unique=bool(row["uniq"]),
            partial=bool(row["partial"]),
        )
        for row in rows
    ]


async def _read_facts(db: Database) -> OrgFacts:
    org_tables = [model_cls._meta.table for model_cls in ORG_MODELS]
    rbac_tables = [UserGroup._meta.table, Group._meta.table]
    # The status timeline the organizations' lifecycle lives on: every
    # in-service read below asks it, so it is as required as the layer's own.
    shared_tables = [model_cls._meta.table for model_cls in ORG_SHARED_MODELS]
    absent = await _absent_tables(db, org_tables + rbac_tables + shared_tables)
    if all(table in absent for table in org_tables):
        return OrgFacts(installed=False)
    missing = [table for table in org_tables + shared_tables if table in absent]

    key_tables = await discover_api_key_tables(db) if not missing else ()
    catalog = await _catalog_indexes(
        db,
        [t for t in org_tables if t not in absent] + [kt.table for kt in key_tables],
    )
    index_present = any(ix.name == _DEFAULT_MEMBERSHIP_INDEX for ix in catalog)
    if missing:
        # A partial schema: every row-level read below joins a table that is
        # not there, so it would fail as a query error rather than as a
        # finding. Report the missing tables — which is the finding — and let
        # the rest say they could not be answered.
        return OrgFacts(
            installed=True,
            missing_tables=tuple(missing),
            default_index_present=index_present,
        )

    expected = [
        want
        for model_cls in ORG_MODELS
        for want in expected_indexes(model_cls, model_cls._meta.table)
    ]
    missing_indexes = _missing(expected, catalog)

    roles = await read_role_templates(db)
    has_grants = not any(table in absent for table in rbac_tables)
    # One reading of the platform's clock for every question of this run
    # (the module comment above the row-level reads says why it is not now()).
    at = render_sql_literal(utc_now())
    questions = _questions(has_grants, index_present, at)
    counts = await _read_counts(db, questions, at)
    facts = await _read_samples(db, questions, counts)
    keys = await _read_key_tables(db, key_tables, catalog, at)

    plan_rows = await db.query(
        f"SELECT DISTINCT s.plan FROM {_SUB} s WHERE {_holding(at)}"  # noqa: S608 — table name from the model
    )
    meters, dimensions = await _read_meters(db)

    return OrgFacts(
        installed=True,
        derived_read=True,
        default_index_present=index_present,
        missing_indexes=missing_indexes,
        duplicate_defaults=facts["duplicate_defaults"],
        key_tables=keys,
        missing_roles=roles.missing_roles,
        role_permission_gaps=roles.gaps,
        ownerless=facts["ownerless"],
        owner_drift=facts["owner_drift"],
        orphans=facts["orphans"],
        active_memberships=counts["active_memberships"],
        roleless=facts["roleless"],
        bad_membership_state=facts["bad_membership_state"],
        bad_subscription_state=facts["bad_subscription_state"],
        endless_trials=facts["endless_trials"],
        dead_invites=counts["dead_invites"],
        oversubscribed=facts["oversubscribed"],
        pending_deletions=counts["pending_deletions"],
        live_aliases=counts["live_aliases"],
        alias_conflicts=facts["alias_conflicts"],
        overdue_deletions=facts["overdue_deletions"],
        subscription_plans=frozenset(str(row["plan"]) for row in plan_rows),
        declared_meters=meters,
        declared_dimensions=dimensions,
    )


# ── Row-level reads ──────────────────────────────────────────────────────
#
# Each problem is a FROM/WHERE over the layer's tables, written once and used
# twice: inside count(*) in the one statement every run issues, and behind a
# LIMIT in the sample read issued only when that count is not zero. Writing it
# twice would let the count and the list disagree about what they count.
#
# The constants they compare against (enum values, the owner role's name) are
# the code's own, so they are written into the SQL as literals rather than
# bound: that keeps each question self-contained, whichever statement it is
# placed in.
#
# So is the instant they judge "now" at (``at``): the literal of ONE reading
# of the PLATFORM's clock (``hyperdjango.clock.utc_now``), taken once per run.
# Periods, aliases, invitations and lifecycle events are written on that clock
# and judged on it everywhere else in the layer; read against the database's
# ``now()`` instead, a host whose clock is skewed from the database's -- or a
# test that moved the platform's clock -- would see the doctor count a trial,
# an alias or a suspension the rest of the platform has already ended.

_ORG = Organization._meta.table
_MEMBER = Membership._meta.table
_INVITE = OrgInvite._meta.table
_SUB = SubscriptionPeriod._meta.table


def _holding(at: str) -> str:
    """SQL: subscription period ``s`` holds at ``at`` — the ledger's own
    definition of current, ``at`` inside ``[valid_from, valid_until)``."""
    return f"s.valid_from <= {at} AND (s.valid_until IS NULL OR s.valid_until > {at})"


_USER = User._meta.table
_UG = UserGroup._meta.table
_GROUP = Group._meta.table


def _lit(value: str) -> str:
    """A code constant as a SQL string literal."""
    return "'" + value.replace("'", "''") + "'"


def _lits(values: list[str]) -> str:
    return "ARRAY[" + ", ".join(_lit(v) for v in values) + "]::text[]"


_ACTIVE = _lit(MembershipState.ACTIVE.value)
_OWNER = _lit(role_group_name(OWNER_ROLE))
#: SQL: the kind an organization-scoped grant is stored under.
_ORG_KIND = _lit(TenantKind.ORGANIZATION.value)
_EVENTS = StatusEvent._meta.table
_ALIAS = OrgSlugAlias._meta.table


def _in_service(at: str) -> str:
    """SQL: organization ``o`` is in service at ``at`` — no lifecycle event
    holds it out."""
    return in_service_sql("o.id", at)


def _alias_live(at: str) -> str:
    """SQL: alias ``a`` still answers at ``at``."""
    return f"a.valid_from <= {at} AND (a.valid_until IS NULL OR a.valid_until > {at})"


#: SQL: status event ``e`` is an organization's open scheduled deletion.
_PENDING_DELETION = (
    f"e.entity_type = {_lit(ORG_ENTITY)} AND e.category = {_lit(LIFECYCLE)} "
    f"AND e.status = {_lit(PENDING_DELETION)} AND e.ended_at IS NULL"
)


def _owner_exists(*, holder: str = "") -> str:
    """SQL: organization ``o`` has an active member holding the owner role.

    ``holder`` narrows it to one user column, which is how "the user
    ``owner_user_id`` names is one of them" is asked.
    """
    narrowed = f" AND m2.user_id = {holder}" if holder else ""
    return (
        f"EXISTS (SELECT 1 FROM {_MEMBER} m2 "
        f"JOIN {_UG} ug ON ug.user_id = m2.user_id "
        f"AND ug.tenant_kind = {_ORG_KIND} AND ug.tenant_id = m2.org_id "
        f"JOIN {_GROUP} g ON g.id = ug.group_id "
        f"WHERE m2.org_id = o.id AND m2.state = {_ACTIVE} "
        f"AND g.name = {_OWNER}{narrowed})"
    )


@dataclass(slots=True, frozen=True)
class _Question:
    """One row-level question: its FROM/WHERE, and what a sample row shows."""

    key: str
    #: ``FROM … WHERE …`` — counted with count(*), sampled with ``select``.
    body: str
    select: str
    order: str
    #: ``str.format`` template over the selected column names.
    render: str


def _questions(has_grants: bool, index_present: bool, at: str) -> list[_Question]:
    """Every row-level question this database can be asked.

    The three that read role grants need the RBAC junction; the duplicate-
    default question is only worth a scan when the index that forbids
    duplicates is absent.
    """
    found = [
        _Question(
            "orphans",
            f"FROM {_MEMBER} m LEFT JOIN {_ORG} o ON o.id = m.org_id "
            f"LEFT JOIN {_USER} u ON u.id = m.user_id "
            f"WHERE o.id IS NULL OR u.id IS NULL",
            "m.id, m.org_id, m.user_id",
            "m.id",
            "membership {id} → org {org_id}, user {user_id}",
        ),
        _Question(
            "bad_membership_state",
            f"FROM {_MEMBER} m WHERE m.state <> ALL("
            f"{_lits([s.value for s in MembershipState])})",
            "m.id, m.org_id, m.state",
            "m.id",
            "membership {id} (org {org_id}): {state!r}",
        ),
        _Question(
            "bad_subscription_state",
            f"FROM {_SUB} s JOIN {_ORG} o ON o.id = s.org_id "
            f"WHERE s.state <> ALL({_lits([s.value for s in SubscriptionState])})",
            "o.slug, s.state",
            "o.slug",
            "{slug}: {state!r}",
        ),
        _Question(
            # A trial is a period that ends; one with no end would entitle its
            # plan forever. The table's CHECK refuses it on every write — this
            # finds rows a table created before that constraint still holds.
            "endless_trials",
            f"FROM {_SUB} s JOIN {_ORG} o ON o.id = s.org_id "
            f"WHERE s.state = {_lit(SubscriptionState.TRIALING.value)} "
            f"AND s.valid_until IS NULL",
            "o.slug, s.id",
            "s.id",
            "{slug}: trial period {id} has no end",
        ),
        _Question(
            "alias_conflicts",
            f"FROM {_ALIAS} a JOIN {_ORG} o ON o.slug = a.slug "
            f"WHERE {_alias_live(at)} AND o.id <> a.org_id",
            "a.slug, a.org_id, o.id AS holder",
            "a.slug",
            "{slug}: alias of org {org_id}, slug of org {holder}",
        ),
        _Question(
            "overdue_deletions",
            f"FROM {_EVENTS} e JOIN {_ORG} o ON o.id = e.entity_id "
            f"WHERE {_PENDING_DELETION} "
            f"AND e.due_at < {at} - interval '1 day'",
            "o.slug, e.due_at AS due",
            "o.slug",
            "{slug}: due since {due}",
        ),
        _Question(
            "oversubscribed",
            f"FROM (SELECT o.slug, s.seats, count(m.id) AS active FROM {_SUB} s "
            f"JOIN {_ORG} o ON o.id = s.org_id "
            f"LEFT JOIN {_MEMBER} m ON m.org_id = s.org_id AND m.state = {_ACTIVE} "
            f"WHERE s.seats > 0 AND {_holding(at)} GROUP BY o.slug, s.seats "
            f"HAVING count(m.id) > s.seats) q",
            "q.slug, q.active, q.seats",
            "q.slug",
            "{slug}: {active} active members, {seats} seats",
        ),
    ]
    if not index_present:
        found.append(
            _Question(
                "duplicate_defaults",
                f"FROM (SELECT m.user_id, count(*) AS n FROM {_MEMBER} m "
                f"WHERE m.is_default GROUP BY m.user_id HAVING count(*) > 1) q",
                "q.user_id, q.n",
                "q.user_id",
                "user {user_id}: {n} default memberships",
            )
        )
    if has_grants:
        found += [
            _Question(
                "roleless",
                f"FROM {_MEMBER} m JOIN {_ORG} o ON o.id = m.org_id "
                f"WHERE m.state = {_ACTIVE} AND {_in_service(at)} AND NOT EXISTS ("
                f"SELECT 1 FROM {_UG} ug "
                f"WHERE ug.user_id = m.user_id AND ug.tenant_kind = {_ORG_KIND} "
                f"AND ug.tenant_id = m.org_id)",
                "o.slug, m.user_id",
                "o.slug, m.user_id",
                "{slug}: user {user_id}",
            ),
            _Question(
                "ownerless",
                f"FROM {_ORG} o WHERE {_in_service(at)} AND NOT {_owner_exists()}",
                "o.slug",
                "o.slug",
                "{slug}",
            ),
            _Question(
                "owner_drift",
                f"FROM {_ORG} o WHERE {_owner_exists()} AND (o.owner_user_id IS NULL "
                f"OR NOT {_owner_exists(holder='o.owner_user_id')})",
                "o.slug, o.owner_user_id, (SELECT min(m3.user_id) "
                f"FROM {_MEMBER} m3 JOIN {_UG} ug3 ON ug3.user_id = m3.user_id "
                f"AND ug3.tenant_kind = {_ORG_KIND} AND ug3.tenant_id = m3.org_id "
                f"JOIN {_GROUP} g3 ON g3.id = ug3.group_id "
                f"WHERE m3.org_id = o.id AND m3.state = {_ACTIVE} "
                f"AND g3.name = {_OWNER}) AS holder",
                "o.slug",
                "{slug}: owner_user_id {owner_user_id}, owner role held by user {holder}",
            ),
        ]
    return found


async def _read_counts(
    db: Database, questions: list[_Question], at: str
) -> dict[str, int]:
    """Every total, in ONE statement: a scalar subquery per question."""
    parts = [f"(SELECT count(*) {q.body}) AS {q.key}" for q in questions]
    parts.append(
        f"(SELECT count(*) FROM {_MEMBER} m JOIN {_ORG} o ON o.id = m.org_id "
        f"WHERE m.state = {_ACTIVE} AND {_in_service(at)}) AS active_memberships"
    )
    parts.append(
        f"(SELECT count(*) FROM {_INVITE} i WHERE i.accepted_at IS NULL "
        f"AND i.revoked_at IS NULL AND i.expires_at < {at}) AS dead_invites"
    )
    parts.append(
        f"(SELECT count(*) FROM {_EVENTS} e WHERE {_PENDING_DELETION}) "
        f"AS pending_deletions"
    )
    parts.append(
        f"(SELECT count(*) FROM {_ALIAS} a WHERE {_alias_live(at)}) AS live_aliases"
    )
    row = await db.query_one("SELECT " + ", ".join(parts))
    return {str(key): int(value or 0) for key, value in row.items()}


async def _read_samples(
    db: Database, questions: list[_Question], counts: dict[str, int]
) -> dict[str, Finding]:
    """The first few rows of each question whose count is not zero.

    A question this database was not asked (no RBAC junction, the default
    index present) is an empty finding, the same as a question it answered
    with nothing.
    """
    found: dict[str, Finding] = {
        key: Finding()
        for key in ("duplicate_defaults", "roleless", "ownerless", "owner_drift")
    }
    for question in questions:
        total = counts[question.key]
        if total == 0:
            found[question.key] = Finding()
            continue
        rows = await db.query(
            f"SELECT {question.select} {question.body} "
            f"ORDER BY {question.order} LIMIT $1",
            _MAX_LISTED,
        )
        found[question.key] = Finding(
            count=total,
            sample=tuple(question.render.format(**row) for row in rows),
        )
    return found


async def _read_key_tables(
    db: Database,
    key_tables: tuple[KeyTable, ...],
    catalog: list[CatalogIndex],
    at: str,
) -> tuple[KeyTableFacts, ...]:
    """Each API-key table's indexes and its keys that expired but stay active."""
    facts: list[KeyTableFacts] = []
    for kt in key_tables:
        missing = _missing(expected_indexes(OrgAPIKeyMixin, kt.table), catalog)
        try:
            expired = key_expired_sql(kt.expires_type, "k.expires_at", at)
        except ValueError:
            facts.append(
                KeyTableFacts(kt.table, missing, unreadable_type=kt.expires_type)
            )
            continue
        body = f"FROM {kt.table} k WHERE k.is_active AND {expired}"  # noqa: S608 — table from the catalog
        total = int(await db.query_val(f"SELECT count(*) {body}") or 0)
        sample: tuple[str, ...] = ()
        if total:
            rows = await db.query(
                f"SELECT k.id, k.org_id, k.key_prefix {body} ORDER BY k.id LIMIT $1",
                _MAX_LISTED,
            )
            sample = tuple(
                f"key {row['id']} ({row['key_prefix']}) of org {row['org_id']}"
                for row in rows
            )
        facts.append(KeyTableFacts(kt.table, missing, Finding(total, sample)))
    return tuple(facts)


async def _read_meters(db: Database) -> tuple[frozenset[str], frozenset[str]]:
    """The meters and ``meter:dimension`` pairs this database declares."""
    meter_table = Meter._meta.table
    if not await db.query_val("SELECT to_regclass($1) IS NOT NULL", meter_table):
        return frozenset(), frozenset()
    meters = await db.query(f"SELECT name FROM {meter_table}")  # noqa: S608 — table name from the model
    dims = await db.query(
        f"SELECT m.name AS meter, d.name AS dimension "  # noqa: S608 — table names from the models
        f"FROM {MeterDimension._meta.table} d "
        f"JOIN {meter_table} m ON m.id = d.meter_id"
    )
    return (
        frozenset(str(row["name"]) for row in meters),
        frozenset(f"{row['meter']}:{row['dimension']}" for row in dims),
    )


def _facts(ctx: DoctorContext) -> OrgFacts:
    """The database facts, or an ``OrgFacts`` saying why there are none."""
    if ctx.skip_db or not ctx.database_url:
        return OrgFacts(
            error="Database checks skipped" if ctx.skip_db else "No DATABASE_URL set"
        )
    try:
        return asyncio.run(_gather(ctx.database_url))
    # blind-except: an introspection that cannot reach the catalogs reports SKIP with the reason rather than aborting the doctor run; the database category already reports connectivity itself.
    except Exception as e:
        return OrgFacts(error=f"{type(e).__name__}: {e}")


def _skip(name: str, message: str, hint: str = "") -> CheckResult:
    return CheckResult(
        name=name,
        category=CATEGORY,
        status=CheckStatus.SKIP,
        message=message,
        hint=hint,
    )


def _result(
    name: str,
    status: CheckStatus,
    message: str,
    *,
    detail: str = "",
    hint: str = "",
    count: int | None = None,
) -> CheckResult:
    return CheckResult(
        name=name,
        category=CATEGORY,
        status=status,
        message=message,
        detail=detail,
        hint=hint,
        metric_value="" if count is None else str(count),
    )


def _not_installed(*names: str, facts: OrgFacts) -> list[CheckResult]:
    """The SKIP results for a database that has no organizations in it."""
    reason = facts.error or "No organization tables in this database"
    return [_skip(name, reason) for name in names]


#: Every verdict the one introspection pass produces, in report order.
SCHEMA_CHECKS = (
    "tables",
    "api_keys",
    "role_templates",
    "states",
    "orphaned",
    "owners",
    "owner_column",
    "grants",
    "seats",
    "trials",
    "deletions",
    "aliases",
    "invites",
    "plans",
)


@doctor_check(CATEGORY, "schema", order=10)
def check_org_schema(ctx: DoctorContext) -> list[CheckResult]:
    """Every check one database read answers.

    Registered as one function because they share one introspection pass: the
    alternative is a connection per question about the same rows, at as many
    different instants.
    """
    facts = _facts(ctx)
    if not facts.installed:
        return _not_installed(*SCHEMA_CHECKS, facts=facts)

    if not facts.derived_read:
        # The schema is incomplete. Report that, and say plainly that the
        # row-level questions were not asked — a PASS here would be a verdict
        # about rows nothing read.
        return [
            _tables_result(facts),
            *(
                _skip(
                    name,
                    "Not checked — the schema is incomplete",
                    hint="Fix the tables above and re-run",
                )
                for name in SCHEMA_CHECKS[1:]
            ),
        ]

    return [
        _tables_result(facts),
        _api_keys_result(facts),
        _role_template_result(facts),
        _state_result(facts),
        _orphan_result(facts),
        _owners_result(facts),
        _owner_column_result(facts),
        _grants_result(facts),
        _seat_result(facts),
        _trials_result(facts),
        _deletions_result(facts),
        _aliases_result(facts),
        _invites_result(facts),
        _plan_result(facts),
    ]


def _tables_result(facts: OrgFacts) -> CheckResult:
    if facts.missing_tables:
        return _result(
            "tables",
            CheckStatus.FAIL,
            f"{len(facts.missing_tables)} organization table(s) missing",
            detail=", ".join(facts.missing_tables),
            hint="Run: hyper setup (or call ensure_org_tables at startup)",
        )
    if facts.missing_indexes:
        detail = ", ".join(facts.missing_indexes)
        if not facts.default_index_present:
            detail += (
                f". {_DEFAULT_MEMBERSHIP_INDEX} is the partial UNIQUE index that "
                "makes 'a user has at most one default membership' true in the "
                "database. Without it two default memberships are accepted and "
                "the session materializer picks whichever the planner returns "
                "first, so a user's active organization changes between logins"
            )
            if facts.duplicate_defaults.count:
                detail += (
                    f" — and {facts.duplicate_defaults.count} user(s) already "
                    f"hold more than one: {facts.duplicate_defaults.detail()}"
                )
        return _result(
            "tables",
            CheckStatus.FAIL,
            f"{len(facts.missing_indexes)} declared organization index(es) missing",
            detail=detail,
            hint="Run: hyper setup (CREATE INDEX IF NOT EXISTS recreates a named "
            "index). A missing UNIQUE constraint is not re-added to a table "
            "that already exists: ALTER TABLE <table> ADD UNIQUE (<columns>)",
            count=len(facts.missing_indexes),
        )
    declared = sum(len(expected_indexes(m, m._meta.table)) for m in ORG_MODELS)
    return _result(
        "tables",
        CheckStatus.PASS,
        f"All {len(ORG_MODELS)} organization tables present, with all "
        f"{declared} declared indexes",
    )


def _api_keys_result(facts: OrgFacts) -> CheckResult:
    if not facts.key_tables:
        return _skip(
            "api_keys",
            "No organization API-key table in this schema",
            hint="A table with a key_hash column and a foreign key to "
            f"{_ORG} is one; none was found, so there is nothing to check",
        )
    missing = [ix for kt in facts.key_tables for ix in kt.missing_indexes]
    unreadable = [
        f"{kt.table}.expires_at is {kt.unreadable_type}, declared "
        f"timestamp with time zone (ALTER TABLE {kt.table} ALTER COLUMN "
        f"expires_at TYPE timestamptz USING NULLIF(expires_at, '')::timestamptz)"
        for kt in facts.key_tables
        if kt.unreadable_type
    ]
    expired = sum(kt.expired_active.count for kt in facts.key_tables)
    names = ", ".join(kt.table for kt in facts.key_tables)
    if missing or unreadable:
        return _result(
            "api_keys",
            CheckStatus.FAIL,
            f"API-key table(s) {names}: {len(missing)} declared index(es) "
            "missing" + (", expiry unreadable" if unreadable else ""),
            detail=" | ".join(missing + unreadable),
            hint="Run: hyper setup with the application loaded (the key model "
            "is the application's). Without key_hash UNIQUE two keys can share a "
            "verifier; without the partial name indexes a member can mint two "
            "live keys under one name.",
            count=len(missing),
        )
    if expired:
        detail = " ; ".join(
            f"{kt.table}: {kt.expired_active.detail()}"
            for kt in facts.key_tables
            if kt.expired_active.count
        )
        return _result(
            "api_keys",
            CheckStatus.WARN,
            f"{expired} API key(s) past expires_at still marked active",
            detail=detail,
            hint="The verifier refuses them, but every listing counts them as "
            "live integrations. Run: hyper orgs purge-keys --older-than-days 0 "
            f"--app <module>:<app> {_ACTOR} --yes",
            count=expired,
        )
    return _result(
        "api_keys",
        CheckStatus.PASS,
        f"API-key table(s) {names}: every declared index present, no expired "
        "key still marked active",
        count=0,
    )


def _role_template_result(facts: OrgFacts) -> CheckResult:
    if facts.missing_roles:
        return _result(
            "role_templates",
            CheckStatus.FAIL,
            f"{len(facts.missing_roles)} role template(s) missing",
            detail=", ".join(facts.missing_roles),
            hint="Run: hyper orgs ensure-roles (or call ensure_org_roles(db) at "
            "startup; the installer's startup hook does it for you)",
        )
    if facts.role_permission_gaps:
        return _result(
            "role_templates",
            CheckStatus.WARN,
            f"{len(facts.role_permission_gaps)} role template(s) below "
            "their declared permissions",
            detail=" | ".join(facts.role_permission_gaps),
            hint="Run: hyper orgs ensure-roles to re-grant them, or keep the "
            "difference deliberately if the application narrowed a role",
        )
    return _result(
        "role_templates",
        CheckStatus.PASS,
        f"All {len(ORG_ROLE_PERMISSIONS)} role templates seeded with their permissions",
    )


def _state_result(facts: OrgFacts) -> CheckResult:
    member = facts.bad_membership_state
    sub = facts.bad_subscription_state
    total = member.count + sub.count
    if not total:
        return _result(
            "states",
            CheckStatus.PASS,
            "Every membership and subscription state is in its vocabulary",
            count=0,
        )
    parts: list[str] = []
    if member.count:
        parts.append(f"{member.count} membership(s): {member.detail()}")
    if sub.count:
        parts.append(f"{sub.count} subscription(s): {sub.detail()}")
    return _result(
        "states",
        CheckStatus.FAIL,
        f"{total} row(s) hold a state outside its enum",
        detail=" ; ".join(parts),
        hint="Such a row cannot be read as a model, so every roster, login and "
        "service write that loads it fails. The service cannot load it to fix "
        f"it either: UPDATE {_MEMBER} SET state = 'suspended' WHERE id IN "
        f"(…), then hyper orgs members unsuspend <slug> <user> {_ACTOR}; for a "
        f"subscription period UPDATE {_SUB} SET state = 'past_due' WHERE id IN "
        f"(…), then hyper orgs subscription-state <slug> <state> {_ACTOR}",
        count=total,
    )


def _orphan_result(facts: OrgFacts) -> CheckResult:
    if not facts.orphans.count:
        return _result(
            "orphaned",
            CheckStatus.PASS,
            "No membership names a missing organization or user",
            count=0,
        )
    return _result(
        "orphaned",
        CheckStatus.WARN,
        f"{facts.orphans.count} membership(s) naming a missing row",
        detail=facts.orphans.detail(),
        hint="Both foreign keys cascade, so a database built by hyper setup "
        "cannot produce these: a table created before the constraints, a "
        "restore in the wrong order, or a DELETE under "
        "session_replication_role = replica can. Delete the rows, then run "
        "hyper setup to put the constraints back.",
        count=facts.orphans.count,
    )


def _owners_result(facts: OrgFacts) -> CheckResult:
    if not facts.ownerless.count:
        return _result(
            "owners",
            CheckStatus.PASS,
            "Every active organization has an active owner",
            count=0,
        )
    return _result(
        "owners",
        CheckStatus.WARN,
        f"{facts.ownerless.count} active organization(s) with no active owner",
        detail=facts.ownerless.detail(),
        hint="Nobody can transfer ownership, change the plan or take such an "
        "organization out of service — each demands the owner role. Run: "
        f"hyper orgs transfer <slug> <member> {_ACTOR}, which grants the role "
        "AND points owner_user_id at them",
        count=facts.ownerless.count,
    )


def _owner_column_result(facts: OrgFacts) -> CheckResult:
    drift = facts.owner_drift
    if not drift.count:
        return _result(
            "owner_column",
            CheckStatus.PASS,
            "Every owner_user_id names an active holder of the owner role",
            count=0,
        )
    return _result(
        "owner_column",
        CheckStatus.WARN,
        f"{drift.count} organization(s) whose owner_user_id holds no owner role",
        detail=drift.detail(),
        hint="The API, the CLI and applications that find 'the owner' by the "
        "column name the wrong user. Moving the owner role with set-roles "
        "leaves the column behind. Run: hyper orgs transfer <slug> "
        f"<current owner> {_ACTOR}",
        count=drift.count,
    )


def _grants_result(facts: OrgFacts) -> CheckResult:
    if not facts.active_memberships:
        return _result(
            "grants",
            CheckStatus.PASS,
            "No active memberships to hold roles yet",
            count=0,
        )
    if not facts.roleless.count:
        return _result(
            "grants",
            CheckStatus.PASS,
            f"All {facts.active_memberships} active membership(s) hold "
            "a role in their organization",
            count=0,
        )
    return _result(
        "grants",
        CheckStatus.FAIL,
        f"{facts.roleless.count} of {facts.active_memberships} "
        "active membership(s) hold no role at all",
        detail=facts.roleless.detail(),
        hint="A member with no role passes Require.org_member and is refused "
        "by every role and permission check after it. Grants cascade from "
        "the role-template groups, so deleting one strips every "
        "organization at once. Run: hyper orgs ensure-roles, then "
        f"hyper orgs set-roles <slug> <user> member {_ACTOR}",
        count=facts.roleless.count,
    )


def _seat_result(facts: OrgFacts) -> CheckResult:
    over = facts.oversubscribed
    if not over.count:
        return _result(
            "seats",
            CheckStatus.PASS,
            "No organization is over its seat count",
            count=0,
        )
    return _result(
        "seats",
        CheckStatus.WARN,
        f"{over.count} organization(s) over their seats",
        detail=over.detail(),
        hint="The seat gate refuses the NEXT join; members already inside a "
        "lowered cap keep working. Raise the seats (hyper orgs set-plan "
        "<slug> <plan> --seats N) or suspend members (hyper orgs members "
        "suspend <slug> <user>).",
        count=over.count,
    )


def _aliases_result(facts: OrgFacts) -> CheckResult:
    conflicts = facts.alias_conflicts
    if conflicts.count:
        return _result(
            "aliases",
            CheckStatus.FAIL,
            f"{conflicts.count} slug alias(es) naming another organization's slug",
            detail=conflicts.detail(),
            hint="A request for the slug reaches its holder and members of the "
            "renamed organization are no longer redirected. These were written "
            "around OrgService.rename, which locks the slug; end the alias.",
            count=conflicts.count,
        )
    return _result(
        "aliases",
        CheckStatus.PASS,
        f"{facts.live_aliases} renamed slug(s) still redirecting, none held by "
        f"another organization",
        count=facts.live_aliases,
    )


def _deletions_result(facts: OrgFacts) -> CheckResult:
    overdue = facts.overdue_deletions
    if overdue.count:
        return _result(
            "deletions",
            CheckStatus.WARN,
            f"{overdue.count} organization(s) past their deletion grace",
            detail=overdue.detail(),
            hint="Nothing purges them: schedule the purge job, or run it once — "
            "hyper orgs purge-deletions --actor system:purger --yes. They stay "
            "out of service until then.",
            count=overdue.count,
        )
    return _result(
        "deletions",
        CheckStatus.PASS,
        f"{facts.pending_deletions} organization(s) scheduled for deletion, "
        f"none past its grace by more than a day",
        count=facts.pending_deletions,
    )


def _trials_result(facts: OrgFacts) -> CheckResult:
    trials = facts.endless_trials
    if not trials.count:
        return _result(
            "trials",
            CheckStatus.PASS,
            "Every trial period has an end (a trial past it entitles nothing)",
            count=0,
        )
    return _result(
        "trials",
        CheckStatus.FAIL,
        f"{trials.count} trial period(s) with no end",
        detail=trials.detail(),
        hint="A trial period with no valid_until entitles its plan forever; the "
        "table's CHECK (hyper_subscription_periods_trial_ends) refuses it on "
        "write, so these predate it. End each one: hyper orgs subscription-state "
        f"<slug> trialing --until <instant> {_ACTOR}, or "
        "cancel-subscription <slug>",
        count=trials.count,
    )


def _invites_result(facts: OrgFacts) -> CheckResult:
    dead = facts.dead_invites
    if dead > _DEAD_INVITE_WARN:
        return _result(
            "invites",
            CheckStatus.WARN,
            f"{dead} expired, never-accepted invitations stored",
            hint="Each refuses its token already; the table only grows. See "
            "them: hyper orgs purge-invites --older-than-days 30",
            count=dead,
        )
    return _result(
        "invites",
        CheckStatus.PASS,
        f"{dead} expired, never-accepted invitation(s) stored "
        f"(warns above {_DEAD_INVITE_WARN})",
        count=dead,
    )


def _plan_result(facts: OrgFacts) -> CheckResult:
    registry = bound_plan_registry()
    if registry is None:
        return _skip(
            "plans",
            "No plan registry is bound in this process — cannot judge "
            f"{len(facts.subscription_plans)} subscribed plan name(s)",
            hint="hyper doctor does not load the application. Run it with the "
            "application's settings module importing its PlanRegistry, or "
            "read the names from hyper_subscription_periods by hand.",
        )

    unknown = sorted(name for name in facts.subscription_plans if name not in registry)
    undeclared: list[str] = []
    for plan in registry:
        for limit in plan.metered_limits:
            if limit.meter not in facts.declared_meters:
                undeclared.append(f"{plan.name}.{limit.feature} → meter {limit.meter}")
            elif f"{limit.meter}:{limit.dimension}" not in facts.declared_dimensions:
                undeclared.append(
                    f"{plan.name}.{limit.feature} → dimension "
                    f"{limit.meter}:{limit.dimension}"
                )

    if not unknown and not undeclared:
        return _result(
            "plans",
            CheckStatus.PASS,
            f"{len(registry)} declared plan(s); every subscription "
            "names one and every metered cap has its meter",
        )

    problems: list[str] = []
    if unknown:
        problems.append("subscriptions on undeclared plans: " + ", ".join(unknown))
    if undeclared:
        problems.append("metered caps with no meter: " + ", ".join(undeclared))
    return _result(
        "plans",
        CheckStatus.FAIL,
        "Plan declarations and stored subscriptions disagree",
        detail=" ; ".join(problems),
        hint="A subscription naming a plan the registry does not hold "
        "entitles nothing and releases nothing on the next set_plan; a "
        "metered cap naming an undeclared meter makes set_plan raise. "
        "Declare the meters (ensure_org_meters) or re-bind the plans.",
    )


@doctor_check(CATEGORY, "quota_enforcement", order=20)
def check_quota_enforcement(ctx: DoctorContext) -> list[CheckResult]:
    """A REJECT cap that nothing enforces is the worst of both answers.

    The quota row is written, the usage is recorded exactly, the cap is visible
    in the database — and every request over it is served. The installer
    refuses this combination when it can see both halves; this check catches
    the deployment that turned enforcement off afterwards, by setting.
    """
    registry = bound_plan_registry()
    if registry is None:
        return [
            _skip(
                "quota_enforcement",
                "No plan registry is bound in this process — no caps to check",
            )
        ]
    enforcing = bool(get_setting("ORG_ENFORCE_QUOTAS"))
    offenders = [
        f"{plan.name}.{limit.feature}"
        for plan in registry
        for limit in plan.metered_limits
        if limit.enforcement is Enforcement.REJECT
    ]
    if enforcing or not offenders:
        return [
            CheckResult(
                name="quota_enforcement",
                category=CATEGORY,
                status=CheckStatus.PASS,
                message=(
                    f"Quota enforcement on; {len(offenders)} REJECT cap(s) bind"
                    if enforcing
                    else "No REJECT caps declared, so enforcement being off "
                    "changes nothing"
                ),
            )
        ]
    return [
        CheckResult(
            name="quota_enforcement",
            category=CATEGORY,
            status=CheckStatus.FAIL,
            message=f"{len(offenders)} REJECT cap(s) declared with "
            "ORG_ENFORCE_QUOTAS off",
            detail=", ".join(sorted(offenders)),
            hint="Set ORG_ENFORCE_QUOTAS=1, or declare those limits as "
            "Enforcement.WARN — which is what unenforced actually means",
        )
    ]


@doctor_check(CATEGORY, "api_key_ttl", order=30)
def check_api_key_ttl(ctx: DoctorContext) -> list[CheckResult]:
    """How long a key revoked by another process keeps working here."""
    ttl = int(get_setting("ORG_API_KEY_CACHE_TTL_SECONDS"))
    definition = SETTING_DEFINITIONS[_TTL_SETTING]
    if ttl == 0:
        return [
            CheckResult(
                name="api_key_ttl",
                category=CATEGORY,
                status=CheckStatus.PASS,
                message="Organization API-key caching is off — every "
                "revocation is immediate",
                detail="Each authenticated machine call costs one indexed "
                "lookup and one signature decode instead of two dict reads.",
                metric_value="0s",
            )
        ]
    if ttl > _API_KEY_TTL_WARN_SECONDS:
        return [
            CheckResult(
                name="api_key_ttl",
                category=CATEGORY,
                status=CheckStatus.WARN,
                message=f"{_TTL_SETTING}={ttl}s leaves a {ttl}s revocation "
                "window across processes",
                detail=(
                    "Revoking a key drops it from THIS process's cache at "
                    "once. Every other worker process, and every other host, "
                    "keeps serving it for up to this long — so a key revoked "
                    "during an incident is still authenticating somewhere."
                ),
                hint=f"Lower {_TTL_SETTING} (0 disables the cache entirely; "
                f"the maximum accepted is {definition.max_value})",
                metric_value=f"{ttl}s",
            )
        ]
    return [
        CheckResult(
            name="api_key_ttl",
            category=CATEGORY,
            status=CheckStatus.PASS,
            message=f"Cross-process API-key revocation window: {ttl}s",
            metric_value=f"{ttl}s",
        )
    ]


@doctor_check(CATEGORY, "policy", order=40)
def check_org_policy(ctx: DoctorContext) -> list[CheckResult]:
    """Whether the ``ORG_*`` settings build a policy at all, and a usable one.

    ``OrgPolicy.from_settings()`` is what ``install_organizations`` calls when
    no policy is passed, so a settings combination it refuses is a process that
    will not start. Saying so here costs one construction and turns a
    deployment-time crash into a pre-deployment line of output.
    """
    try:
        policy = OrgPolicy.from_settings()
    except OrgPolicyError as e:
        return [
            CheckResult(
                name="policy",
                category=CATEGORY,
                status=CheckStatus.FAIL,
                message="The ORG_* settings do not build a policy",
                detail=str(e),
                hint="install_organizations() calls OrgPolicy.from_settings(), "
                "so this combination fails at startup",
            )
        ]

    if policy.personal_org and policy.signup is SignupMode.INVITE:
        return [
            CheckResult(
                name="policy",
                category=CATEGORY,
                status=CheckStatus.FAIL,
                message="ORG_PERSONAL with ORG_SIGNUP='invite' creates no "
                "personal organizations",
                detail=(
                    "A personal organization is created with the brand-new "
                    "user as the actor, and invite-only signup refuses an "
                    "actor who holds neither 'organization.create' nor staff "
                    "status. Every signup leaves a user in no organization, "
                    "and under ORG_REQUIRE every one of their requests is a "
                    "403."
                ),
                hint="Set ORG_SIGNUP='open', or ORG_PERSONAL=0",
            )
        ]

    detail = (
        f"membership={policy.membership.value} signup={policy.signup.value} "
        f"require_org={policy.require_org} personal_org={policy.personal_org}"
    )
    if not policy.require_org:
        return [
            CheckResult(
                name="policy",
                category=CATEGORY,
                status=CheckStatus.WARN,
                message="ORG_REQUIRE is off — a request with no organization "
                "is served unscoped",
                detail=detail,
                hint="Leave ORG_REQUIRE on unless the application deliberately "
                "serves unscoped requests; every exemption should be an "
                "ORG_EXEMPT_PATHS entry instead",
            )
        ]
    return [
        CheckResult(
            name="policy",
            category=CATEGORY,
            status=CheckStatus.PASS,
            message="The ORG_* settings build a fail-closed policy",
            detail=detail,
        )
    ]


@dataclass(frozen=True, slots=True)
class AppQuota:
    """One application-set quota on an organization's meter account."""

    account: str
    meter: str
    dimension: str
    period: str

    def describe(self) -> str:
        return f"{self.account} {self.meter}/{self.dimension}/{self.period}"


# Every organization's meter account starts with this component
# (``metering.org_account``).
_ORG_ACCOUNT_PREFIX = injective_join(("org",)) + "|"


async def _app_quotas(database_url: str) -> tuple[AppQuota, ...] | None:
    """The application-set quotas on organization accounts; None when the
    quota table has no owner column to read (a schema repair adds it)."""
    db = Database(database_url, min_size=1, max_size=2)
    await db.connect()
    try:
        quotas = MeterQuota._meta.table
        has_owner = await db.query_val(
            "SELECT EXISTS (SELECT 1 FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = $1 "
            "AND column_name = 'source')",
            quotas,
        )
        if not has_owner:
            return None
        rows = await db.query(
            f"SELECT q.account_id, m.name AS meter, d.name AS dimension, "  # noqa: S608 — table names from the models
            f"q.period FROM {quotas} q "
            f"JOIN {MeterDimension._meta.table} d ON d.id = q.dimension_id "
            f"JOIN {Meter._meta.table} m ON m.id = d.meter_id "
            "WHERE q.source = $1 AND q.is_active "
            "AND starts_with(q.account_id, $2) "
            "ORDER BY q.account_id, m.name, d.name, q.period",
            QuotaSource.APP.value,
            _ORG_ACCOUNT_PREFIX,
        )
        return tuple(
            AppQuota(
                account=str(row["account_id"]),
                meter=str(row["meter"]),
                dimension=str(row["dimension"]),
                period=str(row["period"]),
            )
            for row in rows
        )
    finally:
        await db.disconnect()


@doctor_check(CATEGORY, "app_quotas", order=25)
def check_app_quotas(ctx: DoctorContext) -> list[CheckResult]:
    """Quotas an application set on an organization, which no plan rewrites.

    A plan binding projects its caps onto the organization's meter account and
    rewrites them on every later binding — except a cap the application set
    itself for the same meter, dimension and period, which outranks the plan
    and stays as it is (``QuotaSource.APP``). That is the intended ownership,
    and it is also how an upgrade or downgrade can appear to "not take" for
    one meter; listing the rows makes it the operator's to see.
    """
    if ctx.skip_db or not ctx.database_url:
        return [_skip("app_quotas", "Database checks skipped")]
    try:
        quotas = asyncio.run(_app_quotas(ctx.database_url))
    # blind-except: a probe that cannot reach the quota table reports SKIP rather than aborting the doctor run; db_connect already reports connectivity.
    except Exception as e:
        return [_skip("app_quotas", f"Quota ownership not inspected ({e})")]
    if quotas is None:
        return [
            _skip(
                "app_quotas",
                "The quota table records no owner yet",
                hint="Run: hyper setup (the schema repair adds the column)",
            )
        ]
    if not quotas:
        return [
            _result(
                "app_quotas",
                CheckStatus.PASS,
                "Every organization quota follows its plan",
            )
        ]
    return [
        _result(
            "app_quotas",
            CheckStatus.WARN,
            f"{len(quotas)} organization quota(s) set by the application; "
            "plan changes leave them as they are",
            detail=" ; ".join(q.describe() for q in quotas),
            hint="Intended when the application overrides a plan's cap. "
            "MeterEngine.release_quota hands one back to the plan; the next "
            "binding then rewrites it.",
            count=len(quotas),
        )
    ]
