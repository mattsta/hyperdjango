"""
Metering API — a metered LLM-style API billed to an organization.

The half of the organizations story that no single-tenant service can show: a
member's usage rolling up to the organization that pays for it, and one shared
quota binding every member of it.

    org:{org_id}                     ← the account the plan's quota hangs from
      ├── user:{alice}:org:{org_id}  ← what Alice spent, inside this company
      └── user:{bob}:org:{org_id}    ← what Bob spent, inside this company

Alice and Bob record against their own accounts and never against the
organization's; the recursive rollup makes the organization's total the sum of
theirs, and ``MeterEngine.check_quota`` walks the ancestors, so the allowance
the company bought is spent by whoever gets there first. Nothing in this file
adds usage up, and nothing stores a cost.

What each concern is, and whose authority it is:

  - who signs in — the framework ``User``;
  - who is billed — ``Organization`` + ``Membership``, through
    ``install_organizations``;
  - what a subscription is worth — a code-declared ``Plan`` whose token
    allowance is a metered ``Limit`` projected onto the organization's account
    by ``set_plan``;
  - what usage costs — a ``PriceList`` of per-million ``Decimal`` prices
    (``services.metering_api.metering``), applied at read time;
  - what a month's usage is — the platform's ``usage_report``, and the one
    refusal a spent allowance gets — the platform's ``enforce_quota``;
  - how fast a caller may go — a flat per-minute limiter whose IETF
    ``RateLimit`` headers ride on every response.

Run (setup + seed + serve on the registry's port):
    uv run hyper service run metering_api

Endpoints:
    POST /auth/login             → Log in (email + password)
    POST /auth/logout            → Drop the session
    GET  /api/v1/me              → Who this caller is and under what plan
    POST /api/v1/completions     → Simulated completion (metered, quota-bound)
    GET  /api/v1/usage           → Usage and cost: organization total + members
    GET  /api/v1/usage/quota     → Quota status, from the metering authority
    GET  /api/orgs/...           → Members, invitations, keys, plan (framework)
    GET  /health                 → Liveness (mount_health)
    GET  /ready                  → Readiness: the database and registered checks
    GET  /admin/                 → HyperAdmin panel
    GET  /docs/                  → Swagger UI
"""

import sys

from hyperdjango import BaseModel as ValidatedModel
from hyperdjango import HTTPException, HyperApp, Response
from hyperdjango.admin import HyperAdmin
from hyperdjango.auth.permissions import LoginField
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.auth.signin import EmailSignInBody, sign_in, sign_out
from hyperdjango.conf import DEFAULTS, get_setting
from hyperdjango.guard import Require, guard
from hyperdjango.metering import MeterEngine, enforce_quota, resolve_account
from hyperdjango.native import random_uniform
from hyperdjango.openapi import mount_docs
from hyperdjango.orgs import (
    Enforcement,
    Limit,
    Organization,
    Plan,
    PlanRegistry,
    current_plan,
    install_organizations,
    org_account,
    require_org_id,
    usage_report,
)
from hyperdjango.orgs.keys import OrgAPIKey
from hyperdjango.ratelimit import RateLimitMiddleware
from hyperdjango.services_registry import get_service
from hyperdjango.services_runner import app_database_url
from hyperdjango.token_metering import TOKENS_IN, TOKENS_OUT, TOKENS_TOTAL
from hyperdjango.types import JSONValue
from hyperdjango.validation.core.fields import Field as VField
from hyperdjango.web_stack import WebProfile, use_web_stack
from services.metering_api.config import load_metering_config
from services.metering_api.metering import LLM, PRICES

CONFIG = load_metering_config()
POLICY = CONFIG.org_policy()

DEFAULTS["DATABASE_URL"] = app_database_url("metering_api")

# ─── Plans ────────────────────────────────────────────────────────────────────
#
# The monthly token allowance is a METERED limit, so it is enforced by metering
# against the organization's account — not by a column on a row this service
# reads and compares. That is what makes it shared: the quota hangs on
# ``org:{id}`` and every member's events are counted beneath it.

MONTHLY_TOKENS = "monthly_tokens"
"""The capped feature: tokens per calendar month, organization-wide."""


