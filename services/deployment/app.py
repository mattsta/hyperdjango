"""
Production Deployment Example — Reference Application.

A minimal production-ready application demonstrating:
  - Production configuration through settings (``HYPER_*`` environment
    variables or a ``.env`` file), no secret in the source
  - Health and readiness probes for load balancers
  - Graceful shutdown with connection draining
  - Structured logging
  - Security middleware stack
  - The platform's accounts: ``hyper_users`` rows, the default ``SessionAuth``
    with a ``TokenEngine``, and the platform's sign-in / sign-out / password
    endpoints (``mount_account_routes``); operator actions need the RBAC
    ``staff`` role, checked by ``@guard``

The service declares no user table, no password column and no account handler.
Accounts are provisioned by the operator (``hyper createsuperuser``, the seed),
not by open registration.

This is the app that the deployment templates (systemd, nginx, logrotate)
are configured to run. Deploy with:

    # 1. Build release
    uv run hyper-build --install

    # 2. Run diagnostics
    uv run hyper doctor

    # 3. Create tables
    uv run hyper setup --app services.deployment.app:app --seed services.deployment.seed:run

    # 4. Install systemd service
    uv run hyper systemd install --app services.deployment.app:app --enable

    # 5. Verify
    curl http://localhost:8000/health
    curl http://localhost:8000/ready
"""

from hyperdjango import HTTPException, HyperApp, Response
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.auth.signin import mount_account_routes
from hyperdjango.conf import DEFAULTS, get_setting
from hyperdjango.enums import Enum
from hyperdjango.guard import Require, guard
from hyperdjango.logging import logger
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model
from hyperdjango.openapi import mount_docs
from hyperdjango.rest import CursorPagination
from hyperdjango.services_runner import app_database_url
from hyperdjango.standalone_middleware import (
    CORSMiddleware,
)
from hyperdjango.validation.core import BaseModel
from hyperdjango.validation.core import Field as VField
from hyperdjango.web_stack import WebProfile, use_web_stack

# ---------------------------------------------------------------------------
# Configuration — all from settings, no hardcoded secrets
# ---------------------------------------------------------------------------

# Set per-app defaults (DEFAULTS tier — env vars still override)
DEFAULTS["DATABASE_URL"] = app_database_url("deployment")
# A production-shaped default: 60 requests a minute per caller.
DEFAULTS["RATE_LIMIT_REQUESTS"] = 60

DATABASE_URL = get_setting("DATABASE_URL")
# Session cookies are signed with keys derived from SESSION_SIGNING_KEYS, else
# SECRET_KEY (SessionAuth.from_settings below); outside DEBUG a missing or weak
# secret refuses to start, naming the setting.
DEBUG = get_setting("DEBUG")
# Empty (the default) allows no cross-origin request at all.
ALLOWED_ORIGINS = get_setting("CORS_ORIGINS")

app = HyperApp(
    title="Production App",
    database=DATABASE_URL,
    debug=DEBUG,
)

# ---------------------------------------------------------------------------
# Middleware — production-grade stack
# ---------------------------------------------------------------------------

auth = SessionAuth.from_settings()
use_web_stack(
    app,
    WebProfile.API,
    session=auth,
    cors=CORSMiddleware(
        origins=ALLOWED_ORIGINS,
        methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        headers=["Content-Type", "Authorization"],
    )
    if ALLOWED_ORIGINS
    else None,
    # RATE_LIMIT_REQUESTS per RATE_LIMIT_WINDOW_SECONDS, per caller.
    rate_limit=True,
)


# ---------------------------------------------------------------------------
# Models — the account is the platform's User; the service owns only items.
# ---------------------------------------------------------------------------


class ItemState(Enum):
    ACTIVE = "active"
    ARCHIVED = "archived"


class Item(TimestampMixin, Model):
    class Meta:
        table = "deploy_items"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field()
    state: ItemState = Field(default=ItemState.ACTIVE)


class ItemIn(BaseModel):
    """The ``POST /api/items/`` body."""

    name: str = VField(min_length=1, max_length=200, strip_whitespace=True)


# ---------------------------------------------------------------------------
# Startup hook
# ---------------------------------------------------------------------------


@app.on_startup
async def _startup():
    count = await Item.objects.count()
    logger.info(
        "Production app ready: {count} items, debug={debug}", count=count, debug=DEBUG
    )


# ---------------------------------------------------------------------------
# Health probes — used by load balancers and systemd
# ---------------------------------------------------------------------------


app.mount_health()
mount_docs(app)


# ---------------------------------------------------------------------------
# Accounts — login / logout / password, JSON, with typed bodies. No open
# registration: the operator provisions accounts.
# ---------------------------------------------------------------------------

mount_account_routes(app, auth=auth, allow_register=False)


@app.get("/")
async def root(request):
    return Response.redirect("/health")


# ---------------------------------------------------------------------------
# Routes — minimal CRUD to verify deployment
# ---------------------------------------------------------------------------


class ItemPagination(CursorPagination):
    page_size = 20
    ordering = "-id"


@app.get("/api/items/")
async def list_items(request):
    """List items with cursor pagination."""
    paginator = ItemPagination()
    items = await paginator.paginate_queryset(Item.objects, request)
    data = [i.to_dict(include={"id", "name", "state", "created_at"}) for i in items]
    return paginator.get_paginated_response(data)


@app.post("/api/items/")
@guard(Require.authenticated())
async def create_item(request, data: ItemIn):
    """Create an item (any signed-in account)."""
    item = Item(name=data.name, state=ItemState.ACTIVE)
    await item.save()
    return Response.json({"id": item.id, "name": item.name}, status=201)


@app.post("/api/items/{item_id:int}/archive")
@guard(Require.staff())
async def archive_item(request, item_id: int):
    """Archive an item — an operator action, so the RBAC ``staff`` role."""
    archived = await Item.objects.filter(id=item_id).update(state=ItemState.ARCHIVED)
    if not archived:
        raise HTTPException(404, "Item not found")
    return Response.json({"id": item_id, "state": ItemState.ARCHIVED.value})


if __name__ == "__main__":
    # Production deployments launch via systemd / supervisord / uv run
    # hyper start, NOT direct `python app.py`. HOST and PORT come from
    # settings so the same build redeploys across staging / production
    # without code changes.
    app.run(
        host=get_setting("HOST"),
        port=get_setting("PORT"),
    )
