"""HTTP surface of a customer's routing policies.

    GET    /api/v1/routing-policy                     → Every policy in force, by scope
    PUT    /api/v1/routing-policy                     → The organization's policy (routing.policy.set)
    DELETE /api/v1/routing-policy                     → End it
    PUT    /api/v1/routing-policy/apps/{slug}         → A client application's policy
    DELETE /api/v1/routing-policy/apps/{slug}         → End it
    PUT    /api/v1/routing-policy/keys/{key_id}       → A key's policy
    DELETE /api/v1/routing-policy/keys/{key_id}       → End it
    POST   /api/v1/routing-policy/effective           → What a request would be routed under

A PUT body is ``{"policy": {…provider policy…}, "mandatory": ["sort", …]}``;
the policy object is the language of :mod:`services.marketplace.routing`
(OpenRouter's ``provider`` field names accepted verbatim). ``effective``
takes ``{"app": slug, "key_id": id, "provider": {…}, "used_parameters":
[…]}`` (each optional) and answers the folded policy with where each field
came from and the attribute codes it compiles to — the same fold and
compile an accept will route by, refused the same way. Every refusal is the
unified error body; the ``errors`` map names the fields.

**Which requests an application's policy binds.** A request is attributed
to an application as accept attributes it
(:func:`~services.marketplace.client_app_attribution.resolve_client_app`):
a key BOUND to the app (``POST /api/v1/apps/{slug}/keys``) is the app's
whatever its headers say, so the app's policy is enforced on every request
that key sends — that binding is the enforcement boundary, and the app PUT
answers the keys it binds today (``enforced_on_keys``). A request from an
unbound key or a session is attributed by what it SAYS (``X-Client-App``,
the Referer), so the app's policy then applies only when the caller names
the app: it is folded as any narrower scope is, so a claimed app can only
narrow what the organization's and the key's policies allow, never widen
it, and a caller that names no app is simply not narrowed by it. To make an
app's policy binding, bind its keys. ``effective`` resolves the app the
same way (a bound ``key_id`` is its app whatever ``app`` says) and reports
how it was attributed (``attributed_by``).
"""

from collections.abc import Mapping

from hyperdjango.clock import utc_now
from hyperdjango.database import Database, get_db
from hyperdjango.guard import Require, guard
from hyperdjango.orgs import require_org_id
from hyperdjango.response import Response
from hyperdjango.types import JSONValue
from services.marketplace.attribute_bits import attribute_registry
from services.marketplace.client_app_attribution import app_table, resolve_client_app
from services.marketplace.market import DEFAULT_CURRENCY, billing_currency
from services.marketplace.models import (
    ClientApp,
    ClientAppState,
    KeyAppBinding,
    PolicyScope,
    RoutingPolicy,
)
from services.marketplace.routing import (
    CompiledRoutingPolicy,
    OrgPolicies,
    PolicyBodyRefused,
    PolicyScopeNotFound,
    StoredPolicy,
    clear_policy,
    parse_policy,
    read_policy_table,
    routing_policy_for,
    set_policy,
)

PERM_ROUTING = "routing.policy.set"
"""The organization permission to set and read its routing policies."""

_PUT_FIELDS = frozenset({"policy", "mandatory"})
_EFFECTIVE_FIELDS = frozenset(
    {"app", "currency", "key_id", "provider", "used_parameters"}
)
MAX_MANDATORY = 20


def _object(raw: JSONValue, allowed: frozenset[str]) -> dict[str, JSONValue]:
    if not isinstance(raw, dict):
        raise PolicyBodyRefused("the body is an object", {"body": ["body"]})
    unknown = sorted(set(raw) - allowed)
    if unknown:
        raise PolicyBodyRefused(
            "unknown field(s): " + ", ".join(unknown), {"body": unknown}
        )
    return raw


def _names(raw: JSONValue, field: str, cap: int) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > cap:
        raise PolicyBodyRefused(f"{field} is a list of at most {cap}", {field: [field]})
    if not all(isinstance(item, str) and 0 < len(item) <= 100 for item in raw):
        raise PolicyBodyRefused(f"{field} lists names", {field: [field]})
    return [item for item in raw if isinstance(item, str)]


