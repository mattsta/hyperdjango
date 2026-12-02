"""Every ``hyper orgs ...`` command, registered by importing this module.

``hyperdjango.commands.PLATFORM_COMMAND_GROUPS`` names this module for the
``orgs`` group, so the organizational layer's operator verbs are ``@command``
verbs like ``hyper jobs``'s: declared once here, parsed from their
signatures, listed by ``hyper orgs``. Each verb builds the typed
:class:`~hyperdjango.orgs.cli.OrgsRequest` its subcommand reads and runs it
through :func:`~hyperdjango.orgs.cli.run_orgs_command` -- the module that
reads and writes through ``OrgService`` (see its docstring for what every
verb does and why it routes through the write authority).

Every option follows the verb that reads it (``hyper orgs list --limit 5
--json``); the group declares none, so ``hyper orgs --actor a list`` is a
usage error. Each verb takes ``--database``, ``--app`` and ``--actor``; a
listing takes ``--limit`` (and, where it pages, ``--cursor``). A verb that
deletes or takes something out of service is ``destructive=True`` and takes
``-y/--yes`` (:func:`~hyperdjango.cliflags.confirm_destructive` asks).
"""

import asyncio
import dataclasses
from typing import Annotated

from hyperdjango.app import HyperApp
from hyperdjango.appload import BadImportPath, NotAHyperApp, load_app
from hyperdjango.commands import (
    Argument,
    DatabaseOption,
    JsonFlag,
    Option,
    YesFlag,
    command,
    command_group,
)
from hyperdjango.conf import resolve_database_url
from hyperdjango.limits import PageLimit
from hyperdjango.logging import logger
from hyperdjango.orgs import installed_service
from hyperdjango.orgs.cli import (
    DEFAULT_LIMIT,
    DEFAULT_OLDER_THAN_DAYS,
    MUTATIONS,
    OrgsRequest,
    run_orgs_command,
)

#: The group's first word: ``hyper orgs <verb>``.
GROUP = "orgs"

#: The exit status of a command line that was wrong before anything ran.
USAGE_ERROR = 2

Slug = Annotated[str, Argument("Organization slug")]
OptionalSlug = Annotated[str, Argument("Limit to one organization")]
Member = Annotated[str, Argument("Username or user id of the member")]
PlanName = Annotated[str, Argument("Plan name declared by the application")]
AppPath = Annotated[
    str,
    Option(
        "Import an application first (e.g. app:app) so its PlanRegistry is bound",
        name="app",
    ),
]
Actor = Annotated[
    str,
    Option(
        "Username or user id the change is authorized and recorded as (required "
        "for every subcommand that changes data)",
        name="actor",
    ),
]
Limit = Annotated[PageLimit, Option("Rows per page (default 100)", name="limit")]
Cursor = Annotated[
    str,
    Option("Continue the listing from the next_cursor a page printed", name="cursor"),
]
Reason = Annotated[str, Option("Why, for the organization's history", name="reason")]
Seats = Annotated[
    int | None, Option("Override the plan's seat count (0 = unlimited)", name="seats")
]
OlderThanDays = Annotated[
    int,
    Option(
        "Only rows that ended more than this many days ago (default 30)",
        name="older-than-days",
    ),
]
DryRun = Annotated[
    bool,
    Option("Count them and change nothing (no --actor needed)", name="dry-run"),
]


def _answer_refusal(exc: Exception) -> None:
    """The group's ``on_error``: the two shapes of "you asked for something
    that cannot be done" -- a malformed invocation (``ValueError``), and a
    refusal from the write authority (``OrgPolicyError``, a ``ValueError``:
    not an owner, last owner, seat limit, unknown plan). Both are answers to
    the operator, not crashes: the message, exit 1, no traceback."""
    if isinstance(exc, ValueError):
        logger.error("{error}", error=exc)
        raise SystemExit(1) from None


# Its help is PLATFORM_COMMAND_GROUPS["orgs"]'s, the one `hyper --help` shows.
command_group(GROUP, on_error=_answer_refusal)
command_group(f"{GROUP} members", "Remove, suspend or unsuspend one member")
command_group(f"{GROUP} invites", "List and withdraw an organization's invitations")
command_group(f"{GROUP} keys", "List and revoke an organization's API keys")


