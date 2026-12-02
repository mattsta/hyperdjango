"""
HyperTicket — a multi-organization SaaS helpdesk.

The largest demonstration of the platform, and of the organizational layer in
particular: an organization is the tenant, its people are members with roles,
its plan is code-declared, its usage is metered and its machine callers carry
organization-owned API keys — none of which this service implements. What is
here is a ticketing product.

  - Organizations (``install_organizations``: membership-verified tenant
    resolution, per-organization roles, invitations, seats, API keys, metering)
  - Multi-tenancy (``TenantMixin`` on every row, fail-closed isolation)
  - Guard-based access control (``Require.org_role``, intent resolvers)
  - BaseModel input validation (VField constraints on every input)
  - Session auth, one flow for staff and for portal customers
  - HyperAdmin over every model, organizations included
  - HTMX-powered interactive UI (ticket list, detail, comments)
  - Background tasks (@app.task, cron scheduling)
  - Realtime (WebSocket, channels, notifications)
  - Plans and quotas (PlanRegistry limits projected onto MeterEngine quotas)
  - Pricing through ``hyperdjango.pricing`` with Decimal amounts

Run (setup + seed + serve on the registry's port):
    uv run hyper service run hyperticket

Or, with the membership shape flipped:
    HYPERTICKET_MEMBERSHIP=multi uv run hyper service run hyperticket

Portals:
    Agent:    /tickets/, /agents/, /teams/
    Customer: /portal/tickets/
    Admin:    /admin/
    Auth:     /auth/agent/login, /auth/customer/register
    Health:   /health, /ready
"""

import dataclasses
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from hyperdjango import BaseModel as ValidatedModel
from hyperdjango import (
    HTTPException,
    HyperApp,
    Response,
    content_disposition_attachment,
)
from hyperdjango.admin import HyperAdmin
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.profiles import profile_for, profile_inlines, register_profile
from hyperdjango.auth.sessions import SessionAuth, build_session_data
from hyperdjango.auth.signin import SessionBuilder, register, sign_in, sign_out
from hyperdjango.auth.user import User
from hyperdjango.auth.validators import PasswordValidationError
from hyperdjango.billing import RECURRING_METER, recurring_extent
from hyperdjango.body import QueryParams, read_body
from hyperdjango.clock import utc_now
from hyperdjango.conf import DEFAULTS, get_setting
from hyperdjango.database import get_db
from hyperdjango.db.pgzig_connection import IntegrityError, is_unique_violation
from hyperdjango.digits import ascii_digits
from hyperdjango.emailaddr import EMAIL_MAX_LENGTH, EMAIL_PATTERN
from hyperdjango.enums import Enum
from hyperdjango.expressions import Count
from hyperdjango.guard import Require, guard
from hyperdjango.htmx import is_htmx, vary_on_htmx
from hyperdjango.humanize import naturaltime_compact
from hyperdjango.jobs.queue import JobQueue
from hyperdjango.logging import logger
from hyperdjango.messaging import install_messaging
from hyperdjango.models import row_id_ceiling
from hyperdjango.notifications import Notification, install_notifications
from hyperdjango.openapi import mount_docs
from hyperdjango.orgs import (
    Membership,
    Organization,
    OrgPolicy,
    OrgPolicyError,
    OrgShape,
    SignupMode,
    billable_holdings,
    check_limit,
    current_org,
    current_plan,
    in_service,
    install_organizations,
    org_account,
    org_context,
    request_org_roles,
    require_org_id,
    switch_active_org,
)
from hyperdjango.orgs.keys import OrgAPIKey
from hyperdjango.orgs.roles import PERM_SUBSCRIPTION_VIEW
from hyperdjango.pricing import ChargeRecord, total
from hyperdjango.ratelimit import TieredRateLimitMiddleware
from hyperdjango.rest import CursorPagination
from hyperdjango.services_runner import app_database_url
from hyperdjango.site_config import style_element_text
from hyperdjango.standalone_middleware import (
    CORSMiddleware,
)
from hyperdjango.storage import default_storage
from hyperdjango.telemetry import configure_from_settings
from hyperdjango.timeline_admin import register_timeline_admin
from hyperdjango.types import JSONObject, JSONValue
from hyperdjango.uploads import UploadPolicy, serve_upload
from hyperdjango.validation.core.fields import Field as VField
from hyperdjango.validation.core.validator import ValidationErrors
from hyperdjango.web_stack import WebProfile, use_web_stack

from . import billing as _billing  # noqa: F401 — bills a plan change when it commits
from . import signals as _signals  # noqa: F401 — connects post_save handlers
from .adapters import adapter_registry
from .adapters.ai_moderation import AIContentModerationAdapter
from .adapters.ai_triage import AITriageAdapter
from .adapters.protocols import AdapterContext
from .config import HyperTicketSiteConfig, load_hyperticket_config
from .members import (
    Member,
    agent_count,
    current_member,
    customers_of,
    ensure_role_templates,
    members_by_id,
    shown_name,
    staff_roster,
)
from .metering import (
    build_engine,
    record_attachment_bytes,
    record_ticket_created,
    setup_meters,
)
from .middleware import (
    check_agent_seat_quota,
    check_storage_quota,
    check_ticket_quota,
)
from .models import (
    AGENT_ROLE,
    CUSTOMER_ROLE,
    ROLE_TEMPLATES,
    ActivityAction,
    AgentRole,
    AgentSkill,
    Approval,
    ApprovalState,
    Attachment,
    AuthorType,
    CannedResponse,
    Comment,
    EscalationRule,
    MemberProfile,
    OrgSettings,
    PriorityConfig,
    RelationType,
    SatisfactionRating,
    SavedView,
    SLAInstance,
    SLAPolicy,
    StateTransition,
    Tag,
    Team,
    TeamMembership,
    TenantTheme,
    Ticket,
    TicketRelation,
    TicketSource,
    TicketStateConfig,
    TicketTag,
    TicketTemplate,
    TicketTypeConfig,
    WorkflowRule,
    log_ticket_activity,
    ticket_history,
)
from .models.tickets import EXTERNAL_REF_MAX
from .notifications import notify_mentions
from .plans import PLAN_ORDER, PLAN_PRICES, PLANS, plan_display
from .realtime import (
    handlers as _rt_handlers,  # noqa: F401 — connects broadcast handlers
)
from .realtime import layer as _channel_layer
from .realtime import register_ws_endpoint
from .services.export import export_tickets_csv, export_tickets_json
from .services.rule_admin import (
    escalation_rule_save_hook,
    ticket_template_save_hook,
    workflow_rule_save_hook,
)
from .services.search import (
    CommentHit,
    TicketHit,
    search_comments,
    search_tickets,
)
from .services.ticket_fields import (
    assign,
    check_transition,
    closing_state,
    is_agent_of,
    priority_in,
    staff_member_in,
    state_config_in,
    team_in,
    template_fields,
    terminal_state,
    ticket_type_in,
    tickets_in_scope,
    write_state_move,
)
from .services.ticket_numbers import next_ticket_number
from .tasks.schedule import declare_schedules

# ---------------------------------------------------------------------------
# Validated input schemas (BaseModel + VField constraints on every input)
# ---------------------------------------------------------------------------

# The largest id each table's key holds. An id an input names is bounded by
# the table it names, so a larger one is the 400 naming the field rather than
# an "out of range" bind error when it reaches PostgreSQL.
_USER_ID_MAX = row_id_ceiling(User)
_TICKET_ID_MAX = row_id_ceiling(Ticket)
_STATE_ID_MAX = row_id_ceiling(TicketStateConfig)
_PRIORITY_ID_MAX = row_id_ceiling(PriorityConfig)
_TYPE_ID_MAX = row_id_ceiling(TicketTypeConfig)
_TEAM_ID_MAX = row_id_ceiling(Team)
_TAG_ID_MAX = row_id_ceiling(Tag)
_TEMPLATE_ID_MAX = row_id_ceiling(TicketTemplate)


class AgentLoginSchema(ValidatedModel):
    """POST /auth/agent/login"""

    email: str = VField(min_length=1, max_length=254, strip_whitespace=True)
    password: str = VField(min_length=1)
    org_slug: str = VField(min_length=1, max_length=50, strip_whitespace=True)


class CustomerRegisterSchema(ValidatedModel):
    """POST /auth/customer/register"""

    # The account's address by the platform's one rule, answered on the form.
    email: str = VField(
        max_length=EMAIL_MAX_LENGTH, pattern=EMAIL_PATTERN, strip_whitespace=True
    )
    display_name: str = VField(min_length=1, max_length=100, strip_whitespace=True)
    # Presence only: the configured password policy (create_user) is the rule.
    password: str = VField(min_length=1)
    org_slug: str = VField(min_length=1, max_length=50, strip_whitespace=True)


class CustomerLoginSchema(ValidatedModel):
    """POST /auth/customer/login"""

    email: str = VField(min_length=1, max_length=254, strip_whitespace=True)
    password: str = VField(min_length=1)
    org_slug: str = VField(min_length=1, max_length=50, strip_whitespace=True)


class TicketCreateSchema(ValidatedModel):
    """POST /tickets/new — agent creates a ticket."""

    title: str = VField(min_length=1, max_length=300, strip_whitespace=True)
    description: str = VField(default="", max_length=10000, strip_whitespace=True)
    priority_id: int = VField(ge=1, le=_PRIORITY_ID_MAX)
    ticket_type_id: int = VField(ge=1, le=_TYPE_ID_MAX)
    customer_id: int = VField(ge=1, le=_USER_ID_MAX)
    team_id: int = VField(default=0, ge=0, le=_TEAM_ID_MAX)
    assignee_id: int = VField(default=0, ge=0, le=_USER_ID_MAX)
    source: str = VField(default="web", pattern=r"^(web|email|api|portal)$")


class TicketUpdateSchema(ValidatedModel):
    """POST /tickets/{id}/edit"""

    title: str = VField(default="", max_length=300, strip_whitespace=True)
    description: str = VField(default="", max_length=10000, strip_whitespace=True)
    priority_id: int = VField(default=0, ge=0, le=_PRIORITY_ID_MAX)
    ticket_type_id: int = VField(default=0, ge=0, le=_TYPE_ID_MAX)


class TicketAssignSchema(ValidatedModel):
    """POST /tickets/{id}/assign"""

    assignee_id: int = VField(default=0, ge=0, le=_USER_ID_MAX)
    team_id: int = VField(default=0, ge=0, le=_TEAM_ID_MAX)


class TicketCloseSchema(ValidatedModel):
    """POST /tickets/{id}/close"""

    comment: str = VField(default="", max_length=5000, strip_whitespace=True)


class TicketReopenSchema(ValidatedModel):
    """POST /tickets/{id}/reopen"""

    reason: str = VField(default="", max_length=2000, strip_whitespace=True)


class TicketMergeSchema(ValidatedModel):
    """POST /tickets/{id}/merge"""

    target_ticket_id: int = VField(ge=1, le=_TICKET_ID_MAX)
    # A merge closes the source ticket, so it is that close: the transition
    # from the source's state may require a comment, written onto it.
    comment: str = VField(default="", max_length=5000, strip_whitespace=True)


class TicketTransitionSchema(ValidatedModel):
    """POST /tickets/{id}/transition"""

    state_id: int = VField(ge=1, le=_STATE_ID_MAX)
    comment: str = VField(default="", max_length=5000, strip_whitespace=True)


class TicketSplitSchema(ValidatedModel):
    """POST /tickets/{id}/split"""

    title: str = VField(min_length=1, max_length=300, strip_whitespace=True)
    description: str = VField(default="", max_length=10000, strip_whitespace=True)


class CommentCreateSchema(ValidatedModel):
    """POST /tickets/{id}/comments"""

    body: str = VField(min_length=1, max_length=10000, strip_whitespace=True)
    is_internal: str = VField(default="")  # "on" from checkbox or empty


class CommentUpdateSchema(ValidatedModel):
    """POST /tickets/{id}/comments/{cid}/edit"""

    body: str = VField(min_length=1, max_length=10000, strip_whitespace=True)


class PortalTicketCreateSchema(ValidatedModel):
    """POST /portal/tickets/new — customer submits a ticket."""

    title: str = VField(min_length=1, max_length=300, strip_whitespace=True)
    description: str = VField(min_length=1, max_length=10000, strip_whitespace=True)
    ticket_type_id: int = VField(ge=1, le=_TYPE_ID_MAX)


class PortalCommentSchema(ValidatedModel):
    """POST /portal/tickets/{id}/comment — customer adds a public comment."""

    body: str = VField(min_length=1, max_length=5000, strip_whitespace=True)


class CSATRatingSchema(ValidatedModel):
    """POST /portal/tickets/{id}/rate — customer satisfaction rating."""

    score: int = VField(ge=1, le=5)
    comment: str = VField(default="", max_length=2000, strip_whitespace=True)


class TagCreateSchema(ValidatedModel):
    """POST /tags/new"""

    name: str = VField(
        min_length=1,
        max_length=50,
        pattern=r"^[a-z0-9][a-z0-9_-]*$",
        strip_whitespace=True,
        to_lower=True,
    )
    color: str = VField(default="#6b7280", pattern=r"^#[0-9a-fA-F]{6}$")
    description: str = VField(default="", max_length=500, strip_whitespace=True)


class TagApplySchema(ValidatedModel):
    """POST /tickets/{id}/tags/add"""

    tag_id: int = VField(ge=1, le=_TAG_ID_MAX)


class TeamCreateSchema(ValidatedModel):
    """POST /teams/new"""

    name: str = VField(min_length=1, max_length=100, strip_whitespace=True)
    slug: str = VField(
        min_length=1,
        max_length=50,
        pattern=r"^[a-z0-9_-]+$",
        strip_whitespace=True,
        to_lower=True,
    )
    description: str = VField(default="", max_length=2000, strip_whitespace=True)
    lead_user_id: int = VField(default=0, ge=0, le=_USER_ID_MAX)


class TeamMemberAddSchema(ValidatedModel):
    """POST /teams/{id}/members"""

    user_id: int = VField(ge=1, le=_USER_ID_MAX)
    is_primary: str = VField(default="")  # "on" from checkbox


class AgentCreateSchema(ValidatedModel):
    """POST /agents/new"""

    email: str = VField(
        max_length=EMAIL_MAX_LENGTH, pattern=EMAIL_PATTERN, strip_whitespace=True
    )
    display_name: str = VField(min_length=1, max_length=100, strip_whitespace=True)
    # Presence only: the configured password policy (create_user) is the rule.
    password: str = VField(min_length=1)
    role: str = VField(default="agent", pattern=r"^(admin|team_lead|agent)$")


class AgentUpdateSchema(ValidatedModel):
    """POST /agents/{id}/edit"""

    display_name: str = VField(default="", max_length=100, strip_whitespace=True)
    role: str = VField(default="", pattern=r"^(admin|team_lead|agent|)$")


class ApplyTemplateSchema(ValidatedModel):
    """POST /tickets/{id}/apply-template"""

    template_id: int = VField(ge=1, le=_TEMPLATE_ID_MAX)


# ---------------------------------------------------------------------------
# Validated query strings (QueryParams: read before the handler runs, a
# refusal is the unified 400 naming the parameter)
# ---------------------------------------------------------------------------


class TicketListQuery(QueryParams):
    """GET /tickets/ — the list filters. An empty value is no filter."""

    state_id: int | None = VField(default=None, ge=1, le=_STATE_ID_MAX)
    priority_id: int | None = VField(default=None, ge=1, le=_PRIORITY_ID_MAX)
    # 0 is a stored value: unassigned / no team.
    assignee_id: int | None = VField(default=None, ge=0, le=_USER_ID_MAX)
    team_id: int | None = VField(default=None, ge=0, le=_TEAM_ID_MAX)


