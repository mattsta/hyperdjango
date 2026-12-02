"""
HyperAI — organization-owned AI chat, metered and priced.

An AI chat product where the *organization* is the customer: it owns the API
keys, the conversations, the token allowance and the bill, and its members
share all four. Everything organizational is the framework's — membership,
per-organization roles, plans with metered token limits, organization-owned
keys, usage rollup and a plan-driven rate tier all come from
``hyperdjango.orgs`` through one ``install_organizations`` call. What is left
is this service's own product: threads, messages, SSE streaming and an
OpenAI-compatible endpoint.

Concretely, that means:

  - Conversations and messages are ``TenantMixin`` rows, so a thread belonging
    to another organization is never in a result set; no handler compares an
    owner id to decide whether to answer.
  - An API key names its organization. A key minted in one organization reads
    that organization's data and nothing else, whatever header it sends.
  - Token usage is recorded on one meter (``services.hyperai.metering``)
    against the account the request resolves to, so a member's spend rolls up
    to the organization and the organization's token cap binds every member.
  - A cost is computed from a price list of per-million ``Decimal`` prices
    (``services.hyperai.metering``) whenever someone asks. No money is stored,
    and nothing is rounded before a screen. The month's report is the
    platform's ``usage_report`` and a spent allowance the platform's
    ``enforce_quota`` refusal.
  - The rate limit comes from the plan's ``rate_tier``, not from a group.
  - Accounts are platform users and the account pages are the platform's:
    ``mount_account_routes`` serves sign-in, registration, sign-out and
    password change over this service's own templates (the lockout counted
    before any password is checked, the password policy the only password
    rule), and every page renders through ``app.render(..., request=)`` so
    the context processors supply the user and the CSRF token.
  - Request bodies are declared by type: validated before the handler runs,
    documented in OpenAPI, refused with the unified 400.

The product shape is one configuration value (``HYPERAI_MEMBERSHIP``), turned
into an ``OrgPolicy`` by the site configuration.

Run:
    uv run hyper service run hyperai
"""

import asyncio
import json
import sys as _sys
import threading
from pathlib import Path

from hyperdjango import HTTPException, HyperApp, Response
from hyperdjango.admin import HyperAdmin
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.auth.signin import AccountTemplates, RegisterBody, mount_account_routes
from hyperdjango.auth.user import PrincipalVia, usernames_for
from hyperdjango.conf import DEFAULTS, get_setting
from hyperdjango.context_processors import RenderContext
from hyperdjango.guard import Require, guard
from hyperdjango.metering import (
    MeterEngine,
    enforce_quota,
    resolve_account,
    set_meter_engine,
)
from hyperdjango.native import token_hex
from hyperdjango.openapi import mount_docs
from hyperdjango.orgs import (
    Enforcement,
    Limit,
    Organization,
    Plan,
    PlanRegistry,
    current_org,
    current_plan,
    install_organizations,
    org_context,
    request_org_roles,
    require_org_id,
    usage_report,
)
from hyperdjango.orgs.keys import OrgAPIKey
from hyperdjango.ratelimit import RateLimit, TieredRateLimitMiddleware
from hyperdjango.rest import CursorPagination
from hyperdjango.services_registry import get_service
from hyperdjango.services_runner import app_database_url
from hyperdjango.standalone_middleware import (
    CORSMiddleware,
)
from hyperdjango.telemetry import configure_from_settings
from hyperdjango.token_metering import TOKENS_IN, TOKENS_OUT, TOKENS_TOTAL
from hyperdjango.types import JSONObject
from hyperdjango.validation.core import BaseModel
from hyperdjango.validation.core import Field as VField
from hyperdjango.web_stack import WebProfile, use_web_stack

from .config import load_hyperai_config
from .metering import LLM, PRICES
from .models import Conversation, Message, MessageRole

# ---------------------------------------------------------------------------
# App setup
# ---------------------------------------------------------------------------

_APP_DIR = Path(__file__).resolve().parent

_DEBUG = get_setting("DEBUG")

CONFIG = load_hyperai_config()
POLICY = CONFIG.org_policy()

# Set per-app defaults (DEFAULTS tier — env vars still override)
DEFAULTS["DATABASE_URL"] = app_database_url("hyperai")