def _application(import_path: str) -> HyperApp:
    """The application ``--app`` names, or the run ended by name: a path that
    names no application exits 2 (the command line was wrong), one that does
    not import exits 1."""
    try:
        return load_app(import_path)
    except (NotAHyperApp, BadImportPath) as exc:
        logger.error("--app {error}", error=exc)
        raise SystemExit(USAGE_ERROR) from None
    except (ImportError, AttributeError) as exc:
        logger.error(
            "Error loading app '{import_path}': {error}",
            import_path=import_path,
            error=exc,
        )
        raise SystemExit(1) from None


def _run(request: OrgsRequest) -> int:
    """Run one parsed ``hyper orgs`` verb and return its exit code.

    Importing ``--app`` binds whatever ``PlanRegistry`` it declares and
    hands back the application, whose installation names the concrete
    API-key model -- both things only the application knows. A mutation
    without ``--actor`` is refused before the database is opened: the change
    is authorized against that user and recorded against them."""
    api_key_model = None
    if request.app:
        service = installed_service(_application(request.app))
        if service is not None:
            api_key_model = service.api_key_model
    if (
        request.command.startswith("keys-") or request.command == "purge-keys"
    ) and api_key_model is None:
        logger.error(
            "hyper orgs {command} needs the application's API-key model, and "
            "only the application knows which one it is. Pass --app "
            "<module>:<app> naming an application that installed organizations "
            "with api_key_model=.",
            command=request.command.replace("-", " "),
        )
        return 1
    db_url = request.database or resolve_database_url()
    if not db_url:
        logger.error("No database URL. Pass --database or set DATABASE_URL.")
        return 1
    if request.command in MUTATIONS and not request.actor:
        logger.error(
            "hyper orgs {command} changes data and needs --actor "
            "<username-or-id>: the change is authorized against that user and "
            "recorded against them in the audit log.",
            command=request.command,
        )
        return 1
    return asyncio.run(
        run_orgs_command(
            dataclasses.replace(request, database=db_url), db_url, api_key_model
        )
    )


# ── Reads ────────────────────────────────────────────────────────────────


@command(name=f"{GROUP} list")
def orgs_list(
    database: DatabaseOption = None,
    app: AppPath = "",
    actor: Actor = "",
    limit: Limit = DEFAULT_LIMIT,
    cursor: Cursor = "",
    as_json: JsonFlag = False,
) -> int:
    """Every organization with members, plan and seats"""
    return _run(
        OrgsRequest(
            command="list",
            database=database or "",
            app=app,
            actor=actor,
            limit=limit,
            cursor=cursor,
            as_json=as_json,
        )
    )


@command(name=f"{GROUP} show")
def orgs_show(
    slug: Slug,
    database: DatabaseOption = None,
    app: AppPath = "",
    actor: Actor = "",
    limit: Limit = DEFAULT_LIMIT,
    cursor: Cursor = "",
    as_json: JsonFlag = False,
) -> int:
    """One organization with its members and their roles"""
    return _run(
        OrgsRequest(
            command="show",
            slug=slug,
            database=database or "",
            app=app,
            actor=actor,
            limit=limit,
            cursor=cursor,
            as_json=as_json,
        )
    )


@command(name=f"{GROUP} audit")
def orgs_audit(
    slug: Slug,
    database: DatabaseOption = None,
    app: AppPath = "",
    actor: Actor = "",
    limit: Limit = DEFAULT_LIMIT,
    cursor: Cursor = "",
    as_json: JsonFlag = False,
) -> int:
    """One organization's audit trail, newest first (--cursor <next_cursor> pages)"""
    return _run(
        OrgsRequest(
            command="audit",
            slug=slug,
            database=database or "",
            app=app,
            actor=actor,
            limit=limit,
            cursor=cursor,
            as_json=as_json,
        )
    )