class TicketExportQuery(QueryParams):
    """GET /tickets/export/ — the export format."""

    format: Literal["csv", "json"] = "csv"


# ---------------------------------------------------------------------------
# App setup
# ---------------------------------------------------------------------------

_APP_DIR = Path(__file__).resolve().parent
_DEBUG = get_setting("DEBUG")
CONFIG = load_hyperticket_config()
"""This deployment's configuration: branding, rate tiers, and the membership
shape :func:`build_policy` turns into the policy the framework enforces."""

ONBOARDING_PATHS: tuple[str, ...] = ("/auth/", "/health", "/ready", "/metrics")
"""What an account with no organization may still reach under ``require_org``.

Signing in and out, and the operational endpoints. ``install_organizations``
adds the JSON routes an invitation is accepted through. Everything else is
denied by the tenant middleware ahead of the route: a helpdesk has nothing to
show somebody who works for no organization.
"""


def build_policy(config: HyperTicketSiteConfig) -> OrgPolicy:
    """Turn the configured membership shape into the policy the framework enforces.

    A helpdesk is organization-first by default, which is a real product
    statement rather than a default nobody chose: staff arrive by invitation,
    belong to the one organization they answer tickets for, and the
    organization is implied on every request. ``allow_switch`` is False, so a
    request cannot name an organization at all.

    The multi shape exists for the contractor who staffs two helpdesks. It
    keeps invitation-only signup — an outsourcer still does not create
    organizations — but permits several memberships and lets a request select
    among them through the organization header. Isolation is identical either
    way: the resolver verifies every selection against the membership set
    materialized in the session, so an unselected organization's rows are as
    invisible as another company's.
    """
    return OrgPolicy.preset(
        OrgShape.WORKSPACES if config.is_multi else OrgShape.ORG_FIRST,
        # Invitation-only in both shapes: an outsourcer staffing two helpdesks
        # still does not create organizations, or get a personal one.
        signup=SignupMode.INVITE,
        personal_org=False,
        require_org=True,
        exempt_paths=ONBOARDING_PATHS,
        # A help desk provisions its people: an administrator creates an
        # agent's account and seats them, and a customer registering on the
        # portal is joining by their own act. Neither is somebody else's
        # account being enrolled without asking, which is what the consent
        # default guards against.
        direct_add=True,
    )


POLICY = build_policy(CONFIG)

# Set per-app defaults (DEFAULTS tier — env vars still override)
DEFAULTS["DATABASE_URL"] = app_database_url("hyperticket")

app = HyperApp(
    database=get_setting("DATABASE_URL"),
    templates=str(_APP_DIR / "templates"),
    static=str(_APP_DIR / "static"),
    debug=_DEBUG,
    secret_key=get_setting("SECRET_KEY"),
    site_config=CONFIG,
)

# --- Native telemetry (v0.15.1) -----------------------------------------------
if _DEBUG:
    # Notification mail is printed, not sent, on a development server.
    DEFAULTS["EMAIL_BACKEND"] = "console"
_telemetry = configure_from_settings(app, debug_defaults=True)
if _telemetry is not None and _telemetry.prometheus_sink is not None:
    app.mount_metrics(_telemetry.prometheus_sink.handler)

# Middleware stack (outermost first)
auth = SessionAuth.from_settings()
use_web_stack(
    app,
    WebProfile.BROWSER,
    session=auth,
    cors=CORSMiddleware(
        origins=["*"],
        methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        headers=["Content-Type"],
    ),
    # Only the admin panel is exempt, because it checks a token of its own on
    # every write; the helpdesk's own management pages live under /manage/ so
    # the exemption covers nothing else. The sign-in forms under /auth/ render
    # the token and echo it like every other form. The JSON API under /api/
    # authenticates with a session cookie or an organization API key, and a
    # session cookie is ambient: a cross-site page can make the browser send
    # it, so a cookie-carrying write there is CSRF-checked like a form post.
    # A machine caller presenting only its key (Authorization or X-API-Key,
    # no session cookie) is let through by the CSRF middleware's key-only
    # rule, which is why /api/ needs no exemption.
)

admin = HyperAdmin(
    app,
    prefix="/admin",
    title=f"{CONFIG.name} Admin",
)


# The meter engine every plan limit is projected onto and every recorder writes
# through. Constructed here, without I/O, so `install_organizations` can hand it
# to the metering middleware; its tables and meter definitions are created at
# startup, before the installer's own hook binds a plan.
_engine = build_engine(app.db)


@app.on_startup
async def _prepare_metering() -> None:
    """Create the metering tables and declare every meter a plan can cap.

    Registered before ``install_organizations`` so the meters exist by the time
    its startup hook projects a plan's limits onto them.
    """
    await setup_meters(_engine)


orgs = install_organizations(
    app,
    policy=POLICY,
    plans=PLANS,
    api_key_model=OrgAPIKey,
    meter_engine=_engine,
    admin=admin,
    routes_prefix="/api",
)


#: The SLA scan, auto-close, activity-retention and billing sweeps, and the
#: platform's retention sweep: schedules on this job queue, each fired once
#: per tick across every server process (readiness under the queue's own name
#: and its halves, ``hyperticket.maintenance.workers`` / ``.housekeeping``).
_maintenance = JobQueue(app.db, name="hyperticket.maintenance", workers=1)
declare_schedules(_maintenance)
_maintenance.install(app)

#: The platform notifications: an inbox, a push on the member's channel (the
#: agent socket subscribes to it) and email as a message (hyperdjango.messaging)
#: to the member's verified email address: a delivery row written with the
#: change that caused it, sent at least once by this job queue (its rows in
#: PostgreSQL, its workers in this process), its dead letters
#: `hyper messaging dead-letters`; each member chooses per kind at
#: /notifications/preferences.
_messages = JobQueue(app.db, name="hyperticket.messages")
install_messaging(_messages)
install_notifications(app, layer=_channel_layer, email=True)
# started with the app, readiness under the queue's name, stopped with it
_messages.install(app)


# The queues are stopped by the application's shutdown sequence
# (hyperdjango.tasks.shutdown_tasks, after the on_shutdown hooks) — no hook of
# ours.


@app.on_startup
async def _prepare_helpdesk() -> None:
    """Create the role templates this helpdesk grants, and register adapters."""
    await ensure_role_templates(app.db)
    adapter_registry.register_ticket_adapter(AITriageAdapter())
    adapter_registry.register_comment_adapter(AIContentModerationAdapter())
    logger.info(
        "HyperTicket ready in the {shape} membership shape",
        shape=CONFIG.membership,
    )


# After the installation, so it reads the organization the resolver established
# and the plan that organization is on. The plan's rate_tier picks the bucket;
# no group is ever consulted.
app.use(TieredRateLimitMiddleware.from_plans(PLANS))


# Deliberately NO catch-all ``@app.exception_handler(Exception)``. The typed
# failures this service raises — a plan's seats exhausted, a policy the shape
# forbids, a caller who may not act — are registered with the exception layer by
# the organizations package and already carry accurate statuses (409, 403). A
# handler for ``Exception`` sits in front of that registry and turns every one of
# them into an opaque 500, so the one line that looks like good hygiene is what
# would break the API's error contract.


# Health
app.mount_health()
mount_docs(app)

# WebSocket endpoint
register_ws_endpoint(app, auth)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def paginate(qs, request, page_size: int = 25, ordering: str = "-id"):
    """Paginate an ORM queryset using CursorPagination.

    Returns (items, next_cursor, prev_cursor) for template rendering.
    """
    paginator = CursorPagination()
    paginator.page_size = page_size
    paginator.ordering = ordering
    items = await paginator.paginate_queryset(qs, request)
    next_cursor = paginator._next_cursor or ""
    prev_cursor = paginator._prev_cursor or ""
    return items, next_cursor, prev_cursor


async def enforce_quota(request, template: str, check, tenant_id: int):
    """Run a plan-quota check before a create handler proceeds.

    Returns ``None`` when the organization is within its plan, or the rendered
    form carrying the quota message when it is not, so the caller
    short-circuits on a truthy result. The plan registry is the authority for
    the number; this only decides how the refusal is rendered.
    """
    try:
        await check(tenant_id)
    except HTTPException as exc:
        return render(
            request, template, errors=[exc.detail], status_code=exc.status_code
        )
    return None


# ── Page context ─────────────────────────────────────────────────────────────
# Every page is rendered through app.render(..., request=request): the
# platform's processor supplies the signed-in user, the CSRF token the forms
# echo and the flash messages, the engine's globals the site configuration
# (``site``, ``site_css``) and ``naturaltime_compact``, and the processor below what a
# helpdesk page needs to know about the caller. A handler passes only its own
# values.

app.template_engine.add_global("naturaltime_compact", naturaltime_compact)


@app.context_processor
def helpdesk_context(request) -> dict[str, str | int | bool | list[str]]:
    """Whether the caller is staff or a portal customer, in this organization.

    Read from the roles the session materialized for the active organization —
    the same set the guards check — so a page can never render as something
    the routes would refuse. Attributes only: the session and the tenant
    context the resolver established.
    """
    user = request.user
    roles = request_org_roles(request)
    is_agent = AGENT_ROLE in roles
    is_customer = CUSTOMER_ROLE in roles
    org = current_org()
    return {
        "user_type": "agent" if is_agent else ("customer" if is_customer else ""),
        "is_agent": is_agent,
        "is_customer": is_customer,
        "roles": sorted(roles),
        "tenant_id": org.tenant_id if org else 0,
    }


def render(request, template: str, status_code: int = 200, **values):
    """Render ``template`` for ``request`` with the handler's own ``values``
    over the context processors' names.

    The response status is ``status_code``, so no template value is mistaken
    for it.
    """
    return app.render(template, values, status_code, request=request)


async def tenant_branding() -> dict[str, HyperTicketSiteConfig | str]:
    """The active organization's branding over the site's, for a page to pass.

    ``site`` and ``site_css`` override the engine's globals of the same name;
    ``custom_css`` is the organization's own stylesheet. Empty when the
    organization has no theme. Uses dataclasses.replace() to create an
    immutable overlay of the base CONFIG with the tenant's values.
    """
    ctx: dict[str, HyperTicketSiteConfig | str] = {}
    org = current_org()
    if org:
        theme = await TenantTheme.objects.filter(tenant_id=org.tenant_id).first()
        if theme:
            # Create per-tenant ThemeColors overlay from DB values
            tenant_theme = dataclasses.replace(
                CONFIG.theme,
                primary=theme.primary_color,
                background=theme.background_color,
                surface=theme.secondary_color,
                text=theme.text_color,
                header_bg=theme.header_background,
                header_text=theme.header_text_color,
            )
            # Create per-tenant SiteConfig overlay
            tenant_config = dataclasses.replace(
                CONFIG,
                name=theme.company_name_display or CONFIG.name,
                logo_url=theme.logo_url or CONFIG.logo_url,
                favicon_url=theme.favicon_url or CONFIG.favicon_url,
                font_family=theme.font_family or CONFIG.font_family,
                theme=tenant_theme,
            )
            ctx["site"] = tenant_config
            ctx["site_css"] = tenant_theme.to_css_vars()
            # Validated at write (CSSStylesheet); written through the style
            # element writer so no text can close the element it lands in.
            # base.html writes it unescaped: HTML-escaping inside <style>
            # only corrupts the CSS.
            ctx["custom_css"] = style_element_text(theme.custom_css)
    return ctx


# ---------------------------------------------------------------------------
# Guard infrastructure — intent-driven resolvers
# ---------------------------------------------------------------------------


# There is no role-precedence table. Seniority is granted rather than inferred:
# an admin literally holds `team_lead` and `agent` inside the organization (see
# ROLE_TEMPLATES), so every check below is one set lookup against the session —
# and the guard, the template and the roster can never disagree about what
# somebody is, because they read the same set.


async def _resolve_agent(request, ctx):
    """The caller as a member of staff → ``request.guard.agent``.

    No tenant re-check: the organization this request is scoped to was resolved
    from the caller's own verified membership, so there is no mismatch left to
    catch. No activity check either — a suspended membership is not in the
    session, and suspending a member invalidates theirs.
    """
    member = await current_member(request)
    if member is None or not member.is_agent:
        return None
    return member


async def _resolve_customer(request, ctx):
    """The caller as a portal customer → ``request.guard.customer``."""
    member = await current_member(request)
    if member is None or not member.is_customer:
        return None
    return member


# Reusable guard chains. `Require.org_role` is the organizations layer's own
# requirement, evaluated against the roles materialized for THIS organization —
# so the same account can be an admin in one helpdesk and a plain agent in
# another, with no code here aware of it.
REQUIRE_AGENT = (
    Require.authenticated(redirect_url="/auth/agent/login"),
    Require.org_role(AGENT_ROLE),
    Require.resource("agent", resolver=_resolve_agent),
)

REQUIRE_TEAM_LEAD = (
    Require.authenticated(redirect_url="/auth/agent/login"),
    Require.org_role(AgentRole.TEAM_LEAD.value),
    Require.resource("agent", resolver=_resolve_agent),
)

REQUIRE_ADMIN = (
    Require.authenticated(redirect_url="/auth/agent/login"),
    Require.org_role(AgentRole.ADMIN.value),
    Require.resource("agent", resolver=_resolve_agent),
)

REQUIRE_CUSTOMER = (
    Require.authenticated(redirect_url="/auth/customer/login"),
    Require.org_role(CUSTOMER_ROLE),
    Require.resource("customer", resolver=_resolve_customer),
)


# ---------------------------------------------------------------------------
# Intent-based ticket access control
# ---------------------------------------------------------------------------


class TicketIntent(Enum):
    """What the caller intends to do with the ticket.

    Each intent implies role-based and ownership-based checks.
    The resolver enforces all checks in one call.
    """

    READ = "read"  # View ticket detail + comments — any agent
    UPDATE = "update"  # Edit title/description — assignee, team member, or team_lead+
    ASSIGN = "assign"  # Change assignee/team — team_lead+ or admin
    CLOSE = "close"  # Close ticket — assignee or team_lead+
    REOPEN = "reopen"  # Reopen — any agent
    LOCK = "lock"  # Lock/unlock — team_lead+
    MERGE = "merge"  # Merge into another — team_lead+
    DELETE = "delete"  # Soft delete — admin only


@dataclass
class TicketAccess:
    """Result of resolving and validating ticket access by intent."""

    ticket: Ticket
    agent: Member
    is_assignee: bool
    is_team_member: bool

    @property
    def may_close(self) -> bool:
        """The CLOSE intent's rule: the assignee, or a team lead and above."""
        return self.is_assignee or self.agent.has_role(AgentRole.TEAM_LEAD.value)


@dataclass(frozen=True, slots=True)
class AvailableTransition:
    """A state the ticket page offers to move a ticket to, as a button."""

    state: TicketStateConfig
    requires_comment: bool
    # Pressing it requests an approver's sign-off rather than moving the ticket.
    requires_approval: bool


# Intent → minimum role (None = any agent, but may require assignee/team check)
_TICKET_INTENT_ROLES: frozendict[TicketIntent, AgentRole | None] = frozendict(
    {
        TicketIntent.READ: None,
        TicketIntent.UPDATE: None,  # checked via assignee/team membership
        TicketIntent.ASSIGN: AgentRole.TEAM_LEAD,
        TicketIntent.CLOSE: None,  # assignee or team_lead+
        TicketIntent.REOPEN: None,
        TicketIntent.LOCK: AgentRole.TEAM_LEAD,
        TicketIntent.MERGE: AgentRole.TEAM_LEAD,
        TicketIntent.DELETE: AgentRole.ADMIN,
    }
)


