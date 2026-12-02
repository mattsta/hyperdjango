"""``hyper orgs`` — operating the organizational layer without a browser.

The platform ships ``hyper createsuperuser`` for the auth layer and had nothing
for this one. Every organization operation lived behind a running admin site
and an authenticated staff session, so the two moments an operator most needs
them — the admin itself is what broke, and a headless incident response on a
box with no browser — left exactly one route: raw SQL, which skips the seat
check, the last-owner refusal, the default-membership transition, the meter
account, the session invalidation and the audit line all at once.

So every mutation here goes through :class:`~hyperdjango.orgs.service.OrgService`
and none of them writes a row directly. ``--actor`` is mandatory for a
mutation and names a real user, which is both the authorization the service
demands and the attribution it records: the audit row says who ran the command,
not "the console". An operator acting on an organization they do not belong to
passes a site superuser, which the service admits everywhere.

Reads (``list``, ``show``, and the ``purge-*`` verbs with ``--dry-run``)
take no actor and change nothing. A verb that deletes or takes an
organization out of service (``purge-*``, ``deactivate``,
``schedule-deletion``, ``members remove``) asks first, through the
platform's :func:`~hyperdjango.cliflags.confirm_destructive`: ``--yes``
answers for a script, and with no terminal and no ``--yes`` it is refused. Every read is bounded: listings
page with ``--limit`` and continue with ``--cursor`` (the ``next_cursor``
a page prints, or carries in its ``--json`` document), and every count is a
``count(*)``, never a row load — so the command an operator reaches for
during an incident costs the same on a deployment of ten members as on one
of a million.

The verbs themselves are declared in :mod:`hyperdjango.orgs.commands`
(``@command`` verbs, parsed from their signatures); each builds an
:class:`OrgsRequest` and runs it through :func:`run_orgs_command` here.

Usage:
    hyper orgs list
    hyper orgs list --limit 50 --cursor <next_cursor>
    hyper orgs show acme
    hyper orgs set-plan acme pro --actor admin --app app:app
    hyper orgs set-roles acme alice owner,billing --actor admin
    hyper orgs transfer acme alice --actor admin
    hyper orgs members remove acme bob --actor admin
    hyper orgs members suspend acme bob --actor admin
    hyper orgs members unsuspend acme bob --actor admin
    hyper orgs subscription-state acme past_due --actor admin
    hyper orgs start-trial acme pro --days 14 --actor admin
    hyper orgs cancel-subscription acme --actor system:billing
    hyper orgs ensure-roles
    hyper orgs deactivate acme --actor admin --reason 'owner request'
    hyper orgs reactivate acme --actor admin
    hyper orgs suspend acme --actor system:billing --reason 'unpaid'
    hyper orgs unsuspend acme --actor system:billing
    hyper orgs rename acme --new-slug acme-corp --name 'Acme Corp' --actor admin
    hyper orgs schedule-deletion acme --actor admin --grace-days 30
    hyper orgs cancel-deletion acme --actor admin
    hyper orgs purge-deletions                        # which are due
    hyper orgs purge-deletions --actor system:purger --yes
    hyper orgs export acme --actor admin > acme.ndjson
    hyper orgs invites list acme --actor admin
    hyper orgs invites revoke acme 7 --actor admin
    hyper orgs purge-invites --older-than-days 30
    hyper orgs keys list acme --actor admin
    hyper orgs keys revoke acme 12 --actor admin
    hyper orgs purge-keys --older-than-days 0 --app app:app --actor admin --yes
"""

import sys
from dataclasses import dataclass
from datetime import datetime, timedelta
from types import EllipsisType

from hyperdjango.auth.user import Group, User, UserGroup
from hyperdjango.cliflags import confirm_destructive
from hyperdjango.clock import utc_now
from hyperdjango.commands import json_text
from hyperdjango.database import Database, set_db
from hyperdjango.digits import ascii_digits
from hyperdjango.immortal import pin_class
from hyperdjango.keyset import KeysetPage, keyset_page
from hyperdjango.limits import max_limit
from hyperdjango.orgs.api_keys import OrgAPIKeyMixin
from hyperdjango.orgs.lifecycle import out_of_service
from hyperdjango.orgs.models import (
    Membership,
    MembershipState,
    Organization,
    OrgInvite,
    SubscriptionPeriod,
    SubscriptionState,
)
from hyperdjango.orgs.operator_reads import (
    RoleTemplateState,
    key_expired_sql,
    key_expiry_type,
    read_role_templates,
)
from hyperdjango.orgs.plans import bound_plan_registry
from hyperdjango.orgs.policy import OrgPolicy
from hyperdjango.orgs.principal import SystemActor
from hyperdjango.orgs.roles import OPERATOR_PERMISSIONS, role_group_name
from hyperdjango.orgs.roster import RosterEntry
from hyperdjango.orgs.serializers import (
    APIKeyListSerializer,
    APIKeySerializer,
    AuditEntrySerializer,
    AuditPageSerializer,
    InviteListSerializer,
    LifecycleEventSerializer,
    OrgOperatorDetailSerializer,
    OrgOperatorListSerializer,
    OrgOperatorSerializer,
    PendingInviteSerializer,
    RosterEntrySerializer,
    invite_state,
)
from hyperdjango.orgs.service import OWNER_ROLE, OrgService, ensure_org_roles
from hyperdjango.tenantref import TenantKind
from hyperdjango.termout import print_table
from hyperdjango.types import JSONValue

#: The ``--actor`` prefix that names a system actor instead of a user.
SYSTEM_ACTOR_PREFIX = "system:"

#: Commands that change something and therefore need an attributable actor.
#: The ``purge-*`` verbs are absent because with ``--dry-run`` they only
#: count; without it, the verb demands the actor itself.
MUTATIONS = frozenset(
    {
        "set-plan",
        "set-roles",
        "deactivate",
        "reactivate",
        "suspend",
        "unsuspend",
        "invites-revoke",
        "keys-revoke",
        "transfer",
        "members-remove",
        "members-suspend",
        "members-unsuspend",
        "subscription-state",
        "start-trial",
        "cancel-subscription",
        "schedule-deletion",
        "cancel-deletion",
        "rename",
    }
)

#: Rows a listing prints when ``--limit`` is not given.
DEFAULT_LIMIT = 100

#: Digits in the largest id an argument can name (a BIGINT's 19).
MAX_ID_DIGITS = 19

#: Age past which ``purge-*`` counts a finished row, when not given.
DEFAULT_OLDER_THAN_DAYS = 30


@dataclass(slots=True, frozen=True)
class OrgsRequest:
    """One invocation of ``hyper orgs``, parsed.

    A typed record rather than the argparse namespace, so this module never
    asks an object whether it happens to carry an attribute: every field a
    subcommand can read is declared here with its type and its default.
    """

    command: str
    slug: str = ""
    user: str = ""
    plan: str = ""
    roles: str = ""
    seats: int | None = None
    invite_id: int = 0
    include_finished: bool = False
    key_id: int = 0
    include_revoked: bool = False
    actor: str = ""
    database: str = ""
    app: str = ""
    as_json: bool = False
    limit: int = DEFAULT_LIMIT
    cursor: str = ""
    state: str = ""
    valid_until: str = ""
    days: int = 0
    reason: str = ""
    grace_days: int = 30
    name: str = ""
    new_slug: str = ""
    external_ref: str | None = None
    older_than_days: int = DEFAULT_OLDER_THAN_DAYS
    dry_run: bool = False
    yes: bool = False
    from_user: str = ""