app = HyperApp(
    title="HyperAI",
    database=get_setting("DATABASE_URL"),
    templates=str(_APP_DIR / "templates"),
    static=str(_APP_DIR / "static"),
    site_config=CONFIG,
    debug=_DEBUG,
    secret_key=get_setting("SECRET_KEY"),
)

# --- Native telemetry ---------------------------------------------------------
_telemetry = configure_from_settings(app, debug_defaults=True)
if _telemetry is not None and _telemetry.prometheus_sink is not None:
    app.mount_metrics(_telemetry.prometheus_sink.handler)

# ---------------------------------------------------------------------------
# Plans — declared in code, bound to an organization by a subscription period
# ---------------------------------------------------------------------------
#
# The token allowance is a METERED limit: ``set_plan`` projects it onto the
# organization's meter account, where it binds every member's usage through the
# account hierarchy. Nothing in this service counts tokens to enforce it, and
# nothing stores what a token costs — the allowance is a quota, the price is a
# rate card, and the two never meet.

MONTHLY_TOKENS = "monthly_tokens"
"""The capped feature: tokens consumed per calendar month, organization-wide."""

PLANS = PlanRegistry()
PLANS.register(
    Plan(
        name="trial",
        seats=1,
        entitlements=frozenset(),
        limits=(
            Limit(
                MONTHLY_TOKENS,
                1_000,
                enforcement=Enforcement.REJECT,
                meter=LLM.name,
                dimension=TOKENS_TOTAL,
            ),
        ),
        rate_tier="free",
        rate_limit=RateLimit(CONFIG.rate_limit_free, CONFIG.rate_limit_window_seconds),
    )
)
PLANS.register(
    Plan(
        name="free",
        seats=3,
        entitlements=frozenset({"api_keys"}),
        limits=(
            Limit(
                MONTHLY_TOKENS,
                50_000,
                enforcement=Enforcement.REJECT,
                meter=LLM.name,
                dimension=TOKENS_TOTAL,
            ),
        ),
        rate_tier="free",
        rate_limit=RateLimit(CONFIG.rate_limit_free, CONFIG.rate_limit_window_seconds),
    ),
    default=True,
)
PLANS.register(
    Plan(
        name="pro",
        seats=10,
        entitlements=frozenset({"api_keys", "priority_support"}),
        limits=(
            Limit(
                MONTHLY_TOKENS,
                1_000_000,
                enforcement=Enforcement.REJECT,
                meter=LLM.name,
                dimension=TOKENS_TOTAL,
            ),
        ),
        rate_tier="pro",
        rate_limit=RateLimit(CONFIG.rate_limit_pro, CONFIG.rate_limit_window_seconds),
    )
)
PLANS.register(
    Plan(
        name="enterprise",
        seats=0,
        entitlements=frozenset({"api_keys", "priority_support"}),
        # Sold by contract: the operator binds it, a tenant cannot pick it.
        self_serve=False,
        limits=(
            Limit(
                MONTHLY_TOKENS,
                -1,
                enforcement=Enforcement.WARN,
                meter=LLM.name,
                dimension=TOKENS_TOTAL,
            ),
        ),
        rate_tier="enterprise",
        rate_limit=RateLimit(
            CONFIG.rate_limit_enterprise, CONFIG.rate_limit_window_seconds
        ),
    )
)

# ---------------------------------------------------------------------------
# Middleware — the installation order the organization layer requires
# ---------------------------------------------------------------------------

# The JSON API authenticates with a session cookie or an organization API key,
# and a session cookie is ambient: a cross-site page can make the browser send
# it, so a cookie-carrying write under /api/ is CSRF-checked like a form post
# and the page's script echoes the token. A machine caller presenting only its
# key (Authorization or X-API-Key, no session cookie) is let through by the
# CSRF middleware's key-only rule, which is why /api/ needs no exemption.
auth = SessionAuth.from_settings()
use_web_stack(
    app,
    WebProfile.BROWSER,
    session=auth,
    csp=(
        "default-src 'self'; script-src 'self'; "
        "style-src 'self' 'unsafe-inline'; connect-src 'self'; img-src 'self' data:"
    ),
    cors=CORSMiddleware(
        origins=get_setting("CORS_ORIGINS"),
        methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        headers=["Content-Type", "Authorization", "X-API-Key", "X-Org-ID"],
    ),
)

