"""HyperAdmin registration for the organization tables, plus an org switcher.

One call — :func:`register_org_admin` — puts :class:`Organization`,
:class:`Membership`, :class:`OrgInvite`, :class:`SubscriptionPeriod` and (when the
application has one) its concrete API key model into an existing
:class:`~hyperdjango.admin.HyperAdmin`, with the bulk actions routed through
:class:`~hyperdjango.orgs.service.OrgService` so an administrator's click obeys
exactly the invariants a request does: last-owner protection, seat limits, role
revocation, meter accounts, auth-epoch bumps and signals.

**Two secrets are never rendered.** ``OrgInvite.token_hash`` and the key
model's ``key_hash`` are excluded from every list, form and search: they are
verifiers, and an admin page that displays them turns a read permission into a
credential leak. A key is identified by its ``key_prefix``.

**Tenant scoping.** The admin scopes list and row queries through
``inject_tenant_condition``, which applies only to ``TenantMixin`` models. None
of the organization tables are ``TenantMixin`` — an ``Organization`` *is* the
tenant, and ``Membership``/``OrgInvite``/``SubscriptionPeriod`` carry a plain
``org_id`` column rather than the tenancy mixin. So these registrations are
inherently cross-organization for site staff, with no ``.unscoped()`` to write:
there is no tenant predicate to escape. ``.unscoped()`` remains what an
application's OWN ``TenantMixin`` models need when a staff view must span
organizations.

Usage:
    from hyperdjango.admin import HyperAdmin
    from hyperdjango.orgs.admin import register_org_admin

    admin = HyperAdmin(app, prefix="/admin")
    admin.register_auth_models()
    register_org_admin(admin, service=service, api_key_model=OrgAPIKey)
    # GET /admin/organizations/switcher/  → the active-organization switcher
    # GET /admin/organizations/create/    → create an organization, via the service

**One write authority, at runtime too.** Every table registered here is
``read_only``: the admin's generic add, change, delete, list-editable and bulk
delete paths answer 405 for every user and leave the rows as they were. Those
forms write a table the way they would write any table, and for these tables
that is not a write at all — an organization added by the generic form kept
its slug as typed and had no owner, no membership, no subscription and no meter
account; a subscription edited by it changed plan and seats without projecting
the plan's quotas, announcing ``subscription_changed``, dropping the cached
plan or recording who did it. What an administrator can change, they change
through an action or page registered here, each of which calls
:class:`~hyperdjango.orgs.service.OrgService` and records itself in the admin's
audit log.
"""

from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlencode

from hyperdjango.admin.fields import Action, Fieldset
from hyperdjango.auth.user import Group, User, UserGroup
from hyperdjango.clock import utc_now
from hyperdjango.digits import ascii_digits
from hyperdjango.expressions import Count
from hyperdjango.immortal import immortal
from hyperdjango.limits import bounded_row_id, max_limit
from hyperdjango.models import row_id_ceiling
from hyperdjango.native import html_escape
from hyperdjango.orgs.api_keys import OrgAPIKeyMixin
from hyperdjango.orgs.lifecycle import in_service_sql
from hyperdjango.orgs.models import (
    Membership,
    MembershipState,
    Organization,
    OrgInvite,
    SubscriptionPeriod,
    SubscriptionState,
)
from hyperdjango.orgs.policy import OrgPolicy, OrgPolicyError
from hyperdjango.orgs.roles import display_role
from hyperdjango.orgs.roster import RosterEntry, holds_role, roster
from hyperdjango.orgs.serializers import invite_state
from hyperdjango.orgs.service import (
    ADMIN_ROLE,
    OWNER_ROLE,
    OrgAuthorizationError,
    OrgService,
)
from hyperdjango.response import Response
from hyperdjango.sqlident import qi
from hyperdjango.tenantref import TenantKind

ORG_SLUG = "organizations"
MEMBERSHIP_SLUG = "memberships"
INVITE_SLUG = "org-invites"
SUBSCRIPTION_SLUG = "subscriptions"
API_KEY_SLUG = "org-api-keys"

SWITCHER_ACTION = "switcher"
ROLES_ACTION = "roles"
CREATE_ACTION = "create"

# Bulk-action name prefixes on the subscription changelist: one action per
# registered plan and one per lifecycle state, each through the service.
SET_PLAN_ACTION_PREFIX = "set_plan__"
SET_STATE_ACTION_PREFIX = "set_state__"

# The membership changelist filter that bounds the role read to one roster.
_ORG_FILTER = "org_id"

# What the roles column says when no organization is selected: reading every
# role grant in the deployment to fill one page is not a trade a staff page
# gets to make silently, and an empty cell would read as "holds no role".
_ROLES_UNKNOWN = "filter by organization"

# What it says for a member past the ceiling the role read stops at: more
# members hold roles than one read may load, and this one is past them. The
# roles page reads any member's roles a page at a time.
_ROLES_PAST_CEILING = "more… see the roles page"

# The page's roles, keyed by user id, put there by the changelist's own
# per-request hook and read by its (necessarily synchronous) column callable.
# A ContextVar rather than an attribute on the request: both run inside the
# same request task, and nothing else may see one page's roles. ``None`` means
# no organization was selected, which is NOT the same as a selected
# organization in which nobody holds a role.
# PINNED: the column callable loads this module-level name once per rendered
# row, and an unpinned name costs a reference count every serving thread
# contends for. The variable is process-lifetime; the roles it holds are one
# page's and stay one frozen record per request.
_page_roles: ContextVar[_OrgRoles | None] = immortal(
    ContextVar("hyperdjango_admin_membership_roles", default=None)
)


#: The three columns that decide an invitation's state.
_INVITE_STATE_COLUMNS = ("accepted_at", "revoked_at", "expires_at")

#: Organizations offered on the roles page. It is a picker, not a report: an
#: operator looking for one organization types its slug into the URL, and a
#: deployment with thousands does not render all of them to be picked from.
_ROLES_PAGE_ORGS = 200


@dataclass(slots=True, frozen=True)
class _InviteRow:
    """The columns of one invitation row that decide its state.

    The changelist hands a column callable a plain row mapping, and
    :func:`~hyperdjango.orgs.serializers.invite_state` answers about an
    invitation — one rule, stated once, for the API, the console and this page.
    This adapts the row to what that rule reads rather than restating the rule.
    """

    accepted_at: datetime | None
    revoked_at: datetime | None
    expires_at: datetime