async def resolve_ticket(
    request, ticket_id: int, intent: TicketIntent, agent: Member | None = None
) -> TicketAccess:
    """Fetch a ticket and enforce intent-specific access control.

    Centralizes: fetch → soft-delete check → role check → ownership check into
    ONE call. There is no tenant check: the queryset is already scoped to the
    organization the resolver verified, so a ticket belonging to another one
    cannot be fetched here at all.

    agent: pre-resolved from guard context to avoid double-fetch.

    Uses `join_related` (non-destructive variant of `select_related`,
    task #196) to eager-load the 4 real-FK relations (state,
    priority, ticket_type, customer) in a single SQL roundtrip via
    JOINs. The FK integer columns (state_id, priority_id, etc.) are
    PRESERVED as ints, so all downstream handlers that read them for
    equality checks, filter kwargs, and Activity log entries keep
    working unchanged. Instances are attached on sibling attributes:
    `ticket.state`, `ticket.priority`, `ticket.ticket_type`,
    `ticket.customer`. Collapses 4 follow-up SELECT queries per
    /tickets/{id} view into the main query.

    `assignee_id` + `team_id` are logical FKs (`int = Field(default=0)`
    with `0 = unassigned` convention) so they aren't eligible for
    join_related and remain as separate queries in `ticket_detail`.
    """
    ticket = (
        await Ticket.objects.join_related(
            state="state_id",
            priority="priority_id",
            ticket_type="ticket_type_id",
        )
        .filter(id=ticket_id)
        .first()
    )
    if not ticket:
        raise HTTPException(404, "Ticket not found")

    # Soft-deleted tickets not accessible (except admin for restore)
    if ticket.is_deleted and intent != TicketIntent.DELETE:
        raise HTTPException(404, "Ticket not found")

    # Use the pre-resolved member from the guard, or assemble one from the
    # session as a fallback for a direct call (a task, a test).
    if agent is None:
        agent = await current_member(request)
    if agent is None or not agent.is_agent:
        raise HTTPException(403, "Not a member of staff in this organization")

    is_assignee = ticket.assignee_id == agent.id
    is_team_member = False
    if ticket.team_id:
        membership = await TeamMembership.objects.filter(
            team_id=ticket.team_id, user_id=agent.id
        ).first()
        is_team_member = membership is not None

    # Minimum role for this intent — a set lookup, because seniority is granted.
    min_role = _TICKET_INTENT_ROLES[intent]
    if min_role is not None and not agent.has_role(min_role.value):
        raise HTTPException(403, f"Requires {min_role.value} role or higher")

    is_lead = agent.has_role(AgentRole.TEAM_LEAD.value)

    # Ownership-based checks for UPDATE and CLOSE intents
    if intent == TicketIntent.UPDATE and not (is_assignee or is_team_member or is_lead):
        raise HTTPException(403, "Only assignee, team member, or team lead can update")

    if intent == TicketIntent.CLOSE and not (is_assignee or is_lead):
        raise HTTPException(403, "Only assignee or team lead can close")

    return TicketAccess(ticket, agent, is_assignee, is_team_member)


def _make_ticket_resolver(intent: TicketIntent):
    """Create a guard resource resolver for a specific ticket intent.

    Passes the already-resolved agent from ctx to avoid double DB fetch.
    """

    async def resolver(request, ctx, ticket_id):
        agent = ctx.resources.get("agent")
        return await resolve_ticket(request, int(ticket_id), intent, agent=agent)

    return resolver


_resolve_ticket_read = _make_ticket_resolver(TicketIntent.READ)
_resolve_ticket_update = _make_ticket_resolver(TicketIntent.UPDATE)
_resolve_ticket_assign = _make_ticket_resolver(TicketIntent.ASSIGN)
_resolve_ticket_close = _make_ticket_resolver(TicketIntent.CLOSE)
_resolve_ticket_reopen = _make_ticket_resolver(TicketIntent.REOPEN)
_resolve_ticket_lock = _make_ticket_resolver(TicketIntent.LOCK)
_resolve_ticket_merge = _make_ticket_resolver(TicketIntent.MERGE)
_resolve_ticket_delete = _make_ticket_resolver(TicketIntent.DELETE)


# Portal: customer can only access own tickets
async def _resolve_portal_ticket(request, ctx, ticket_id):
    """Resolve a ticket for the customer portal — the caller's own, only.

    Two isolations, and they are independent. The organization's is the
    resolver's: the queryset cannot see another helpdesk's rows. The customer's
    is here: within one helpdesk, a customer sees the tickets they filed and no
    other customer's, which is a product rule the tenant scope cannot express.
    A foreign ticket answers 404 rather than 403, so the portal never confirms
    that somebody else's ticket exists.
    """
    ticket = await Ticket.objects.filter(id=int(ticket_id)).first()
    if not ticket:
        raise HTTPException(404, "Ticket not found")
    if ticket.is_deleted:
        raise HTTPException(404, "Ticket not found")
    customer = ctx.resources.get("customer")
    if customer is None or ticket.customer_id != customer.id:
        raise HTTPException(404, "Ticket not found")
    return ticket


# ---------------------------------------------------------------------------
# HyperAdmin — the helpdesk's models
# ---------------------------------------------------------------------------
# The organization, its memberships, invitations, subscriptions and API keys are
# registered by ``install_organizations(admin=admin)`` above: the layer that owns
# those tables owns their admin too, including the actions that deactivate an
# organization or suspend a member. Nothing below re-registers them.

admin.register(
    MemberProfile,
    list_display=["id", "tenant_id", "user_id", "display_name", "is_verified"],
    search_fields=["display_name"],
    list_filter=["is_verified"],
    ordering="-id",
)
# The helpdesk profile of an account, one per organization it works in, shown
# inline on the platform's user page too.
register_profile(
    MemberProfile,
    admin_fields=(
        "tenant_id",
        "display_name",
        "avatar_url",
        "max_concurrent_tickets",
        "is_verified",
    ),
)

admin.register(
    Team,
    list_display=["id", "name", "slug", "lead_user_id", "is_active"],
    search_fields=["name", "slug"],
    list_filter=["is_active"],
    ordering="name",
)

admin.register(
    TeamMembership,
    list_display=["id", "team_id", "user_id", "is_primary"],
    ordering="-id",
)
admin.register(
    AgentSkill,
    list_display=["id", "user_id", "skill_tag", "proficiency"],
    ordering="-id",
)

admin.register(
    Ticket,
    list_display=[
        "id",
        "ticket_number",
        "title",
        "state_id",
        "priority_id",
        "assignee_id",
        "created_at",
    ],
    search_fields=["ticket_number", "title"],
    list_filter=["state_id", "priority_id", "team_id"],
    ordering="-id",
)

admin.register(
    TicketStateConfig,
    list_display=[
        "id",
        "slug",
        "label",
        "color",
        "category",
        "is_default",
        "is_terminal",
        "sort_order",
    ],
    list_filter=["category", "is_active"],
    ordering="sort_order",
)

admin.register(
    StateTransition,
    list_display=["id", "from_state_id", "to_state_id", "requires_role"],
    ordering="-id",
)
admin.register(
    PriorityConfig,
    list_display=["id", "slug", "label", "color", "sla_multiplier", "sort_order"],
    ordering="sort_order",
)
admin.register(
    TicketTypeConfig,
    list_display=["id", "slug", "label", "color", "sort_order"],
    ordering="sort_order",
)

admin.register(
    Tag, list_display=["id", "name", "color"], search_fields=["name"], ordering="name"
)
admin.register(TicketTag, list_display=["id", "ticket_id", "tag_id"], ordering="-id")
admin.register(
    TicketRelation,
    list_display=["id", "source_ticket_id", "target_ticket_id", "relation_type"],
    ordering="-id",
)

admin.register(
    Comment,
    list_display=[
        "id",
        "ticket_id",
        "author_type",
        "author_id",
        "is_internal",
        "created_at",
    ],
    list_filter=["author_type", "is_internal"],
    ordering="-id",
)

admin.register(
    Attachment,
    list_display=["id", "ticket_id", "filename", "content_type", "size_bytes"],
    ordering="-id",
)
admin.register(
    CannedResponse,
    list_display=["id", "title", "shortcut", "category"],
    search_fields=["title", "shortcut"],
    ordering="title",
)
admin.register(
    SatisfactionRating,
    list_display=["id", "ticket_id", "customer_id", "score"],
    ordering="-id",
)

admin.register(
    SLAPolicy,
    list_display=[
        "id",
        "name",
        "is_default",
        "first_response_normal",
        "resolution_normal",
    ],
    ordering="-id",
)
admin.register(
    SLAInstance,
    list_display=[
        "id",
        "ticket_id",
        "sla_policy_id",
        "breached",
        "first_response_met",
        "resolution_met",
    ],
    ordering="-id",
)
# A rule names people and teams a machine later writes onto tickets; saving
# one checks them as the routes do, and refuses by field and id.
admin.register(
    EscalationRule,
    list_display=["id", "name", "trigger_type", "is_active"],
    ordering="-id",
    save_hooks=[escalation_rule_save_hook],
)

admin.register(
    WorkflowRule,
    list_display=["id", "name", "trigger_event", "is_active", "execution_order"],
    ordering="execution_order",
    save_hooks=[workflow_rule_save_hook],
)
admin.register(
    Approval, list_display=["id", "ticket_id", "state", "approver_id"], ordering="-id"
)
# A template names a type, priority and team that applying it writes onto a
# ticket; saving one checks them as the routes do.
admin.register(
    TicketTemplate,
    list_display=["id", "name", "ticket_type_id", "priority_id"],
    search_fields=["name"],
    ordering="name",
    save_hooks=[ticket_template_save_hook],
)
admin.register(
    SavedView,
    list_display=["id", "name", "owner_user_id", "is_default"],
    ordering="name",
)
admin.register(
    Notification,
    list_display=["id", "recipient_id", "kind", "message", "read_at", "created_at"],
    ordering="-id",
)

admin.register(
    OrgSettings,
    list_display=["id", "tenant_id", "timezone", "auto_assignment_strategy"],
    ordering="-id",
)
admin.register(
    TenantTheme,
    list_display=["id", "tenant_id", "company_name_display", "primary_color"],
    ordering="-id",
)

register_timeline_admin(admin)
# The platform admin: accounts, RBAC and the activity trail (/admin/activity/),
# where a ticket's events are browsed beside every other event.
admin.register_auth_models(user_inlines=profile_inlines())
admin.register_ratelimit_models()
admin.register_cache_dashboard()


# ---------------------------------------------------------------------------
# Auth routes
# ---------------------------------------------------------------------------


@app.get("/")
async def root_redirect(request):
    """Send the caller to the portal their roles admit them to."""
    user = request.user
    if user is not None and user.is_authenticated:
        held = request_org_roles(request)
        if AGENT_ROLE in held:
            return Response.redirect("/dashboard/")
        if CUSTOMER_ROLE in held:
            return Response.redirect("/portal/")
    return Response.redirect("/auth/agent/login")


# ── Signing in ───────────────────────────────────────────────────────────────
# Both portals sign in through the platform's one path, ``sign_in``: the
# lockout is counted before any credential is checked, the password is
# verified exactly once whether or not the account exists, and the outcome is
# in the security log. What a helpdesk adds is WHERE the account signs in: the
# organization the form names, holding the role the portal requires. That is
# the session builder below — one for both portals, because they differ in the
# role alone — and an account that is not an active member there, or holds
# the wrong role, is refused exactly as a wrong password is.


async def _organization(slug: str) -> Organization | None:
    """The in-service organization with this slug, or None."""
    org = await Organization.objects.filter(slug=slug).first()
    if org is None or not await in_service(get_db(), org.id):
        return None
    return org


async def _session_in(
    user: User, db, org: Organization, role: str
) -> dict[str, object] | None:
    """The session ``user`` works in inside ``org``, or None.

    None when the account is not an active member of that organization holding
    ``role``. Under the multi shape the session is built with the named
    organization forced active, which is the framework's switch path — the
    roles and permissions materialized are that organization's, so an account
    that is an admin in one helpdesk and a plain agent in another gets exactly
    the rights it has where it just signed in.
    """
    with org_context(org.id):
        profile = await profile_for(user.id, MemberProfile)
    extra = {
        "username": user.username,
        "email": user.email,
        "display_name": shown_name(profile, user.email),
    }
    if CONFIG.is_multi:
        try:
            session = await switch_active_org(user.id, db, org.id, **extra)
        except OrgPolicyError:
            return None
    else:
        session = await build_session_data(user.id, db, **extra)
        if session["active_org_id"] != org.id:
            return None
    if role not in session["org_roles"]:
        return None
    return session


def _signs_in_to(org_slug: str, role: str) -> SessionBuilder:
    """The session builder for a sign-in to the organization named
    ``org_slug`` as ``role``. An unknown slug refuses like any other mismatch:
    which organizations exist is not something the form answers."""

    async def build(user: User, db) -> dict[str, object] | None:
        org = await _organization(org_slug)
        if org is None:
            return None
        return await _session_in(user, db, org, role)

    return build


async def _portal_sign_in(
    request, schema: type[ValidatedModel], template: str, role: str, home: str
):
    """A portal's sign-in form post: the form re-rendered with the reason, or
    the portal's home with the new session."""
    try:
        data = await read_body(request, schema)
    except ValidationErrors as exc:
        return render(
            request, template, errors=[str(e) for e in exc.errors], status_code=400
        )
    result = await sign_in(
        request,
        data.email,
        data.password,
        auth=auth,
        session=_signs_in_to(data.org_slug, role),
    )
    if not result.ok:
        page = render(
            request, template, errors=[result.detail()], status_code=result.status()
        )
        page.headers.update(result.headers())
        return page
    return result.apply(Response.redirect(home))


async def _portal_sign_out(request, login_path: str):
    signed_out = await sign_out(request, auth=auth)
    return signed_out.apply(Response.redirect(login_path))


@app.get("/auth/agent/login")
async def agent_login_form(request):
    return render(request, "agent_login.html")


@app.post("/auth/agent/login")
async def agent_login_handler(request):
    """Sign a member of staff in to the organization they named."""
    return await _portal_sign_in(
        request, AgentLoginSchema, "agent_login.html", AGENT_ROLE, "/dashboard/"
    )


@app.post("/auth/agent/logout")
async def agent_logout(request):
    return await _portal_sign_out(request, "/auth/agent/login")


@app.get("/auth/customer/register")
async def customer_register_form(request):
    return render(request, "customer_register.html")


@app.post("/auth/customer/register")
async def customer_register_handler(request):
    """Admit a customer to an organization's portal, then sign them in there.

    The account is created by the platform's ``register`` (the configured
    password policy is the only password rule; a taken address is refused by
    the UNIQUE constraint as well as the pre-check), and in the same
    transaction the customer's profile is written and the organization admits
    them — through the membership write authority with the organization's
    owner as the actor, the same path an invitation takes, with the same seat,
    policy and role guarantees, joined to the account's transaction
    (``within=tx``), so a refused join leaves no account behind. The service
    never writes a membership row itself. ``register`` then signs the new
    account in to this organization as a customer with the portal's session
    builder — the password was hashed once to create the account and is not
    verified a second time to sign it in.
    """
    try:
        data = await read_body(request, CustomerRegisterSchema)
    except ValidationErrors as exc:
        return render(
            request,
            "customer_register.html",
            errors=[str(e) for e in exc.errors],
            status_code=400,
        )

    org = await _organization(data.org_slug)
    owner = (
        None
        if org is None or org.owner_user_id is None
        else await User.objects.filter(id=org.owner_user_id).first()
    )
    if owner is None:
        return render(
            request,
            "customer_register.html",
            errors=["Organization not found"],
            status_code=400,
        )

    async def join_with_profile(user: User, tx) -> None:
        with org_context(org.id):
            await MemberProfile.objects.using(tx).create(
                user_id=user.id,
                display_name=data.display_name,
                # Auto-verified in this demonstration; a deployment mails a link.
                is_verified=True,
            )
        await orgs.add_member(owner, org, user, roles=(CUSTOMER_ROLE,), within=tx)

    try:
        registered = await register(
            request,
            data.email,
            data.password,
            auth=auth,
            email=data.email,
            on_created=join_with_profile,
            session=_signs_in_to(org.slug, CUSTOMER_ROLE),
        )
    except PasswordValidationError as exc:
        return render(
            request,
            "customer_register.html",
            errors=list(exc.messages),
            status_code=400,
        )
    except HTTPException as exc:
        if exc.status_code != 409:
            raise
        return render(
            request,
            "customer_register.html",
            errors=["Email already registered"],
            status_code=409,
        )
    return registered.apply(Response.redirect("/portal/"))