@dataclass(slots=True, frozen=True)
class OrgRow:
    """One organization, as the CLI reads it — what
    :class:`~hyperdjango.orgs.serializers.OrgOperatorSerializer` renders for
    ``--json``; the table prints the same row in columns."""

    id: int
    slug: str
    name: str
    #: ``active``, or the status holding it out of service (``deactivated``,
    #: ``suspended``, ``pending_deletion``).
    state: str
    is_personal: bool
    owner_user_id: int | None
    active_members: int
    #: The subscription period holding now; None when none holds and the
    #: default plan applies.
    subscription: SubscriptionPeriod | None


@dataclass(slots=True, frozen=True)
class Page[T]:
    """One bounded page of a listing, and where the next one starts.

    ``next_cursor`` is the ``--cursor`` value that continues the listing (the
    keyset page's opaque, signed cursor), or None when this page is the last.
    """

    rows: list[T]
    next_cursor: str | None = None


pin_class(Page)


@dataclass(slots=True, frozen=True)
class RosterCounts:
    """How many memberships an organization holds, by state."""

    by_state: dict[str, int]

    @property
    def total(self) -> int:
        return sum(self.by_state.values())

    @property
    def active(self) -> int:
        return self.by_state.get(MembershipState.ACTIVE.value, 0)


@dataclass(slots=True, frozen=True)
class PurgeCounts:
    """What a ``purge-*`` run found, and what it did about it."""

    #: Rows the verb may act on: invitations that ran out unaccepted, or keys
    #: past their expiry that still say active.
    expired: int
    #: Rows withdrawn more than the cut-off ago, kept for the audit trail.
    revoked: int
    #: Rows the run actually changed (none with ``--dry-run``).
    acted: int
    sample: tuple[str, ...]


def _emit(text: str) -> None:
    """Write one line of command output verbatim.

    Straight to stdout, because this is the command's PAYLOAD — the table an
    operator reads and the document ``--json`` promises a script. Diagnostics
    go through the framework logger, which writes to stderr; sending the
    payload through it as well would put both back in one stream and leave
    ``hyper orgs list --json | jq`` parsing log lines.
    """
    sys.stdout.write(text + "\n")


def _emit_json(payload: JSONValue) -> None:
    _emit(json_text(payload))


def _page_footer(shown: int, total: int, next_cursor: str | None, command: str) -> None:
    """Say how much of a listing this page is, and how to read the rest."""
    if next_cursor:
        _emit(
            f"-- {shown} of {total}; next page: hyper orgs {command} --cursor "
            f"{next_cursor}"
        )


def _limit_refused(limit: int) -> ValueError:
    """The refusal every paging read raises for a ``--limit`` out of range.

    Each read compares against the platform's page ceiling (``REQUEST_MAX_LIMIT``) itself, at its own top, so
    the ceiling on the rows it loads is visible where the rows are loaded.
    """
    return ValueError(
        f"--limit {limit} is outside 1..{max_limit()}; page through a longer "
        f"listing with --cursor instead"
    )


def _cursor(request: OrgsRequest) -> str | None:
    """``--cursor``: the previous page's ``next_cursor``, or None for the
    first page. Opaque here; :func:`hyperdjango.keyset.keyset_page` verifies
    it against the listing it was minted for."""
    return request.cursor or None


async def _resolve_actor(request: OrgsRequest) -> User | SystemActor:
    """The actor every mutation is performed and recorded as.

    Accepts a username or a numeric id — or ``system:<name>``, which acts as a
    :class:`~hyperdjango.orgs.principal.SystemActor` holding the operator
    permissions and is recorded as ``system:<name>``: the form for a scheduled
    job or a runbook step that no person should be named for (the purge of
    organizations whose deletion grace has run out, a billing reconciliation).
    Whoever can run this command against the deployment's database already
    operates it; the name says which of their jobs did.

    Refusing early, by name, is the point: the alternative is ``OrgService``
    raising "actor is not an active member of organization 7" about a user
    that does not exist at all.
    """
    if not request.actor:
        raise ValueError(
            f"hyper orgs {request.command.replace('-', ' ')} needs --actor "
            f"<username-or-id> or --actor system:<name>: the organization "
            f"service authorizes against that actor, and records it in the "
            f"audit log for anything that changes. Use a site superuser, an "
            f"owner of the organization, or a system actor for a job."
        )
    if request.actor.startswith(SYSTEM_ACTOR_PREFIX):
        return SystemActor(
            request.actor.removeprefix(SYSTEM_ACTOR_PREFIX), OPERATOR_PERMISSIONS
        )
    found = await _user_by_name_or_id(request.actor)
    if found is None:
        raise ValueError(
            f"--actor {request.actor!r} names no user. Pass a username or a "
            f"numeric user id from hyper_users."
        )
    return found


async def _resolve_org(slug: str) -> Organization:
    if not slug:
        raise ValueError("this subcommand needs an organization slug")
    org = await Organization.objects.filter(slug=slug).first()
    if org is None:
        raise ValueError(
            f"no organization with slug {slug!r}. Run `hyper orgs list` to see "
            f"the ones that exist."
        )
    return org


async def _user_by_name_or_id(raw: str) -> User | None:
    """The user a command-line argument names: an id when it is one, else a
    username. A digit string longer than any id is read as a username rather
    than converted — ``int()`` is quadratic in the digits it is handed."""
    if ascii_digits(raw) and len(raw) <= MAX_ID_DIGITS:
        return await User.objects.filter(id=int(raw)).first()
    return await User.objects.filter(username=raw).first()


async def _resolve_member(raw: str) -> User:
    if not raw:
        raise ValueError("this subcommand needs a username or user id")
    found = await _user_by_name_or_id(raw)
    if found is None:
        raise ValueError(f"{raw!r} names no user in hyper_users.")
    return found


# ── Organizations ────────────────────────────────────────────────────────


async def _org_page(request: OrgsRequest) -> Page[Organization]:
    """One keyset page of organizations in slug order, after ``--cursor``."""
    limit = request.limit
    if not 1 <= limit <= max_limit():
        raise _limit_refused(limit)
    # bounded: keyset_page reads at most limit + 1 rows, limit <= REQUEST_MAX_LIMIT
    page = await keyset_page(
        Organization.objects, ordering="slug", cursor=_cursor(request), limit=limit
    )
    return Page(page.items, page.next_cursor)