@dataclass(slots=True, frozen=True)
class _OrgRoles:
    """The role grants inside one organization, as far as one read reached.

    ``roles`` maps a user id to the roles they hold there, complete for every
    user at or below ``through``; ``through`` is None when the read reached the
    end, so a user absent from ``roles`` holds none. Past ``through`` the read
    stopped at its ceiling and a user's roles are unknown, not empty.
    """

    roles: dict[int, tuple[str, ...]]
    through: int | None

    def known(self, user_id: int) -> bool:
        """Whether this read answers for ``user_id``."""
        return self.through is None or user_id <= self.through


#: Each grant-holding user's roles inside one organization ($1), one row per
#: user in user-id order, up to a row ceiling ($2). The grouping is the
#: database's, so a user with many grants is still one row, and each row
#: carries every role its user holds: the ceiling never splits a user.
_ROLES_BY_USER_SQL = (
    f"SELECT ug.{qi('user_id')} AS user_id, "
    f"array_agg(DISTINCT g.{qi('name')}::text) AS names "
    f"FROM {qi(UserGroup._meta.table)} ug "
    f"JOIN {qi(Group._meta.table)} g ON g.{qi('id')} = ug.{qi('group_id')} "
    f"WHERE ug.{qi('tenant_kind')} = '{TenantKind.ORGANIZATION.value}' "
    f"AND ug.{qi('tenant_id')} = $1 "
    f"GROUP BY ug.{qi('user_id')} ORDER BY ug.{qi('user_id')} LIMIT $2"
)


async def _roles_in_org(service: OrgService, org_id: int) -> _OrgRoles:
    """The role grants inside ONE organization, up to the platform ceiling.

    One statement, grouped per user in SQL and read in user-id order up to
    ``REQUEST_MAX_LIMIT`` users. Reading every grant of the organization made
    one admin page load cost the organization's size — every grant row, then
    its group row — for a page that shows a few dozen members. One row past
    the ceiling says the read stopped short, and where.
    """
    cap = max_limit()
    rows = await service.db.query(_ROLES_BY_USER_SQL, org_id, cap + 1)
    through = None
    if len(rows) > cap:
        rows = rows[:cap]
        through = int(rows[-1]["user_id"])
    return _OrgRoles(
        roles={
            int(row["user_id"]): tuple(
                sorted({display_role(name) for name in row["names"]})
            )
            for row in rows
        },
        through=through,
    )


async def _roles_of(service: OrgService, org_id: int, user_id: int) -> tuple[str, ...]:
    """The roles one member holds inside one organization."""
    grants = (
        await UserGroup.objects.using(service.db)
        .select_related("group_id")
        .filter(tenant_kind=TenantKind.ORGANIZATION, tenant_id=org_id, user_id=user_id)
        .all()
    )
    return tuple(
        sorted(
            {
                display_role(row.group_id.name)
                for row in grants
                if row.group_id is not None
            }
        )
    )


def register_org_admin(
    admin,
    *,
    service: OrgService | None = None,
    api_key_model: type[OrgAPIKeyMixin] | None = None,
    switch_url_prefix: str = "",
    register_switcher: bool = True,
) -> OrgService:
    """Register the organization tables and the switcher on ``admin``.

    Args:
        admin: The :class:`~hyperdjango.admin.HyperAdmin` to register into.
        service: The membership write authority the bulk actions call. When
            omitted one is built from the admin's own database handle and
            ``OrgPolicy.from_settings()`` — the same policy every other
            subsystem reads, so an admin action can never run under a different
            product shape than the request path. Pass the application's own
            service whenever it has one (it carries the plan registry, meter
            engine and key model the fallback cannot know about).
        api_key_model: The application's concrete ``OrgAPIKeyMixin`` model.
            Registered read-mostly, with a revoke action and never its hash.
        switch_url_prefix: Prefix the organization router was mounted under, so
            the switcher posts to the right ``/orgs/{slug}/switch``.
        register_switcher: Whether to offer the switcher page and its sidebar
            entry at all. False when the application has no switch route for
            it to post to — a button that 404s is worse than no button, and
            the models are useful without it.

    Returns:
        The service the actions use — the supplied one, or the one built here.
    """
    if service is None:
        service = OrgService(
            admin._get_db(), OrgPolicy.from_settings(), api_key_model=api_key_model
        )

    _register_organizations(admin, service)
    _register_memberships(admin, service)
    _register_invites(admin, service)
    _register_subscriptions(admin, service)
    if api_key_model is not None:
        _register_api_keys(admin, api_key_model)
    _register_roles_page(admin, service)
    if register_switcher:
        _register_switcher(admin, service, switch_url_prefix)
    admin.add_nav_link(
        "Organization roles", f"{admin.prefix}/{ORG_SLUG}/{ROLES_ACTION}/"
    )
    return service


# ── Actor resolution ─────────────────────────────────────────────────────


async def _admin_actor(service: OrgService, request) -> User | None:
    """The :class:`User` row the signed-in administrator acts as.

    The admin carries its user as a session dict; the service authorizes against
    the persisted row, so an action never runs on privileges frozen into a
    session before they were revoked. ``None`` when the admin runs without
    authentication (``require_auth=False``), which the actions refuse rather
    than performing an unattributable organization mutation.
    """
    session = request._admin_user
    if not session:
        return None
    user_id = session.get("id")
    if user_id is None:
        return None
    # bounded: the user id off the admin SESSION this process minted at login,
    # not a value the request carried
    return await User.objects.using(service.db).filter(id=int(user_id)).first()


# ── Organizations ────────────────────────────────────────────────────────