def _token_plan(name: str, allowance: int, seats: int, *, extras=()) -> Plan:
    """One plan, differing from its neighbours only in what it may spend.

    Written once rather than three times: the shape of these plans is "an
    allowance and a seat count", and spelling that out per plan invites two of
    them to drift into different enforcement.
    """
    return Plan(
        name=name,
        seats=seats,
        entitlements=frozenset({"completions", *extras}),
        limits=(
            Limit(
                MONTHLY_TOKENS,
                allowance,
                enforcement=Enforcement.REJECT,
                meter=LLM.name,
                dimension=TOKENS_TOTAL,
            ),
        ),
    )


PLANS = PlanRegistry()
PLANS.register(_token_plan("free", 10_000, seats=3), default=True)
PLANS.register(_token_plan("pro", 100_000, seats=10, extras=("usage_export",)))
PLANS.register(
    _token_plan("enterprise", -1, seats=0, extras=("usage_export", "priority_support"))
)

# ─── App ──────────────────────────────────────────────────────────────────────

app = HyperApp(
    title="Metering API",
    database=get_setting("DATABASE_URL"),
    site_config=CONFIG,
    debug=get_setting("DEBUG"),
)

# The browser profile: a caller signed in with the session cookie is a
# browser, and its unsafe requests carry the CSRF token — a cross-site page
# could otherwise post a completion, a plan change or a key mint as whoever is
# signed in. A machine calling with an organization key and no session cookie
# is not checked, because the key header is nothing a forger can attach; the
# admin validates its own token.
auth = SessionAuth.from_settings()
use_web_stack(app, WebProfile.BROWSER, session=auth)

admin = HyperAdmin(app, prefix="/admin", title="Metering Admin")


engine = MeterEngine(app.db)

orgs = install_organizations(
    app,
    policy=POLICY,
    plans=PLANS,
    api_key_model=OrgAPIKey,
    meter_engine=engine,
    admin=admin,
    routes_prefix="/api",
)

# Inside BOTH identity establishers — SessionAuth and the OrgAPIKeyAuth the
# installation adds — so the limiter's key function can name whichever caller
# arrived, rather than collapsing every machine client into one IP bucket.
# IETF-compliant rate limiting. Flat rather than plan-driven on purpose: what a
# plan buys here is a monthly token allowance, and metering already enforces it.
app.use(
    RateLimitMiddleware(
        max_requests=CONFIG.rate_limit_requests,
        window_seconds=CONFIG.rate_limit_window_seconds,
        policy_name=CONFIG.rate_limit_policy,
    )
)


@app.on_startup
async def _declare_meters() -> None:
    """Declare this service's meter, after the layer declared its own."""
    await LLM.ensure(engine)


# ─── Shared helpers ───────────────────────────────────────────────────────────


async def _quota(account_id: str):
    """This account's binding quota decision, ancestors included."""
    return await engine.check_quota(account_id, LLM.name, TOKENS_TOTAL, "monthly")


async def _usage_report(org_id: int) -> dict[str, JSONValue]:
    """This month's usage and cost: the organization total, split per member.

    The account ids are part of the payload rather than an internal detail:
    ``org:{id}`` with one ``user:{uid}:org:{oid}`` child per member IS the
    rollup, and a client reading this report can see that the organization's
    total is the sum of the children's. ``duration_ms`` is a gauge, so the
    report shows its average.
    """
    report = await usage_report(
        engine,
        org_id,
        LLM.name,
        LLM.dimensions,
        member_dimensions=(TOKENS_IN, TOKENS_OUT, TOKENS_TOTAL),
    )
    payload = report.to_json(cost=lambda usage: PRICES.cost(usage).to_json())
    payload["plan"] = (await current_plan(org_id, PLANS)).name
    return payload


# ─── Auth ─────────────────────────────────────────────────────────────────────


@app.post("/auth/login")
async def login(request, creds: EmailSignInBody):
    """Log in with an email address and password.

    The email is the product's login name. ``sign_in`` matches it in the same
    query and with the same single password verification as a username — an
    address with no account costs what a wrong password costs, so the time a
    refusal takes says nothing about who has an account — and counts the
    attempt against the login lockout before anything is verified. Signing in
    materializes the caller's membership and roles into the session, which is
    what makes every later request organization-scoped with no database read.
    """
    result = await sign_in(
        request, creds.email, creds.password, auth=auth, by=LoginField.EMAIL
    )
    if not result.ok:
        return result.refusal()
    account = result.user
    org_id = request.user.org_id
    plan = None if org_id is None else await current_plan(org_id, PLANS)
    return result.apply(
        Response.json(
            {
                "id": account.id,
                "name": account.username,
                "email": account.email,
                "org_id": org_id,
                "plan": None if plan is None else plan.name,
            }
        )
    )