async def _org_rows(db: Database, orgs: list[Organization]) -> list[OrgRow]:
    """The organizations' report rows: two statements for any number of them.

    The active-member counts are counted by PostgreSQL, grouped by
    organization — the rows themselves are never loaded, so the cost is the
    number of organizations on the page, not the number of people in them.
    """
    if not orgs:
        return []
    # bounded: orgs is one page, at most REQUEST_MAX_LIMIT rows (_org_page LIMITs it)
    ids = [org.id for org in orgs]
    # bounded: one row per organization on the page, at most REQUEST_MAX_LIMIT
    counts: dict[int, int] = {
        int(row["org_id"]): int(row["n"])
        for row in await db.query(
            f"SELECT org_id, count(*) AS n FROM {Membership._meta.table} "  # noqa: S608 — table name from the model
            f"WHERE org_id = ANY($1::int[]) AND state = $2 GROUP BY org_id",
            ids,
            MembershipState.ACTIVE.value,
        )
    }
    # bounded: at most one period holds per organization (the ledger's
    # exclusion constraint), so one per organization on the page
    subs: dict[int, SubscriptionPeriod] = {
        sub.org_id: sub
        for sub in await SubscriptionPeriod.objects.using(db)
        .filter(org_id__in=ids)
        .current()
        .all()
    }
    held = await out_of_service(db, ids)
    rows: list[OrgRow] = []
    for org in orgs:
        rows.append(
            OrgRow(
                id=org.id,
                slug=org.slug,
                name=org.name,
                state=held.get(org.id, "active"),
                is_personal=org.is_personal,
                owner_user_id=org.owner_user_id,
                active_members=counts.get(org.id, 0),
                subscription=subs.get(org.id),
            )
        )
    return rows


async def _roster_counts(db: Database, org_id: int) -> RosterCounts:
    rows = await db.query(
        f"SELECT state, count(*) AS n FROM {Membership._meta.table} "  # noqa: S608 — table name from the model
        f"WHERE org_id = $1 GROUP BY state",
        org_id,
    )
    # bounded: GROUP BY state gives one row per state value; each count is
    # the bigint PostgreSQL computed
    return RosterCounts({str(row["state"]): int(row["n"]) for row in rows})


async def _member_page(
    service: OrgService, org: Organization, request: OrgsRequest
) -> KeysetPage[RosterEntry]:
    """One page of the roster — :meth:`OrgService.roster`, the read ``GET
    /orgs/{slug}/members`` answers, with addresses (the operator may see
    them)."""
    limit = request.limit
    if not 1 <= limit <= max_limit():
        raise _limit_refused(limit)
    # bounded: the roster reads one keyset page, limit <= REQUEST_MAX_LIMIT
    return await service.roster(
        org, cursor=_cursor(request), limit=limit, with_email=True
    )


async def _owner_names(db: Database, org_id: int) -> list[str]:
    """The usernames holding the owner role as active members, in one read."""
    rows = await db.query(
        f"SELECT u.username FROM {Membership._meta.table} m "  # noqa: S608 — table names from the models
        f"JOIN {UserGroup._meta.table} ug ON ug.user_id = m.user_id "
        f"  AND ug.tenant_kind = '{TenantKind.ORGANIZATION.value}' "
        f"  AND ug.tenant_id = m.org_id "
        f"JOIN {Group._meta.table} g ON g.id = ug.group_id "
        f"JOIN {User._meta.table} u ON u.id = m.user_id "
        f"WHERE m.org_id = $1 AND m.state = $2 AND g.name = $3 "
        f"ORDER BY u.username LIMIT $4",
        org_id,
        MembershipState.ACTIVE.value,
        role_group_name(OWNER_ROLE),
        max_limit(),
    )
    # bounded: the read above is LIMITed to REQUEST_MAX_LIMIT rows
    return [str(row["username"]) for row in rows]


async def _usernames(ids: list[int]) -> dict[int, str]:
    """The usernames a table names people by, one read for a page's ids (the
    ``--json`` document carries the ids, as the HTTP route does)."""
    if not ids:
        return {}
    # bounded: ids come from one page, at most REQUEST_MAX_LIMIT rows
    return {
        user.id: user.username for user in await User.objects.filter(id__in=ids).all()
    }


def _print_org_table(rows: list[OrgRow]) -> None:
    if not rows:
        _emit("No organizations.")
        return
    table: list[list[str]] = []
    for row in rows:
        state = row.state if row.state == "active" else row.state.upper()
        if row.is_personal:
            state += "/personal"
        sub = row.subscription
        table.append(
            [
                row.slug,
                row.name,
                state,
                str(row.active_members),
                sub.plan if sub is not None else "-",
                str(sub.seats or "-") if sub is not None else "-",
            ]
        )
    print_table(["SLUG", "NAME", "STATE", "MEMBERS", "PLAN", "SEATS"], table)


async def _cmd_list(request: OrgsRequest, service: OrgService) -> int:
    """One page of organizations. JSON is
    :class:`~hyperdjango.orgs.serializers.OrgOperatorListSerializer`
    (``{"results", "next_cursor"}``); a script continues with ``--cursor`` set
    to ``next_cursor`` until it is null."""
    page = await _org_page(request)
    rows = await _org_rows(service.db, page.rows)
    if request.as_json:
        _emit_json(
            OrgOperatorListSerializer(
                obj={
                    # bounded: rows is one page, at most REQUEST_MAX_LIMIT (_org_page LIMITs it)
                    "results": OrgOperatorSerializer(obj=rows, many=True).data,
                    "next_cursor": page.next_cursor,
                }
            ).data
        )
        return 0
    _print_org_table(rows)
    if page.next_cursor:
        total = await Organization.objects.using(service.db).count()
        _page_footer(len(rows), total, page.next_cursor, "list")
    return 0


async def _cmd_show(request: OrgsRequest, service: OrgService) -> int:
    """One organization and a page of its roster. JSON is
    :class:`~hyperdjango.orgs.serializers.OrgOperatorDetailSerializer`: the
    page ``GET /orgs/{slug}/members`` answers, with the organization."""
    db = service.db
    org = await _resolve_org(request.slug)
    row = (await _org_rows(db, [org]))[0]
    counts = await _roster_counts(db, org.id)
    page = await _member_page(service, org, request)
    if request.as_json:
        _emit_json(
            OrgOperatorDetailSerializer(
                obj={
                    "org_id": org.id,
                    # bounded: one roster page, at most REQUEST_MAX_LIMIT (_member_page)
                    "results": RosterEntrySerializer(obj=page.items, many=True).data,
                    "next_cursor": page.next_cursor,
                    "organization": row,
                    "members_total": counts.total,
                }
            ).data
        )
        return 0

    sub = row.subscription
    _emit(f"{row.slug}  (id {row.id})")
    _emit(f"  name          {row.name}")
    _emit(f"  state         {row.state}")
    _emit(f"  personal      {row.is_personal}")
    _emit(f"  owner user    {row.owner_user_id or '-'}")
    if sub is None:
        _emit("  plan          -")
        _emit("  seats         unlimited")
    else:
        _emit(f"  plan          {sub.plan} ({sub.state.value})")
        _emit(f"  seats         {sub.seats or 'unlimited'}")
        if sub.valid_until is not None:
            _emit(f"  period ends   {sub.valid_until.isoformat()}")
    schedule = await service.deletion_schedule(org)
    if schedule is not None:
        _emit(f"  purged after  {schedule.purge_after.isoformat()}")
    _emit(f"  members       {counts.active} active of {counts.total}")
    _emit("")
    print_table(
        ["USER", "STATE", "DEFAULT", "ROLES"],
        # bounded: one roster page, at most REQUEST_MAX_LIMIT (_member_page)
        [
            [
                member.username or "<deleted>",
                member.state.value,
                "yes" if member.is_default else "",
                ", ".join(member.roles) or "-",
            ]
            for member in page.items
        ],
    )
    _page_footer(len(page.items), counts.total, page.next_cursor, f"show {org.slug}")
    return 0