def _register_organizations(admin, service: OrgService) -> None:
    async def _set_active(config, request, selected_ids, active: bool) -> str:
        """Flip the active flag on the selected organizations, one by one.

        Through :meth:`OrgService.set_org_active` rather than a bulk ``update``:
        the flag is a kill switch, and only the write authority also authorizes
        the actor, bumps every member's auth epoch so live sessions stop
        resolving the organization, and announces the change. A bulk update
        would leave every signed-in member acting inside an organization the
        administrator believes is switched off.

        One refusal does not abort the rest of the selection — an administrator
        who owns four of five selected organizations still acts on their four —
        so each refusal is reported back with its reason.

        Bumping the epochs includes the administrator's own when they are a
        member, which ends their admin session: an epoch advance means frozen
        privileges are no longer authoritative, so they sign in again, exactly
        as any other live-revocation does.

        Every organization actually switched is recorded in the admin's own
        audit log, which also bumps ``hyperdjango_admin_actions_total``. The
        built-in delete action records itself through the row writer; a custom
        action has no row writer to record it, so it records itself — otherwise
        the admin trail shows the one destructive action and none of the safe
        ones it is supposed to be used instead of.
        """
        actor = await _admin_actor(service, request)
        if actor is None:
            return "No signed-in administrator to attribute this change to."
        verb = "Reactivated" if active else "Deactivated"
        changed = 0
        refused: list[str] = []
        for raw_id in selected_ids:
            org_id = int(raw_id)
            try:
                await service.set_org_active(
                    actor, org_id, active, reason="admin action"
                )
                changed += 1
            except (OrgAuthorizationError, OrgPolicyError) as exc:
                # Reported verbatim, not swallowed: the service refuses for
                # stated reasons (the actor does not own this organization, or
                # it no longer exists), and the rows already done stand.
                refused.append(f"#{org_id}: {exc}")
                continue
            await admin._audit_log(
                "change",
                config,
                org_id,
                f"organization {org_id} {verb.lower()}",
                changes={"lifecycle": verb.lower()},
                request=request,
            )
        message = f"{verb} {changed} organization(s)."
        if refused:
            message += " Refused — " + "; ".join(refused)
        return message

    async def _set_suspended(config, request, selected_ids, suspended: bool) -> str:
        """Suspend or lift the operator's suspension, through the service."""
        actor = await _admin_actor(service, request)
        if actor is None:
            return "No signed-in administrator to attribute this change to."
        verb = "Suspended" if suspended else "Unsuspended"
        changed = 0
        refused: list[str] = []
        for raw_id in selected_ids:
            org_id = int(raw_id)
            try:
                if suspended:
                    await service.suspend_org(actor, org_id, reason="admin action")
                else:
                    await service.unsuspend_org(actor, org_id, reason="admin action")
                changed += 1
            except (OrgAuthorizationError, OrgPolicyError) as exc:
                refused.append(f"#{org_id}: {exc}")
                continue
            await admin._audit_log(
                "change",
                config,
                org_id,
                f"organization {org_id} {verb.lower()}",
                changes={"suspension": verb.lower()},
                request=request,
            )
        message = f"{verb} {changed} organization(s)."
        if refused:
            message += " Refused — " + "; ".join(refused)
        return message

    async def suspend_organizations(config, request, selected_ids) -> str:
        """The operator's suspension (organization.operate): out of service
        until lifted, whatever the owner does."""
        return await _set_suspended(config, request, selected_ids, True)

    async def unsuspend_organizations(config, request, selected_ids) -> str:
        """Lift the operator's suspension."""
        return await _set_suspended(config, request, selected_ids, False)

    async def _deletion(config, request, selected_ids, schedule: bool) -> str:
        """Schedule (default grace) or cancel deletions, through the service."""
        actor = await _admin_actor(service, request)
        if actor is None:
            return "No signed-in administrator to attribute this change to."
        verb = "Scheduled deletion of" if schedule else "Cancelled deletion of"
        changed = 0
        refused: list[str] = []
        for raw_id in selected_ids:
            org_id = int(raw_id)
            try:
                if schedule:
                    await service.schedule_deletion(
                        actor, org_id, reason="admin action"
                    )
                else:
                    await service.cancel_deletion(actor, org_id, reason="admin action")
                changed += 1
            except (OrgAuthorizationError, OrgPolicyError) as exc:
                refused.append(f"#{org_id}: {exc}")
                continue
            await admin._audit_log(
                "change",
                config,
                org_id,
                f"organization {org_id}: {verb.lower()}",
                changes={"deletion": "scheduled" if schedule else "cancelled"},
                request=request,
            )
        message = f"{verb} {changed} organization(s)."
        if refused:
            message += " Refused — " + "; ".join(refused)
        return message

    async def schedule_deletions(config, request, selected_ids) -> str:
        """Schedule deletion after the default grace: out of service now,
        purged by the purge job when the grace runs out."""
        return await _deletion(config, request, selected_ids, True)

    async def cancel_deletions(config, request, selected_ids) -> str:
        """Cancel scheduled deletions inside their grace."""
        return await _deletion(config, request, selected_ids, False)

    async def deactivate_organizations(config, request, selected_ids) -> str:
        """Deactivate organizations: every membership in one stops resolving.

        Session materialization omits memberships in an organization out of
        service, the resolver refuses a claim on one and the key middleware 403s
        a key belonging to one, so this one event is a complete kill switch.
        """
        return await _set_active(config, request, selected_ids, False)

    async def reactivate_organizations(config, request, selected_ids) -> str:
        """Return deactivated organizations to service."""
        return await _set_active(config, request, selected_ids, True)

    org_config = admin.register(
        Organization,
        slug=ORG_SLUG,
        list_display=["slug", "name", "is_personal", "owner_user_id"],
        search_fields=["slug", "name"],
        list_filter=["is_personal"],
        ordering="slug",
        # Shown, never written by the generic form: an organization created
        # there has no owner, membership, subscription or meter account and
        # keeps its slug as typed. It is created on the service-backed page
        # below and changed by the actions. The memberships and subscription
        # of one organization are the other two changelists filtered to it —
        # an inline here would be a second generic writer of both tables.
        read_only=True,
        fieldsets=[
            Fieldset(title="Organization", fields=["slug", "name"]),
            Fieldset(title="Ownership", fields=["owner_user_id"]),
            Fieldset(title="State", fields=["is_personal"]),
            Fieldset(
                title="Settings",
                fields=["settings"],
                description=(
                    "Free-form per-organization configuration. The keys are "
                    "the application's — the framework declares none and reads "
                    "none. Change them through PATCH /orgs/{slug}/settings, "
                    "which merges rather than replacing and records who did it."
                ),
            ),
        ],
        actions=[
            Action(
                "deactivate_organizations",
                "Deactivate selected organizations",
                deactivate_organizations,
                confirm=True,
            ),
            Action(
                "reactivate_organizations",
                "Reactivate selected organizations",
                reactivate_organizations,
            ),
            Action(
                "suspend_organizations",
                "Suspend selected organizations (operator)",
                suspend_organizations,
                confirm=True,
            ),
            Action(
                "unsuspend_organizations",
                "Lift the suspension of selected organizations",
                unsuspend_organizations,
            ),
            Action(
                "schedule_deletions",
                "Schedule deletion of selected organizations",
                schedule_deletions,
                confirm=True,
            ),
            Action(
                "cancel_deletions",
                "Cancel the scheduled deletion of selected organizations",
                cancel_deletions,
            ),
        ],
    )
    _register_create_page(admin, service, org_config)