@command(name=f"{GROUP} export")
def orgs_export(
    slug: Slug,
    database: DatabaseOption = None,
    app: AppPath = "",
    actor: Actor = "",
) -> int:
    """Write an organization's export to stdout (NDJSON)"""
    return _run(
        OrgsRequest(
            command="export",
            slug=slug,
            database=database or "",
            app=app,
            actor=actor,
        )
    )


# ── Plans, roles and ownership ───────────────────────────────────────────


@command(name=f"{GROUP} set-plan")
def orgs_set_plan(
    slug: Slug,
    plan: PlanName,
    seats: Seats = None,
    database: DatabaseOption = None,
    app: AppPath = "",
    actor: Actor = "",
) -> int:
    """Put an organization on a plan"""
    return _run(
        OrgsRequest(
            command="set-plan",
            slug=slug,
            plan=plan,
            seats=seats,
            database=database or "",
            app=app,
            actor=actor,
        )
    )


@command(name=f"{GROUP} set-roles")
def orgs_set_roles(
    slug: Slug,
    user: Member,
    roles: Annotated[
        str,
        Argument("Comma-separated role names, e.g. owner,billing (empty clears)"),
    ],
    database: DatabaseOption = None,
    app: AppPath = "",
    actor: Actor = "",
) -> int:
    """Replace a member's roles inside one organization"""
    return _run(
        OrgsRequest(
            command="set-roles",
            slug=slug,
            user=user,
            roles=roles,
            database=database or "",
            app=app,
            actor=actor,
        )
    )


@command(name=f"{GROUP} transfer")
def orgs_transfer(
    slug: Slug,
    user: Annotated[str, Argument("Username or user id of the new owner")],
    from_user: Annotated[
        str,
        Option(
            "Move ownership away from this owner (operator repair; needs "
            "organization.operate or a superuser --actor)",
            name="from",
        ),
    ] = "",
    database: DatabaseOption = None,
    app: AppPath = "",
    actor: Actor = "",
    as_json: JsonFlag = False,
) -> int:
    """Make a member the owner, and point owner_user_id at them"""
    return _run(
        OrgsRequest(
            command="transfer",
            slug=slug,
            user=user,
            from_user=from_user,
            database=database or "",
            app=app,
            actor=actor,
            as_json=as_json,
        )
    )


@command(name=f"{GROUP} ensure-roles")
def orgs_ensure_roles(
    database: DatabaseOption = None,
    app: AppPath = "",
    actor: Actor = "",
    as_json: JsonFlag = False,
) -> int:
    """Seed the owner/admin/member/billing role templates (idempotent)"""
    return _run(
        OrgsRequest(
            command="ensure-roles",
            database=database or "",
            app=app,
            actor=actor,
            as_json=as_json,
        )
    )


# ── Members ──────────────────────────────────────────────────────────────

MemberReason = Annotated[
    str, Option("Why, for the membership's history", name="reason")
]


def _member(
    verb: str,
    slug: str,
    user: str,
    reason: str,
    database: str | None,
    app: str,
    actor: str,
    as_json: bool,
    yes: bool,
) -> int:
    return _run(
        OrgsRequest(
            command=f"members-{verb}",
            slug=slug,
            user=user,
            reason=reason,
            database=database or "",
            app=app,
            actor=actor,
            as_json=as_json,
            yes=yes,
        )
    )


@command(name=f"{GROUP} members remove", destructive=True)
def orgs_members_remove(
    slug: Slug,
    user: Member,
    reason: MemberReason = "",
    database: DatabaseOption = None,
    app: AppPath = "",
    actor: Actor = "",
    as_json: JsonFlag = False,
    yes: YesFlag = False,
) -> int:
    """Remove a member, with their roles and the keys they created"""
    return _member("remove", slug, user, reason, database, app, actor, as_json, yes)


@command(name=f"{GROUP} members suspend")
def orgs_members_suspend(
    slug: Slug,
    user: Member,
    reason: MemberReason = "",
    database: DatabaseOption = None,
    app: AppPath = "",
    actor: Actor = "",
    as_json: JsonFlag = False,
) -> int:
    """Keep the membership but grant nothing through it"""
    return _member("suspend", slug, user, reason, database, app, actor, as_json, False)