@app.get("/auth/customer/login")
async def customer_login_form(request):
    return render(request, "customer_login.html")


@app.post("/auth/customer/login")
async def customer_login_handler(request):
    """Sign a portal customer in to the organization they named."""
    return await _portal_sign_in(
        request, CustomerLoginSchema, "customer_login.html", CUSTOMER_ROLE, "/portal/"
    )


@app.post("/auth/customer/logout")
async def customer_logout(request):
    return await _portal_sign_out(request, "/auth/customer/login")


# ---------------------------------------------------------------------------
# Agent ticket routes
# ---------------------------------------------------------------------------


@app.get("/tickets/")
@guard(*REQUIRE_AGENT)
@vary_on_htmx
async def ticket_list(request, filters: TicketListQuery):
    """List tickets for the current tenant, filtered by the query string."""
    agent = request.guard.agent

    qs = Ticket.objects.order_by("-id")
    if filters.state_id is not None:
        qs = qs.filter(state_id=filters.state_id)
    if filters.priority_id is not None:
        qs = qs.filter(priority_id=filters.priority_id)
    if filters.assignee_id is not None:
        qs = qs.filter(assignee_id=filters.assignee_id)
    if filters.team_id is not None:
        qs = qs.filter(team_id=filters.team_id)

    # Cursor pagination
    tickets, next_cursor, prev_cursor = await paginate(qs, request, page_size=25)

    # Fetch state/priority labels for display
    states = await TicketStateConfig.objects.all()
    state_map = {s.id: s for s in states}
    priorities = await PriorityConfig.objects.all()
    priority_map = {p.id: p for p in priorities}

    template = (
        "_partials/ticket_list_rows.html" if is_htmx(request) else "ticket_list.html"
    )
    return render(
        request,
        template,
        tickets=tickets,
        state_map=state_map,
        priority_map=priority_map,
        agent=agent,
        next_cursor=next_cursor,
        prev_cursor=prev_cursor,
        **await tenant_branding(),
    )


@app.get("/tickets/new")
@guard(*REQUIRE_AGENT)
async def ticket_create_form(request):
    """Show ticket creation form."""
    states = (
        await TicketStateConfig.objects.filter(is_active=True)
        .order_by("sort_order")
        .all()
    )
    priorities = (
        await PriorityConfig.objects.filter(is_active=True).order_by("sort_order").all()
    )
    types = (
        await TicketTypeConfig.objects.filter(is_active=True)
        .order_by("sort_order")
        .all()
    )
    customers = await customers_of(require_org_id())
    teams = await Team.objects.filter(is_active=True).all()

    return render(
        request,
        "ticket_form.html",
        states=states,
        priorities=priorities,
        types=types,
        customers=customers,
        teams=teams,
    )


async def _adapted_ticket_text(
    ctx: AdapterContext, title: str, description: str
) -> tuple[str, str]:
    """A new ticket's title and description after the ticket adapters' create
    pre-hooks (which may rewrite them). An adapter that answers anything but
    text for either is a defect in the adapter, raised — never stored."""
    fields = await adapter_registry.run_ticket_create_pre(
        ctx, {"title": title, "description": description}
    )
    adapted_title, adapted_description = fields["title"], fields["description"]
    if not isinstance(adapted_title, str) or not isinstance(adapted_description, str):
        raise TypeError("a ticket adapter's on_create_pre returned a non-text field")
    return adapted_title, adapted_description


async def _adapted_comment_body(ctx: AdapterContext, ticket: Ticket, body: str) -> str:
    """A new comment's body after the comment adapters' pre-hooks (content
    moderation may mark it). Text in, text out, or the adapter is wrong."""
    fields = await adapter_registry.run_comment_pre(ctx, ticket, {"body": body})
    adapted = fields["body"]
    if not isinstance(adapted, str):
        raise TypeError("a comment adapter's on_comment_pre returned a non-text body")
    return adapted


@app.post("/tickets/new")
@guard(*REQUIRE_AGENT)
async def ticket_create_handler(request):
    """Create a new ticket."""
    agent = request.guard.agent

    try:
        data = await read_body(request, TicketCreateSchema)
    except ValidationErrors as exc:
        return render(
            request,
            "ticket_form.html",
            errors=[str(e) for e in exc.errors],
            status_code=400,
        )

    tenant_id = agent.tenant_id

    denied = await enforce_quota(
        request, "ticket_form.html", check_ticket_quota, tenant_id
    )
    if denied is not None:
        return denied

    # Validate FK references exist within tenant
    state_config = await TicketStateConfig.objects.filter(is_default=True).first()
    if not state_config:
        raise HTTPException(500, "No default state configured")

    await priority_in(data.priority_id)
    await ticket_type_in(data.ticket_type_id)
    # A ticket created with an assignee or a team is assigned from the start
    # (its assignee is told as it is saved), so both pass the check an
    # assignment does.
    if data.assignee_id:
        await staff_member_in(tenant_id, data.assignee_id, "assignee_id")
    if data.team_id:
        await team_in(data.team_id)

    # The customer has to be a member of THIS organization: a user id is a
    # global identity, so "is this a customer here" is a membership question
    # and not something the tenant scope answers on its own.
    if not await members_by_id(tenant_id, {data.customer_id}):
        raise HTTPException(400, "Invalid customer")

    adapter_ctx = AdapterContext(
        tenant_id=tenant_id, actor_type="agent", actor_id=agent.id, request=request
    )
    title, description = await _adapted_ticket_text(
        adapter_ctx, data.title, data.description
    )

    ticket_number = await next_ticket_number(tenant_id)

    ticket = Ticket(
        tenant_id=tenant_id,
        ticket_number=ticket_number,
        title=title,
        description=description,
        state_id=state_config.id,
        priority_id=data.priority_id,
        ticket_type_id=data.ticket_type_id,
        customer_id=data.customer_id,
        assignee_id=data.assignee_id,
        team_id=data.team_id,
        source=TicketSource(data.source),
    )
    await ticket.save()
    # Note: the CREATED activity event is recorded handled by post_save signal in signals.py
    await record_ticket_created(tenant_id)
    await adapter_registry.run_ticket_create_post(adapter_ctx, ticket)

    return Response.redirect(f"/tickets/{ticket.id}")


@app.get("/tickets/{ticket_id:int}")
@guard(
    *REQUIRE_AGENT,
    Require.resource("access", resolver=_resolve_ticket_read, from_path="ticket_id"),
)
async def ticket_detail(request, ticket_id: int):
    """Show ticket detail with comments, activity, SLA status."""
    access = request.guard.access
    ticket = access.ticket

    # Fetch related data
    comments = (
        await Comment.objects.filter(ticket_id=ticket.id)
        .order_by("id")
        .limit(200)
        .all()
    )
    tags = await TicketTag.objects.filter(ticket_id=ticket.id).all()
    tag_ids = [tt.tag_id for tt in tags]
    tag_objects = await Tag.objects.filter(id__in=tag_ids).all() if tag_ids else []

    # State/priority/type are already loaded by resolve_ticket()'s
    # join_related() — read from the attached sibling attributes. Three
    # follow-up SELECTs collapsed into the single JOIN query it already ran.
    state = ticket.state
    priority = ticket.priority
    ticket_type = ticket.ticket_type

    # The two people on a ticket are members, so they are loaded together: one
    # roster read answers both, and a stale assignment pointing at somebody who
    # left the organization simply renders as unassigned.
    wanted = {ticket.customer_id, ticket.assignee_id} - {0}
    people = {m.id: m for m in await members_by_id(access.agent.tenant_id, wanted)}
    customer = people.get(ticket.customer_id)
    assignee = people.get(ticket.assignee_id)

    # Activity timeline (recent 50)
    activity = await ticket_history(ticket.id, limit=50)

    # The moves this agent may make from here, one button each: the
    # organization's transitions out of the ticket's state whose required
    # role the session holds — the transition route asks the same rows, so a
    # button is never offered for a move it would refuse on role. A move to
    # the terminal state is a close, offered to whoever may close.
    roles = request_org_roles(request)
    transitions = {
        t.to_state_id: t
        for t in await StateTransition.objects.filter(
            from_state_id=ticket.state_id
        ).all()
        if t.requires_role in roles
    }
    available_transitions = [
        AvailableTransition(
            s, transitions[s.id].requires_comment, transitions[s.id].requires_approval
        )
        for s in (
            await TicketStateConfig.objects.filter(id__in=sorted(transitions))
            .order_by("sort_order", "id")
            .all()
            if transitions
            else []
        )
        if access.may_close or not s.is_terminal
    ]

    # Resolve timeline-based flags for template rendering (templates can't call async)
    is_locked = await ticket.has_status("moderation", "locked")
    is_muted = await ticket.has_status("moderation", "muted")

    return render(
        request,
        "ticket_detail.html",
        ticket=ticket,
        comments=comments,
        tags=tag_objects,
        state=state,
        priority=priority,
        ticket_type=ticket_type,
        assignee=assignee,
        customer=customer,
        activity=activity,
        available_transitions=available_transitions,
        access=access,
        is_locked=is_locked,
        is_muted=is_muted,
    )


@app.post("/tickets/{ticket_id:int}/edit")
@guard(
    *REQUIRE_AGENT,
    Require.resource("access", resolver=_resolve_ticket_update, from_path="ticket_id"),
)
async def ticket_edit_handler(request, ticket_id: int):
    """Update ticket fields."""
    access = request.guard.access
    ticket = access.ticket

    try:
        data = await read_body(request, TicketUpdateSchema)
    except ValidationErrors as exc:
        raise HTTPException(400, str(exc.errors))

    updates: dict[str, object] = {}
    if data.title:
        updates["title"] = data.title
    if data.description:
        updates["description"] = data.description
    if data.priority_id:
        updates["priority_id"] = await priority_in(data.priority_id)
    if data.ticket_type_id:
        updates["ticket_type_id"] = await ticket_type_in(data.ticket_type_id)

    if updates:
        await Ticket.objects.filter(id=ticket.id).update(**updates)
        await log_ticket_activity(
            ticket.id,
            ActivityAction.UPDATED,
            actor_id=access.agent.id,
            actor_role="agent",
        )

    return Response.redirect(f"/tickets/{ticket.id}")


@app.post("/tickets/{ticket_id:int}/assign")
@guard(
    *REQUIRE_AGENT,
    Require.resource("access", resolver=_resolve_ticket_assign, from_path="ticket_id"),
)
async def ticket_assign_handler(request, ticket_id: int):
    """Assign ticket to agent and/or team. Requires team_lead+."""
    access = request.guard.access
    ticket = access.ticket

    try:
        data = await read_body(request, TicketAssignSchema)
    except ValidationErrors as exc:
        raise HTTPException(400, str(exc.errors))

    await assign(
        [ticket],
        org_id=access.agent.tenant_id,
        actor_id=access.agent.id,
        assignee_id=data.assignee_id,
        team_id=data.team_id,
    )

    return Response.redirect(f"/tickets/{ticket.id}")


@app.post("/tickets/{ticket_id:int}/close")
@guard(
    *REQUIRE_AGENT,
    Require.resource("access", resolver=_resolve_ticket_close, from_path="ticket_id"),
)
async def ticket_close_handler(request, ticket_id: int):
    """Close a ticket. Validates state transition is allowed."""
    access = request.guard.access
    ticket = access.ticket

    try:
        data = await read_body(request, TicketCloseSchema)
    except ValidationErrors as exc:
        raise HTTPException(400, str(exc.errors))

    # The terminal state, when the transition to it from here is allowed to
    # this agent with this comment — the same verb the bulk form's close asks.
    # A close that needs approval is refused naming the approval it requested.
    closed_state = await closing_state(
        [ticket],
        roles=request_org_roles(request),
        comment=data.comment,
        requester_id=access.agent.id,
    )
    await write_state_move(
        ticket,
        closed_state,
        tenant_id=access.agent.tenant_id,
        actor_id=access.agent.id,
        comment=data.comment,
    )
    return Response.redirect(f"/tickets/{ticket.id}")


@app.post("/tickets/{ticket_id:int}/transition")
@guard(
    *REQUIRE_AGENT,
    Require.resource("access", resolver=_resolve_ticket_update, from_path="ticket_id"),
)
async def ticket_transition_handler(request, ticket_id: int):
    """Move a ticket to another state, as the organization's state machine allows.

    The ticket page's state buttons post here. The move is the one state
    move every route makes (``check_transition``): refused unless there is a
    transition from the ticket's state to ``state_id``, this agent holds the
    role it requires, and a comment is given where it requires one. A move to
    the terminal state is a close, so it also asks the close rule (the
    assignee, or a team lead).
    """
    access = request.guard.access
    ticket = access.ticket

    try:
        data = await read_body(request, TicketTransitionSchema)
    except ValidationErrors as exc:
        raise HTTPException(400, str(exc.errors))

    to_state = await state_config_in(data.state_id)
    if to_state.is_terminal and not access.may_close:
        raise HTTPException(403, "Only assignee or team lead can close")
    await check_transition(
        [ticket],
        to_state,
        roles=request_org_roles(request),
        comment=data.comment,
        verb=f"move to {to_state.label}",
        requester_id=access.agent.id,
    )
    await write_state_move(
        ticket,
        to_state,
        tenant_id=access.agent.tenant_id,
        actor_id=access.agent.id,
        comment=data.comment,
    )
    return Response.redirect(f"/tickets/{ticket.id}")


@app.post("/tickets/{ticket_id:int}/reopen")
@guard(
    *REQUIRE_AGENT,
    Require.resource("access", resolver=_resolve_ticket_reopen, from_path="ticket_id"),
)
async def ticket_reopen_handler(request, ticket_id: int):
    """Reopen a closed ticket."""
    access = request.guard.access
    ticket = access.ticket

    try:
        data = await read_body(request, TicketReopenSchema)
    except ValidationErrors as exc:
        raise HTTPException(400, str(exc.errors))

    reopened_state = await TicketStateConfig.objects.filter(slug="reopened").first()
    if not reopened_state:
        reopened_state = await TicketStateConfig.objects.filter(slug="open").first()
    if not reopened_state:
        raise HTTPException(500, "No reopen state configured")

    # The transition the organization allows, to this agent, with the reason
    # it requires — the one check every state move asks.
    await check_transition(
        [ticket],
        reopened_state,
        roles=request_org_roles(request),
        comment=data.reason,
        verb="reopen",
        requester_id=access.agent.id,
    )

    # The move every allowed transition makes: the state, the reason as an
    # internal comment and the history entry in one transaction, recorded as
    # a reopen.
    await write_state_move(
        ticket,
        reopened_state,
        tenant_id=access.agent.tenant_id,
        actor_id=access.agent.id,
        comment=data.reason,
        action=ActivityAction.REOPENED,
    )
    return Response.redirect(f"/tickets/{ticket.id}")