admin = HyperAdmin(
    app,
    prefix="/admin",
    title="HyperAI Admin",
)


# The process's meter engine: installed (and pinned for the serve) through the
# platform's one installer, so every metered request reaches the same engine.
engine = MeterEngine(app.db)
set_meter_engine(engine)

# One call installs the API-key middleware, the membership-verified tenant
# resolver, the metering middleware, the login-time session enricher, the
# ``Require.org_*`` requirements, the organization tables, roles and key
# indexes, the ``/api/orgs/`` routes and the organization admin views.
orgs = install_organizations(
    app,
    policy=POLICY,
    plans=PLANS,
    api_key_model=OrgAPIKey,
    meter_engine=engine,
    admin=admin,
    routes_prefix="/api",
)


@app.on_startup
async def _declare_meters() -> None:
    """Declare this service's own meter, after the layer declared its own.

    A plan's token allowance is projected onto ``llm_usage`` the moment an
    organization is created, so the meter has to exist before the first write —
    including the writes the seed makes with no server running, which is why
    this is an idempotent routine both callers share.
    """
    await LLM.ensure(engine)


# The plan's rate_tier decides the bucket; no group is ever consulted. Installed
# after the organization layer so it reads the organization the resolver
# established and the plan that organization is on.
app.use(TieredRateLimitMiddleware.from_plans(PLANS))


# ---------------------------------------------------------------------------
# Simulated AI responses — realistic multi-topic responses
# ---------------------------------------------------------------------------

SIMULATED_RESPONSES: list[str] = [
    (
        "That's a great question! Let me break this down step by step.\n\n"
        "First, it's important to understand the underlying principles. "
        "When we talk about building scalable web applications, we need to "
        "consider several key factors: database design, caching strategy, "
        "connection pooling, and horizontal scaling.\n\n"
        "For database design, I recommend starting with a well-normalized "
        "schema and then selectively denormalizing based on your read patterns. "
        "PostgreSQL is an excellent choice here because it offers both relational "
        "integrity and JSON flexibility when you need it.\n\n"
        "For caching, use PostgreSQL UNLOGGED tables for fast key-value "
        "lookups. This keeps your infrastructure simpler with no external "
        "dependencies.\n\n"
        "Would you like me to dive deeper into any of these areas?"
    ),
    (
        "Here's a Python example that demonstrates the pattern:\n\n"
        "```python\n"
        "from hyperdjango import HyperApp, Response\n"
        "from hyperdjango.models import Model, Field\n\n"
        "class Task(Model):\n"
        "    class Meta:\n"
        '        table = "tasks"\n\n'
        "    id: int = Field(primary_key=True, auto=True)\n"
        "    title: str = Field(max_length=200)\n"
        "    done: bool = Field(default=False)\n\n"
        "app = HyperApp(title='Task API')\n\n"
        '@app.get("/tasks")\n'
        "async def list_tasks(request):\n"
        "    tasks = await Task.objects.all()\n"
        "    return [t.model_dump() for t in tasks]\n"
        "```\n\n"
        "This gives you a fully typed, validated model with automatic "
        "SQL generation, native Zig-accelerated query execution, and "
        "SIMD-validated fields. The performance difference compared to "
        "traditional ORMs is significant — we're talking microsecond-level "
        "query times versus milliseconds."
    ),
    (
        "I'd be happy to help you understand that concept better.\n\n"
        "Server-Sent Events (SSE) provide a simple, efficient mechanism for "
        "server-to-client streaming over HTTP. Unlike WebSockets, SSE uses "
        "a standard HTTP connection and is inherently unidirectional — the "
        "server pushes events to the client.\n\n"
        "The key advantages of SSE for AI chat applications are:\n\n"
        "1. **Automatic reconnection** — the browser handles reconnects natively\n"
        "2. **Event IDs** — allows resuming from the last received event\n"
        "3. **Simplicity** — no upgrade handshake, works through proxies\n"
        "4. **Back-pressure** — TCP flow control prevents buffer overflow\n\n"
        "For streaming AI responses, SSE is the ideal transport because the "
        "communication is naturally one-directional: the model generates tokens "
        "and streams them to the client. The user sends new messages via "
        "standard POST requests."
    ),
    (
        "Let me walk you through the architecture.\n\n"
        "The system is built around three core layers:\n\n"
        "**1. Request Layer** — Handles incoming HTTP requests with native Zig "
        "parsing. The radix-trie router resolves routes in under 500 nanoseconds. "
        "Request bodies are lazily parsed (JSON, form data, multipart) only "
        "when accessed.\n\n"
        "**2. Business Logic Layer** — Your async Python handlers process the "
        "request. The ORM provides a Django-like QuerySet API with native "
        "PostgreSQL execution via pg.zig. Prepared statements are cached and "
        "reused automatically.\n\n"
        "**3. Response Layer** — Supports JSON, HTML, streaming, SSE, file "
        "downloads, and redirects. The native JSON serializer is SIMD-accelerated, "
        "producing responses 6x faster than stdlib json.\n\n"
        "Each layer is designed to minimize allocations and maximize throughput."
    ),
    (
        "Absolutely, security is paramount. Here are the key practices:\n\n"
        "**Authentication**: Use session-based auth with HMAC-signed cookies. "
        "Never use JWT for session management — they can't be revoked and "
        "increase your attack surface.\n\n"
        "**Password Storage**: Always use argon2id with appropriate memory "
        "and iteration parameters. Never roll your own hashing.\n\n"
        "**CSRF Protection**: Double-submit cookie pattern on all state-changing "
        "endpoints. API endpoints authenticated via API keys are exempt since "
        "they use non-cookie credentials.\n\n"
        "**Rate Limiting**: The plan sets the tier; the tier sets the window.\n\n"
        "**Input Validation**: SIMD-accelerated validation at the model layer "
        "catches malformed data before it reaches your database."
    ),
]