def _form_text(form, name: str) -> str:
    """One text field off a parsed admin form, which holds a list per name."""
    raw = form.get(name, "")
    value = raw[0] if isinstance(raw, list) else raw
    return value.strip() if isinstance(value, str) else ""


def _redirect_with(admin, slug: str, key: str, text: str) -> Response:
    """Back to a changelist carrying a ``msg`` or ``err`` toast."""
    return Response.redirect(f"{admin.prefix}/{slug}/?{urlencode({key: text})}")


def _register_create_page(admin, service: OrgService, org_config) -> None:
    """Register the page that creates an organization through the service.

    ``OrgService.create_org`` is the whole creation: the slug normalized and
    checked for collision, the organization, the owner's membership and owner
    role, the meter accounts, the subscription on the chosen or default plan,
    the RBAC audit line and ``org_created``. The owner is the signed-in
    administrator — the service creates an organization for the actor, and
    ownership is then handed on with the membership actions or the transfer
    route, which are themselves service writes.

    The POST is a mutating ``model_action``, so it carries the admin's CSRF and
    ``can_add`` gates; the service then authorizes the actor under the
    deployment's signup and membership policy.
    """

    @admin.model_action(ORG_SLUG, CREATE_ACTION, method="GET")
    async def create_org_form(request):
        """Create organization."""
        return Response.html(
            _create_html(admin, service, admin._generate_csrf_token(request))
        )

    @admin.model_action(ORG_SLUG, CREATE_ACTION, method="POST", permission="can_add")
    async def create_org_submit(request):
        """Create an organization owned by the signed-in administrator."""
        actor = await _admin_actor(service, request)
        if actor is None:
            return _redirect_with(
                admin,
                ORG_SLUG,
                "err",
                "No signed-in administrator to own the organization.",
            )
        form = await request.form()
        slug = _form_text(form, "slug")
        name = _form_text(form, "name")
        plan = _form_text(form, "plan") or None
        try:
            org = await service.create_org(actor, slug, name, plan=plan)
        except (OrgAuthorizationError, OrgPolicyError, LookupError) as exc:
            # Reported verbatim: the service refuses for stated reasons (an
            # unusable or taken slug, invite-only signup, the SINGLE membership
            # rule, an unknown plan) and nothing was written.
            return _redirect_with(admin, ORG_SLUG, "err", f"Not created — {exc}")
        await admin._audit_log(
            "add",
            org_config,
            org.id,
            f"organization {org.slug} created",
            changes={"slug": org.slug, "owner_user_id": actor.id, "plan": plan},
            request=request,
        )
        return _redirect_with(
            admin, ORG_SLUG, "msg", f"Created organization {org.slug}."
        )

    admin.add_nav_link(
        "Create organization", f"{admin.prefix}/{ORG_SLUG}/{CREATE_ACTION}/"
    )


def _create_html(admin, service: OrgService, csrf_token: str) -> str:
    """Render the create-organization form."""
    plans = (
        "".join(
            f'<option value="{html_escape(p.name)}"'
            f"{' selected' if p.name == service.registry.default else ''}>"
            f"{html_escape(p.name)}</option>"
            for p in service.registry
        )
        if service.registry is not None
        else ""
    )
    plan_field = (
        f'<label>Plan <select name="plan">{plans}</select></label>' if plans else ""
    )
    action = html_escape(f"{admin.prefix}/{ORG_SLUG}/{CREATE_ACTION}/")
    return (
        '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
        "<title>Create organization</title></head>"
        f'<body style="{_SWITCHER_CSS}">'
        "<h1>Create organization</h1>"
        "<p>You become its owner. The slug is normalized to lowercase letters, "
        "digits and hyphens.</p>"
        f'<form method="post" action="{action}">'
        f'<input type="hidden" name="_csrf_token" value="{html_escape(csrf_token)}">'
        '<p><label>Slug <input name="slug" required></label></p>'
        '<p><label>Name <input name="name"></label></p>'
        f"<p>{plan_field}</p>"
        '<button type="submit">Create</button></form></body></html>'
    )


# ── Memberships ──────────────────────────────────────────────────────────