async def _cmd_set_plan(request: OrgsRequest, service: OrgService) -> int:
    if service.registry is None:
        raise ValueError(
            "no PlanRegistry is bound in this process, so no plan name can be "
            "validated. Pass --app <module>:<app> so the application that "
            "declares its plans is imported first."
        )
    org = await _resolve_org(request.slug)
    actor = await _resolve_actor(request)
    period = await service.set_plan(actor, org, request.plan, seats=request.seats)
    _emit(
        f"{org.slug}: plan {period.plan}, "
        f"{period.seats or 'unlimited'} seats, "
        f"state {period.state.value} (by {actor.username})"
    )
    return 0


async def _cmd_set_roles(request: OrgsRequest, service: OrgService) -> int:
    org = await _resolve_org(request.slug)
    actor = await _resolve_actor(request)
    target = await _resolve_member(request.user)
    names = [part.strip() for part in request.roles.split(",") if part.strip()]
    applied = await service.set_roles(actor, org, target, names)
    _emit(
        f"{org.slug}: {target.username} now holds "
        f"{', '.join(applied) or 'no roles'} (by {actor.username})"
    )
    return 0


async def _cmd_transfer(request: OrgsRequest, service: OrgService) -> int:
    """Make a member the organization's owner, and ``owner_user_id`` with it.

    Through ``OrgService.transfer_ownership``: the new owner is granted the
    role before anyone loses it, the column follows, and the audit row names
    the actor. An owner running it hands the role away. A superuser running it
    — the operator repairing an organization nobody owns, or one whose column
    names the wrong user — grants the role and moves the column, and takes the
    role from nobody else; the owners it leaves in place are printed so the
    result is never a surprise.
    """
    org = await _resolve_org(request.slug)
    actor = await _resolve_actor(request)
    target = await _resolve_member(request.user)
    source = await _resolve_member(request.from_user) if request.from_user else None
    record = await service.transfer_ownership(actor, org, target, from_user=source)
    owners = await _owner_names(service.db, org.id)
    if request.as_json:
        _emit_json(
            {
                "slug": record.slug,
                "owner_user_id": record.owner_user_id,
                "owners": owners,
                "actor": actor.username,
            }
        )
        return 0
    _emit(
        f"{record.slug}: owner_user_id is now {target.username}; the owner role "
        f"is held by {', '.join(owners) or 'nobody'} (by {actor.username})"
    )
    return 0


async def _cmd_member(request: OrgsRequest, service: OrgService, verb: str) -> int:
    """Remove, suspend or unsuspend one member, through the write authority.

    Each is the service's own method, so the last-owner refusal, the seat
    check on unsuspending, the default-membership hand-off, the meter account,
    the API-key revocation on removal and the audit row all happen exactly as
    they do from the admin.
    """
    org = await _resolve_org(request.slug)
    actor = await _resolve_actor(request)
    target = await _resolve_member(request.user)
    if verb == "remove":
        if not confirm_destructive(
            f"Remove {target.username} from {org.slug}, with their roles and the "
            f"API keys they created?",
            yes=request.yes,
        ):
            _emit("Cancelled")
            return 0
        await service.remove_member(actor, org, target)
        state = "removed"
    elif verb == "suspend":
        suspended = await service.suspend_member(
            actor, org, target, reason=request.reason
        )
        state = suspended.state.value
    else:
        unsuspended = await service.unsuspend_member(
            actor, org, target, reason=request.reason
        )
        state = unsuspended.state.value
    if request.as_json:
        _emit_json(
            {
                "slug": org.slug,
                "user": target.username,
                "state": state,
                "actor": actor.username,
            }
        )
        return 0
    _emit(f"{org.slug}: {target.username} {state} (by {actor.username})")
    return 0


def _parse_moment(flag: str, raw: str) -> datetime | None:
    """An ISO-8601 instant with its offset, or None when the flag was not given.

    A naive time is refused rather than guessed at: a billing period read in
    the operator's local zone and stored as UTC is off by that zone, silently.
    """
    if not raw:
        return None
    try:
        moment = datetime.fromisoformat(raw)
    except ValueError:
        raise ValueError(
            f"{flag} {raw!r} is not an ISO-8601 time, e.g. 2026-10-01T00:00:00+00:00"
        ) from None
    if moment.tzinfo is None:
        raise ValueError(
            f"{flag} {raw!r} has no UTC offset; give one (…+00:00) so the "
            f"instant is unambiguous"
        )
    return moment


async def _cmd_subscription_state(request: OrgsRequest, service: OrgService) -> int:
    """Move a subscription to a new state from now, as a billing adapter would.

    ``--until`` gives the new period its end (an ISO-8601 instant, or ``open``
    for none); left out, the end the replaced period had carries over.
    """
    valid = {state.value: state for state in SubscriptionState}
    state = valid.get(request.state)
    if state is None:
        raise ValueError(
            f"{request.state!r} is not a subscription state; expected one of "
            f"{', '.join(valid)} (a cancellation is `hyper orgs "
            f"cancel-subscription`)"
        )
    until = _parse_until(request.valid_until)
    org = await _resolve_org(request.slug)
    actor = await _resolve_actor(request)
    period = await service.set_subscription_state(
        actor,
        org,
        state,
        valid_until=until,
        external_ref=request.external_ref,
        reason=request.reason,
    )
    return _emit_period(request, org, period, actor)


async def _cmd_start_trial(request: OrgsRequest, service: OrgService) -> int:
    """Put an organization on a plan as a trial that ends ``--days`` from now."""
    if request.days <= 0:
        raise ValueError("start-trial needs --days N, a positive number of days")
    org = await _resolve_org(request.slug)
    actor = await _resolve_actor(request)
    period = await service.start_trial(
        actor,
        org,
        request.plan,
        length=timedelta(days=request.days),
        seats=request.seats,
        reason=request.reason,
    )
    return _emit_period(request, org, period, actor)


async def _cmd_cancel_subscription(request: OrgsRequest, service: OrgService) -> int:
    """Close the period holding now: the organization is on the default plan."""
    org = await _resolve_org(request.slug)
    actor = await _resolve_actor(request)
    closed = await service.cancel_subscription(actor, org, reason=request.reason)
    if closed is None:
        raise ValueError(f"{org.slug} has no subscription period holding to cancel")
    return _emit_period(request, org, closed, actor)