_response_index = 0
_response_index_lock = threading.Lock()


def _pick_response() -> str:
    """Round-robin through simulated responses."""
    global _response_index
    with _response_index_lock:
        response = SIMULATED_RESPONSES[_response_index % len(SIMULATED_RESPONSES)]
        _response_index += 1
    return response


def _count_tokens(text: str) -> int:
    """Approximate token count (words as proxy)."""
    return len(text.split())


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _actor_id(request) -> int:
    """The account this request acts as, session or API key alike.

    A key acts as the member who minted it, so a machine's conversations are
    attributed to a person rather than to an anonymous caller. An
    organization-owned key (``via`` is ``SERVICE``) is nobody's, and owns no
    conversation.

    Called only from routes whose guard admits a signed-in caller or an
    organization member (``Require.authenticated`` / ``Require.org_member``):
    who may call is the guard's to decide, so there is no second sign-in
    check here — only the rule the guard cannot state, that a key no member
    minted acts as nobody.
    """
    user = request.user
    if user.id is None:
        raise HTTPException(403, "This key is not bound to a member")
    return user.id


async def _enforce_token_budget(account_id: str | None) -> None:
    """Refuse the request when the organization's token allowance is spent.

    The platform's one quota refusal: metering walks the account's ancestors,
    so the cap the plan projected onto the ORGANIZATION binds a member's
    request and counts every member's usage, and a spent allowance is a 429
    whose ``Retry-After`` is the time until the month resets.
    """
    if account_id is None:
        return
    await enforce_quota(engine, account_id, LLM.name, TOKENS_TOTAL)


async def _record_usage(
    account_id: str | None, tokens_in: int, tokens_out: int
) -> None:
    """Record one completion against ``account_id``.

    The account comes from ``resolve_account``, the framework's single answer
    to "whose usage is this": a key meters against its creating member inside
    its organization, a session against the member inside the active one.
    Either way the event rolls up to the organization account the plan's quota
    hangs from. It is taken as an argument rather than read from the request,
    because the streaming paths record after the request scope has ended.
    """
    if account_id is None:
        return
    await engine.record(LLM.name, account_id, LLM.event(tokens_in, tokens_out))


