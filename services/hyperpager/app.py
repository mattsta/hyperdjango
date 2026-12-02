"""
HyperPager — on-call schedules, incidents, escalation and notification.

The whole cycle an on-call platform owns, on the platform's own pieces:

    schedule → who is on call at an instant → an event arrives → an alert →
    an incident → an escalation run with deadlines → notifications →
    acknowledge / snooze / resolve → automation hooks → resolution criteria

Every organization is a tenant (``hyperdjango.orgs``): its schedules, services,
escalation policies and incidents are rows scoped to it, its members carry
per-organization roles, its monitoring systems authenticate with
organization-owned keys, and its plan decides the rate tier ingest runs under.
People are platform accounts; nothing here keeps a user table.

This module is the service's skeleton: the application, the organizations
layer, accounts, the pages and the operator surfaces (health, docs, admin).
The domain arrives in the packages beside it, row by row of the plan.

Run (setup + seed + serve on the registry's port, with its companion):
    uv run hyper service run hyperpager
"""

from pathlib import Path

from hyperdjango import HyperApp, Response
from hyperdjango.admin import HyperAdmin
from hyperdjango.auth.db_sessions import DatabaseLoginLockout, DatabaseSessionStore
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.auth.signin import AccountTemplates, mount_account_routes
from hyperdjango.channels import PgChannelLayer
from hyperdjango.conf import DEFAULTS, get_setting
from hyperdjango.context_processors import RenderContext
from hyperdjango.database import get_db
from hyperdjango.deadlines import DeadlineSweeper
from hyperdjango.guard import Require, guard
from hyperdjango.idempotency import IdempotencyMiddleware
from hyperdjango.idempotency.database import DatabaseIdempotencyBackend
from hyperdjango.jobs.queue import JobQueue
from hyperdjango.messaging import (
    INBOUND_PREFIX,
    RECEIPT_PREFIX,
    install_messaging,
    mount_receipt_routes,
)
from hyperdjango.metering import MeterEngine
from hyperdjango.notifications import install_notifications
from hyperdjango.openapi import mount_docs
from hyperdjango.orgs import (
    HTTP_REQUESTS_METER,
    Enforcement,
    Limit,
    Organization,
    OrgPolicy,
    OrgShape,
    Plan,
    PlanRegistry,
    current_org,
    current_plan,
    install_organizations,
    request_org_roles,
)
from hyperdjango.orgs.keys import OrgAPIKey
from hyperdjango.orgs.resource_keys import ResourceKeyAuth
from hyperdjango.ratelimit import RateLimit, TieredRateLimitMiddleware, org_key
from hyperdjango.security import SecurityLog, set_security_log
from hyperdjango.services_runner import app_database_url
from hyperdjango.telemetry import configure_from_settings
from hyperdjango.types import JSONObject
from hyperdjango.web_stack import WebProfile, use_web_stack
from services.hyperpager import (
    chat,
    feed,
    hooks,
    observability,
    runbooks,
    status,
    ticketing,
)
from services.hyperpager import (
    models as _models,  # noqa: F401 — the tables `hyper setup` creates
)
from services.hyperpager import (
    purge as _purge,  # noqa: F401 — connects the org purge receiver
)
from services.hyperpager.admin_models import register_hyperpager_models
from services.hyperpager.analytics import install_analytics_routes
from services.hyperpager.catalog_api import install_catalog_routes
from services.hyperpager.chat_api import install_chat_routes
from services.hyperpager.checks import (
    DOCTOR_CATEGORY,
    alert_history,
    ingest_payload_refusals,
    ingest_rejections,
    ingest_to_page_slo,
    rule_channels,
    stuck_escalations,
    stuck_pages,
    undelivered_pages,
)
from services.hyperpager.config import load_hyperpager_config
from services.hyperpager.coverage_checks import (
    coverage_check,
    unreachable_people_check,
    zone_database_check,
)
from services.hyperpager.dashboard import StreamAdmission, install_dashboard_routes
from services.hyperpager.entitlements import ANALYTICS, AUTOMATION
from services.hyperpager.escalation_api import install_escalation_routes
from services.hyperpager.events import INGEST
from services.hyperpager.grouping_api import install_grouping_routes
from services.hyperpager.heartbeats_api import install_heartbeat_routes
from services.hyperpager.hooks_api import install_webhook_routes
from services.hyperpager.incident_page import install_incident_page
from services.hyperpager.incidents_api import install_incident_routes
from services.hyperpager.ingest_refusals import record_refusals
from services.hyperpager.integration_api import install_integration_routes
from services.hyperpager.links_api import install_link_routes
from services.hyperpager.maintenance import declare_schedules
from services.hyperpager.maintenance_api import install_maintenance_routes
from services.hyperpager.models.events import IntegrationKey
from services.hyperpager.oncall_page import install_oncall_pages
from services.hyperpager.paging_api import install_paging_routes
from services.hyperpager.policy_pages import install_policy_pages
from services.hyperpager.postmortem import install_postmortem_routes
from services.hyperpager.replies import install_reply_handling
from services.hyperpager.rostering.api import install_roster_routes
from services.hyperpager.rules_api import install_rule_routes
from services.hyperpager.runbooks_api import install_runbook_routes
from services.hyperpager.schedule_api import install_schedule_routes
from services.hyperpager.schedule_pages import install_schedule_pages
from services.hyperpager.service_pages import install_service_pages
from services.hyperpager.status_api import install_status_routes
from services.hyperpager.ticketing_api import install_ticketing_routes