def _register_memberships(admin, service: OrgService) -> None:
    async def _transition(config, request, selected_ids, suspend: bool) -> str:
        """Suspend or unsuspend the selected memberships through the service.

        Each membership actually moved is recorded in the admin's own audit log
        (and counted under ``hyperdjango_admin_actions_total``), for the reason
        the organization kill switch is: a custom bulk action writes no row of
        its own, so without this the admin trail would show only deletions.
        """
        actor = await _admin_actor(service, request)
        if actor is None:
            return "No signed-in administrator to attribute this change to."
        rows = (
            await Membership.objects.using(service.db)
            .filter(id__in=[int(i) for i in selected_ids])
            .all()
        )
        verb = "Suspended" if suspend else "Unsuspended"
        changed = 0
        refused: list[str] = []
        for row in rows:
            try:
                if suspend:
                    await service.suspend_member(actor, row.org_id, row.user_id)
                else:
                    await service.unsuspend_member(actor, row.org_id, row.user_id)
                changed += 1
            # blind-except: a bulk action must report EACH row's refusal rather
            # than abort the rest, and a refusal is surfaced verbatim in the
            # returned message — handled, not swallowed. The service refuses for
            # stated reasons (the last owner, a seat limit, the SINGLE
            # membership rule, a missing permission), and any other failure is
            # reported the same way instead of losing the rows already done.
            except Exception as exc:
                refused.append(f"#{row.id}: {exc}")
                continue
            await admin._audit_log(
                "change",
                config,
                row.id,
                f"membership {row.id} {verb.lower()}",
                changes={"state": "suspended" if suspend else "active"},
                request=request,
            )
        message = f"{verb} {changed} membership(s)."
        if refused:
            message += " Refused — " + "; ".join(refused)
        return message

    async def suspend_members(config, request, selected_ids) -> str:
        """Suspend memberships: kept for history, granting nothing."""
        return await _transition(config, request, selected_ids, suspend=True)

    async def unsuspend_members(config, request, selected_ids) -> str:
        """Return suspended memberships to active, retaking a seat."""
        return await _transition(config, request, selected_ids, suspend=False)

    async def _change_roles(config, request, selected_ids, role: str, grant: bool):
        """Add or remove ONE role on the selected memberships, via the service.

        Roles are the whole point of this layer and the admin could not change
        one: de-escalating a compromised account mid-incident meant a code path
        or raw SQL. It goes through :meth:`OrgService.set_roles`, which is the
        only writer of the role table that also keeps last-owner protection,
        drops the member's live sessions and writes the audit line — a direct
        grant row would do none of the three, and the attacker would keep their
        session.

        Each membership's CURRENT roles are read first and the one role is
        added to or removed from them, because ``set_roles`` replaces the set:
        sending only the role being changed would silently strip every other
        role the member holds.
        """
        actor = await _admin_actor(service, request)
        if actor is None:
            return "No signed-in administrator to attribute this change to."
        rows = (
            await Membership.objects.using(service.db)
            .filter(id__in=[int(i) for i in selected_ids])
            .all()
        )
        verb = "Granted" if grant else "Revoked"
        changed = 0
        refused: list[str] = []
        for row in rows:
            held = set(await _roles_of(service, row.org_id, row.user_id))
            target = sorted(held | {role} if grant else held - {role})
            if set(target) == held:
                continue
            try:
                await service.set_roles(actor, row.org_id, row.user_id, target)
                changed += 1
            # blind-except: a bulk action reports EACH row's refusal verbatim in
            # the message it returns rather than abandoning the rows already
            # done — handled, not swallowed. The service refuses for stated
            # reasons (the last owner, a missing permission, an unknown role),
            # and anything else is reported the same way.
            except Exception as exc:
                refused.append(f"#{row.id}: {exc}")
                continue
            await admin._audit_log(
                "change",
                config,
                row.id,
                f"membership {row.id} roles set to {', '.join(target) or 'none'}",
                changes={"roles": ",".join(target)},
                request=request,
            )
        message = f"{verb} {role!r} on {changed} membership(s)."
        if refused:
            message += " Refused — " + "; ".join(refused)
        return message

    async def grant_owner(config, request, selected_ids) -> str:
        """Make the selected members owners of their organization."""
        return await _change_roles(config, request, selected_ids, OWNER_ROLE, True)

    async def revoke_owner(config, request, selected_ids) -> str:
        """Take the owner role away — refused for an organization's last one."""
        return await _change_roles(config, request, selected_ids, OWNER_ROLE, False)

    async def grant_admin(config, request, selected_ids) -> str:
        """Give the selected members the admin role in their organization."""
        return await _change_roles(config, request, selected_ids, ADMIN_ROLE, True)

    async def revoke_admin(config, request, selected_ids) -> str:
        """Take the admin role away from the selected members."""
        return await _change_roles(config, request, selected_ids, ADMIN_ROLE, False)

    async def _preload_roles(request) -> None:
        """Fill the per-request role map the ``roles`` column reads.

        A ``list_display`` callable is synchronous, so the roles it renders
        have to be in hand before the page is built. They are read for ONE
        organization — the one the operator filtered to — which bounds the read
        by a single roster instead of by every role grant in the deployment.
        Unfiltered, the column says so rather than pretending the member holds
        nothing.

        Returns None: this is the ``get_queryset`` hook, and it adds no filter
        of its own. The hook is where it lives because it is the only place
        that runs per request, before the rows are fetched, with the request in
        hand.
        """
        raw = request.GET.get(f"filter_{_ORG_FILTER}", "")
        # The filter names a row, so it is checked against the range of the
        # identity column rather than converted: `isdigit()` is true of four
        # thousand digits, and what refuses that is the database, as a 500.
        _page_roles.set(
            None
            if not ascii_digits(raw)
            else await _roles_in_org(
                service,
                bounded_row_id(
                    raw,
                    name=f"filter_{_ORG_FILTER}",
                    hi=row_id_ceiling(Organization),
                    lo=0,
                ),
            )
        )
        return None

    def _roles_column(row: dict[str, object]) -> str:
        """The roles one member holds inside their organization."""
        loaded = _page_roles.get()
        if loaded is None:
            return _ROLES_UNKNOWN
        user_id = int(row["user_id"])
        if not loaded.known(user_id):
            # Past the ceiling the read stopped at: unknown, never "none".
            return _ROLES_PAST_CEILING
        return ", ".join(loaded.roles.get(user_id, ())) or "—"

    _roles_column._admin_description = "Roles"  # dynamic-attr: the admin reads
    # an optional label off a list_display callable; there is no other way to
    # title a computed column, and the attribute is the documented contract.

    admin.register(
        Membership,
        slug=MEMBERSHIP_SLUG,
        list_display=[
            "user_id",
            "org_id",
            "roles",
            "state",
            "is_default",
            "joined_at",
        ],
        list_display_callables={"roles": _roles_column},
        list_filter=["state", "is_default", _ORG_FILTER],
        get_queryset=_preload_roles,
        ordering="-id",
        # Seat limits, the SINGLE membership rule, the default-membership
        # transition, meter accounts and role grants all live in the service,
        # which the actions below call; the generic form would skip every one.
        read_only=True,
        actions=[
            Action(
                "suspend_members",
                "Suspend selected members",
                suspend_members,
                confirm=True,
            ),
            Action(
                "unsuspend_members",
                "Unsuspend selected members",
                unsuspend_members,
            ),
            Action("grant_owner", "Grant the owner role", grant_owner, confirm=True),
            Action("revoke_owner", "Revoke the owner role", revoke_owner, confirm=True),
            Action("grant_admin", "Grant the admin role", grant_admin),
            Action("revoke_admin", "Revoke the admin role", revoke_admin),
        ],
    )


# ── Invitations ──────────────────────────────────────────────────────────