@app.post("/auth/logout")
async def logout(request):
    signed_out = await sign_out(request, auth=auth)
    return signed_out.apply(Response.json({"ok": True}))


@app.get("/api/v1/me")
@guard(Require.org_member())
async def whoami(request):
    """Who this caller is, which organization they bill to, and under what plan."""
    org_id = require_org_id()
    plan = await current_plan(org_id, PLANS)
    record = await Organization.objects.filter(id=org_id).first()
    return {
        "org_id": org_id,
        "org": None if record is None else record.slug,
        "account_id": resolve_account(request),
        "via": request.user.via,
        "user_id": request.user.id,
        "plan": plan.name,
        "entitlements": sorted(plan.entitlements),
    }


# ─── Completions (metered) ────────────────────────────────────────────────────


class CompletionBody(ValidatedModel):
    prompt: str = VField(min_length=1)


@app.post("/api/v1/completions")
@guard(Require.org_member())
async def completions(request, body: CompletionBody):
    """A simulated completion, metered against the caller's account.

    ``resolve_account`` is the framework's single answer to "whose usage is
    this": a session meters against ``user:{uid}:org:{oid}``, an organization
    key against the member who minted it. Either way the event lands under the
    organization, which is where the allowance is.
    """
    account_id = resolve_account(request)
    if account_id is None:
        raise HTTPException(403, "No metering account for this caller")
    # A spent allowance is a 429 whose Retry-After is the time until the month
    # resets, with the RateLimit headers naming the capped dimension.
    await enforce_quota(engine, account_id, LLM.name, TOKENS_TOTAL)

    prompt = body.prompt
    tokens_in = len(prompt.split())
    tokens_out = int(random_uniform(10, 101))
    duration_ms = int(random_uniform(50, 501))

    await engine.record(
        LLM.name, account_id, LLM.event(tokens_in, tokens_out, duration_ms=duration_ms)
    )

    return Response.json(
        {
            "text": f"Simulated completion for: {prompt[:50]}... ({tokens_out} tokens)",
            "account_id": account_id,
            "usage": {
                "tokens_in": tokens_in,
                "tokens_out": tokens_out,
                "total_tokens": tokens_in + tokens_out,
                "duration_ms": duration_ms,
            },
            "cost": PRICES.cost(LLM.quantities(tokens_in, tokens_out)).to_json(),
        }
    )


# ─── Usage ────────────────────────────────────────────────────────────────────


@app.get("/api/v1/usage")
@guard(Require.org_member())
async def monthly_usage(request):
    """The organization's usage and cost this month, with the member split."""
    return await _usage_report(require_org_id())


@app.get("/api/v1/usage/quota")
@guard(Require.org_member())
async def quota_status(request):
    """How much of the organization's allowance is left.

    Read from ``MeterEngine.check_quota``, the same call the completion path
    is refused by — so the figure a client sees and the rule it is held to can
    never disagree.
    """
    org_id = require_org_id()
    plan = await current_plan(org_id, PLANS)
    account_id = resolve_account(request) or org_account(org_id)
    decision = await _quota(account_id)

    limit = decision.limit_value
    unlimited = limit == float("inf")
    used = 0.0 if unlimited else max(0.0, limit - decision.remaining)
    pct_used = 0.0 if unlimited or limit <= 0 else used / limit * 100
    return {
        "org_id": org_id,
        "account_id": account_id,
        "plan": plan.name,
        "monthly_limit": None if unlimited else int(limit),
        "used": int(used),
        "remaining": None if unlimited else int(decision.remaining),
        "percent_used": round(pct_used, 1),
        "action": decision.action,
        "status": "ok"
        if pct_used < 80
        else ("warning" if pct_used < 100 else "exceeded"),
    }


# ─── Service surface ──────────────────────────────────────────────────────────


app.mount_health()


@app.get("/")
async def root(request):
    return Response.redirect("/docs/")


mount_docs(app)


if __name__ == "__main__":
    _port = int(sys.argv[1]) if len(sys.argv) > 1 else get_service("metering_api").port
    app.run(port=_port)