@command(name=f"{GROUP} members unsuspend")
def orgs_members_unsuspend(
    slug: Slug,
    user: Member,
    reason: MemberReason = "",
    database: DatabaseOption = None,
    app: AppPath = "",
    actor: Actor = "",
    as_json: JsonFlag = False,
) -> int:
    """Return a suspended member to active (takes a seat)"""
    return _member(
        "unsuspend", slug, user, reason, database, app, actor, as_json, False
    )


# ── Subscriptions ────────────────────────────────────────────────────────

HistoryReason = Annotated[str, Option("Why, for the history", name="reason")]


@command(name=f"{GROUP} subscription-state")
def orgs_subscription_state(
    slug: Slug,
    state: Annotated[str, Argument("active, trialing or past_due")],
    valid_until: Annotated[
        str,
        Option(
            "The new period's end: an ISO-8601 instant with its UTC offset, or "
            "'open'; left out, the current period's end carries over",
            name="until",
        ),
    ] = "",
    external_ref: Annotated[
        str | None,
        Option("The billing provider's identifier", name="external-ref"),
    ] = None,
    reason: HistoryReason = "",
    database: DatabaseOption = None,
    app: AppPath = "",
    actor: Actor = "",
    as_json: JsonFlag = False,
) -> int:
    """Move a subscription to active, trialing or past_due, from now"""
    return _run(
        OrgsRequest(
            command="subscription-state",
            slug=slug,
            state=state,
            valid_until=valid_until,
            external_ref=external_ref,
            reason=reason,
            database=database or "",
            app=app,
            actor=actor,
            as_json=as_json,
        )
    )


@command(name=f"{GROUP} start-trial")
def orgs_start_trial(
    slug: Slug,
    plan: PlanName,
    days: Annotated[int, Option("How many days the trial lasts", name="days")] = 0,
    seats: Seats = None,
    reason: HistoryReason = "",
    database: DatabaseOption = None,
    app: AppPath = "",
    actor: Actor = "",
    as_json: JsonFlag = False,
) -> int:
    """Put an organization on a plan as a trial that ends"""
    return _run(
        OrgsRequest(
            command="start-trial",
            slug=slug,
            plan=plan,
            days=days,
            seats=seats,
            reason=reason,
            database=database or "",
            app=app,
            actor=actor,
            as_json=as_json,
        )
    )


@command(name=f"{GROUP} cancel-subscription")
def orgs_cancel_subscription(
    slug: Slug,
    reason: HistoryReason = "",
    database: DatabaseOption = None,
    app: AppPath = "",
    actor: Actor = "",
    as_json: JsonFlag = False,
) -> int:
    """End the subscription now; the organization falls to the default plan"""
    return _run(
        OrgsRequest(
            command="cancel-subscription",
            slug=slug,
            reason=reason,
            database=database or "",
            app=app,
            actor=actor,
            as_json=as_json,
        )
    )


# ── Service state ────────────────────────────────────────────────────────


def _state(
    verb: str,
    slug: str,
    reason: str,
    database: str | None,
    app: str,
    actor: str,
    yes: bool,
) -> int:
    return _run(
        OrgsRequest(
            command=verb,
            slug=slug,
            reason=reason,
            database=database or "",
            app=app,
            actor=actor,
            yes=yes,
        )
    )


@command(name=f"{GROUP} deactivate", destructive=True)
def orgs_deactivate(
    slug: Slug,
    reason: Reason = "",
    database: DatabaseOption = None,
    app: AppPath = "",
    actor: Actor = "",
    yes: YesFlag = False,
) -> int:
    """Take an organization out of service (owner-only)"""
    return _state("deactivate", slug, reason, database, app, actor, yes)


@command(name=f"{GROUP} reactivate")
def orgs_reactivate(
    slug: Slug,
    reason: Reason = "",
    database: DatabaseOption = None,
    app: AppPath = "",
    actor: Actor = "",
) -> int:
    """End the owner's deactivation (owner-only)"""
    return _state("reactivate", slug, reason, database, app, actor, False)