def _parse_until(raw: str) -> datetime | None | EllipsisType:
    """``--until``: ``...`` when not given (carry the end over), None for
    ``open``, else the instant."""
    if not raw:
        return ...
    if raw == "open":
        return None
    return _parse_moment("--until", raw)


def _emit_period(
    request: OrgsRequest,
    org: Organization,
    period: SubscriptionPeriod,
    actor: User | SystemActor,
) -> int:
    """Report one subscription period a command left (or closed)."""
    end = period.valid_until
    if request.as_json:
        _emit_json(
            {
                "slug": org.slug,
                "plan": period.plan,
                "state": period.state.value,
                "valid_from": period.valid_from.isoformat(),
                "valid_until": end.isoformat() if end is not None else None,
                "ended_at": (
                    period.ended_at.isoformat() if period.ended_at is not None else None
                ),
                "actor": actor.username,
            }
        )
        return 0
    verb = "ended" if period.ended_at is not None else "is"
    _emit(
        f"{org.slug}: subscription {period.plan} {verb} {period.state.value}"
        + (f", period ends {end.isoformat()}" if end is not None else "")
        + f" (by {actor.username})"
    )
    return 0


def _role_state_text(state: RoleTemplateState) -> str:
    if state.complete:
        return "complete"
    parts: list[str] = []
    if state.missing_roles:
        parts.append(f"missing {', '.join(state.missing_roles)}")
    parts.extend(state.gaps)
    return "; ".join(parts)


async def _cmd_ensure_roles(request: OrgsRequest, service: OrgService) -> int:
    """Seed the role templates and their permissions, and say what changed.

    The doctor's ``role_templates`` and ``grants`` hints point here. It is the
    idempotent seed ``ensure_org_roles`` — an upsert by name, so running it
    over a healthy database changes nothing — and it reports the template
    state before and after, so the operator sees whether it did anything.
    """
    db = service.db
    # With --actor the run is attributed in the audit trail; the seed itself
    # is idempotent, so a run without one changes nothing that needs a name.
    actor = await _resolve_actor(request) if request.actor else None
    before = await read_role_templates(db)
    roles = await ensure_org_roles(db, actor=actor)
    after = await read_role_templates(db)
    if request.as_json:
        _emit_json(
            {
                # bounded: one entry per role in the org role catalog, fixed by code
                "roles": sorted(roles),
                "before": _role_state_text(before),
                "after": _role_state_text(after),
            }
        )
        return 0
    _emit(f"role templates before: {_role_state_text(before)}")
    _emit(f"role templates after:  {_role_state_text(after)}")
    return 0 if after.complete else 1


# ── Invitations ──────────────────────────────────────────────────────────


async def _cmd_invites_list(request: OrgsRequest, service: OrgService) -> int:
    """Show who has been invited to one organization and whether it still works.

    Reads, so it takes no ``--actor`` of its own — except that the service
    authorizes a listing against a member who may issue invitations, so one is
    still required here. Seeing who has been invited is exactly as privileged
    as inviting them. JSON is ``GET /orgs/{slug}/invites``'s
    :class:`~hyperdjango.orgs.serializers.InviteListSerializer`; the table
    names the inviter where the document carries their id.
    """
    org = await _resolve_org(request.slug)
    actor = await _resolve_actor(request)
    limit = request.limit
    if not 1 <= limit <= max_limit():
        raise _limit_refused(limit)
    # One page, filtered and paged by the service in SQL.
    page = await service.list_invites(
        actor,
        org,
        include_finished=request.include_finished,
        limit=limit,
        cursor=_cursor(request),
    )
    roles = await service.invite_role_names(page.items)
    if request.as_json:
        _emit_json(
            InviteListSerializer(
                obj={
                    "org_id": org.id,
                    # bounded: one page, at most REQUEST_MAX_LIMIT (the service reads one)
                    "results": PendingInviteSerializer(
                        obj=page.items, many=True, context={"roles": roles}
                    ).data,
                    "next_cursor": page.next_cursor,
                }
            ).data
        )
        return 0
    if not page.items:
        _emit(f"{org.slug}: no invitations.")
        return 0
    # bounded: one id per invitation on the page, at most REQUEST_MAX_LIMIT
    inviters = await _usernames([i.invited_by_user_id for i in page.items])
    print_table(
        ["ID", "EMAIL", "ROLE", "STATE", "BY", "EXPIRES"],
        # bounded: one invitations page, at most REQUEST_MAX_LIMIT rows
        [
            [
                str(invite.id),
                invite.email,
                roles[invite.id],
                invite_state(invite),
                inviters.get(invite.invited_by_user_id, "<deleted>"),
                invite.expires_at.isoformat(),
            ]
            for invite in page.items
        ],
    )
    if page.next_cursor:
        _emit(
            f"-- next page: hyper orgs invites list {org.slug} --cursor "
            f"{page.next_cursor}"
        )
    return 0


async def _cmd_invites_revoke(request: OrgsRequest, service: OrgService) -> int:
    """Withdraw one invitation, so the token it issued stops working."""
    org = await _resolve_org(request.slug)
    actor = await _resolve_actor(request)
    invite = await service.revoke_invite(actor, org, request.invite_id)
    _emit(
        f"{org.slug}: invitation {invite.id} to {invite.email} withdrawn "
        f"(by {actor.username})"
    )
    return 0


def _cutoff(request: OrgsRequest) -> datetime:
    if request.older_than_days < 0:
        raise ValueError(
            f"--older-than-days {request.older_than_days} is negative; 0 means "
            f"'anything already past'"
        )
    return utc_now() - timedelta(days=request.older_than_days)


async def _scope_org_id(request: OrgsRequest) -> int | None:
    return (await _resolve_org(request.slug)).id if request.slug else None


async def _cmd_purge_invites(request: OrgsRequest, service: OrgService) -> int:
    """Count the invitations that ended and are only history now.

    Two kinds: invitations that ran out without being accepted or withdrawn
    (their tokens are already refused), and invitations withdrawn more than
    ``--older-than-days`` ago. Both are counted by PostgreSQL and a bounded
    sample is printed.

    Without ``--dry-run`` it deletes them (after asking) through
    ``OrgService.purge_invites`` — an
    operator action (``organization.operate``, or a superuser ``--actor``)
    recorded as one audit row with the count. The withdrawal itself is
    already in the audit trail naming who withdrew it; accepted invitations
    are never deleted, since they are how a member arrived.
    """
    actor = None if request.dry_run else await _resolve_actor(request)
    db = service.db
    limit = request.limit
    if not 1 <= limit <= max_limit():
        raise _limit_refused(limit)
    cutoff = _cutoff(request)
    org_id = await _scope_org_id(request)
    table = OrgInvite._meta.table
    scope = "AND i.org_id = $2" if org_id is not None else ""
    args: list[datetime | int] = [cutoff] + ([org_id] if org_id is not None else [])
    expired = "i.accepted_at IS NULL AND i.revoked_at IS NULL AND i.expires_at < $1"
    revoked = "i.revoked_at IS NOT NULL AND i.revoked_at < $1"
    row = await db.query_one(
        f"SELECT (SELECT count(*) FROM {table} i WHERE {expired} {scope}) AS expired, "  # noqa: S608 — table name from the model
        f"(SELECT count(*) FROM {table} i WHERE {revoked} {scope}) AS revoked",
        *args,
    )
    sample_rows = await db.query(
        f"SELECT o.slug, i.id, i.email FROM {table} i "  # noqa: S608 — table names from the models
        f"JOIN {Organization._meta.table} o ON o.id = i.org_id "
        f"WHERE (({expired}) OR ({revoked})) {scope} ORDER BY i.id "
        f"LIMIT {limit}",
        *args,
    )
    # bounded: the sample read above is LIMITed to limit, at most REQUEST_MAX_LIMIT
    sample = tuple(
        f"{r['slug']}: invite {r['id']} to {r['email']}" for r in sample_rows
    )
    acted = 0
    if actor is not None and not _confirm_purge("invitation", row, request):
        _emit("Cancelled")
        return 0
    if actor is not None:
        acted = await service.purge_invites(
            actor,
            timedelta(days=request.older_than_days),
            org=org_id,
        )
    counts = _purge_counts(row, acted, sample)
    _print_purge("invitation", counts, request)
    return 0