def _register_invites(admin, service: OrgService) -> None:
    async def revoke_invites(config, request, selected_ids) -> str:
        """Withdraw the selected invitations through the write authority.

        Deleting the row from this page was the only thing an administrator
        could do to a mis-sent invitation, and it erased the record of who sent
        it along with the credential. Withdrawal marks the row, kills the token
        it issued, writes the audit line and announces ``invite_revoked``, so
        an application that emailed the link can tell the recipient it is dead.
        """
        actor = await _admin_actor(service, request)
        if actor is None:
            return "No signed-in administrator to attribute this change to."
        rows = (
            await OrgInvite.objects.using(service.db)
            .filter(id__in=[int(i) for i in selected_ids])
            .all()
        )
        changed = 0
        refused: list[str] = []
        for row in rows:
            try:
                await service.revoke_invite(actor, row.org_id, row.id)
                changed += 1
            # blind-except: a bulk action reports EACH row's refusal verbatim
            # in the message it returns rather than abandoning the rows already
            # done — handled, not swallowed. The service refuses for stated
            # reasons (already accepted, already withdrawn, no permission in
            # that organization), and anything else is reported the same way.
            except Exception as exc:
                refused.append(f"#{row.id}: {exc}")
                continue
            await admin._audit_log(
                "change",
                config,
                row.id,
                f"invitation {row.id} to {row.email} withdrawn",
                changes={"revoked": True},
                request=request,
            )
        message = f"Withdrew {changed} invitation(s)."
        if refused:
            message += " Refused — " + "; ".join(refused)
        return message

    def _state_column(row: dict[str, object]) -> str:
        """Whether this invitation can still be accepted."""
        return invite_state(_InviteRow(**{k: row[k] for k in _INVITE_STATE_COLUMNS}))

    _state_column._admin_description = "State"  # dynamic-attr: the admin reads
    # an optional label off a list_display callable; there is no other way to
    # title a computed column, and the attribute is the documented contract.

    admin.register(
        OrgInvite,
        slug=INVITE_SLUG,
        list_display=[
            "org_id",
            "email",
            "role_group_id",
            "state",
            "expires_at",
            "accepted_at",
        ],
        list_display_callables={"state": _state_column},
        search_fields=["email"],
        ordering="-id",
        # token_hash is the verifier for the invitation; rendering it would let
        # a read of this page be replayed as an acceptance. The model excludes
        # it from to_dict() as well — this is the admin saying so a second
        # time, for the form and the search, which read the columns directly.
        exclude_fields=["token_hash"],
        # An invitation is issued by the service, which signs the token and
        # stores only its hash; a row typed into a form would be an invitation
        # nobody can accept, or one nobody sent.
        read_only=True,
        actions=[
            Action(
                "revoke_invites",
                "Withdraw selected invitations",
                revoke_invites,
                confirm=True,
            ),
        ],
    )


# ── Subscriptions ────────────────────────────────────────────────────────


def _register_subscriptions(admin, service: OrgService) -> None:
    """Register subscription periods read-only, changed by plan, state and cancel actions.

    A period is the output of a plan binding, not its input: binding a plan
    closes the period holding and opens the next under the organization's
    ledger lock, projects the plan's metered caps onto the organization's meter
    account (releasing the ones the previous plan declared), announces
    ``subscription_changed`` and drops the cached plan after commit. So the
    changelist — every period, the history included — offers one action per
    registered plan, one per state a billing adapter moves a subscription to,
    and a cancellation, each calling the service for the ORGANIZATION of every
    selected period — the plans offered are the registry's when the page is
    asked, so a plan registered after this call gets its action too.
    """

    async def _apply(
        config,
        request,
        selected_ids,
        label: str,
        write: Callable[[User, int], Awaitable[None]],
    ) -> str:
        """Run one service write per selected subscription, reporting refusals.

        Each subscription actually changed is recorded in the admin's audit log
        and counted under ``hyperdjango_admin_actions_total``, as every other
        organization action is.
        """
        actor = await _admin_actor(service, request)
        if actor is None:
            return "No signed-in administrator to attribute this change to."
        rows = (
            await SubscriptionPeriod.objects.using(service.db)
            .filter(id__in=[int(i) for i in selected_ids])
            .all()
        )
        changed = 0
        refused: list[str] = []
        for row in rows:
            try:
                await write(actor, row.org_id)
                changed += 1
            except (
                OrgAuthorizationError,
                OrgPolicyError,
                LookupError,
                ValueError,
            ) as exc:
                # Reported verbatim, not swallowed: the service refuses for
                # stated reasons (no permission in that organization, no plan
                # registry, an unknown plan, no period holding, a trial with
                # no end) and the rows already done stand.
                refused.append(f"#{row.id}: {exc}")
                continue
            await admin._audit_log(
                "change",
                config,
                row.id,
                f"subscription {row.id} of organization {row.org_id}: {label}",
                changes={"org_id": row.org_id, "set": label},
                request=request,
            )
        message = f"{label}: {changed} subscription(s)."
        if refused:
            message += " Refused — " + "; ".join(refused)
        return message

    def _plan_action(plan_name: str) -> Action:
        async def put_on_plan(config, request, selected_ids) -> str:
            async def write(actor, org_id: int) -> None:
                await service.set_plan(actor, org_id, plan_name)

            return await _apply(
                config, request, selected_ids, f"plan {plan_name}", write
            )

        return Action(
            f"{SET_PLAN_ACTION_PREFIX}{plan_name}",
            f"Put on plan {plan_name!r}",
            put_on_plan,
            confirm=True,
        )

    def _state_action(state: SubscriptionState) -> Action:
        async def move_to_state(config, request, selected_ids) -> str:
            async def write(actor, org_id: int) -> None:
                await service.set_subscription_state(actor, org_id, state)

            return await _apply(
                config, request, selected_ids, f"state {state.value}", write
            )

        return Action(
            f"{SET_STATE_ACTION_PREFIX}{state.value}",
            f"Mark subscription {state.value}",
            move_to_state,
            confirm=True,
        )

    async def cancel(config, request, selected_ids) -> str:
        async def write(actor, org_id: int) -> None:
            await service.cancel_subscription(actor, org_id, reason="admin")

        return await _apply(config, request, selected_ids, "canceled", write)

    def plan_actions() -> list[Action]:
        if service.registry is None:
            return []
        return [_plan_action(plan.name) for plan in service.registry]

    admin.register(
        SubscriptionPeriod,
        slug=SUBSCRIPTION_SLUG,
        list_display=[
            "org_id",
            "plan",
            "state",
            "seats",
            "valid_from",
            "valid_until",
            "ended_at",
            "reason",
        ],
        search_fields=["plan", "external_ref"],
        list_filter=["plan", "state"],
        ordering="-id",
        read_only=True,
        actions_provider=plan_actions,
        # A trial is started with its length (OrgService.start_trial), not by
        # re-labelling a period, so the state actions are the two a billing
        # adapter records: a payment failing and a payment recovering.
        actions=[
            _state_action(state)
            for state in (SubscriptionState.ACTIVE, SubscriptionState.PAST_DUE)
        ]
        + [
            Action(
                f"{SET_STATE_ACTION_PREFIX}canceled",
                "Cancel subscription",
                cancel,
                confirm=True,
            )
        ],
    )


# ── API keys ─────────────────────────────────────────────────────────────


