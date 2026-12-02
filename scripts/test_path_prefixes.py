# hyper-test: unit
"""A configured request-path prefix matches on a segment boundary.

What was wrong. CSRFMiddleware's ``exempt_prefixes`` and CacheMiddleware's
``exclude`` matched with a bare ``str.startswith``, so ``"/admin"`` also
exempted ``/administrator`` and ``/admin-backdoor`` from CSRF — routes nobody
configured, under an entry that reads correctly (content_hub configured exactly
``"/admin"``). The organization policy already anchored its exempt routes on a
segment boundary, in a copy of its own.

What the fix is. ``hyperdjango.pathprefix``: ``PathPrefixes`` (built once,
refusing an entry without a leading ``/``) and ``under_prefix`` (one prefix).
CSRF exemptions, the response cache's exclusions and the org policy's exempt
routes match through them.

What this proves: ``"/admin"`` and ``"/admin/"`` match ``/admin/users``,
``"/admin"`` matches ``/admin`` itself, neither matches ``/administrator``; a
relative entry is refused by name; CSRF under ``exempt_prefixes={"/admin"}``
exempts ``/admin/write`` and checks ``/administrator/write``; the cache's
``exclude=["/admin"]`` leaves ``/admin/page`` uncached and caches
``/administrator``; the org policy's ``is_exempt`` agrees with ``under_prefix``.
"""

import asyncio

from hyperdjango import HyperApp
from hyperdjango.cache import LocMemCache
from hyperdjango.cache_adapters import CacheMiddleware
from hyperdjango.orgs.policy import OrgPolicy
from hyperdjango.pathprefix import PathPrefixError, PathPrefixes, under_prefix
from hyperdjango.response import Response
from hyperdjango.standalone_middleware import CSRFMiddleware
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, run_main


def test_matching() -> None:
    print("\n── PathPrefixes / under_prefix ──")
    bare = PathPrefixes.of(("/admin",), what="test")
    slashed = PathPrefixes.of(("/admin/",), what="test")
    check("'/admin' matches /admin/users", bare.matches("/admin/users"))
    check("'/admin/' matches /admin/users", slashed.matches("/admin/users"))
    check("'/admin' matches /admin itself", bare.matches("/admin"))
    check(
        "neither matches /administrator",
        not bare.matches("/administrator") and not slashed.matches("/administrator"),
    )
    check("neither matches /admin-backdoor", not bare.matches("/admin-backdoor"))
    check(
        "no prefixes match nothing", not PathPrefixes.of((), what="test").matches("/")
    )
    check(
        "under_prefix is the same rule for one prefix",
        under_prefix("/admin/users", "/admin")
        and under_prefix("/admin", "/admin")
        and not under_prefix("/administrator", "/admin"),
    )
    try:
        PathPrefixes.of(("admin",), what="CSRFMiddleware exempt_prefixes")
    except PathPrefixError as exc:
        check(
            "a relative entry is refused, naming who configured it",
            "CSRFMiddleware exempt_prefixes" in str(exc) and "'admin'" in str(exc),
            str(exc),
        )
    else:
        check("a relative entry is refused, naming who configured it", False)


def test_csrf_exemption() -> None:
    print("\n── CSRF exempt_prefixes ──")
    app = HyperApp(title="path-prefix-csrf")
    app.use(CSRFMiddleware(exempt_prefixes={"/admin"}))

    @app.post("/admin/write")
    async def admin_write(request):
        return Response.json({"ok": True})

    @app.post("/administrator/write")
    async def administrator_write(request):
        return Response.json({"ok": True})

    client = TestClient(app)
    check(
        "a write under /admin/ is exempt",
        client.post("/admin/write", json={}).status == 200,
    )
    check(
        "a write under /administrator/ is checked (403 without a token)",
        client.post("/administrator/write", json={}).status == 403,
    )


def test_cache_exclusion() -> None:
    print("\n── CacheMiddleware exclude ──")
    calls = {"/admin/page": 0, "/administrator": 0}
    app = HyperApp(title="path-prefix-cache")
    app.use(CacheMiddleware(LocMemCache(), ttl=60, exclude=["/admin"]))

    @app.get("/admin/page")
    async def admin_page(request):
        calls["/admin/page"] += 1
        return Response.text("admin")

    @app.get("/administrator")
    async def administrator(request):
        calls["/administrator"] += 1
        return Response.text("administrator")

    asyncio.run(app.startup())
    client = TestClient(app)
    for _ in range(2):
        client.get("/admin/page")
        client.get("/administrator")
    check(
        "an excluded path is served by its handler every time",
        calls["/admin/page"] == 2,
        str(calls),
    )
    check(
        "/administrator is not excluded — the second read is the cache's",
        calls["/administrator"] == 1,
        str(calls),
    )
    asyncio.run(app.shutdown())


def test_org_policy() -> None:
    print("\n── OrgPolicy.is_exempt ──")
    policy = OrgPolicy(exempt_paths=("/invites",))
    check(
        "the org policy's exempt routes follow the same rule",
        policy.is_exempt("/invites")
        and policy.is_exempt("/invites/abc")
        and not policy.is_exempt("/invites-backdoor"),
    )


def main() -> int:
    test_matching()
    test_csrf_exemption()
    test_cache_exclusion()
    test_org_policy()
    return finish()


if __name__ == "__main__":
    run_main(main)