@app.post("/tickets/{ticket_id:int}/lock")
@guard(
    *REQUIRE_AGENT,
    Require.resource("access", resolver=_resolve_ticket_lock, from_path="ticket_id"),
)
async def ticket_lock_handler(request, ticket_id: int):
    """Toggle the lock. Requires team_lead+."""
    access = request.guard.access
    ticket = access.ticket
    is_locked = await ticket.has_status("moderation", "locked")
    if is_locked:
        await ticket.clear_status(
            "moderation", reason="Unlocked by agent", actor_id=access.agent.id
        )
        action = ActivityAction.UNLOCKED
    else:
        await ticket.set_status(
            "moderation", "locked", reason="Locked by agent", actor_id=access.agent.id
        )
        action = ActivityAction.LOCKED
    await log_ticket_activity(
        ticket.id, action, actor_id=access.agent.id, actor_role="agent"
    )
    return Response.redirect(f"/tickets/{ticket.id}")


@app.post("/tickets/{ticket_id:int}/mute")
@guard(
    *REQUIRE_AGENT,
    Require.resource("access", resolver=_resolve_ticket_update, from_path="ticket_id"),
)
async def ticket_mute_handler(request, ticket_id: int):
    """Toggle mute — suppress notifications for this ticket."""
    access = request.guard.access
    ticket = access.ticket
    is_muted = await ticket.has_status("moderation", "muted")
    if is_muted:
        await ticket.clear_status(
            "moderation", reason="Unmuted by agent", actor_id=access.agent.id
        )
    else:
        await ticket.set_status(
            "moderation", "muted", reason="Muted by agent", actor_id=access.agent.id
        )
    return Response.redirect(f"/tickets/{ticket.id}")


@app.post("/tickets/{ticket_id:int}/merge")
@guard(
    *REQUIRE_AGENT,
    Require.resource("access", resolver=_resolve_ticket_merge, from_path="ticket_id"),
)
async def ticket_merge_handler(request, ticket_id: int):
    """Merge this ticket into a target. Moves comments, closes source."""
    access = request.guard.access
    ticket = access.ticket

    try:
        data = await read_body(request, TicketMergeSchema)
    except ValidationErrors as exc:
        raise HTTPException(400, str(exc.errors))

    target = await Ticket.objects.filter(id=data.target_ticket_id).first()
    if not target:
        raise HTTPException(400, "Target ticket not found")
    if target.id == ticket.id:
        raise HTTPException(400, "Cannot merge ticket into itself")
    if target.tenant_id != ticket.tenant_id:
        raise HTTPException(400, "Target ticket not found")  # Tenant isolation

    # A merge closes the source ticket, and that close is a state transition
    # like any other: from the source's state, by this agent, with the
    # comment the move requires — or the merge is refused and nothing moves.
    closed_state = await closing_state(
        [ticket], roles=request_org_roles(request), comment=data.comment, verb="merge"
    )

    async with get_db().transaction():
        # Move comments to target
        await Comment.objects.filter(ticket_id=ticket.id).update(ticket_id=target.id)
        await Ticket.objects.filter(id=ticket.id).update(merged_into_id=target.id)
        await write_state_move(
            ticket,
            closed_state,
            tenant_id=access.agent.tenant_id,
            actor_id=access.agent.id,
            comment=data.comment,
            detail={"merged_into_id": target.id},
        )
        await log_ticket_activity(
            ticket.id,
            ActivityAction.MERGED,
            actor_id=access.agent.id,
            actor_role="agent",
            detail={"target_ticket_id": target.id},
        )

    return Response.redirect(f"/tickets/{target.id}")


@app.post("/tickets/{ticket_id:int}/split")
@guard(
    *REQUIRE_AGENT,
    Require.resource("access", resolver=_resolve_ticket_update, from_path="ticket_id"),
)
async def ticket_split_handler(request, ticket_id: int):
    """Split — create a child ticket."""
    access = request.guard.access
    ticket = access.ticket

    try:
        data = await read_body(request, TicketSplitSchema)
    except ValidationErrors as exc:
        raise HTTPException(400, str(exc.errors))

    tenant_id = access.agent.tenant_id

    default_state = await TicketStateConfig.objects.filter(is_default=True).first()
    state_id = default_state.id if default_state else ticket.state_id

    # The child starts with the parent's assignee only while that person is
    # still an agent here: a ticket created with an assignee tells them, and
    # somebody who has left is told nothing about this organization's tickets.
    assignee_id = ticket.assignee_id
    if assignee_id and not await is_agent_of(tenant_id, assignee_id):
        assignee_id = 0

    child_number = await next_ticket_number(tenant_id)
    child = Ticket(
        tenant_id=tenant_id,
        ticket_number=child_number,
        title=data.title,
        description=data.description,
        state_id=state_id,
        priority_id=ticket.priority_id,
        ticket_type_id=ticket.ticket_type_id,
        customer_id=ticket.customer_id,
        assignee_id=assignee_id,
        team_id=ticket.team_id,
        parent_ticket_id=ticket.id,
        source=ticket.source,
    )
    await child.save()

    await log_ticket_activity(
        ticket.id,
        ActivityAction.SPLIT,
        actor_id=access.agent.id,
        actor_role="agent",
        detail={"child_ticket_id": child.id, "child_number": child_number},
    )

    return Response.redirect(f"/tickets/{child.id}")


@app.post("/tickets/{ticket_id:int}/comments")
@guard(
    *REQUIRE_AGENT,
    Require.resource("access", resolver=_resolve_ticket_read, from_path="ticket_id"),
)
@vary_on_htmx
async def ticket_add_comment(request, ticket_id: int):
    """Add a comment to a ticket."""
    access = request.guard.access
    ticket = access.ticket

    if await ticket.has_status("moderation", "locked"):
        raise HTTPException(403, "This ticket is locked")

    try:
        data = await read_body(request, CommentCreateSchema)
    except ValidationErrors as exc:
        raise HTTPException(400, str(exc.errors))

    adapter_ctx = AdapterContext(
        tenant_id=access.agent.tenant_id,
        actor_type="agent",
        actor_id=access.agent.id,
        request=request,
    )
    comment = Comment(
        tenant_id=access.agent.tenant_id,
        ticket_id=ticket.id,
        author_type=AuthorType.AGENT,
        author_id=access.agent.id,
        body=await _adapted_comment_body(adapter_ctx, ticket, data.body),
        is_internal=data.is_internal == "on",
    )
    await comment.save()
    await adapter_registry.run_comment_post(adapter_ctx, ticket, comment)

    await log_ticket_activity(
        ticket.id,
        ActivityAction.COMMENT_ADDED,
        actor_id=access.agent.id,
        actor_role="agent",
    )
    await notify_mentions(
        data.body,
        ticket,
        actor_id=access.agent.id,
        tenant_id=access.agent.tenant_id,
    )

    if is_htmx(request):
        return render(
            request, "_partials/comment.html", comment=comment, agent=access.agent
        )
    return Response.redirect(f"/tickets/{ticket.id}")


@app.get("/tickets/{ticket_id:int}/timeline")
@guard(
    *REQUIRE_AGENT,
    Require.resource("access", resolver=_resolve_ticket_read, from_path="ticket_id"),
)
async def ticket_timeline(request, ticket_id: int):
    """Activity log for a ticket — JSON endpoint for HTMX."""
    access = request.guard.access
    activity = await ticket_history(access.ticket.id, limit=100)

    entries = []
    for a in activity:
        entries.append(
            {
                "id": a.id,
                "actor_role": a.actor_role,
                "actor_id": a.actor_id,
                "verb": a.verb,
                "detail": a.detail,
                "created_at": a.created_at.isoformat(),
            }
        )
    return Response.json({"timeline": entries})


# ---------------------------------------------------------------------------
# Customer portal routes
# ---------------------------------------------------------------------------


@app.get("/portal/")
@guard(*REQUIRE_CUSTOMER)
async def portal_dashboard(request):
    """Customer portal dashboard — own tickets summary."""
    customer = request.guard.customer
    qs = Ticket.objects.filter(customer_id=customer.id).order_by("-id")
    tickets, next_cursor, prev_cursor = await paginate(qs, request, page_size=20)
    states = await TicketStateConfig.objects.all()
    state_map = {s.id: s for s in states}

    return render(
        request,
        "portal_dashboard.html",
        tickets=tickets,
        state_map=state_map,
        customer=customer,
        next_cursor=next_cursor,
        prev_cursor=prev_cursor,
        **await tenant_branding(),
    )


@app.get("/portal/tickets/")
@guard(*REQUIRE_CUSTOMER)
async def portal_ticket_list(request):
    """Customer's own tickets only."""
    customer = request.guard.customer
    qs = Ticket.objects.filter(customer_id=customer.id).order_by("-id")
    tickets, next_cursor, prev_cursor = await paginate(qs, request, page_size=25)
    states = await TicketStateConfig.objects.all()
    state_map = {s.id: s for s in states}

    return render(
        request,
        "portal_ticket_list.html",
        tickets=tickets,
        state_map=state_map,
        next_cursor=next_cursor,
        prev_cursor=prev_cursor,
    )


@app.get("/portal/tickets/{ticket_id:int}")
@guard(
    *REQUIRE_CUSTOMER,
    Require.resource("ticket", resolver=_resolve_portal_ticket, from_path="ticket_id"),
)
async def portal_ticket_detail(request, ticket_id: int):
    """Ticket detail — own ticket, public comments only (internal hidden)."""
    ticket = request.guard.ticket

    # Only public comments
    comments = (
        await Comment.objects.filter(ticket_id=ticket.id, is_internal=False)
        .order_by("id")
        .limit(200)
        .all()
    )

    state = await TicketStateConfig.objects.filter(id=ticket.state_id).first()
    priority = await PriorityConfig.objects.filter(id=ticket.priority_id).first()

    is_locked = await ticket.has_status("moderation", "locked")

    return render(
        request,
        "portal_ticket_detail.html",
        ticket=ticket,
        comments=comments,
        state=state,
        priority=priority,
        is_locked=is_locked,
    )


@app.get("/portal/tickets/new")
@guard(*REQUIRE_CUSTOMER)
async def portal_ticket_create_form(request):
    """Customer ticket submission form."""
    types = (
        await TicketTypeConfig.objects.filter(is_active=True)
        .order_by("sort_order")
        .all()
    )
    return render(request, "portal_ticket_form.html", types=types)


@app.post("/portal/tickets/new")
@guard(*REQUIRE_CUSTOMER)
async def portal_ticket_create_handler(request):
    """Customer submits a new ticket."""
    customer = request.guard.customer

    try:
        data = await read_body(request, PortalTicketCreateSchema)
    except ValidationErrors as exc:
        return render(
            request,
            "portal_ticket_form.html",
            errors=[str(e) for e in exc.errors],
            status_code=400,
        )

    tenant_id = customer.tenant_id

    denied = await enforce_quota(
        request, "portal_ticket_form.html", check_ticket_quota, tenant_id
    )
    if denied is not None:
        return denied

    default_state = await TicketStateConfig.objects.filter(is_default=True).first()
    if not default_state:
        raise HTTPException(500, "No default state configured")

    # Validate type exists
    ticket_type = await TicketTypeConfig.objects.filter(id=data.ticket_type_id).first()
    if not ticket_type:
        raise HTTPException(400, "Invalid ticket type")

    # Use type's default priority or org default
    default_priority = await PriorityConfig.objects.filter(is_default=True).first()
    priority_id = ticket_type.default_priority_id or (
        default_priority.id if default_priority else 0
    )

    adapter_ctx = AdapterContext(
        tenant_id=tenant_id,
        actor_type="customer",
        actor_id=customer.id,
        request=request,
    )
    title, description = await _adapted_ticket_text(
        adapter_ctx, data.title, data.description
    )

    ticket_number = await next_ticket_number(tenant_id)

    ticket = Ticket(
        tenant_id=tenant_id,
        ticket_number=ticket_number,
        title=title,
        description=description,
        state_id=default_state.id,
        priority_id=priority_id,
        ticket_type_id=data.ticket_type_id,
        customer_id=customer.id,
        source=TicketSource.PORTAL,
    )
    await ticket.save()
    # Note: the CREATED activity event is recorded handled by post_save signal in signals.py
    await adapter_registry.run_ticket_create_post(adapter_ctx, ticket)

    return Response.redirect(f"/portal/tickets/{ticket.id}")


@app.post("/portal/tickets/{ticket_id:int}/comment")
@guard(
    *REQUIRE_CUSTOMER,
    Require.resource("ticket", resolver=_resolve_portal_ticket, from_path="ticket_id"),
)
async def portal_add_comment(request, ticket_id: int):
    """Customer adds a public comment (internal notes not allowed)."""
    ticket = request.guard.ticket
    customer = request.guard.customer

    if await ticket.has_status("moderation", "locked"):
        raise HTTPException(403, "This ticket is locked")

    try:
        data = await read_body(request, PortalCommentSchema)
    except ValidationErrors as exc:
        raise HTTPException(400, str(exc.errors))

    adapter_ctx = AdapterContext(
        tenant_id=customer.tenant_id,
        actor_type="customer",
        actor_id=customer.id,
        request=request,
    )
    comment = Comment(
        tenant_id=customer.tenant_id,
        ticket_id=ticket.id,
        author_type=AuthorType.CUSTOMER,
        author_id=customer.id,
        body=await _adapted_comment_body(adapter_ctx, ticket, data.body),
        is_internal=False,  # Customer comments are always public
    )
    await comment.save()
    await adapter_registry.run_comment_post(adapter_ctx, ticket, comment)

    await log_ticket_activity(
        ticket.id,
        ActivityAction.COMMENT_ADDED,
        actor_id=customer.id,
        actor_role="customer",
    )

    return Response.redirect(f"/portal/tickets/{ticket.id}")


@app.post("/portal/tickets/{ticket_id:int}/rate")
@guard(
    *REQUIRE_CUSTOMER,
    Require.resource("ticket", resolver=_resolve_portal_ticket, from_path="ticket_id"),
)
async def portal_rate_ticket(request, ticket_id: int):
    """Customer satisfaction rating (CSAT)."""
    ticket = request.guard.ticket
    customer = request.guard.customer

    try:
        data = await read_body(request, CSATRatingSchema)
    except ValidationErrors as exc:
        raise HTTPException(400, str(exc.errors))

    # Check if already rated
    existing = await SatisfactionRating.objects.filter(
        ticket_id=ticket.id, customer_id=customer.id
    ).first()
    if existing:
        # Update existing rating
        await SatisfactionRating.objects.filter(id=existing.id).update(
            score=data.score, comment=data.comment
        )
    else:
        await SatisfactionRating(
            tenant_id=customer.tenant_id,
            ticket_id=ticket.id,
            customer_id=customer.id,
            score=data.score,
            comment=data.comment,
        ).save()

    return Response.redirect(f"/portal/tickets/{ticket.id}")


# ---------------------------------------------------------------------------
# Management routes (admin-gated)
# ---------------------------------------------------------------------------


@app.get("/agents/")
@guard(*REQUIRE_ADMIN)
async def agent_list(request):
    """The organization's staff — every member holding an agent role.

    Every agent shown is an active member by construction: the roster reads
    role grants scoped to this organization and intersects them with active
    memberships, so there is no separate "is this one still with us" flag to
    keep in step.
    """
    agents = await staff_roster(request.guard.agent.tenant_id)
    return render(
        request,
        "agent_list.html",
        agents=agents,
        next_cursor="",
        prev_cursor="",
        agent_active={a.id: True for a in agents},
    )


@app.get("/agents/new")
@guard(*REQUIRE_ADMIN)
async def agent_create_form(request):
    return render(request, "agent_form.html")


