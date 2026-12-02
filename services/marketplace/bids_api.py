"""HTTP surface of an organization's spend ceilings (RBAC bid ceilings).

    GET    /api/v1/spend-ceilings                   → Every ceiling in force
    PUT    /api/v1/spend-ceilings/roles/{role}      → The ceiling of an organization role
    DELETE /api/v1/spend-ceilings/roles/{role}      → End it
    PUT    /api/v1/spend-ceilings/keys/{key_id}     → A key's ceiling
    DELETE /api/v1/spend-ceilings/keys/{key_id}     → End it
    PUT    /api/v1/spend-ceilings/apps/{slug}       → A client application's ceiling
    DELETE /api/v1/spend-ceilings/apps/{slug}       → End it

Guarded by the organization permission ``billing.ceilings.set`` (the
``billing_admin`` role). A PUT body is ``{"max_price": {…}, "currency":
"USD"}`` — the currency the ceiling's amounts are in (one ceiling per
principal and currency; a DELETE names it, ``?currency=USD``) and the routing
language's ``max_price`` object (``request``, ``per_metric`` with units,
OpenRouter's ``prompt`` / ``completion``, ``enforcement``), read by the same
strict reader. What a ceiling does is :mod:`services.marketplace.bids`'s: a
cap every request of the principal it binds is folded under; a request
stating more is refused 403 ``bid_above_ceiling`` naming it.
"""

from hyperdjango.database import Database, get_db
from hyperdjango.guard import Require, guard
from hyperdjango.orgs import require_org_id
from hyperdjango.response import Response
from hyperdjango.types import JSONValue
from services.marketplace.bids import (
    CeilingScopeRef,
    ceiling_json,
    clear_ceiling,
    set_ceiling,
)
from services.marketplace.models import (
    CeilingScope,
    ClientApp,
    ClientAppState,
    SpendCeiling,
)
from services.marketplace.routing import (
    PolicyBodyRefused,
    PolicyScopeNotFound,
    parse_max_price,
)

PERM_CEILINGS = "billing.ceilings.set"
"""The organization permission to set and read its spend ceilings."""

_PUT_FIELDS = frozenset({"currency", "max_price"})


async def _app_id(org_id: int, slug: str, db: Database) -> int:
    app = (
        await ClientApp.objects.using(db)
        .filter(org_id=org_id, slug=slug, state=ClientAppState.ACTIVE)
        .first()
    )
    if app is None:
        raise PolicyScopeNotFound(f"client app {slug!r} does not exist")
    return app.id


def install_bid_routes(app) -> None:
    """Register the spend-ceiling routes on ``app``."""
    manager = (Require.org_member(), Require.org_permission(PERM_CEILINGS))

    async def put(request, where: CeilingScopeRef, db: Database) -> Response:
        raw: JSONValue = await request.json()
        if not isinstance(raw, dict):
            raise PolicyBodyRefused("the body is an object", {"body": ["body"]})
        unknown = sorted(set(raw) - _PUT_FIELDS)
        if unknown:
            raise PolicyBodyRefused(
                "unknown field(s): " + ", ".join(unknown), {"body": unknown}
            )
        missing = sorted(_PUT_FIELDS - set(raw))
        if missing:
            raise PolicyBodyRefused(
                "the body states " + " and ".join(missing), {"body": missing}
            )
        currency = raw["currency"]
        if not isinstance(currency, str):
            raise PolicyBodyRefused(
                "currency is a currency code", {"body": ["currency"]}
            )
        row = await set_ceiling(
            require_org_id(),
            where,
            parse_max_price(raw["max_price"]),
            currency=currency,
            by=request.user.id,
            db=db,
        )
        return Response.json(ceiling_json(row), status=201)

    async def delete(request, where: CeilingScopeRef, db: Database) -> JSONValue:
        currency = request.query("currency", "")
        if not currency:
            raise PolicyBodyRefused(
                "a ceiling is cleared in the currency it names: ?currency=",
                {"query": ["currency"]},
            )
        ended = await clear_ceiling(
            require_org_id(), where, currency=currency, by=request.user.id, db=db
        )
        return {"cleared": ended is not None}

    @app.get("/api/v1/spend-ceilings")
    @guard(*manager)
    async def api_spend_ceilings(request):
        """Every spend ceiling of the organization in force now."""
        rows = (
            await SpendCeiling.objects.filter(org_id=require_org_id())
            .current()
            .order_by("id")
            .all()
        )
        return {"ceilings": [ceiling_json(row) for row in rows]}

    @app.put("/api/v1/spend-ceilings/roles/{role}")
    @guard(*manager)
    async def api_spend_ceiling_role_set(request, role: str):
        """The most a member holding ``role`` (and its keys) may bid, from
        now on (201)."""
        return await put(request, CeilingScopeRef(CeilingScope.ROLE, role), get_db())

    @app.delete("/api/v1/spend-ceilings/roles/{role}")
    @guard(*manager)
    async def api_spend_ceiling_role_clear(request, role: str):
        """End a role's spend ceiling."""
        return await delete(request, CeilingScopeRef(CeilingScope.ROLE, role), get_db())

    @app.put("/api/v1/spend-ceilings/keys/{key_id:int}")
    @guard(*manager)
    async def api_spend_ceiling_key_set(request, key_id: int):
        """The most a request sent with the key may bid, from now on (201)."""
        return await put(
            request, CeilingScopeRef(CeilingScope.KEY, ref=key_id), get_db()
        )

    @app.delete("/api/v1/spend-ceilings/keys/{key_id:int}")
    @guard(*manager)
    async def api_spend_ceiling_key_clear(request, key_id: int):
        """End a key's spend ceiling."""
        return await delete(
            request, CeilingScopeRef(CeilingScope.KEY, ref=key_id), get_db()
        )

    @app.put("/api/v1/spend-ceilings/apps/{slug}")
    @guard(*manager)
    async def api_spend_ceiling_app_set(request, slug: str):
        """The most a request attributed to the application may bid, from now
        on (201)."""
        db = get_db()
        app_id = await _app_id(require_org_id(), slug, db)
        return await put(request, CeilingScopeRef(CeilingScope.APP, ref=app_id), db)

    @app.delete("/api/v1/spend-ceilings/apps/{slug}")
    @guard(*manager)
    async def api_spend_ceiling_app_clear(request, slug: str):
        """End a client application's spend ceiling."""
        db = get_db()
        app_id = await _app_id(require_org_id(), slug, db)
        return await delete(request, CeilingScopeRef(CeilingScope.APP, ref=app_id), db)