@command(name=f"{GROUP} suspend", destructive=True)
def orgs_suspend(
    slug: Slug,
    reason: Reason = "",
    database: DatabaseOption = None,
    app: AppPath = "",
    actor: Actor = "",
    yes: YesFlag = False,
) -> int:
    """Suspend an organization (operator: organization.operate)"""
    return _state("suspend", slug, reason, database, app, actor, yes)


@command(name=f"{GROUP} unsuspend")
def orgs_unsuspend(
    slug: Slug,
    reason: Reason = "",
    database: DatabaseOption = None,
    app: AppPath = "",
    actor: Actor = "",
) -> int:
    """Lift the operator's suspension (organization.operate)"""
    return _state("unsuspend", slug, reason, database, app, actor, False)


@command(name=f"{GROUP} rename")
def orgs_rename(
    slug: Slug,
    name: Annotated[str, Option("The new display name", name="name")] = "",
    new_slug: Annotated[str, Option("The new slug", name="new-slug")] = "",
    reason: Annotated[str, Option("Why, for the audit trail", name="reason")] = "",
    database: DatabaseOption = None,
    app: AppPath = "",
    actor: Actor = "",
) -> int:
    """Rename an organization; the old slug redirects for a year"""
    return _run(
        OrgsRequest(
            command="rename",
            slug=slug,
            name=name,
            new_slug=new_slug,
            reason=reason,
            database=database or "",
            app=app,
            actor=actor,
        )
    )


# ── Deletion ─────────────────────────────────────────────────────────────

DeletionReason = Annotated[str, Option("Why, for its history", name="reason")]


@command(name=f"{GROUP} schedule-deletion", destructive=True)
def orgs_schedule_deletion(
    slug: Slug,
    grace_days: Annotated[
        int, Option("Days before it is purged", name="grace-days")
    ] = 30,
    reason: DeletionReason = "",
    database: DatabaseOption = None,
    app: AppPath = "",
    actor: Actor = "",
    yes: YesFlag = False,
) -> int:
    """Take an organization out of service and delete it after a grace"""
    return _run(
        OrgsRequest(
            command="schedule-deletion",
            slug=slug,
            grace_days=grace_days,
            reason=reason,
            database=database or "",
            app=app,
            actor=actor,
            yes=yes,
        )
    )


@command(name=f"{GROUP} cancel-deletion")
def orgs_cancel_deletion(
    slug: Slug,
    reason: DeletionReason = "",
    database: DatabaseOption = None,
    app: AppPath = "",
    actor: Actor = "",
) -> int:
    """Cancel a scheduled deletion inside its grace"""
    return _run(
        OrgsRequest(
            command="cancel-deletion",
            slug=slug,
            reason=reason,
            database=database or "",
            app=app,
            actor=actor,
        )
    )


@command(name=f"{GROUP} purge-deletions", destructive=True)
def orgs_purge_deletions(
    dry_run: Annotated[
        bool,
        Option("List them and change nothing (no --actor needed)", name="dry-run"),
    ] = False,
    database: DatabaseOption = None,
    app: AppPath = "",
    actor: Actor = "",
    limit: Limit = DEFAULT_LIMIT,
    yes: YesFlag = False,
) -> int:
    """Delete organizations whose deletion grace ran out (asks first)"""
    return _run(
        OrgsRequest(
            command="purge-deletions",
            dry_run=dry_run,
            database=database or "",
            app=app,
            actor=actor,
            limit=limit,
            yes=yes,
        )
    )


# ── Invitations and keys ─────────────────────────────────────────────────


def _purge(
    verb: str,
    slug: str,
    older_than_days: int,
    dry_run: bool,
    database: str | None,
    app: str,
    actor: str,
    limit: int,
    as_json: bool,
    yes: bool,
) -> int:
    return _run(
        OrgsRequest(
            command=verb,
            slug=slug,
            older_than_days=older_than_days,
            dry_run=dry_run,
            database=database or "",
            app=app,
            actor=actor,
            limit=limit,
            as_json=as_json,
            yes=yes,
        )
    )


