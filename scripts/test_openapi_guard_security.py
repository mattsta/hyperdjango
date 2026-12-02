#!/usr/bin/env python3
# hyper-test: unit
"""OpenAPI states each guarded operation's security: who may call it, with what scope.

What was wrong: the document carried one global ``security`` (a session OR an
API key) and no operation said more, so HyperPager's ``pager.*`` scopes --
what an organization API key must carry for each route -- were nowhere in
it, and its session-only pages (the dashboard, analytics) read as callable
with a key.

What this proves:
* an operation guarded by ``Require.org_scope(s)`` lists ``s`` on the API-key
  scheme, beside the session (a person is not scope-limited);
* one guarded by ``Require.session()`` names the session scheme alone;
* an operation whose guard says neither keeps the document's default;
* every HyperPager ``/api`` operation names a ``pager.*`` scope or is
  session-only, but for the listed exceptions (who the caller is; a public
  invitation preview).

Measured peak RSS: ~400 MB (the HyperPager app imported).
"""

from hyperdjango.app import HyperApp
from hyperdjango.auth.api_keys import APIKeyAuth
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.guard import Require, guard
from hyperdjango.openapi import generate_openapi
from hyperdjango.orgs.guard import org_member, org_scope, session_caller
from hyperdjango.response import Response
from hyperdjango.testkit import check, finish, run_main
lazy from services.hyperpager.app import app as pager_app

#: HyperPager /api operations that name no key scope, and why.
UNSCOPED: frozendict[tuple[str, str], str] = frozendict(
    {
        ("get", "/api/me"): "who the caller is: any member, any credential",
        (
            "post",
            "/api/invites/preview",
        ): "public: an invitation token previewed before sign-in",
    }
)


async def _accept(key: str) -> bool:
    return key == "k"


def test_platform_rule() -> None:
    app = HyperApp()
    app.use(SessionAuth(secret="openapi-guard-security-secret-0123456789"))
    app.use(APIKeyAuth(validate_func=_accept))

    @app.get("/scoped")
    @guard(org_member(), org_scope("things.read"))
    async def scoped(request):
        """Scoped."""
        return Response.json({})

    @app.get("/page")
    @guard(Require.authenticated(), session_caller())
    async def page(request):
        """Sessions only."""
        return Response.json({})

    @app.get("/members")
    @guard(Require.authenticated())
    async def members(request):
        """Any credential."""
        return Response.json({})

    spec = generate_openapi(app, title="t", version="1")
    paths = spec["paths"]
    check(
        "a scoped operation lists its scope on the key scheme, beside the session",
        paths["/scoped"]["get"].get("security")
        == [{"sessionAuth": []}, {"apiKeyAuth": ["things.read"]}],
        paths["/scoped"]["get"].get("security"),
    )
    check(
        "a sessions-only operation names the session scheme alone",
        paths["/page"]["get"].get("security") == [{"sessionAuth": []}],
        paths["/page"]["get"].get("security"),
    )
    check(
        "a guard naming neither keeps the document's default",
        "security" not in paths["/members"]["get"] and spec.get("security"),
        paths["/members"]["get"].get("security"),
    )


def test_hyperpager_routes_carry_their_scopes() -> None:
    spec = generate_openapi(pager_app, title="HyperPager", version="1")
    unscoped = []
    for path, ops in spec["paths"].items():
        if not path.startswith("/api/"):
            continue
        for method, op in ops.items():
            security = op.get("security") or []
            scopes = [s for req in security for s in req.get("apiKeyAuth", [])]
            session_only = security == [{"sessionAuth": []}]
            if not (scopes or session_only) and (method, path) not in UNSCOPED:
                unscoped.append(f"{method.upper()} {path}")
    check(
        "every HyperPager /api operation names its pager.* scope (or is session-only)",
        not unscoped,
        str(unscoped),
    )
    dashboard = spec["paths"]["/incidents"]["get"].get("security")
    check(
        "the session-only dashboard says so",
        dashboard == [{"sessionAuth": []}],
        dashboard,
    )


def main() -> bool:
    test_platform_rule()
    test_hyperpager_routes_carry_their_scopes()
    return finish()


if __name__ == "__main__":
    run_main(main)