async def _usage_report(org_id: int) -> JSONObject:
    """This month's token usage: the organization total, split per member, priced.

    The platform's report over the organization's account subtree, costed by
    the price list at read time; no amount is stored anywhere. ``token_limit``
    is the plan's allowance, or None for an unlimited plan.
    """
    report = await usage_report(
        engine,
        org_id,
        LLM.name,
        LLM.dimensions,
        member_dimensions=(TOKENS_IN, TOKENS_OUT, TOKENS_TOTAL),
    )
    payload = report.to_json(cost=lambda usage: PRICES.cost(usage).to_json())
    plan = await current_plan(org_id, PLANS)
    limit = plan.limit_for(MONTHLY_TOKENS)
    payload["plan"] = plan.name
    payload["token_limit"] = (
        None if limit is None or limit.value < 0 else int(limit.value)
    )
    return payload


async def _my_conversations(request, limit: int = 20) -> list[Conversation]:
    """The caller's own threads inside this organization, newest first.

    Two filters with two different jobs: the organization scope is injected by
    the tenant queryset and is what makes another organization's threads
    invisible; ``created_by_user_id`` is a product rule — a chat thread is
    personal, even among colleagues.
    """
    rows = (
        await Conversation.objects.filter(created_by_user_id=_actor_id(request))
        .order_by("-updated_at")
        .limit(limit)
        .all()
    )
    for row in rows:
        row.cid = row.get_external_id()
    return rows


async def _my_conversation(request, cid: str) -> Conversation:
    """One of the caller's own threads, or a 404.

    A thread in another organization and a thread belonging to a colleague are
    both simply absent from this query, so both answer 404 — no comparison, no
    branch, and nothing to forget at a new call site.
    """
    try:
        conv_id = Conversation.decode_external_id(cid)
    except ValueError:
        raise HTTPException(404, "Conversation not found") from None
    conversation = await Conversation.objects.filter(
        id=conv_id, created_by_user_id=_actor_id(request)
    ).first()
    if conversation is None:
        raise HTTPException(404, "Conversation not found")
    return conversation


async def _page(request, **extra: object) -> RenderContext:
    """What every product page shows beside the platform's request context:
    the active organization, its plan, and the caller's threads for the
    sidebar. The signed-in user and the CSRF token come from the context
    processors ``app.render(..., request=)`` merges."""
    ctx: RenderContext = {"plan": None, "org": None, "conversations": []}
    user = request.user
    if user is not None and user.is_authenticated:
        org = current_org()
        if org is not None:
            ctx["org"] = await Organization.objects.filter(id=org.tenant_id).first()
            ctx["plan"] = await current_plan(org.tenant_id, PLANS)
            ctx["conversations"] = await _my_conversations(request)
    ctx.update(extra)
    return ctx


def _render(request, template: str, ctx: dict, status: int = 200) -> Response:
    """Render ``template`` for this request, the context processors merged."""
    return app.render(template, ctx, status, request=request)


async def _account_context(request, **extra: object) -> RenderContext:
    """Everything the account page renders: keys, plan, usage and cost."""
    org_id = require_org_id()
    keys = (
        await OrgAPIKey.objects.filter(org_id=org_id, is_active=True)
        .order_by("-created_at")
        .all()
    )
    creators = await usernames_for(
        {k.created_by_user_id for k in keys if k.created_by_user_id}
    )
    return await _page(
        request,
        api_keys=[
            {
                "kid": key.get_external_id(),
                "name": key.name,
                "prefix": key.key_prefix,
                "creator": creators.get(key.created_by_user_id, "—"),
                "last_used_at": key.last_used_at,
            }
            for key in keys
        ],
        report=await _usage_report(org_id),
        plans=sorted(PLANS, key=lambda p: p.seats or 10_000),
        roles=sorted(request_org_roles(request)),
        **extra,
    )


# ---------------------------------------------------------------------------
# Exception handling
# ---------------------------------------------------------------------------
# Deliberately no catch-all ``@app.exception_handler(Exception)``: the typed
# failures this service can raise — a policy the shape forbids, an actor who
# may not act, a seat limit — are registered with the exception layer by the
# organizations package and already carry accurate statuses. A handler for
# ``Exception`` sits in front of that registry and turns every one of them into
# an opaque 500.


# ---------------------------------------------------------------------------
# Accounts — the platform's pages, over this service's templates
# ---------------------------------------------------------------------------


class Registration(RegisterBody):
    """The platform's registration body with this product's rules: a username
    of letters, digits, hyphens and underscores, and an email address it
    requires. The password's only rule is the configured policy."""

    username: str = VField(
        min_length=1, max_length=50, pattern=r"^[a-zA-Z0-9_-]+$", strip_whitespace=True
    )
    email: str = VField(min_length=1, max_length=254, strip_whitespace=True)