def _register_api_keys(admin, api_key_model: type[OrgAPIKeyMixin]) -> None:
    async def revoke_keys(config, request, selected_ids) -> str:
        """Revoke API keys — deactivated, never deleted, so the trail survives.

        Each goes through ``deactivate``, which drops the key's cached
        verification and announces the revocation as well as writing the row; a
        bulk update would leave every selected key authenticating for up to one
        cache lifetime and tell nobody.

        Each key actually revoked is recorded in the admin's own audit log and
        counted under ``hyperdjango_admin_actions_total``. Cutting a live
        credential is the most consequential thing this page does; it was the
        one action here that left no trace of having been taken.
        """
        db = admin._get_db()
        count = 0
        for raw_id in selected_ids:
            key_id = int(raw_id)
            if not await api_key_model.deactivate(key_id, db=db):
                continue
            count += 1
            await admin._audit_log(
                "change",
                config,
                key_id,
                f"api key {key_id} revoked",
                changes={"is_active": False},
                request=request,
            )
        return f"Revoked {count} API key(s)."

    admin.register(
        api_key_model,
        slug=API_KEY_SLUG,
        list_display=[
            "key_prefix",
            "name",
            "org_id",
            "created_by_user_id",
            "last_used_at",
            "is_active",
        ],
        search_fields=["name", "key_prefix"],
        list_filter=["is_active"],
        ordering="-id",
        # key_hash verifies a presented key. It is never rendered, never
        # searched and never editable.
        exclude_fields=["key_hash"],
        # A key is minted by the service, which returns the secret once and
        # stores its hash; the generic form could only write a key that
        # verifies nothing, or edit one without dropping its cached verification.
        read_only=True,
        actions=[
            Action("revoke_keys", "Revoke selected keys", revoke_keys, confirm=True),
        ],
    )


# ── Organization switcher ────────────────────────────────────────────────

_SWITCHER_CSS = (
    "font:14px system-ui,sans-serif;max-width:40rem;margin:2rem auto;padding:0 1rem"
)


def _register_roles_page(admin, service: OrgService) -> None:
    """Register the page that answers "who is an owner of this organization".

    The admin could not answer it. ``Organization.list_display`` shows
    ``owner_user_id``, which is the denormalized column — not the ``owner``
    ROLE grants, which are what the service actually checks before letting
    anyone transfer or deactivate an organization. The two can disagree, and
    the admin showed only the one that is not authoritative.

    So this page reads the grants, per organization, and says plainly when the
    column and the role set disagree. It is a ``model_action`` rather than a
    new admin section: that is the supported way to add a page under a model,
    and it inherits the same staff gate as every other admin view.
    """

    @admin.model_action(ORG_SLUG, ROLES_ACTION, method="GET")
    async def org_roles(request):
        """Organization roles."""
        # The picker's size is the query's LIMIT: reading every organization
        # to keep the first page made the page's cost the deployment's size.
        orgs = (
            await Organization.objects.using(service.db)
            .order_by("slug")
            .limit(_ROLES_PAGE_ORGS)
            .all()
        )
        wanted = request.GET.get("org", "")
        chosen = next(
            (o for o in orgs if o.slug == wanted or str(o.id) == wanted), None
        )
        if chosen is None and wanted:
            # Past the picker's page the organization is still reachable by
            # the slug (or id) the operator types into the URL.
            named = Organization.objects.using(service.db)
            chosen = await (
                named.filter(
                    id=bounded_row_id(
                        wanted, name="org", hi=row_id_ceiling(Organization)
                    )
                )
                if wanted.isascii() and wanted.isdigit()
                else named.filter(slug=wanted)
            ).first()
        detail: _RolesPage | None = None
        if chosen is not None:
            # The roles page walks the organization's members by user id,
            # continued by the previous page's opaque cursor.
            detail = await _role_holders(
                service, chosen, cursor=request.GET.get("cursor") or None
            )
        return Response.html(_roles_html(orgs, chosen, detail))


#: Members listed per page of the roles page. The page is a keyset walk of the
#: roster in user-id order; the next page is one link away.
_ROLES_PAGE_MEMBERS = 100


@dataclass(slots=True, frozen=True)
class _RolesPage:
    """One page of an organization's roles, and the facts about the whole.

    ``counts`` is members per state, counted by the database. ``owners`` are
    the ACTIVE owners — an owner role on a suspended membership owns nothing,
    which is how the service counts them — up to one roster page;
    ``more_owners`` says the list stopped there. ``column_is_owner`` answers
    whether ``owner_user_id`` names one of them, asked of the database when the
    list is cut. ``members`` is one keyset page, ``next_cursor`` the cursor
    of the next, or None on the last.
    """

    counts: dict[str, int]
    owners: list[RosterEntry]
    more_owners: bool
    column_is_owner: bool
    members: list[RosterEntry]
    next_cursor: str | None


async def _role_holders(
    service: OrgService, org: Organization, *, cursor: str | None = None
) -> _RolesPage:
    """One page of an organization's members with their roles, and its owners.

    A fixed number of statements whatever the organization's size, none of
    them larger than a page: the member count per state (``GROUP BY`` in
    SQL), a page of active owners and a page of members through
    :func:`~hyperdjango.orgs.roster.roster` (each the page, its accounts and
    its role grants), and — only when the owner page is cut — one
    probe for the column's owner. It used to read every membership and every
    role grant of the organization, then its usernames, to render one table.
    """
    db = service.db
    page = min(_ROLES_PAGE_MEMBERS, max_limit())
    counts = {
        MembershipState(row["state"]).value: int(row["n"])
        # bounded: one row per MembershipState member, grouped in SQL
        for row in await Membership.objects.using(db)
        .filter(org_id=org.id)
        .values("state")
        .annotate(n=Count("id"))
        .order_by("state")
        .limit(len(MembershipState))
        .all()
    }
    owners = await roster(
        db,
        org.id,
        role=OWNER_ROLE,
        state=MembershipState.ACTIVE,
        limit=page,
        with_email=False,
    )
    column = org.owner_user_id
    column_is_owner = column is not None and any(
        entry.user_id == column for entry in owners.items
    )
    if column is not None and not column_is_owner and owners.has_next:
        column_is_owner = await holds_role(db, org.id, column, OWNER_ROLE)
    members = await roster(db, org.id, cursor=cursor, limit=page, with_email=False)
    return _RolesPage(
        counts=counts,
        owners=owners.items,
        more_owners=owners.has_next,
        column_is_owner=column_is_owner,
        members=members.items,
        next_cursor=members.next_cursor,
    )