@app.post("/agents/new")
@guard(*REQUIRE_ADMIN)
async def agent_create_handler(request):
    """Hire an agent: an account, a membership, the roles for their level.

    The membership and the role grants go through the organizations write
    authority, so this handler enforces no policy of its own — the seat cap,
    the membership shape and the role templates all bind here because they bind
    there.
    """
    try:
        data = await read_body(request, AgentCreateSchema)
    except ValidationErrors as exc:
        return render(
            request,
            "agent_form.html",
            errors=[str(e) for e in exc.errors],
            status_code=400,
        )

    tenant_id = request.guard.agent.tenant_id

    denied = await enforce_quota(
        request, "agent_form.html", check_agent_seat_quota, tenant_id
    )
    if denied is not None:
        return denied

    db = get_db()
    checker = PermissionChecker(db)
    org = await Organization.objects.filter(id=tenant_id).first()
    if org is None:
        raise HTTPException(404, "Organization not found")

    actor = request.user

    user = await User.objects.filter(username=data.email).first()
    if user is None:
        try:
            user = await checker.create_user(
                data.email, data.password, email=data.email
            )
        except PasswordValidationError as exc:
            return render(
                request, "agent_form.html", errors=list(exc.messages), status_code=400
            )
    elif (
        await Membership.objects.filter(user_id=user.id, org_id=tenant_id).first()
        is not None
    ):
        return render(
            request, "agent_form.html", errors=["Email already in use"], status_code=400
        )

    try:
        await orgs.add_member(
            actor, org, user, roles=ROLE_TEMPLATES[AgentRole(data.role)]
        )
    except OrgPolicyError as exc:
        return render(request, "agent_form.html", errors=[str(exc)], status_code=409)

    with org_context(tenant_id):
        await MemberProfile.objects.create(
            user_id=user.id, display_name=data.display_name
        )

    return Response.redirect("/agents/")


@app.get("/teams/")
@guard(*REQUIRE_AGENT)
async def team_list(request):
    """List teams."""
    teams = await Team.objects.filter(is_active=True).order_by("name").all()
    return render(request, "team_list.html", teams=teams)


@app.post("/teams/new")
@guard(*REQUIRE_ADMIN)
async def team_create_handler(request):
    """Create a new team. Admin only."""
    try:
        data = await read_body(request, TeamCreateSchema)
    except ValidationErrors as exc:
        raise HTTPException(400, str(exc.errors))

    tenant_id = request.guard.agent.tenant_id
    # A team's lead is one of this organization's agents, by the same check an
    # assignment makes.
    if data.lead_user_id:
        await staff_member_in(tenant_id, data.lead_user_id, "lead_user_id")

    team = Team(
        tenant_id=tenant_id,
        name=data.name,
        slug=data.slug,
        description=data.description,
        lead_user_id=data.lead_user_id,
    )
    await team.save()

    return Response.redirect("/teams/")


@app.get("/tags/")
@guard(*REQUIRE_AGENT)
async def tag_list(request):
    """List tags."""
    tags = await Tag.objects.order_by("name").all()
    return render(request, "tag_list.html", tags=tags)


@app.post("/tags/new")
@guard(*REQUIRE_TEAM_LEAD)
async def tag_create_handler(request):
    """Create a new tag. Team lead+ only."""
    try:
        data = await read_body(request, TagCreateSchema)
    except ValidationErrors as exc:
        raise HTTPException(400, str(exc.errors))

    tenant_id = request.guard.agent.tenant_id

    # Check uniqueness within tenant
    existing = await Tag.objects.filter(name=data.name).first()
    if existing:
        raise HTTPException(400, "Tag already exists")

    tag = Tag(
        tenant_id=tenant_id,
        name=data.name,
        color=data.color,
        description=data.description,
    )
    await tag.save()

    return Response.json(
        {"id": tag.id, "name": tag.name, "color": tag.color}, status=201
    )


# ---------------------------------------------------------------------------
# Search route
# ---------------------------------------------------------------------------


@app.get("/search/")
@guard(*REQUIRE_AGENT)
async def search_handler(request):
    """Full-text search — renders search page with results."""
    agent = request.guard.agent
    tenant_id = agent.tenant_id
    query = request.GET.get("q", "").strip()

    tickets: list[TicketHit] = []
    comments: list[CommentHit] = []

    if query:
        adapter_ctx = AdapterContext(
            tenant_id=tenant_id,
            actor_type="agent",
            actor_id=agent.id,
            request=request,
        )
        query = await adapter_registry.run_search_pre(adapter_ctx, query)
        tickets = await search_tickets(query, tenant_id)
        comments = await search_comments(query, tenant_id)
        tickets = await adapter_registry.run_search_post(adapter_ctx, query, tickets)

    return render(
        request, "search.html", query=query, tickets=tickets, comments=comments
    )


# ---------------------------------------------------------------------------
# Analytics routes
# ---------------------------------------------------------------------------


@app.get("/dashboard/")
@guard(*REQUIRE_AGENT)
async def analytics_dashboard(request):
    """Dashboard page: open tickets, avg resolution, SLA compliance."""
    agent = request.guard.agent
    tenant_id = agent.tenant_id

    db = get_db()
    row = await db.query_one(
        "SELECT "
        "  COUNT(*) FILTER (WHERE is_deleted = FALSE AND is_current = TRUE) AS total_tickets, "
        "  COUNT(*) FILTER (WHERE is_deleted = FALSE AND is_current = TRUE "
        "    AND state_id IN (SELECT id FROM ht_ticket_state_configs WHERE category = 'open' AND tenant_id = $1)) AS open_tickets, "
        "  COUNT(*) FILTER (WHERE is_deleted = FALSE AND is_current = TRUE AND assignee_id = 0) AS unassigned "
        "FROM ht_tickets WHERE tenant_id = $1",
        tenant_id,
    )

    sla_stats = await SLAInstance.objects.filter(tenant_id=tenant_id).aggregate(
        total_sla=Count("id"),
        breached=Count("id", filter_expr={"breached": True}),
    )
    total_sla = sla_stats.get("total_sla", 0) or 0
    breached = sla_stats.get("breached", 0) or 0
    sla_compliance = (
        round((1 - breached / total_sla) * 100, 1) if total_sla > 0 else 100.0
    )

    stats = {
        "total_tickets": row["total_tickets"] if row else 0,
        "open_tickets": row["open_tickets"] if row else 0,
        "unassigned": row["unassigned"] if row else 0,
        "sla_compliance_pct": sla_compliance,
        "sla_breached": breached,
    }

    return render(request, "dashboard.html", stats=stats, **await tenant_branding())


@app.get("/analytics/agents/")
@guard(*REQUIRE_AGENT)
async def analytics_agents(request):
    """Agent performance list.

    Who counts as an agent is the roster's answer — active membership plus an
    agent role grant — and the ticket counts are one grouped query keyed by the
    member's user id. The old query joined a per-service agent table to a state
    timeline to work out who was still employed; both of those are gone, and
    with them the chance of the page and the routes disagreeing about who is on
    staff.
    """
    tenant_id = request.guard.agent.tenant_id
    roster = await staff_roster(tenant_id)
    if not roster:
        return render(request, "_partials/agent_stats.html", agents=[])

    db = get_db()
    rows = await db.query(
        "SELECT t.assignee_id AS user_id, "
        "  COUNT(t.id) AS assigned_tickets, "
        "  COUNT(t.id) FILTER (WHERE t.state_id IN "
        "    (SELECT id FROM ht_ticket_state_configs "
        "      WHERE is_terminal = TRUE AND tenant_id = $1)) AS resolved "
        "FROM ht_tickets t "
        "WHERE t.tenant_id = $1 AND t.is_deleted = FALSE AND t.is_current = TRUE "
        "  AND t.assignee_id <> 0 "
        "GROUP BY t.assignee_id",
        tenant_id,
    )
    counts = {
        row["user_id"]: (row["assigned_tickets"], row["resolved"]) for row in rows
    }

    agents = []
    for member in roster:
        assigned, resolved = counts.get(member.id, (0, 0))
        agents.append(
            {
                "id": member.id,
                "display_name": member.display_name,
                "email": member.email,
                "assigned_tickets": assigned,
                "resolved": resolved,
            }
        )
    agents.sort(key=lambda a: a["assigned_tickets"], reverse=True)
    return render(request, "_partials/agent_stats.html", agents=agents)


@app.get("/analytics/teams/")
@guard(*REQUIRE_AGENT)
async def analytics_teams(request):
    """Team performance list."""
    agent = request.guard.agent
    all_teams = (
        await Team.objects.filter(
            tenant_id=agent.tenant_id,
            is_active=True,
        )
        .order_by("name")
        .all()
    )

    teams = []
    for tm in all_teams:
        queue_depth = await Ticket.objects.filter(
            team_id=tm.id,
            is_deleted=False,
            is_current=True,
        ).count()
        teams.append({"id": tm.id, "name": tm.name, "queue_depth": queue_depth})
    teams.sort(key=lambda t: t["queue_depth"], reverse=True)

    return render(request, "_partials/team_stats.html", teams=teams)


# ---------------------------------------------------------------------------
# Export route
# ---------------------------------------------------------------------------


@app.get("/tickets/export/")
@guard(*REQUIRE_AGENT)
async def ticket_export(request, export: TicketExportQuery):
    """Export tickets as CSV or JSON; any other format is refused by name."""
    agent = request.guard.agent

    if export.format == "json":
        data = await export_tickets_json(agent.tenant_id)
        return Response(
            body=data.encode(),
            content_type="application/json",
            headers={
                "Content-Disposition": content_disposition_attachment("tickets.json")
            },
        )

    data = await export_tickets_csv(agent.tenant_id)
    return Response(
        body=data.encode(),
        content_type="text/csv",
        headers={"Content-Disposition": content_disposition_attachment("tickets.csv")},
    )


# ---------------------------------------------------------------------------
# Org admin routes (admin-gated)
# ---------------------------------------------------------------------------


@app.get("/manage/settings/")
@guard(*REQUIRE_ADMIN)
async def org_settings_view(request):
    """Organization settings, with what the plan allows and what is used.

    The plan is the code-declared one the subscription names, so the numbers on
    this page and the numbers the routes enforce are the same numbers.
    """
    tenant_id = request.guard.agent.tenant_id
    settings = await OrgSettings.objects.first()
    ticket_count = await Ticket.objects.count()
    seats_used = await agent_count(tenant_id)
    plan = await current_plan(tenant_id, PLANS, db=get_db())

    return render(
        request,
        "org_settings.html",
        settings=settings,
        plan=plan_display(plan),
        usage={"tickets_total": ticket_count, "agents_active": seats_used},
    )


@app.get("/api/tickets")
@guard(Require.org_member(), Require.org_role(AGENT_ROLE))
async def api_tickets(request):
    """The organization's tickets, as JSON, for a machine caller.

    Guarded by organization requirements alone — no ``Require.authenticated`` —
    which is what makes it reachable by an organization-owned API key as well as
    by a signed-in agent: a key carries its own identity, its own organization
    and its creator's roles, so there is no session to demand. The agent role is
    still demanded, so a portal customer's session does not reach staff data
    merely by being a member.

    No organization filter appears in the query either: the rows are already
    scoped to whatever the resolver established, which for a key is the
    organization that key belongs to and nothing else.
    """
    tickets = await Ticket.objects.order_by("-id").limit(100).all()
    return {
        "org_id": require_org_id(),
        "via": request.user.via,
        "tickets": [
            {
                "id": t.id,
                "ticket_number": t.ticket_number,
                "title": t.title,
                "state_id": t.state_id,
                "assignee_id": t.assignee_id,
            }
            for t in tickets
        ],
    }


SCOPE_TICKETS_WRITE = "hyperticket.tickets.write"
"""What an organization key needs to open tickets through the API."""
INCIDENT_TYPE = "incident"


class TicketApiIn(ValidatedModel):
    """POST /api/tickets — a ticket another system opens about something of
    its own, named by ``external_ref`` (the create's idempotency key)."""

    title: str = VField(min_length=1, max_length=300, strip_whitespace=True)
    description: str = VField(default="", max_length=10000)
    external_ref: str = VField(
        min_length=1, max_length=EXTERNAL_REF_MAX, pattern=r"^[A-Za-z0-9._:/-]+\Z"
    )
    external_url: str = VField(default="", max_length=2000)
    ticket_type: str = VField(default=INCIDENT_TYPE, max_length=64)


def _api_ticket_json(ticket: Ticket, *, created: bool) -> JSONObject:
    return {
        "id": ticket.id,
        "ticket_number": ticket.ticket_number,
        "title": ticket.title,
        "external_ref": ticket.external_ref,
        "url": f"/tickets/{ticket.id}",
        "created": created,
    }


@app.post("/api/tickets")
@guard(
    Require.org_member(),
    Require.org_role(AGENT_ROLE),
    Require.org_scope(SCOPE_TICKETS_WRITE),
)
async def api_ticket_create(request, body: TicketApiIn):
    """Open a ticket for another system's ``external_ref`` (a pager's
    incident): 201 with it, or 200 with the ticket already opened for that
    reference — a retried create opens no second ticket. The caller (a
    member's key: its creator) is the customer of record; the ticket is of
    ``ticket_type`` (default ``incident``), at that type's default priority,
    in the default state; ``external_url`` is its back-link (http or https).
    429 past the plan's monthly allowance."""
    tenant_id = require_org_id()
    if request.user.id is None:
        raise HTTPException(403, "an organization's own key opens no ticket")
    if body.external_url and urlsplit(body.external_url).scheme not in (
        "http",
        "https",
    ):
        raise HTTPException(400, "external_url is an http or https URL")
    existing = await Ticket.objects.filter(external_ref=body.external_ref).first()
    if existing is not None:
        return Response.json(_api_ticket_json(existing, created=False))
    await check_ticket_quota(tenant_id)
    state_config = await TicketStateConfig.objects.filter(is_default=True).first()
    ticket_type = await TicketTypeConfig.objects.filter(
        slug=body.ticket_type, is_active=True
    ).first()
    if state_config is None:
        raise HTTPException(500, "No default state configured")
    if ticket_type is None:
        raise HTTPException(400, f"no ticket type {body.ticket_type!r}")
    priority = (
        await PriorityConfig.objects.filter(id=ticket_type.default_priority_id).first()
        if ticket_type.default_priority_id
        else None
    ) or await PriorityConfig.objects.filter(is_default=True).first()
    if priority is None:
        raise HTTPException(500, "No default priority configured")
    description = body.description
    if body.external_url:
        description = f"{description}\n\n{body.external_url}".strip()
    ticket = Ticket(
        tenant_id=tenant_id,
        ticket_number=await next_ticket_number(tenant_id),
        title=body.title,
        description=description,
        state_id=state_config.id,
        priority_id=priority.id,
        ticket_type_id=ticket_type.id,
        customer_id=request.user.id,
        source=TicketSource.API,
        external_ref=body.external_ref,
        external_url=body.external_url,
    )
    try:
        await ticket.save()
    except IntegrityError as exc:
        if not is_unique_violation(exc):
            raise
        # Two creates of one reference raced: the first one's is the ticket.
        raced = await Ticket.objects.filter(external_ref=body.external_ref).first()
        if raced is None:
            raise
        return Response.json(_api_ticket_json(raced, created=False))
    await record_ticket_created(tenant_id)
    return Response.json(_api_ticket_json(ticket, created=True), status=201)