def stored_json(policy: StoredPolicy | None) -> JSONValue:
    """A stored policy as its organization reads it."""
    if policy is None:
        return None
    return {
        "id": policy.id,
        "policy": policy.body.to_json(),
        "mandatory": sorted(policy.mandatory),
        "generation": policy.generation,
    }


def table_json(table: OrgPolicies) -> dict[str, JSONValue]:
    return {
        "org": stored_json(table.org),
        "apps": {str(k): stored_json(v) for k, v in sorted(table.apps.items())},
        "keys": {str(k): stored_json(v) for k, v in sorted(table.keys.items())},
    }


def written_json(
    policy: RoutingPolicy, conflicts: tuple[str, ...]
) -> dict[str, JSONValue]:
    return {
        "id": policy.id,
        "scope": policy.scope.value,
        "scope_ref": policy.scope_ref,
        "policy": dict(policy.body),
        "mandatory": list(policy.mandatory),
        "generation": policy.generation,
        "valid_from": policy.valid_from.isoformat(),
        # Narrower scopes whose stored policy no longer combines with this
        # one: each is refused by name at its next request until changed.
        "narrower_conflicts": list(conflicts),
    }


async def bound_keys(app_id: int, db: Database) -> list[int]:
    """The keys bound to app ``app_id`` now — the ones its policy is
    enforced on whatever their requests say."""
    bindings = (
        await KeyAppBinding.objects.using(db)
        .filter(app_id=app_id)
        .current(utc_now())
        .order_by("key_id")
        .all()
    )
    return [binding.key_id for binding in bindings]


async def _app_id(org_id: int, slug: str, db: Database) -> int:
    app = (
        await ClientApp.objects.using(db)
        .filter(org_id=org_id, slug=slug, state=ClientAppState.ACTIVE)
        .first()
    )
    if app is None:
        raise PolicyScopeNotFound(f"client app {slug!r} does not exist")
    return app.id


async def compiled_json(
    compiled: CompiledRoutingPolicy, db: Database
) -> dict[str, JSONValue]:
    """A compiled policy with its masks named as attribute codes."""
    registry = await attribute_registry(db)
    return {
        "generation_key": compiled.generation_key,
        "require": registry.codes_of(compiled.require_all),
        "forbid": registry.codes_of(compiled.forbid_any),
        "one_of": [registry.codes_of(group) for group in compiled.one_of],
        "provider_only": None
        if compiled.provider_only is None
        else sorted(compiled.provider_only),
        "provider_ignore": sorted(compiled.provider_ignore),
        "order": list(compiled.order),
        "allow_fallbacks": compiled.allow_fallbacks,
        "min_context": compiled.min_context,
    }