_APP_DIR = Path(__file__).resolve().parent

CONFIG = load_hyperpager_config()

DEFAULTS["DATABASE_URL"] = app_database_url("hyperpager")

# ── Organizations ────────────────────────────────────────────────────────────
# Workspaces: open signup, a personal organization per account, membership in
# as many organizations as the person is on call for, switching between them.
# A responder on two teams in two companies is an ordinary case, not an edge.

POLICY = OrgPolicy.preset(OrgShape.WORKSPACES)

# Declared in code and never stored: a subscription period only names one of
# these. The team plan's entitlements are checked where they are used
# (`entitlements`): analytics, and changing the automation that fires on an
# incident's moves (webhooks, runbook actions, chat channels); the free plan
# has neither. The metered limit counts the organization's authenticated requests —
# sessions acting in it and its organization keys (`orgs.metering.resolve_account`;
# an anonymous request is not metered). It WARNs rather than rejects: a pager
# that refuses its own users past a quota fails exactly when it is needed.
PLANS = PlanRegistry()
PLANS.register(
    Plan(
        name="free",
        seats=5,
        entitlements=frozenset(),
        limits=(
            Limit(
                "http_requests",
                100_000,
                enforcement=Enforcement.WARN,
                meter=HTTP_REQUESTS_METER,
                dimension="requests",
            ),
        ),
        rate_tier="free",
        rate_limit=RateLimit(CONFIG.rate_limit_free, CONFIG.rate_limit_window_seconds),
    ),
    default=True,
)
PLANS.register(
    Plan(
        name="team",
        seats=0,
        entitlements=frozenset({AUTOMATION, ANALYTICS}),
        limits=(
            Limit(
                "http_requests",
                10_000_000,
                enforcement=Enforcement.WARN,
                meter=HTTP_REQUESTS_METER,
                dimension="requests",
            ),
        ),
        rate_tier="team",
        rate_limit=RateLimit(CONFIG.rate_limit_team, CONFIG.rate_limit_window_seconds),
    )
)

# ── Application ──────────────────────────────────────────────────────────────

app = HyperApp(
    title="HyperPager",
    database=get_setting("DATABASE_URL"),
    templates=str(_APP_DIR / "templates"),
    static=str(_APP_DIR / "static"),
    site_config=CONFIG,
    debug=get_setting("DEBUG"),
)