def _purge_counts(
    row: dict[str, int], acted: int, sample: tuple[str, ...]
) -> PurgeCounts:
    """The two totals a purge query counted, with what the run did."""
    return PurgeCounts(
        # bounded: a count(*) — PostgreSQL's bigint, never text to parse
        expired=int(row["expired"] or 0),
        # bounded: a count(*) — PostgreSQL's bigint, never text to parse
        revoked=int(row["revoked"] or 0),
        acted=acted,
        sample=sample,
    )


def _confirm_purge(noun: str, row: dict[str, int], request: OrgsRequest) -> bool:
    """Ask before a ``purge-*`` run acts on what it counted."""
    # bounded: two count(*)s -- PostgreSQL's bigints, never text to parse
    found = int(row["expired"] or 0) + int(row["revoked"] or 0)
    return confirm_destructive(
        f"Act on {found} {noun}(s) older than {request.older_than_days} day(s)? "
        f"Expired ones are revoked or deleted, withdrawn ones deleted",
        yes=request.yes,
    )


def _print_purge(noun: str, counts: PurgeCounts, request: OrgsRequest) -> None:
    if request.as_json:
        _emit_json(
            {
                "expired": counts.expired,
                "revoked": counts.revoked,
                "acted": counts.acted,
                "dry_run": request.dry_run,
                "older_than_days": request.older_than_days,
                # bounded: the sample read is LIMITed to REQUEST_MAX_LIMIT rows
                "sample": list(counts.sample),
            }
        )
        return
    age = f"older than {request.older_than_days} day(s)"
    _emit(f"{counts.expired} expired {noun}(s) {age}")
    _emit(f"{counts.revoked} withdrawn {noun}(s) {age}, kept for the audit trail")
    for line in counts.sample:
        _emit(f"  {line}")
    if not request.dry_run:
        _emit(f"{counts.acted} {noun}(s) changed")
    else:
        _emit("dry run: nothing changed")


# ── API keys ─────────────────────────────────────────────────────────────


async def _cmd_keys_list(request: OrgsRequest, service: OrgService) -> int:
    """Show which API keys authenticate against one organization.

    Reads, and still takes an ``--actor``: the service authorizes a listing
    against a member who may view the organization, which is what keeps the
    console from being a way around the permission the HTTP route enforces.
    ``--include-revoked`` adds the revoked ones, because the question after an
    incident is what WAS authenticating, not only what is. JSON is ``GET
    /orgs/{slug}/keys``'s :class:`~hyperdjango.orgs.serializers.APIKeyListSerializer`
    (the creator as ``created_by_user_id``, null for an organization's own
    key; ``expires_at`` null for never); the table names the creator.
    """
    org = await _resolve_org(request.slug)
    actor = await _resolve_actor(request)
    limit = request.limit
    if not 1 <= limit <= max_limit():
        raise _limit_refused(limit)
    # One page, filtered and paged by the service in SQL.
    page = await service.list_api_keys(
        actor,
        org,
        include_revoked=request.include_revoked,
        limit=limit,
        cursor=_cursor(request),
    )
    if request.as_json:
        _emit_json(
            APIKeyListSerializer(
                obj={
                    "org_id": org.id,
                    # bounded: one page, at most REQUEST_MAX_LIMIT (the service reads one)
                    "results": APIKeySerializer(obj=page.items, many=True).data,
                    "next_cursor": page.next_cursor,
                }
            ).data
        )
        return 0
    if not page.items:
        _emit(f"{org.slug}: no API keys.")
        return 0
    creators = await _usernames(
        # bounded: one id per key on the page, at most REQUEST_MAX_LIMIT
        [k.created_by_user_id for k in page.items if k.created_by_user_id]
    )
    table: list[list[str]] = []
    for key in page.items:
        by = (
            "the organization"
            if key.created_by_user_id is None
            else creators.get(key.created_by_user_id, "<deleted>")
        )
        expires = "-" if key.expires_at is None else key.expires_at.isoformat()
        table.append(
            [
                str(key.id),
                key.name,
                key.key_prefix,
                key.scopes,
                "active" if key.is_active else "REVOKED",
                by,
                expires,
            ]
        )
    print_table(["ID", "NAME", "PREFIX", "SCOPES", "STATE", "BY", "EXPIRES"], table)
    if page.next_cursor:
        _emit(
            f"-- next page: hyper orgs keys list {org.slug} --cursor {page.next_cursor}"
        )
    return 0


async def _cmd_keys_revoke(request: OrgsRequest, service: OrgService) -> int:
    """Stop one API key from authenticating, now rather than at its next TTL."""
    org = await _resolve_org(request.slug)
    actor = await _resolve_actor(request)
    revoked = await service.revoke_api_key(actor, org, request.key_id)
    if revoked is None:
        raise ValueError(
            f"{org.slug} has no live API key with id {request.key_id}. Run "
            f"`hyper orgs keys list {org.slug} --actor {actor.username}` to "
            f"see the ones it has."
        )
    _emit(
        f"{org.slug}: key {revoked.id} ({revoked.name or revoked.key_prefix}) "
        f"revoked (by {actor.username})"
    )
    return 0