@app.get("/plans/")
@guard(*REQUIRE_AGENT)
async def plan_page(request):
    """The current plan, every plan it could become, and what each costs.

    Prices are ``Decimal`` amounts from the rate card. No cents column exists
    anywhere in this service: a per-ticket overage of a third of a cent is a
    real price, and an integer-minor-units column cannot hold one.
    """
    tenant_id = request.guard.agent.tenant_id
    plan = await current_plan(tenant_id, PLANS, db=get_db())
    return Response.json(
        {
            "org_id": tenant_id,
            "plan": _jsonable(plan_display(plan)),
            "plans": [_jsonable(plan_display(PLANS.get(n))) for n in PLAN_ORDER],
            "seats_used": await agent_count(tenant_id),
        }
    )


@app.get("/billing/")
@guard(
    Require.authenticated(redirect_url="/auth/agent/login"),
    Require.org_permission(PERM_SUBSCRIPTION_VIEW),
)
async def billing_page(request):
    """This month's subscription bill: every plan line, prorated exactly.

    Read straight from the charge ledger, which the platform's recurring close
    writes (:mod:`services.hyperticket.billing`): after a plan change it holds
    the old plan's line, an ADJUSTMENT crediting the days it no longer holds,
    and the new plan's line for the days it does — each the plan's price
    accrued over exactly that part of the month. Amounts are exact decimal
    strings; nothing here rounds or recomputes them.

    Reading it takes ``subscription.view`` (the owner and the ``billing``
    role), not ``subscription.change``: an accountant reads the bill without
    being able to change the plan it bills.
    """
    org_id = require_org_id()
    month = recurring_extent(PLAN_PRICES, utc_now())
    if month is None:
        return Response.error(404, "no plan is priced")
    held = await billable_holdings(org_id, start=month.start, end=month.end)
    lines = (
        await ChargeRecord.objects.filter(
            account_id=org_account(org_id),
            meter=RECURRING_METER,
            period_start__gte=month.start,
            period_end__lte=month.end,
        )
        .order_by("id")
        .all()
    )
    return Response.json(
        {
            "org_id": org_id,
            "currency": PLAN_PRICES.currency,
            "month_start": month.start.isoformat(),
            "month_end": month.end.isoformat(),
            # What the lines are rated from: the paid periods this month.
            "periods": [
                {
                    "plan": holding.label,
                    "start": holding.start.isoformat(),
                    "end": None if holding.end is None else holding.end.isoformat(),
                }
                for holding in held
            ],
            "lines": [
                {
                    "plan": line.dimension,
                    "kind": line.kind.value,
                    "share": str(line.quantity),
                    "price": str(line.unit_price),
                    "amount": str(line.amount),
                    "period_start": line.period_start.isoformat(),
                    "period_end": line.period_end.isoformat(),
                }
                for line in lines
            ],
            "total": str(total(line.amount for line in lines)),
        }
    )


def _jsonable(plan: dict) -> dict:
    """One plan rendered for JSON: Decimal amounts as exact decimal strings.

    Strings rather than floats, because a float cannot carry a nanodollar rate
    without changing it — the whole reason prices are Decimal here.
    """
    out = dict(plan)
    out["price"] = None if plan["price"] is None else str(plan["price"])
    out["limits"] = [
        {
            **limit,
            "overage_price": (
                None if limit["overage_price"] is None else str(limit["overage_price"])
            ),
        }
        for limit in plan["limits"]
    ]
    return out


# ---------------------------------------------------------------------------
# File storage for attachments
# ---------------------------------------------------------------------------

_upload_storage = default_storage()

#: What an attachment may be. The table is the allowlist AND the type each
#: extension is stored and served as — never the uploader's declared type: a
#: part declared ``text/html`` (or an SVG), echoed back, is a page the browser
#: renders and runs on this origin in the downloading agent's session. The
#: policy also checks each binary type's signature, and serves every
#: attachment as a download that no browser may re-type.
ATTACHMENTS = UploadPolicy(
    types={
        "pdf": "application/pdf",
        "png": "image/png",
        "jpg": "image/jpeg",
        "jpeg": "image/jpeg",
        "gif": "image/gif",
        "txt": "text/plain; charset=utf-8",
        "csv": "text/csv; charset=utf-8",
        "doc": "application/msword",
        "docx": (
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        ),
        "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "zip": "application/zip",
    },
    max_file_bytes=10 * 1024 * 1024,
)


# ---------------------------------------------------------------------------
# Attachment routes
# ---------------------------------------------------------------------------


@app.get("/tickets/{ticket_id:int}/attachments/")
@guard(
    *REQUIRE_AGENT,
    Require.resource("access", resolver=_resolve_ticket_read, from_path="ticket_id"),
)
async def attachment_list(request, ticket_id: int):
    """List attachments on a ticket."""
    access = request.guard.access
    attachments = (
        await Attachment.objects.filter(ticket_id=access.ticket.id)
        .order_by("-id")
        .limit(100)
        .all()
    )
    return Response.json(
        {
            "attachments": [
                {
                    "id": a.id,
                    "filename": a.filename,
                    "content_type": a.content_type,
                    "size_bytes": a.size_bytes,
                    "created_at": str(a.created_at),
                }
                for a in attachments
            ]
        }
    )


@app.post("/tickets/{ticket_id:int}/attachments/")
@guard(
    *REQUIRE_AGENT,
    Require.resource("access", resolver=_resolve_ticket_read, from_path="ticket_id"),
)
@vary_on_htmx
async def attachment_upload(request, ticket_id: int):
    """Upload a file attachment to a ticket."""
    access = request.guard.access
    ticket = access.ticket

    uploaded_files = await request.files()
    uploaded = uploaded_files.get("file")
    if not uploaded or not uploaded.filename:
        raise HTTPException(400, "No file uploaded")

    # The cleaned name, the policy's type for its extension, the size bound
    # and the signature check; a refusal is the unified 400.
    accepted = ATTACHMENTS.accept(uploaded)
    original_name = accepted.name
    size = accepted.size

    # The plan's storage cap binds the upload that would cross it, before the
    # bytes are stored or counted.
    await check_storage_quota(access.agent.tenant_id, size)

    stored_name = await _upload_storage.save(original_name, accepted.data)

    attachment = Attachment(
        tenant_id=access.agent.tenant_id,
        ticket_id=ticket.id,
        filename=original_name,
        content_type=accepted.content_type,
        size_bytes=size,
        storage_path=stored_name,
        uploaded_by_type=AuthorType.AGENT,
        uploaded_by_id=access.agent.id,
    )
    await attachment.save()
    await record_attachment_bytes(access.agent.tenant_id, size)

    await log_ticket_activity(
        ticket.id,
        ActivityAction.UPDATED,
        actor_id=access.agent.id,
        actor_role="agent",
        detail={"attachment_added": original_name},
    )

    if is_htmx(request):
        # The name is the part's own ``filename=``: the template escapes it.
        return render(
            request,
            "_partials/attachment_uploaded.html",
            filename=original_name,
            size_kb=size // 1024,
        )
    return Response.redirect(f"/tickets/{ticket.id}")


@app.get("/tickets/{ticket_id:int}/attachments/{attachment_id:int}/download")
@guard(
    *REQUIRE_AGENT,
    Require.resource("access", resolver=_resolve_ticket_read, from_path="ticket_id"),
)
async def attachment_download(request, ticket_id: int, attachment_id: int):
    """Download an attachment."""
    stored = await Attachment.objects.filter(
        id=attachment_id, ticket_id=ticket_id
    ).first()
    if not stored:
        raise HTTPException(404, "Attachment not found")

    # Served as its stored type only when the policy issues it (a row written
    # otherwise is opaque bytes), always a download, never sniffed; the
    # Content-Disposition is built by serve_upload's RFC 6266 helper.
    return await serve_upload(
        _upload_storage,
        stored.storage_path,
        filename=stored.filename,
        content_type=stored.content_type,
        policy=ATTACHMENTS,
    )


# ---------------------------------------------------------------------------
# Ticket template routes
# ---------------------------------------------------------------------------


@app.get("/templates/")
@guard(*REQUIRE_AGENT)
async def template_list(request):
    """List available ticket templates."""
    templates = await TicketTemplate.objects.order_by("name").all()
    return render(request, "template_list.html", templates=templates)


@app.post("/tickets/{ticket_id:int}/apply-template")
@guard(
    *REQUIRE_AGENT,
    Require.resource("access", resolver=_resolve_ticket_update, from_path="ticket_id"),
)
async def apply_template_handler(request, ticket_id: int):
    """Apply a template's fields to a ticket."""
    access = request.guard.access
    ticket = access.ticket

    try:
        data = await read_body(request, ApplyTemplateSchema)
    except ValidationErrors as exc:
        raise HTTPException(400, str(exc.errors))

    template = await TicketTemplate.objects.filter(id=data.template_id).first()
    if not template:
        raise HTTPException(404, "Template not found")

    # Each id the template names is asked the question the routes ask, so a
    # template naming a row this organization does not have is refused by
    # field and id rather than written onto the ticket.
    updates = await template_fields(template)
    if updates:
        await Ticket.objects.filter(id=ticket.id).update(**updates)

    return Response.redirect(f"/tickets/{ticket.id}")


# ---------------------------------------------------------------------------
# Canned response routes
# ---------------------------------------------------------------------------


@app.get("/canned-responses/")
@guard(*REQUIRE_AGENT)
async def canned_response_list(request):
    """List canned responses."""
    responses = await CannedResponse.objects.order_by("title").all()
    return render(request, "canned_response_list.html", canned_responses=responses)


@app.post("/tickets/{ticket_id:int}/apply-canned/{canned_id:int}")
@guard(
    *REQUIRE_AGENT,
    Require.resource("access", resolver=_resolve_ticket_read, from_path="ticket_id"),
)
async def apply_canned_response(request, ticket_id: int, canned_id: int):
    """Apply a canned response as a comment on a ticket."""
    access = request.guard.access
    ticket = access.ticket

    canned = await CannedResponse.objects.filter(id=canned_id).first()
    if not canned:
        raise HTTPException(404, "Canned response not found")

    # Variable substitution
    people = await members_by_id(access.agent.tenant_id, {ticket.customer_id})
    customer = people[0] if people else None
    body = canned.body
    body = body.replace("{{ticket_number}}", ticket.ticket_number)
    body = body.replace(
        "{{customer_name}}", customer.display_name if customer else "Customer"
    )
    body = body.replace("{{agent_name}}", access.agent.display_name)

    adapter_ctx = AdapterContext(
        tenant_id=access.agent.tenant_id,
        actor_type="agent",
        actor_id=access.agent.id,
        request=request,
    )
    comment = Comment(
        tenant_id=access.agent.tenant_id,
        ticket_id=ticket.id,
        author_type=AuthorType.AGENT,
        author_id=access.agent.id,
        body=await _adapted_comment_body(adapter_ctx, ticket, body),
        body_html=canned.body_html or "",
    )
    await comment.save()
    await adapter_registry.run_comment_post(adapter_ctx, ticket, comment)

    await log_ticket_activity(
        ticket.id,
        ActivityAction.COMMENT_ADDED,
        actor_id=access.agent.id,
        actor_role="agent",
        detail={"canned_response_id": canned.id},
    )

    return Response.redirect(f"/tickets/{ticket.id}")


# ---------------------------------------------------------------------------
# Saved views routes
# ---------------------------------------------------------------------------


@app.get("/saved-views/")
@guard(*REQUIRE_AGENT)
async def saved_view_list(request):
    """List agent's saved views + shared views."""
    agent = request.guard.agent
    # Own views + shared (owner_user_id=0)
    views = (
        await SavedView.objects.filter(owner_user_id__in=[agent.id, 0])
        .order_by("name")
        .all()
    )
    return render(request, "saved_view_list.html", saved_views=views)


def _json_form_field(text: str, name: str) -> JSONValue:
    """The JSON document a form's text field spells, or a 400 naming it."""
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise HTTPException(400, f"{name} is not valid JSON: {exc}") from exc


class SavedViewCreateSchema(ValidatedModel):
    name: str = VField(min_length=1, max_length=100, strip_whitespace=True)
    # The filter as the form's text field carries it: a JSON object, parsed
    # into the view's document below.
    filter_criteria: str = VField(default="{}", max_length=5000)
    sort_order: str = VField(default="-created_at", max_length=100)
    is_shared: str = VField(default="")  # "on" = shared


@app.post("/saved-views/new")
@guard(*REQUIRE_AGENT)
async def saved_view_create(request):
    """Save current filter criteria as a named view."""
    agent = request.guard.agent

    try:
        data = await read_body(request, SavedViewCreateSchema)
    except ValidationErrors as exc:
        raise HTTPException(400, str(exc.errors))

    criteria = _json_form_field(data.filter_criteria, "filter_criteria")
    if not isinstance(criteria, dict):
        raise HTTPException(400, "filter_criteria must be a JSON object")

    view = SavedView(
        tenant_id=agent.tenant_id,
        name=data.name,
        owner_user_id=0 if data.is_shared == "on" else agent.id,
        filter_criteria=criteria,
        sort_order=data.sort_order,
    )
    await view.save()

    return Response.redirect("/saved-views/")


# ---------------------------------------------------------------------------
# Kanban board + ticket relations
# ---------------------------------------------------------------------------


@app.get("/board/")
@guard(*REQUIRE_AGENT)
async def kanban_board(request):
    """Kanban board — tickets grouped by state columns."""
    agent = request.guard.agent
    tenant_id = agent.tenant_id

    db = get_db()
    states = (
        await TicketStateConfig.objects.filter(is_active=True)
        .order_by("sort_order")
        .all()
    )
    state_ids = [s.id for s in states]

    # Single query for all tickets across all active states
    all_tickets = (
        await Ticket.objects.filter(
            state_id__in=state_ids,
        )
        .order_by("-id")
        .limit(500)
        .all()
    )

    # Group by state in Python (cap 50 per column)
    tickets_by_state: dict[int, list[object]] = {sid: [] for sid in state_ids}
    for t in all_tickets:
        bucket = tickets_by_state.get(t.state_id)
        if bucket is not None and len(bucket) < 50:
            bucket.append(t)

    columns: list[dict[str, object]] = []
    for state in states:
        bucket = tickets_by_state.get(state.id, [])
        columns.append(
            {
                "state": state,
                "tickets": bucket,
                "count": len(bucket),
            }
        )

    return render(request, "board.html", columns=columns)


class TicketRelationSchema(ValidatedModel):
    target_ticket_id: int = VField(ge=1, le=_TICKET_ID_MAX)
    relation_type: str = VField(
        default="related", pattern=r"^(related|blocks|blocked_by|duplicates)$"
    )


@app.post("/tickets/{ticket_id:int}/relate")
@guard(
    *REQUIRE_AGENT,
    Require.resource("access", resolver=_resolve_ticket_update, from_path="ticket_id"),
)
async def add_ticket_relation(request, ticket_id: int):
    """Add a relation between two tickets."""
    access = request.guard.access

    try:
        data = await read_body(request, TicketRelationSchema)
    except ValidationErrors as exc:
        raise HTTPException(400, str(exc.errors))

    target = await Ticket.objects.filter(id=data.target_ticket_id).first()
    if not target or target.tenant_id != access.agent.tenant_id:
        raise HTTPException(404, "Target ticket not found")

    await TicketRelation(
        tenant_id=access.agent.tenant_id,
        source_ticket_id=access.ticket.id,
        target_ticket_id=data.target_ticket_id,
        relation_type=RelationType(data.relation_type),
    ).save()

    return Response.redirect(f"/tickets/{access.ticket.id}")


# ---------------------------------------------------------------------------
# Bulk operations
# ---------------------------------------------------------------------------


class BulkUpdateSchema(ValidatedModel):
    ticket_ids: str = VField(min_length=1)  # comma-separated IDs
    action: str = VField(pattern=r"^(assign|change_priority|change_state|close)$")
    value: int = VField(default=0, ge=0)  # agent_id, priority_id, or state_id
    # Why the tickets move, for a state transition that requires a comment;
    # written onto each ticket as an internal comment, as the ticket page's
    # close writes its own.
    comment: str = VField(default="", max_length=5000, strip_whitespace=True)