# A session cookie is ambient, so a cookie-carrying write under /api/ is
# CSRF-checked like a form post. A caller presenting an organization key
# (Authorization: Bearer or X-API-Key) and no session cookie passes the CSRF
# middleware's key-only rule.
#
# Event ingest (/v2) authenticates with a service's integration key instead —
# the routing_key of an Events v2 body, Alertmanager's Basic password, or
# X-Routing-Key — read by ResourceKeyAuth before the organization layer, so
# the request acts in the key's organization (metered, plan-tiered). Its
# route admits ONLY such a key (resource_key), never a session, so it takes
# no ambient authority and is exempt from the CSRF double-submit.
#
# Sessions and the login lockout live in the shared database, not in each
# process's memory: HyperPager runs as several replicas behind a load balancer
# with no stickiness (OPERATIONS.md), so a dashboard signed in through one
# replica is served by every other, a sign-out or an authorization change ends
# the session everywhere, and the replicas together allow one lockout's worth
# of guesses (the doctor's config/process_local_authorities stays clean).
auth = SessionAuth.from_settings(
    store=DatabaseSessionStore(max_age=get_setting("SESSION_COOKIE_AGE_SECONDS")),
    login_lockout=DatabaseLoginLockout(),
)
use_web_stack(
    app,
    WebProfile.BROWSER,
    session=auth,
    identities=(ResourceKeyAuth(model=IntegrationKey, transport=INGEST),),
    # The channel providers' inbound callbacks (row H2) carry no session
    # either: the provider's signature, checked by the channel, is their
    # credential.
    csrf_exempt_prefixes=frozenset((*INGEST.prefixes, INBOUND_PREFIX, RECEIPT_PREFIX)),
)

admin = HyperAdmin(app, prefix="/admin", title="HyperPager Admin")
# Every HyperPager table, read-only (row D9): each has one writer.
register_hyperpager_models(admin)

_engine = MeterEngine(app.db)

orgs = install_organizations(
    app,
    policy=POLICY,
    plans=PLANS,
    api_key_model=OrgAPIKey,
    meter_engine=_engine,
    admin=admin,
    routes_prefix="/api",
)

# After the installation, so it reads the organization the resolver established
# and the plan that organization is on. The plan grants its budget to the
# organization, so the bucket is the organization (`org_key`), not each caller
# in it. The default backend counts per process; a budget shared across
# replicas is decided with storm protection (plan row B14).
app.use(TieredRateLimitMiddleware.from_plans(PLANS, key_func=org_key))

# Idempotency-Key on unsafe requests, shared by every replica (the database
# backend): a monitoring system retrying an event with the same key gets the
# first answer back, and the event is recorded once. Scoped per caller — a
# replay of one integration key never answers another's.
app.use(IdempotencyMiddleware(backend=DatabaseIdempotencyBackend()))

# An ingest answer that refuses what a source sent is counted and noted on its
# key (row C33): a source whose payload stopped mapping is visible.
app.use(record_refusals)

mount_account_routes(
    app,
    auth=auth,
    templates=AccountTemplates(login="login.html", register="register.html"),
    json=True,
    prefix="",
)


def _render(request, template: str, ctx: RenderContext, status: int = 200) -> Response:
    """Render a page for this request: the platform's context processors (the
    user, the CSRF token the forms echo, flash messages) under the handler's
    own context."""
    return app.render(template, ctx, status, request=request)


# ── Pages ────────────────────────────────────────────────────────────────────


@app.get("/")
@guard(Require.authenticated(redirect_url="/login"), Require.session())
async def dashboard(request):
    """The organization's on-call overview.

    Every account is given a personal organization under the workspaces shape,
    but an account can leave every organization it belonged to; that state is
    a page saying so, not an error.
    """
    org = current_org()
    if org is None:
        return _render(request, "dashboard.html", {"org": None, "orgs": []})
    record = await Organization.objects.filter(id=org.tenant_id).first()
    plan = await current_plan(org.tenant_id, PLANS)
    return _render(
        request,
        "dashboard.html",
        {
            "org": record,
            "orgs": list(request.user.orgs),
            "roles": sorted(request_org_roles(request)),
            "plan": plan,
        },
    )


# ── JSON ─────────────────────────────────────────────────────────────────────