async def _cmd_purge_keys(request: OrgsRequest, service: OrgService) -> int:
    """Find keys past their expiry that still say active, and revoke them.

    The verifier already refuses an expired key, so none of these
    authenticates; but each one is listed and counted as a live integration
    until something marks it. Without ``--dry-run`` (and once confirmed)
    it marks them through
    ``OrgService.revoke_api_key`` — one transaction, one audit row, one cache
    drop per key — up to ``--limit`` keys per run, oldest first; the output
    says how many remain.

    Keys withdrawn more than ``--older-than-days`` ago are counted too, and
    the run deletes them through ``OrgService.purge_api_keys`` — an
    operator action recorded as one audit row; the revocation of each was
    already audited when it happened.
    """
    model = service.api_key_model
    if model is None:
        raise ValueError(
            "purge-keys needs the application's API-key model; pass --app "
            "<module>:<app> naming an application that installed organizations "
            "with api_key_model=."
        )
    actor = None if request.dry_run else await _resolve_actor(request)
    db = service.db
    limit = request.limit
    if not 1 <= limit <= max_limit():
        raise _limit_refused(limit)
    cutoff = _cutoff(request)
    org_id = await _scope_org_id(request)
    table = model._meta.table
    expired = key_expired_sql(await key_expiry_type(db, table), "k.expires_at", "$1")
    scope = "AND k.org_id = $2" if org_id is not None else ""
    args: list[datetime | int] = [cutoff] + ([org_id] if org_id is not None else [])
    live = f"k.is_active AND {expired}"
    withdrawn = "NOT k.is_active AND k.updated_at < $1"
    row = await db.query_one(
        f"SELECT (SELECT count(*) FROM {table} k WHERE {live} {scope}) AS expired, "  # noqa: S608 — table name from the model
        f"(SELECT count(*) FROM {table} k WHERE {withdrawn} {scope}) AS revoked",
        *args,
    )
    candidates = await db.query(
        f"SELECT k.id, k.org_id, k.key_prefix FROM {table} k "  # noqa: S608 — table name from the model
        f"WHERE {live} {scope} ORDER BY k.id LIMIT {limit}",
        *args,
    )
    acted = 0
    if actor is not None and not _confirm_purge("API key", row, request):
        _emit("Cancelled")
        return 0
    if actor is not None:
        # Keys withdrawn before this run and past the age go first, so a key
        # this run revokes is kept (its revocation is fresh history) rather
        # than revoked and deleted in one breath.
        await service.purge_api_keys(
            actor, timedelta(days=request.older_than_days), org=org_id
        )
        # One transaction, one audit row and one cache drop per key: the
        # service's own revocation, for at most ``limit`` keys per run.
        for candidate in candidates:
            record = await service.revoke_api_key(
                actor, candidate["org_id"], candidate["id"]
            )
            if record is not None:
                acted += 1
    # bounded: the candidate read above is LIMITed to limit, at most REQUEST_MAX_LIMIT
    sample = tuple(
        f"org {c['org_id']}: key {c['id']} ({c['key_prefix']})" for c in candidates
    )
    counts = _purge_counts(row, acted, sample)
    _print_purge("API key", counts, request)
    if actor is not None and counts.expired > acted and not request.as_json:
        _emit(f"{counts.expired - acted} remain; run again to continue")
    return 0


async def _cmd_set_active(
    request: OrgsRequest, service: OrgService, active: bool
) -> int:
    """The owner's switch (``deactivate`` / ``reactivate``), with ``--reason``."""
    org = await _resolve_org(request.slug)
    actor = await _resolve_actor(request)
    if not active and not confirm_destructive(
        f"Take {org.slug} out of service? Its members lose access until it is "
        f"reactivated",
        yes=request.yes,
    ):
        _emit("Cancelled")
        return 0
    record = await service.set_org_active(actor, org, active, reason=request.reason)
    return await _emit_state(service, record, actor)


async def _cmd_set_suspended(
    request: OrgsRequest, service: OrgService, suspended: bool
) -> int:
    """The operator's switch (``suspend`` / ``unsuspend``), with ``--reason``."""
    org = await _resolve_org(request.slug)
    actor = await _resolve_actor(request)
    if suspended:
        if not confirm_destructive(
            f"Suspend {org.slug}? Its members lose access until it is unsuspended",
            yes=request.yes,
        ):
            _emit("Cancelled")
            return 0
        record = await service.suspend_org(actor, org, reason=request.reason)
    else:
        record = await service.unsuspend_org(actor, org, reason=request.reason)
    return await _emit_state(service, record, actor)


async def _emit_state(
    service: OrgService, record: Organization, actor: User | SystemActor
) -> int:
    """Report where an organization's service state stands after a change."""
    held = (await out_of_service(service.db, (record.id,))).get(record.id)
    _emit(f"{record.slug}: {held.upper() if held else 'active'} (by {actor.username})")
    return 0


async def _cmd_rename(request: OrgsRequest, service: OrgService) -> int:
    """Rename an organization; the old slug keeps redirecting for a year."""
    org = await _resolve_org(request.slug)
    actor = await _resolve_actor(request)
    record = await service.rename(
        actor,
        org,
        name=request.name or None,
        slug=request.new_slug or None,
        reason=request.reason,
    )
    _emit(f"{org.slug}: now {record.slug} ({record.name}) (by {actor.username})")
    return 0


async def _cmd_schedule_deletion(request: OrgsRequest, service: OrgService) -> int:
    """Schedule an organization's deletion ``--grace-days`` from now."""
    org = await _resolve_org(request.slug)
    actor = await _resolve_actor(request)
    if not confirm_destructive(
        f"Schedule {org.slug} for deletion in {request.grace_days} day(s)? It is "
        f"out of service from now",
        yes=request.yes,
    ):
        _emit("Cancelled")
        return 0
    schedule = await service.schedule_deletion(
        actor, org, grace=timedelta(days=request.grace_days), reason=request.reason
    )
    _emit(
        f"{org.slug}: deletion scheduled, purged after "
        f"{schedule.purge_after.isoformat()} (by {actor.username})"
    )
    return 0


async def _cmd_cancel_deletion(request: OrgsRequest, service: OrgService) -> int:
    """Cancel a scheduled deletion inside its grace."""
    org = await _resolve_org(request.slug)
    actor = await _resolve_actor(request)
    await service.cancel_deletion(actor, org, reason=request.reason)
    return await _emit_state(service, org, actor)


async def _cmd_purge_deletions(request: OrgsRequest, service: OrgService) -> int:
    """Delete the organizations whose deletion grace ran out (an operator
    ``--actor``, after asking); ``--dry-run`` lists them and changes nothing."""
    limit = request.limit
    if not 1 <= limit <= max_limit():
        raise _limit_refused(limit)
    due = await service.due_deletions(limit=limit)
    if request.dry_run:
        _emit(f"{len(due)} organization(s) due for deletion")
        for schedule in due:
            _emit(
                f"  org {schedule.org_id}: due since {schedule.purge_after.isoformat()}"
            )
        if due:
            _emit(
                "-- delete them: hyper orgs purge-deletions --actor system:<job> --yes"
            )
        return 0
    actor = await _resolve_actor(request)
    if not confirm_destructive(
        f"Delete {len(due)} organization(s) whose deletion grace ran out, with "
        f"everything they hold?",
        yes=request.yes,
    ):
        _emit("Cancelled")
        return 0
    purged = await service.purge_due_organizations(actor, limit=limit)
    # bounded: at most --limit ids, which is checked against REQUEST_MAX_LIMIT above
    ids = ", ".join(str(org_id) for org_id in purged)
    _emit(
        f"purged {len(purged)} of {len(due)} due organization(s) "
        f"(by {actor.username})" + (f": {ids}" if ids else "")
    )
    return 0 if len(purged) == len(due) else 1