@app.post("/tickets/bulk-update")
@guard(*REQUIRE_TEAM_LEAD)
async def bulk_update_handler(request):
    """Bulk update tickets — requires team_lead+."""
    agent = request.guard.agent

    try:
        data = await read_body(request, BulkUpdateSchema)
    except ValidationErrors as exc:
        raise HTTPException(400, str(exc.errors))

    ids = [
        int(x.strip()) for x in data.ticket_ids.split(",") if ascii_digits(x.strip())
    ]
    if not ids:
        raise HTTPException(400, "No valid ticket IDs")

    # Every named ticket is this organization's, or nothing is done: the
    # queryset is tenant-scoped, and a request that names a ticket it cannot
    # see is refused whole rather than carried out on the rest.
    tickets = await tickets_in_scope(ids)

    if data.action == "assign":
        # The same assignment the ticket page makes: the same check on the
        # assignee, the same activity record, the same notification.
        await assign(
            tickets, org_id=agent.tenant_id, actor_id=agent.id, assignee_id=data.value
        )
        return Response.redirect("/tickets/")

    roles = request_org_roles(request)
    if data.action == "change_priority":
        updates = {"priority_id": await priority_in(data.value)}
    elif data.action == "change_state":
        # A state move is a transition the organization allows, to this
        # agent, with the comment it requires — the ticket page's rule.
        to_state = await state_config_in(data.value)
        await check_transition(
            tickets,
            to_state,
            roles=roles,
            comment=data.comment,
            verb=f"move to {to_state.label}",
            requester_id=agent.id,
        )
        updates = {"state_id": to_state.id}
    else:  # close
        # The close the ticket page makes: refused whole, naming the tickets,
        # when any of them may not move to the terminal state from its own,
        # by this agent, with the comment and approval the move requires.
        updates = {
            "state_id": (
                await closing_state(
                    tickets, roles=roles, comment=data.comment, requester_id=agent.id
                )
            ).id
        }

    async with get_db().transaction():
        await Ticket.objects.filter(id__in=[t.id for t in tickets]).update(**updates)
        for ticket in tickets:
            if data.comment and "state_id" in updates:
                await Comment(
                    tenant_id=agent.tenant_id,
                    ticket_id=ticket.id,
                    author_type=AuthorType.AGENT,
                    author_id=agent.id,
                    body=data.comment,
                    is_internal=True,
                ).save()
            await log_ticket_activity(
                ticket.id,
                ActivityAction.UPDATED,
                actor_id=agent.id,
                actor_role="agent",
                detail={"bulk_action": data.action},
            )

    return Response.redirect("/tickets/")


# ---------------------------------------------------------------------------
# Approval workflow routes
# ---------------------------------------------------------------------------


class ApprovalRequestSchema(ValidatedModel):
    comment: str = VField(default="", max_length=2000, strip_whitespace=True)


class ApprovalDecisionSchema(ValidatedModel):
    # The approver's own word on the close, for a transition that requires a
    # comment the request did not carry.
    comment: str = VField(default="", max_length=5000, strip_whitespace=True)


@app.post("/tickets/{ticket_id:int}/request-approval")
@guard(
    *REQUIRE_AGENT,
    Require.resource("access", resolver=_resolve_ticket_read, from_path="ticket_id"),
)
async def request_approval(request, ticket_id: int):
    """Request approval to close a ticket; the approver's approve closes it."""
    access = request.guard.access

    try:
        data = await read_body(request, ApprovalRequestSchema)
    except ValidationErrors as exc:
        raise HTTPException(400, str(exc.errors))

    approval = Approval(
        tenant_id=access.agent.tenant_id,
        ticket_id=access.ticket.id,
        to_state_id=(await terminal_state()).id,
        requested_by_id=access.agent.id,
        comment=data.comment,
    )
    await approval.save()

    return Response.redirect(f"/tickets/{access.ticket.id}")


@app.get("/approvals/")
@guard(*REQUIRE_TEAM_LEAD)
async def approval_list(request):
    """Pending approvals for team lead+."""
    qs = Approval.objects.filter(
        state=ApprovalState.PENDING.value,
    ).order_by("-id")
    approvals, next_cursor, prev_cursor = await paginate(qs, request, page_size=25)

    # Batch fetch ticket numbers
    ticket_ids = [a.ticket_id for a in approvals]
    tickets = await Ticket.objects.filter(id__in=ticket_ids).all() if ticket_ids else []
    ticket_map = {t.id: t for t in tickets}
    # The move each approval signs off on, by the state it moves to.
    state_ids = sorted({a.to_state_id for a in approvals})
    states = (
        await TicketStateConfig.objects.filter(id__in=state_ids).all()
        if state_ids
        else []
    )
    state_map = {s.id: s for s in states}

    return render(
        request,
        "approval_list.html",
        approvals=approvals,
        ticket_map=ticket_map,
        state_map=state_map,
        next_cursor=next_cursor,
        prev_cursor=prev_cursor,
    )


@app.post("/approvals/{approval_id:int}/approve")
@guard(*REQUIRE_TEAM_LEAD)
async def approve_handler(request, approval_id: int):
    """Approve a pending approval: the approver carries out the move it asked for.

    The move is the approver's, so it is the move every route makes
    (``check_transition``): refused — and the approval left pending — unless
    the organization allows the move from the ticket's state to the approval's
    state, by the approver's roles, with the comment it requires (the
    approver's, else the one the request was made with). This approval,
    decided in the same transaction, is the sign-off a transition that
    requires approval asks for. The decision and the move commit together, so
    an approval is never approved with its ticket left where it was.
    """
    agent = request.guard.agent
    approval = await Approval.objects.filter(id=approval_id).first()
    # The row reads back as the enum, so it is compared with the enum: a
    # comparison with the string value is never equal, and every approval
    # would read as already decided.
    if not approval or approval.state is not ApprovalState.PENDING:
        raise HTTPException(404, "Approval not found or already decided")

    try:
        data = await read_body(request, ApprovalDecisionSchema)
    except ValidationErrors as exc:
        raise HTTPException(400, str(exc.errors))

    ticket = await Ticket.objects.filter(id=approval.ticket_id).first()
    if ticket is None or ticket.is_deleted:
        raise HTTPException(404, "Ticket not found")
    to_state = await state_config_in(approval.to_state_id)
    comment = data.comment or approval.comment

    async with get_db().transaction():
        # Conditional on the approval still pending: of two approvers deciding
        # at once, one decides and the other is told it is already decided.
        decided = await Approval.objects.filter(
            id=approval.id, state=ApprovalState.PENDING.value
        ).update(
            state=ApprovalState.APPROVED.value,
            approver_id=agent.id,
            decided_at=utc_now(),
        )
        if decided != 1:
            raise HTTPException(404, "Approval not found or already decided")
        approval.state = ApprovalState.APPROVED
        # A refusal here rolls the decision back with it.
        await check_transition(
            [ticket],
            to_state,
            roles=request_org_roles(request),
            comment=comment,
            verb="close" if to_state.is_terminal else f"move to {to_state.label}",
            approval=approval,
        )
        await write_state_move(
            ticket,
            to_state,
            tenant_id=agent.tenant_id,
            actor_id=agent.id,
            comment=comment,
            comment_author_id=agent.id if data.comment else approval.requested_by_id,
            detail={"approval_id": approval.id},
        )

    return Response.redirect("/approvals/")


@app.post("/approvals/{approval_id:int}/reject")
@guard(*REQUIRE_TEAM_LEAD)
async def reject_handler(request, approval_id: int):
    """Reject a pending approval."""
    agent = request.guard.agent
    approval = await Approval.objects.filter(id=approval_id).first()
    # The row reads back as the enum, so it is compared with the enum: a
    # comparison with the string value is never equal, and every approval
    # would read as already decided.
    if not approval or approval.state is not ApprovalState.PENDING:
        raise HTTPException(404, "Approval not found or already decided")

    await Approval.objects.filter(id=approval.id).update(
        state=ApprovalState.REJECTED.value,
        approver_id=agent.id,
    )

    return Response.redirect("/approvals/")


# ---------------------------------------------------------------------------
# API key management
# ---------------------------------------------------------------------------


@app.get("/manage/api-keys/")
@guard(*REQUIRE_ADMIN)
async def api_key_list(request):
    """The organization's API keys, by prefix.

    Keys are minted here and actually VERIFIED on every request: the
    ``OrgAPIKeyAuth`` middleware ``install_organizations`` put in front of the
    tenant resolver turns a presented key into the request's principal, and the
    resolver scopes the request to the key's organization. A key that is
    forged, revoked, expired, or belongs to a deactivated organization is
    refused before any handler runs, and a key created by somebody who has
    since left the organization is revoked with their membership.
    """
    keys = await orgs.list_api_keys(
        request.user, request.guard.agent.tenant_id, include_revoked=True
    )
    return render(
        request,
        "api_key_list.html",
        api_keys=[
            {
                "kid": key.get_external_id(),
                "name": key.name,
                "prefix": key.key_prefix,
                "is_active": key.is_active,
                "created_at": key.created_at,
            }
            for key in reversed(keys.items)
        ],
    )


class APIKeyCreateSchema(ValidatedModel):
    name: str = VField(min_length=1, max_length=100, strip_whitespace=True)


@app.post("/manage/api-keys/new")
@guard(*REQUIRE_ADMIN)
async def api_key_create(request):
    """Generate a new API key. Shows full key ONCE."""
    agent = request.guard.agent

    try:
        data = await read_body(request, APIKeyCreateSchema)
    except ValidationErrors as exc:
        raise HTTPException(400, str(exc.errors))

    # Minted by the organization write authority, as the signed-in admin: it
    # checks they may create keys here, records which member minted the key
    # (what lets the layer cut it when that member leaves) and audits it.
    _key, raw_key = await orgs.create_api_key(
        request.user, agent.tenant_id, name=data.name, scopes="*"
    )

    # Show the full key ONCE
    return render(request, "api_key_created.html", new_key=raw_key, key_name=data.name)


@app.post("/manage/api-keys/{kid}/revoke")
@guard(*REQUIRE_ADMIN)
async def api_key_revoke(request, kid: str):
    """Revoke an API key belonging to THIS organization, named by its public id.

    Through the organization write authority: the key is matched by id AND
    organization (another organization's key is not found), the revocation is
    audited, and the verification the key middleware cached for it is dropped
    when it commits — a bare update would leave the key working for up to one
    cache TTL, a revoked key that still opens the door.
    """
    try:
        key_id = OrgAPIKey.decode_external_id(kid)
    except ValueError:
        raise HTTPException(404, "API key not found") from None
    revoked = await orgs.revoke_api_key(
        request.user, request.guard.agent.tenant_id, key_id
    )
    if revoked is None:
        raise HTTPException(404, "API key not found")
    return Response.redirect("/manage/api-keys/")


# ---------------------------------------------------------------------------
# Tag management on tickets
# ---------------------------------------------------------------------------


@app.post("/tickets/{ticket_id:int}/tags/add")
@guard(
    *REQUIRE_AGENT,
    Require.resource("access", resolver=_resolve_ticket_update, from_path="ticket_id"),
)
async def add_tag_to_ticket(request, ticket_id: int):
    """Add a tag to a ticket."""
    access = request.guard.access

    try:
        data = await read_body(request, TagApplySchema)
    except ValidationErrors as exc:
        raise HTTPException(400, str(exc.errors))

    tag = await Tag.objects.filter(id=data.tag_id).first()
    if not tag:
        raise HTTPException(404, "Tag not found")

    existing = await TicketTag.objects.filter(
        ticket_id=access.ticket.id, tag_id=tag.id
    ).first()
    if not existing:
        await TicketTag(
            tenant_id=access.agent.tenant_id,
            ticket_id=access.ticket.id,
            tag_id=tag.id,
        ).save()

    await log_ticket_activity(
        access.ticket.id,
        ActivityAction.TAG_ADDED,
        actor_id=access.agent.id,
        actor_role="agent",
        detail={"tag_id": tag.id, "tag_name": tag.name},
    )

    return Response.redirect(f"/tickets/{access.ticket.id}")


@app.post("/tickets/{ticket_id:int}/tags/{tag_id:int}/remove")
@guard(
    *REQUIRE_AGENT,
    Require.resource("access", resolver=_resolve_ticket_update, from_path="ticket_id"),
)
async def remove_tag_from_ticket(request, ticket_id: int, tag_id: int):
    """Remove a tag from a ticket."""
    access = request.guard.access

    await TicketTag.objects.filter(
        ticket_id=access.ticket.id,
        tag_id=tag_id,
    ).delete()

    await log_ticket_activity(
        access.ticket.id,
        ActivityAction.TAG_REMOVED,
        actor_id=access.agent.id,
        actor_role="agent",
        detail={"tag_id": tag_id},
    )

    return Response.redirect(f"/tickets/{access.ticket.id}")


# ---------------------------------------------------------------------------
# Volume trends
# ---------------------------------------------------------------------------


@app.get("/analytics/volume/")
@guard(*REQUIRE_AGENT)
async def volume_trends(request):
    """Ticket creation volume by day — HTMX partial for dashboard."""
    agent = request.guard.agent
    db = get_db()

    rows = await db.query(
        "SELECT DATE(created_at) AS day, COUNT(*) AS count "
        "FROM ht_tickets "
        "WHERE tenant_id = $1 AND is_deleted = FALSE AND is_current = TRUE "
        "GROUP BY DATE(created_at) "
        "ORDER BY day DESC LIMIT 30",
        agent.tenant_id,
    )

    days = [{"day": str(r["day"]), "count": r["count"]} for r in rows]
    return render(request, "_partials/volume_trends.html", days=days)


# ---------------------------------------------------------------------------
# Custom fields schema management
# ---------------------------------------------------------------------------


class CustomFieldsSchema(ValidatedModel):
    # The schema as the editor's textarea carries it: a JSON array of field
    # objects, parsed into the organization's document below.
    schema_json: str = VField(default="[]", max_length=10000, strip_whitespace=True)


@app.get("/manage/custom-fields/")
@guard(*REQUIRE_ADMIN)
async def custom_fields_view(request):
    """View and edit custom field schema."""
    settings = await OrgSettings.objects.first()
    fields = settings.custom_fields_schema if settings else []
    return render(request, "custom_fields.html", custom_fields=fields)


@app.post("/manage/custom-fields/")
@guard(*REQUIRE_ADMIN)
async def custom_fields_update(request):
    """Update custom fields schema."""
    try:
        data = await read_body(request, CustomFieldsSchema)
    except ValidationErrors as exc:
        raise HTTPException(400, str(exc.errors))

    parsed = _json_form_field(data.schema_json, "schema_json")
    if not isinstance(parsed, list) or not all(
        isinstance(field, dict) for field in parsed
    ):
        raise HTTPException(400, "Schema must be a JSON array of field objects")

    # How many custom fields a helpdesk may define is a plan cap, checked the
    # same way every non-metered cap is: the registry holds the number, the
    # caller supplies the current value.
    tenant_id = request.guard.agent.tenant_id
    allowed, _remaining, enforcement = await check_limit(
        tenant_id, "custom_fields_count", len(parsed), PLANS, db=get_db()
    )
    if not allowed:
        raise HTTPException(
            409,
            f"The plan allows fewer custom fields than this schema defines "
            f"({enforcement.value}). Upgrade the plan to add more.",
        )

    settings = await OrgSettings.objects.first()
    if settings:
        await OrgSettings.objects.filter(id=settings.id).update(
            custom_fields_schema=parsed
        )
    return Response.redirect("/manage/custom-fields/")