# /login, /register, /logout and /password. The organization a new account
# gets comes from the policy, not from here: under the multi-membership shape
# the personal-organization hook gives it one of its own inside the account's
# transaction.
mount_account_routes(
    app,
    auth=auth,
    templates=AccountTemplates(
        login="login.html", register="register.html", password="password.html"
    ),
    prefix="",
    register_body=Registration,
)


class MessageIn(BaseModel):
    content: str = VField(min_length=1, max_length=32_000, strip_whitespace=True)


class KeyIn(BaseModel):
    name: str = VField(min_length=1, max_length=100, strip_whitespace=True)


class ChatMessageIn(BaseModel):
    role: MessageRole = VField(default=MessageRole.USER)
    content: str = VField(default="", max_length=32_000)


class CompletionRequest(BaseModel):
    """The OpenAI chat-completions request body."""

    model: str = VField(default="hyper-4", min_length=1, max_length=100)
    messages: list[ChatMessageIn] = VField(min_length=1, max_length=256)
    stream: bool = VField(default=True)


# ---------------------------------------------------------------------------
# Dashboard
# ---------------------------------------------------------------------------


@app.get("/")
@guard(Require.authenticated(redirect_url="/login"))
async def dashboard(request):
    if current_org() is None:
        return Response.redirect("/account")

    org_id = require_org_id()
    paginator = CursorPagination()
    paginator.page_size = 20
    paginator.ordering = "-id"
    conversations = await paginator.paginate_queryset(
        Conversation.objects.filter(created_by_user_id=_actor_id(request)), request
    )
    for conv in conversations:
        conv.cid = conv.get_external_id()

    total_messages = (
        await Message.objects.filter(
            conversation_id__in=[c.id for c in conversations]
        ).count()
        if conversations
        else 0
    )

    report = await _usage_report(org_id)
    return _render(
        request,
        "dashboard.html",
        await _page(
            request,
            conversations=conversations,
            total_messages=total_messages,
            total_conversations=len(conversations),
            report=report,
        ),
    )


# ---------------------------------------------------------------------------
# Chat routes
# ---------------------------------------------------------------------------


@app.get("/chat/new")
@guard(Require.authenticated(redirect_url="/login"), Require.org_member())
async def new_chat(request):
    conversation = await Conversation.objects.create(
        created_by_user_id=_actor_id(request)
    )
    return Response.redirect(f"/chat/{conversation.get_external_id()}")


@app.get("/chat/{cid}")
@guard(Require.authenticated(redirect_url="/login"), Require.org_member())
async def chat_view(request, cid: str):
    conversation = await _my_conversation(request, cid)
    messages = (
        await Message.objects.filter(conversation_id=conversation.id)
        .order_by("created_at")
        .all()
    )
    conversation.cid = conversation.get_external_id()
    return _render(
        request,
        "chat.html",
        await _page(request, conversation=conversation, messages=messages),
    )


@app.post("/chat/{cid}/send")
@guard(Require.authenticated(redirect_url="/login"), Require.org_member())
async def send_message(request, cid: str, data: MessageIn):
    """Send a message and stream the AI response via SSE."""
    conversation = await _my_conversation(request, cid)
    await _enforce_token_budget(resolve_account(request))
    content = data.content

    input_tokens = _count_tokens(content)
    await Message.objects.create(
        conversation_id=conversation.id,
        role=MessageRole.USER,
        content=content,
        token_count=input_tokens,
    )

    existing = await Message.objects.filter(conversation_id=conversation.id).count()
    if existing <= 1:
        title = content[:80] + ("..." if len(content) > 80 else "")
        await Conversation.objects.filter(id=conversation.id).update(title=title)

    ai_response = _pick_response()
    output_tokens = _count_tokens(ai_response)
    # A streamed body outlives the request scope, so the organization it acts
    # for has to travel with it: the tenant context is per-request, and a write
    # made after the handler returned would be refused as unowned rather than
    # silently landing in nobody's organization.
    org_id = require_org_id()
    account_id = resolve_account(request)

    async def generate():
        words = ai_response.split(" ")
        accumulated = []
        for i, word in enumerate(words):
            token = word + (" " if i < len(words) - 1 else "")
            accumulated.append(token)
            yield {"data": json.dumps({"token": token})}
            await asyncio.sleep(0.03)

        with org_context(org_id):
            await Message.objects.create(
                conversation_id=conversation.id,
                role=MessageRole.ASSISTANT,
                content="".join(accumulated),
                token_count=output_tokens,
            )
        await _record_usage(account_id, input_tokens, output_tokens)
        yield {"data": json.dumps({"done": True, "token_count": output_tokens})}

    return Response.sse(generate())