@app.get("/api/me")
@guard(Require.org_member())
async def api_me(request):
    """Who this request is, the organization it acts in, and that
    organization's plan — for a session caller and an API key alike."""
    user = request.user
    org = current_org()
    plan = await current_plan(org.tenant_id, PLANS)
    body: JSONObject = {
        "id": user.id,
        "username": user.username,
        "org_id": org.tenant_id,
        "org_roles": sorted(request_org_roles(request)),
        "plan": plan.name,
    }
    return Response.json(body)


# Schedules: define, publish, and ask who is on call (`schedule_api`). After the
# organizations installation, so its guards read the organization the resolver
# established, and its writer checks membership through the installed service.
install_schedule_routes(app, orgs)
# The rotation generator (row E4): a roster that keeps the rules, or why none.
install_roster_routes(app, orgs)

# Escalation policies and who a service pages (`escalation_api`).
install_escalation_routes(app, orgs)

# Event ingest and integration keys (`integration_api`), incidents
# (`incidents_api`).
install_integration_routes(app)
# Services, teams and team members: a new organization builds its catalog.
install_catalog_routes(app)
install_incident_routes(app)
install_paging_routes(app)

# Routing rule sets per scope: drafts, checks, publishes, versions (`rules_api`).
install_rule_routes(app)

# The organization's outbound webhook endpoints (`hooks_api`).
install_webhook_routes(app)
install_heartbeat_routes(app)
install_maintenance_routes(app)
install_grouping_routes(app)
install_runbook_routes(app)
install_chat_routes(app)
install_ticketing_routes(app)
install_status_routes(app)

# The one-time acknowledge / resolve links a page's message carries.
install_link_routes(app)
# Replies to a page, through a channel that takes them: ack / resolve (H2).
install_reply_handling(app)
# The providers' delivery receipts, beside the replies: a page message's
# SENT -> DELIVERED / FAILED.
mount_receipt_routes(app)

# The incident dashboard (row D1): filters, bulk actions, live over SSE. Its
# hints travel on the channel layer below — PostgreSQL LISTEN/NOTIFY, so a
# move on any replica refreshes the dashboards on every replica.
install_dashboard_routes(
    app,
    _render,
    auth,
    StreamAdmission(
        per_person=CONFIG.dashboard_streams_per_person,
        worker_reserve=CONFIG.dashboard_stream_worker_reserve,
        reauthorize_seconds=float(CONFIG.dashboard_reauthorize_seconds),
    ),
)
# One incident's page (row D2): actions, timeline, responders, alerts.
install_incident_page(app, _render, orgs)
# An incident's postmortem (row D12): drafted from its timeline, edited, exported.
install_postmortem_routes(app, _render)
# Who is on call now and next, and a person's own shifts (row D4).
install_oncall_pages(app, _render)
# The schedule editor (row D3): layers previewed by the exact checker before saving.
install_schedule_pages(app, _render, orgs)
# The escalation policy editor (row D6): each level's reach shown.
install_policy_pages(app, _render, orgs)
# Integration setup (row D7): URLs, keys, a test event, the last received.
install_service_pages(app, _render)
# Incident analytics (row E7): MTTA/MTTR with intervals, noise, flapping.
install_analytics_routes(app, _render)
_live_layer = PgChannelLayer(database_url=get_setting("DATABASE_URL"))
# Connected with the server, released at its shutdown, and its readiness the
# platform's `channel_layer` (§5 rule 4, "channel listener listening"): a
# dashboard on this replica sees another replica's incident moves only while
# the layer's LISTEN is live, so a dropped listener reads as not ready.
_live_layer.install(app)

# The inbox a page's in-app leg lands in (`paging.PAGE_KIND`): GET /notifications.
install_notifications(app)

#: Deadlines (`hyperdjango.deadlines`): every instant something must happen —
#: an escalation step, an acknowledgement timeout — is a row of the ledger,
#: claimed and fired once across every process by this sweeper.
_deadlines = DeadlineSweeper(app.db)

#: Messages (`hyperdjango.messaging`): every page's email, text or call is a
#: delivery sent at least once by this job queue, in PostgreSQL; its workers
#: start with the app (readiness under the queue's name).
_messages = JobQueue(app.db, name="hyperpager.messages")
_messages.install(app)
install_messaging(_messages)