@command(name=f"{GROUP} purge-invites", destructive=True)
def orgs_purge_invites(
    slug: OptionalSlug = "",
    older_than_days: OlderThanDays = DEFAULT_OLDER_THAN_DAYS,
    dry_run: DryRun = False,
    database: DatabaseOption = None,
    app: AppPath = "",
    actor: Actor = "",
    limit: Limit = DEFAULT_LIMIT,
    as_json: JsonFlag = False,
    yes: YesFlag = False,
) -> int:
    """Count invitations that expired unaccepted or were withdrawn"""
    return _purge(
        "purge-invites",
        slug,
        older_than_days,
        dry_run,
        database,
        app,
        actor,
        limit,
        as_json,
        yes,
    )


@command(name=f"{GROUP} purge-keys", destructive=True)
def orgs_purge_keys(
    slug: OptionalSlug = "",
    older_than_days: OlderThanDays = DEFAULT_OLDER_THAN_DAYS,
    dry_run: DryRun = False,
    database: DatabaseOption = None,
    app: AppPath = "",
    actor: Actor = "",
    limit: Limit = DEFAULT_LIMIT,
    as_json: JsonFlag = False,
    yes: YesFlag = False,
) -> int:
    """Revoke API keys past their expiry that still say active"""
    return _purge(
        "purge-keys",
        slug,
        older_than_days,
        dry_run,
        database,
        app,
        actor,
        limit,
        as_json,
        yes,
    )


@command(name=f"{GROUP} invites list")
def orgs_invites_list(
    slug: Slug,
    include_finished: Annotated[
        bool,
        Option(
            "Include invitations already accepted, withdrawn or expired",
            name="include-finished",
        ),
    ] = False,
    database: DatabaseOption = None,
    app: AppPath = "",
    actor: Actor = "",
    limit: Limit = DEFAULT_LIMIT,
    cursor: Cursor = "",
    as_json: JsonFlag = False,
) -> int:
    """Who has been invited, and whether the link still works"""
    return _run(
        OrgsRequest(
            command="invites-list",
            slug=slug,
            include_finished=include_finished,
            database=database or "",
            app=app,
            actor=actor,
            limit=limit,
            cursor=cursor,
            as_json=as_json,
        )
    )


@command(name=f"{GROUP} invites revoke")
def orgs_invites_revoke(
    slug: Slug,
    invite_id: Annotated[
        int, Argument("Invitation id, from `hyper orgs invites list`")
    ],
    database: DatabaseOption = None,
    app: AppPath = "",
    actor: Actor = "",
) -> int:
    """Withdraw one invitation, killing the token it issued"""
    return _run(
        OrgsRequest(
            command="invites-revoke",
            slug=slug,
            invite_id=invite_id,
            database=database or "",
            app=app,
            actor=actor,
        )
    )


@command(name=f"{GROUP} keys list")
def orgs_keys_list(
    slug: Slug,
    include_revoked: Annotated[
        bool,
        Option(
            "Include keys already revoked, which the row keeps for audit",
            name="include-revoked",
        ),
    ] = False,
    database: DatabaseOption = None,
    app: AppPath = "",
    actor: Actor = "",
    limit: Limit = DEFAULT_LIMIT,
    cursor: Cursor = "",
    as_json: JsonFlag = False,
) -> int:
    """Which API keys authenticate against this organization"""
    return _run(
        OrgsRequest(
            command="keys-list",
            slug=slug,
            include_revoked=include_revoked,
            database=database or "",
            app=app,
            actor=actor,
            limit=limit,
            cursor=cursor,
            as_json=as_json,
        )
    )


@command(name=f"{GROUP} keys revoke")
def orgs_keys_revoke(
    slug: Slug,
    key_id: Annotated[int, Argument("Key id, from `hyper orgs keys list`")],
    database: DatabaseOption = None,
    app: AppPath = "",
    actor: Actor = "",
) -> int:
    """Stop one API key from authenticating, now"""
    return _run(
        OrgsRequest(
            command="keys-revoke",
            slug=slug,
            key_id=key_id,
            database=database or "",
            app=app,
            actor=actor,
        )
    )