@app.post("/chat/{cid}/delete")
@guard(Require.authenticated(redirect_url="/login"), Require.org_member())
async def delete_conversation(request, cid: str):
    conversation = await _my_conversation(request, cid)
    await Message.objects.filter(conversation_id=conversation.id).delete()
    await Conversation.objects.filter(id=conversation.id).delete()
    return Response.redirect("/")


# ---------------------------------------------------------------------------
# Account & API keys
# ---------------------------------------------------------------------------


@app.get("/account")
@guard(Require.authenticated(redirect_url="/login"))
async def account_page(request):
    if current_org() is None:
        return _render(request, "no_org.html", await _page(request))
    return _render(request, "account.html", await _account_context(request, new_key=""))


@app.post("/api-keys/create")
@guard(
    Require.authenticated(redirect_url="/login"),
    Require.org_member(),
    Require.entitlement("api_keys"),
)
async def create_api_key(request, data: KeyIn):
    """Mint an organization key — an entitlement the plan has to include.

    The entitlement is a guard requirement rather than a handler check, so the
    refusal is counted and logged like every other denial and the handler only
    ever runs for a caller whose plan includes it. The key is minted by the
    organization write authority, which checks the member may create keys
    there, records the minting in the audit trail and returns the plaintext
    key once. A signed-in person mints here; a key does not mint keys from a
    browser page.
    """
    user = request.user
    if user.via is not PrincipalVia.SESSION:
        raise HTTPException(403, "Sign in to mint an API key")
    _key, raw_key = await orgs.create_api_key(user, require_org_id(), name=data.name)
    return _render(
        request,
        "account.html",
        await _account_context(request, new_key=raw_key),
    )


@app.post("/api-keys/{kid}/revoke")
@guard(Require.authenticated(redirect_url="/login"), Require.org_member())
async def revoke_api_key(request, kid: str):
    """Revoke one of THIS organization's keys, named by its public id.

    Through the organization write authority: the key is matched by id AND
    organization (a key from another organization is not found), a member
    revokes their own key and an owner or admin anyone's, the revocation is
    audited, and the verification cache drops the key when it commits, so the
    very next call with it is refused.
    """
    try:
        key_id = OrgAPIKey.decode_external_id(kid)
    except ValueError:
        raise HTTPException(404, "API key not found") from None
    if await orgs.revoke_api_key(request.user, require_org_id(), key_id) is None:
        raise HTTPException(404, "API key not found")
    return Response.redirect("/account")


# ---------------------------------------------------------------------------
# JSON API
# ---------------------------------------------------------------------------


@app.get("/api/me")
@guard(Require.authenticated())
async def api_me(request):
    """Who this request is, where it acts, and under what plan."""
    user = request.user
    org = current_org()
    payload: dict[str, object] = {
        "org_id": None if org is None else org.tenant_id,
        "via": user.via,
        "user_id": user.id,
        "org_roles": sorted(request_org_roles(request)),
    }
    if user.via is PrincipalVia.SESSION:
        payload["username"] = user.username
        payload["orgs"] = [entry.to_session() for entry in user.orgs]
    else:
        # A key principal: what its scopes let it do.
        payload["scopes"] = sorted(user.scopes)
    if org is not None:
        plan = await current_plan(org.tenant_id, PLANS)
        payload["plan"] = plan.name
        payload["rate_tier"] = plan.rate_tier
        payload["entitlements"] = sorted(plan.entitlements)
    return payload


@app.get("/api/v1/usage")
@guard(Require.org_member())
async def api_usage(request):
    """This month's tokens and cost: the organization total and each member's."""
    return await _usage_report(require_org_id())