def install_routing_routes(app) -> None:
    """Register the routing-policy routes on ``app``."""
    manager = (Require.org_member(), Require.org_permission(PERM_ROUTING))

    async def put(
        request, scope: PolicyScope, scope_ref: int, db: Database
    ) -> Response:
        raw = _object(await request.json(), _PUT_FIELDS)
        if "policy" not in raw:
            raise PolicyBodyRefused("the body states a policy", {"body": ["policy"]})
        body = parse_policy(raw["policy"])
        mandatory = _names(raw.get("mandatory"), "mandatory", MAX_MANDATORY)
        written = await set_policy(
            require_org_id(),
            scope,
            scope_ref,
            body,
            mandatory,
            by=request.user.id,
            db=db,
        )
        answer = written_json(written.policy, written.conflicts)
        if scope is PolicyScope.APP:
            # The keys the app's policy is enforced on: a request from any
            # other key or a session is under it only when it names the app.
            answer["enforced_on_keys"] = list(await bound_keys(scope_ref, db))
        return Response.json(answer, status=201)

    async def delete(
        request, scope: PolicyScope, scope_ref: int, db: Database
    ) -> Mapping[str, JSONValue]:
        ended = await clear_policy(
            require_org_id(), scope, scope_ref, by=request.user.id, db=db
        )
        return {"cleared": ended is not None}

    @app.get("/api/v1/routing-policy")
    @guard(*manager)
    async def api_routing_policies(request):
        """Every routing policy of the organization in force now, by scope."""
        return table_json(await read_policy_table(require_org_id(), get_db()))

    @app.put("/api/v1/routing-policy")
    @guard(*manager)
    async def api_routing_policy_set(request):
        """The organization's routing policy from now on (201)."""
        return await put(request, PolicyScope.ORG, 0, get_db())

    @app.delete("/api/v1/routing-policy")
    @guard(*manager)
    async def api_routing_policy_clear(request):
        """End the organization's routing policy."""
        return await delete(request, PolicyScope.ORG, 0, get_db())

    @app.put("/api/v1/routing-policy/apps/{slug}")
    @guard(*manager)
    async def api_routing_policy_app_set(request, slug: str):
        """A client application's routing policy from now on — it may
        narrow the organization's, never widen it. Enforced on the keys
        bound to the app (answered as ``enforced_on_keys``); a request from
        another key or a session is under it only when it names the app
        (see the module docstring)."""
        db = get_db()
        return await put(
            request, PolicyScope.APP, await _app_id(require_org_id(), slug, db), db
        )

    @app.delete("/api/v1/routing-policy/apps/{slug}")
    @guard(*manager)
    async def api_routing_policy_app_clear(request, slug: str):
        """End a client application's routing policy."""
        db = get_db()
        return await delete(
            request, PolicyScope.APP, await _app_id(require_org_id(), slug, db), db
        )

    @app.put("/api/v1/routing-policy/keys/{key_id:int}")
    @guard(*manager)
    async def api_routing_policy_key_set(request, key_id: int):
        """A key's routing policy from now on — it may narrow the
        organization's and its bound application's, never widen them."""
        return await put(request, PolicyScope.KEY, key_id, get_db())

    @app.delete("/api/v1/routing-policy/keys/{key_id:int}")
    @guard(*manager)
    async def api_routing_policy_key_clear(request, key_id: int):
        """End a key's routing policy."""
        return await delete(request, PolicyScope.KEY, key_id, get_db())

    @app.post("/api/v1/routing-policy/effective")
    @guard(*manager)
    async def api_routing_policy_effective(request):
        """What a request would be routed under: the organization's, the
        application's and the key's policies folded with the request's own,
        where each field came from, and the attribute codes it compiles to.
        Refused exactly as an accept would be (403 widening or a mandatory
        field, 409 unsatisfiable, 400 an unknown code)."""
        db = get_db()
        org_id = require_org_id()
        raw = _object(await request.json(), _EFFECTIVE_FIELDS)
        slug = raw.get("app")
        if slug is not None and not isinstance(slug, str):
            raise PolicyBodyRefused("app is a client app's slug", {"body": ["app"]})
        if slug is not None:
            await _app_id(org_id, slug, db)
        key_id = raw.get("key_id")
        if key_id is not None and (
            isinstance(key_id, bool) or not isinstance(key_id, int)
        ):
            raise PolicyBodyRefused("key_id is a key's id", {"body": ["key_id"]})
        # The app as accept attributes it: a bound key is its app, whatever
        # ``app`` names; otherwise ``app`` is what the request would claim.
        attribution = resolve_client_app(
            await app_table(org_id, db), key_id, slug or "", ""
        )
        app_id = attribution.app_id
        request_body = (
            parse_policy(raw["provider"]) if raw.get("provider") is not None else None
        )
        used = _names(raw.get("used_parameters"), "used_parameters", 64)
        currency = raw.get("currency", DEFAULT_CURRENCY)
        if not isinstance(currency, str):
            raise PolicyBodyRefused(
                "currency is a currency code", {"body": ["currency"]}
            )
        resolved = await routing_policy_for(
            org_id,
            app_id,
            key_id,
            request_body,
            used,
            db,
            currency=billing_currency(currency),
        )
        return {
            "effective": resolved.effective.to_json(),
            "compiled": await compiled_json(resolved.compiled, db),
            "app_id": app_id,
            "attributed_by": attribution.source.value,
        }