#: The recurring work (`maintenance`): the retention sweep of settled events,
#: a schedule on this job queue fired once per tick across every process
#: (readiness under the queue's name and its halves,
#: ``hyperpager.maintenance.workers`` / ``.housekeeping``). Stopped by the
#: platform's shutdown sequence (hyperdjango.tasks.shutdown_tasks).
_maintenance_queue = JobQueue(app.db, name="hyperpager.maintenance", workers=1)
declare_schedules(_maintenance_queue)
_maintenance_queue.install(app)

#: Outbound effects of every transition on the bus, each written in the
#: transition's transaction and sent at least once by this queue: a signed
#: webhook to each of the organization's endpoints that wants it (`hooks`)
#: a change record to the HyperManager hub when one is configured (`feed`),
#: each runbook action's call (`runbooks`) and each chat channel's post (`chat`).
#: A job queue: its workers start with the app (readiness under the queue's
#: name), and run the monitor's sweeps that recover a lost process's jobs.
_outbound = JobQueue(app.db, name="hyperpager.outbound")
_outbound.install(app)
hooks.install(_outbound)
# Runbook actions (`runbooks`): calls to an operator's URL on incident moves.
runbooks.install(_outbound)
# Chat channels (`chat`): Slack and Teams posts on incident moves.
chat.install(_outbound)
# Ticketing (`ticketing`): a HyperTicket ticket opened for an incident.
ticketing.install(_outbound)
# Status pages (`status`): a component's change appended with the move.
status.install()
feed.install(
    _outbound, manager_url=CONFIG.manager_url, manager_token=CONFIG.manager_token
)


@app.on_startup
async def _start_maintenance() -> None:
    """Start the recurring sweeps with the server."""
    # The security audit trail (hyper_security_log, from its model): guard
    # denials — an integration whose key or signature does not verify — land
    # here, and the doctor reads them (row C15).
    set_security_log(SecurityLog(app.db))


# Started with the app, stopped on its shutdown path, and on /ready as the
# platform's "deadline_sweeper".
_deadlines.install(app)

# `hyper doctor --app services.hyperpager.app:app`: no incident silently stuck (I5).
app.doctor_check(DOCTOR_CATEGORY, "stuck_escalations")(stuck_escalations)
# The SLO, undelivered pages, integrations refused (row C15).
app.doctor_check(DOCTOR_CATEGORY, "ingest_to_page_slo")(ingest_to_page_slo)
app.doctor_check(DOCTOR_CATEGORY, "undelivered_pages")(undelivered_pages)
app.doctor_check(DOCTOR_CATEGORY, "stuck_pages")(stuck_pages)
app.doctor_check(DOCTOR_CATEGORY, "ingest_rejections")(ingest_rejections)
app.doctor_check(DOCTOR_CATEGORY, "ingest_payload_refusals")(ingest_payload_refusals)
# The bound on an open alert's stored history holds (compaction).
app.doctor_check(DOCTOR_CATEGORY, "alert_history")(alert_history)
app.doctor_check(DOCTOR_CATEGORY, "coverage")(coverage_check)
app.doctor_check(DOCTOR_CATEGORY, "unreachable_people")(unreachable_people_check)
app.doctor_check(DOCTOR_CATEGORY, "zone_database")(zone_database_check)
# A page rule on a channel nobody installed reaches nobody (row H1).
app.doctor_check(DOCTOR_CATEGORY, "rule_channels")(rule_channels)


# ── Operator surfaces ────────────────────────────────────────────────────────

app.mount_health()

# Watching itself (row C15): the I10 budget, the request spans and HTTP
# series, and /metrics behind the scrape token.
observability.configure(
    observability.I10Budget(
        CONFIG.i10_budget_ms, CONFIG.i10_objective_per_mille, CONFIG.i10_min_sample
    )
)
_telemetry = configure_from_settings(app, debug_defaults=True)
if _telemetry is not None and _telemetry.prometheus_sink is not None:
    app.mount_metrics(
        observability.metrics_handler(_telemetry.prometheus_sink.handler, db=get_db)
    )
mount_docs(app)