@app.post("/api/v1/chat/completions")
@guard(Require.org_member())
async def api_completions(request, body: CompletionRequest):
    """OpenAI-compatible chat completions endpoint with SSE streaming.

    Authenticate with an organization API key (``Authorization: Bearer sk_org_…``)
    or a session cookie. The key names the organization; everything the request
    writes and everything it meters lands there.

    Request body:
        {"model": "hyper-4", "messages": [{"role": "user", "content": "Hi"}],
         "stream": true}
    """
    account_id = resolve_account(request)
    await _enforce_token_budget(account_id)

    messages = body.messages
    model = body.model
    stream = body.stream

    last_user_msg = ""
    for msg in reversed(messages):
        if msg.role is MessageRole.USER:
            last_user_msg = msg.content
            break

    input_tokens = _count_tokens(last_user_msg)

    conversation = await Conversation.objects.create(
        created_by_user_id=_actor_id(request),
        title=last_user_msg[:80] if last_user_msg else "API Request",
        model_name=model,
    )
    for msg in messages:
        await Message.objects.create(
            conversation_id=conversation.id,
            role=msg.role,
            content=msg.content,
            token_count=_count_tokens(msg.content),
        )

    ai_response = _pick_response()
    output_tokens = _count_tokens(ai_response)
    completion_id = f"chatcmpl-{token_hex(12)}"
    # Carried into the streamed body below, which outlives the request scope
    # and therefore its tenant context.
    org_id = require_org_id()

    if not stream:
        await Message.objects.create(
            conversation_id=conversation.id,
            role=MessageRole.ASSISTANT,
            content=ai_response,
            token_count=output_tokens,
        )
        await _record_usage(account_id, input_tokens, output_tokens)
        return Response.json(
            {
                "id": completion_id,
                "object": "chat.completion",
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": ai_response},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": input_tokens,
                    "completion_tokens": output_tokens,
                    "total_tokens": input_tokens + output_tokens,
                },
            }
        )

    async def generate():
        words = ai_response.split(" ")
        accumulated = []
        for i, word in enumerate(words):
            token = word + (" " if i < len(words) - 1 else "")
            accumulated.append(token)
            yield {
                "data": json.dumps(
                    {
                        "id": completion_id,
                        "object": "chat.completion.chunk",
                        "model": model,
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"content": token},
                                "finish_reason": None,
                            }
                        ],
                    }
                )
            }
            await asyncio.sleep(0.03)

        yield {
            "data": json.dumps(
                {
                    "id": completion_id,
                    "object": "chat.completion.chunk",
                    "model": model,
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                }
            )
        }

        with org_context(org_id):
            await Message.objects.create(
                conversation_id=conversation.id,
                role=MessageRole.ASSISTANT,
                content="".join(accumulated),
                token_count=output_tokens,
            )
        await _record_usage(account_id, input_tokens, output_tokens)
        yield {"data": "[DONE]"}

    return Response.sse(generate())


# ---------------------------------------------------------------------------
# Health, docs, static text
# ---------------------------------------------------------------------------


app.mount_health()
mount_docs(app)


@app.get("/robots.txt")
async def robots_txt(request):
    body = (
        "User-agent: *\nAllow: /\nDisallow: /account\nDisallow: /chat/\n"
        "Disallow: /api/\n"
    )
    return Response(body=body.encode(), content_type="text/plain")


@app.get("/.well-known/security.txt")
async def security_txt(request):
    body = "Contact: security@example.com\nPreferred-Languages: en\n"
    return Response(body=body.encode(), content_type="text/plain")


# ---------------------------------------------------------------------------
# HyperAdmin model registration
# ---------------------------------------------------------------------------
# The organization, membership, subscription, invite and API-key views come
# from ``install_organizations``; these are the product's own models.

admin.register(
    Conversation,
    list_display=["id", "tenant_id", "created_by_user_id", "title", "model_name"],
    search_fields=["title"],
    ordering="-created_at",
)

admin.register(
    Message,
    list_display=["id", "tenant_id", "conversation_id", "role", "token_count"],
    list_filter=["role"],
    ordering="-created_at",
)


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    _port = int(_sys.argv[1]) if len(_sys.argv) > 1 else get_service("hyperai").port
    app.run(port=_port)