async def _cmd_export(request: OrgsRequest, service: OrgService) -> int:
    """Write the organization's export to stdout as newline-delimited JSON."""
    org = await _resolve_org(request.slug)
    actor = await _resolve_actor(request)
    async for chunk in await service.export_organization(actor, org):
        # bounded: one chunk is one page of at most EXPORT_PAGE_ROWS rows
        _emit(json_text({"model": chunk.model, "rows": list(chunk.rows)}))
    return 0


async def _cmd_audit(request: OrgsRequest, service: OrgService) -> int:
    """One organization's audit trail, newest first, a page at a time.

    Every change the write authority made inside the organization, read by
    its ``tenant_kind`` and ``tenant_id`` — an indexed range, whatever the size
    of the whole trail. Takes an ``--actor`` like every read here: the service
    authorizes it against ``organization.audit`` (owners, admins, site
    superusers), so the console is not a way around the permission the route
    enforces.
    ``--cursor <next_cursor>`` continues from the last page printed. JSON is
    ``GET /orgs/{slug}/audit``'s
    :class:`~hyperdjango.orgs.serializers.AuditPageSerializer`, the service
    history riding the first page.
    """
    limit = request.limit
    if not 1 <= limit <= max_limit():
        raise _limit_refused(limit)
    org = await _resolve_org(request.slug)
    actor = await _resolve_actor(request)
    page = await service.audit_trail(actor, org, cursor=_cursor(request), limit=limit)
    rows = page.items
    if request.as_json:
        # The service history rides the first page, as on the route.
        lifecycle = (
            [] if page.has_previous else await service.lifecycle_history(actor, org)
        )
        _emit_json(
            AuditPageSerializer(
                obj={
                    "org_id": org.id,
                    # bounded: one page, at most REQUEST_MAX_LIMIT rows (the service's page size)
                    "results": AuditEntrySerializer(obj=rows, many=True).data,
                    "lifecycle": LifecycleEventSerializer(
                        obj=lifecycle, many=True
                    ).data,
                    "next_cursor": page.next_cursor,
                }
            ).data
        )
        return 0
    if not rows:
        _emit(f"{org.slug}: no audit entries.")
        return 0
    print_table(
        ["ID", "AT", "ACTOR", "VERB", "TARGET"],
        # bounded: one audit page, at most REQUEST_MAX_LIMIT rows (audit_page LIMITs it)
        [
            [
                str(entry.id),
                entry.created_at.isoformat(),
                entry.actor_username or str(entry.actor_id or "-"),
                entry.verb,
                f"{entry.target_type}:{entry.target_id}",
            ]
            for entry in rows
        ],
    )
    if page.next_cursor:
        _emit(f"-- next page: hyper orgs audit {org.slug} --cursor {page.next_cursor}")
    return 0


#: Every subcommand, as the flat name hyperdjango.orgs.commands builds
#: (``members remove`` is ``members-remove``), in help order.
COMMANDS: tuple[str, ...] = (
    "list",
    "show",
    "audit",
    "set-plan",
    "set-roles",
    "transfer",
    "members-remove",
    "members-suspend",
    "members-unsuspend",
    "subscription-state",
    "start-trial",
    "cancel-subscription",
    "ensure-roles",
    "deactivate",
    "reactivate",
    "suspend",
    "unsuspend",
    "rename",
    "schedule-deletion",
    "cancel-deletion",
    "purge-deletions",
    "export",
    "invites-list",
    "invites-revoke",
    "purge-invites",
    "keys-list",
    "keys-revoke",
    "purge-keys",
)


async def _dispatch(request: OrgsRequest, service: OrgService) -> int:
    command = request.command
    if command == "list":
        return await _cmd_list(request, service)
    if command == "show":
        return await _cmd_show(request, service)
    if command == "audit":
        return await _cmd_audit(request, service)
    if command == "set-plan":
        return await _cmd_set_plan(request, service)
    if command == "set-roles":
        return await _cmd_set_roles(request, service)
    if command == "transfer":
        return await _cmd_transfer(request, service)
    if command in ("members-remove", "members-suspend", "members-unsuspend"):
        return await _cmd_member(request, service, command.removeprefix("members-"))
    if command == "subscription-state":
        return await _cmd_subscription_state(request, service)
    if command == "start-trial":
        return await _cmd_start_trial(request, service)
    if command == "cancel-subscription":
        return await _cmd_cancel_subscription(request, service)
    if command == "ensure-roles":
        return await _cmd_ensure_roles(request, service)
    if command == "deactivate":
        return await _cmd_set_active(request, service, active=False)
    if command == "reactivate":
        return await _cmd_set_active(request, service, active=True)
    if command == "suspend":
        return await _cmd_set_suspended(request, service, suspended=True)
    if command == "unsuspend":
        return await _cmd_set_suspended(request, service, suspended=False)
    if command == "rename":
        return await _cmd_rename(request, service)
    if command == "schedule-deletion":
        return await _cmd_schedule_deletion(request, service)
    if command == "cancel-deletion":
        return await _cmd_cancel_deletion(request, service)
    if command == "purge-deletions":
        return await _cmd_purge_deletions(request, service)
    if command == "export":
        return await _cmd_export(request, service)
    if command == "invites-list":
        return await _cmd_invites_list(request, service)
    if command == "invites-revoke":
        return await _cmd_invites_revoke(request, service)
    if command == "purge-invites":
        return await _cmd_purge_invites(request, service)
    if command == "keys-list":
        return await _cmd_keys_list(request, service)
    if command == "keys-revoke":
        return await _cmd_keys_revoke(request, service)
    if command == "purge-keys":
        return await _cmd_purge_keys(request, service)
    raise ValueError(
        f"unknown subcommand {command!r}; expected one of "
        + ", ".join(_spoken(name) for name in COMMANDS)
    )


def _spoken(command: str) -> str:
    """A flat command name as it is typed: ``members-remove`` → ``members remove``."""
    group, _, verb = command.partition("-")
    return f"{group} {verb}" if group in _GROUPS else command


#: The subcommands that take a second-level verb (``hyper orgs keys list``).
_GROUPS = frozenset({"members", "invites", "keys"})


async def run_orgs_command(
    request: OrgsRequest,
    database_url: str,
    api_key_model: type[OrgAPIKeyMixin] | None = None,
) -> int:
    """Open a connection, run one subcommand, and report its exit code.

    The service is built here rather than taken from an installed application:
    an application's installation wires middleware and routes, none of which a
    command needs, and the write authority is the same object either way. Two
    things it cannot derive come from whatever ``--app`` imported: the plan
    registry, which ``set-plan`` says so about when there is none, and the
    application's concrete API-key model, which the key verbs need because only
    the application knows what table its keys live in.
    """
    db = Database(database_url, min_size=1, max_size=4)
    await db.connect()
    set_db(db)
    try:
        service = OrgService(
            db,
            OrgPolicy.from_settings(),
            registry=bound_plan_registry(),
            api_key_model=api_key_model,
        )
        return await _dispatch(request, service)
    finally:
        await db.disconnect()