def _roles_html(
    orgs: list[Organization], chosen: Organization | None, detail: _RolesPage | None
) -> str:
    """Render the roles page: pick an organization, then read its role grants."""
    picker = "".join(
        f'<li><a href="?org={html_escape(org.slug)}">{html_escape(org.slug)}</a>'
        f" — {html_escape(org.name)}</li>"
        for org in orgs
    )
    body = f"<h2>Organizations</h2><ul>{picker or '<li>None.</li>'}</ul>"
    if chosen is not None and detail is not None:
        rows = "".join(
            f"<tr><td>{html_escape(entry.username or '<deleted>')}</td>"
            f"<td>{entry.user_id}</td>"
            f"<td>{html_escape(entry.state.value)}</td>"
            f"<td>{html_escape(', '.join(entry.roles)) or '—'}</td></tr>"
            for entry in detail.members
        )
        owner_names = (
            ", ".join(html_escape(entry.username) for entry in detail.owners)
            or "NOBODY"
        )
        if detail.more_owners:
            owner_names += " and more"
        counts = ", ".join(
            f"{count} {html_escape(state)}"
            for state, count in sorted(detail.counts.items())
        )
        # The denormalized column and the role grants are both shown, because
        # the service authorizes off the grants and everything else in the
        # admin reads the column: when they disagree, the disagreement is the
        # fact an operator needs, not an implementation detail.
        disagree = ""
        if chosen.owner_user_id is not None and not detail.column_is_owner:
            disagree = (
                f"<p><strong>owner_user_id is {chosen.owner_user_id}, which holds "
                f"no owner role here.</strong> The service authorizes ownership "
                f"by the role, so that column is not what decides.</p>"
            )
        more = ""
        if detail.next_cursor is not None:
            query = urlencode({"org": chosen.slug, "cursor": detail.next_cursor})
            more = f'<p><a href="?{html_escape(query)}">More members →</a></p>'
        body += (
            f"<h2>{html_escape(chosen.slug)}</h2>"
            f"<p>Members: {counts or 'none'}</p>"
            f"<p>Owner role held by: <strong>{owner_names}</strong>"
            f" &middot; owner_user_id: {chosen.owner_user_id or '—'}</p>"
            f"{disagree}"
            f"<table><thead><tr><th>User</th><th>Id</th><th>State</th>"
            f"<th>Roles in this organization</th></tr></thead>"
            f"<tbody>{rows or '<tr><td colspan=4>No members.</td></tr>'}"
            f"</tbody></table>{more}"
        )
    return (
        '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
        "<title>Organization roles</title></head>"
        f'<body style="{_SWITCHER_CSS}">'
        "<h1>Organization roles</h1>"
        f"{body}</body></html>"
    )


def _register_switcher(admin, service: OrgService, switch_url_prefix: str) -> None:
    """Register the switcher page under the organization admin section.

    The page itself is a custom admin view — ``model_action`` is the supported
    way to add a page under a model's section, and it inherits the same staff
    gate as every other admin view — and ``add_nav_link`` puts it in the
    sidebar, so an administrator reaches it without knowing the URL.

    The memberships come from the request's session user when the application's
    own session layer is present (already materialized, no query); otherwise
    they are read for the signed-in administrator, so the page works on an admin
    mounted without the application's ``SessionAuth``.
    """

    @admin.model_action(ORG_SLUG, SWITCHER_ACTION, method="GET")
    async def org_switcher(request):
        """Organization switcher."""
        entries = await _switcher_entries(service, request)
        active_id = _active_org_id(request)
        return Response.html(_switcher_html(entries, active_id, switch_url_prefix))

    admin.add_nav_link(
        "Switch organization", f"{admin.prefix}/{ORG_SLUG}/{SWITCHER_ACTION}/"
    )


def _active_org_id(request) -> int | None:
    """The organization the request's session user is currently acting in."""
    user = request.user
    if user is None or not user.is_authenticated:
        return None
    return user.org_id


# The membership's organization is in service, folded into the switcher's one
# read — the same condition the session builder applies to the same rows.
_MEMBERSHIP_ORG_IN_SERVICE = in_service_sql(f"{Membership._meta.table}.org_id", "{idx}")


async def _switcher_entries(service: OrgService, request) -> list[dict[str, object]]:
    """The organizations the viewer may switch into, as ``{id, slug, name}``."""
    user = request.user
    if user is not None and user.is_authenticated and user.orgs:
        # bounded: the session's materialized memberships, which the session
        # builder truncates at ORG_SESSION_MAX_MEMBERSHIPS
        return [entry.to_session() for entry in user.orgs]

    actor = await _admin_actor(service, request)
    if actor is None:
        return []
    rows = (
        await Membership.objects.using(service.db)
        .select_related("org_id")
        .filter(user_id=actor.id, state=MembershipState.ACTIVE)
        .where_raw(_MEMBERSHIP_ORG_IN_SERVICE, utc_now())
        .all()
    )
    entries: list[dict[str, object]] = []
    for row in rows:
        org = row.org_id
        if not isinstance(org, Organization):
            continue
        entries.append(
            {
                "id": org.id,
                "slug": org.slug,
                "name": org.name,
                "default": bool(row.is_default),
            }
        )
    entries.sort(key=lambda e: e["id"])
    return entries


def _switcher_html(
    entries: list[dict[str, object]], active_id: int | None, prefix: str
) -> str:
    """Render the switcher.

    Built as escaped HTML rather than an admin template so it needs no template
    slot the admin does not offer. Each row posts to the organization router's
    switch route, which rebuilds the session and re-issues its cookie.
    """
    rows: list[str] = []
    for entry in entries:
        slug = str(entry.get("slug", ""))
        name = str(entry.get("name", slug))
        org_id = entry.get("id")
        is_active = org_id == active_id
        marker = " (active)" if is_active else ""
        action = html_escape(f"{prefix}/orgs/{slug}/switch")
        rows.append(
            f'<li data-org-slug="{html_escape(slug)}">'
            f"<strong>{html_escape(name)}</strong> "
            f"<code>{html_escape(slug)}</code>{marker} "
            f'<form method="post" action="{action}" style="display:inline">'
            f'<button type="submit"{" disabled" if is_active else ""}>'
            f"Switch</button></form></li>"
        )
    body = (
        "<ul>" + "".join(rows) + "</ul>"
        if rows
        else "<p>No organizations to switch into.</p>"
    )
    return (
        '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
        "<title>Organization switcher</title></head>"
        f'<body style="{_SWITCHER_CSS}">'
        "<h1>Organization switcher</h1>"
        f"{body}</body></html>"
    )


__all__ = [
    "API_KEY_SLUG",
    "CREATE_ACTION",
    "INVITE_SLUG",
    "MEMBERSHIP_SLUG",
    "ORG_SLUG",
    "ROLES_ACTION",
    "SET_PLAN_ACTION_PREFIX",
    "SET_STATE_ACTION_PREFIX",
    "SUBSCRIPTION_SLUG",
    "SWITCHER_ACTION",
    "register_org_admin",
]
