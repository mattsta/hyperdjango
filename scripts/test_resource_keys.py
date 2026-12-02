#!/usr/bin/env python3
# hyper-test: db_isolated
"""Resource keys: an organization-owned credential for one resource, read
from a declared transport, established as the organization's principal.

What this proves about ``hyperdjango.orgs.resource_keys``, through the
installed organization layer and ``TestClient``:

* a key minted inside an organization authenticates from each declared
  transport — a JSON body field, a header of its own, a bearer token on the
  transport's paths (the organization key layer leaves it alone), the
  password of HTTP Basic — and the request acts in THAT organization as a service
  (``via=service``), whatever ``x-org-id`` claims;
* the handler reads which key it was (``request_resource_key_id``);
* the route takes no ambient authority: no key → 401, a member's session
  cookie and no key → 401, an organization API key → 401;
* a key is read on its declared paths only: the same body elsewhere is
  anonymous;
* refusals: a forged key 401, a revoked key 401 at once, an expired key 401,
  a key whose scopes lack the route's 403, a key of an organization out of
  service 403;
* rotation: with an overlap both raw keys work, without one the old stops;
* bounds: past ``max_active_per_tenant`` a mint is ``ResourceKeyLimit``
  (409); the mixin and the transport refuse what would collide with the
  organization key (its prefix, its headers, declared signing keys);
* the key rows are the organization's: another organization does not see
  them.

Peak RSS: 178 MB measured (one application, a handful of rows).
"""

import asyncio
import base64
import sys
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _orgs_surface_app import (  # noqa: E402
    build_surface,
    close_database,
    make_user,
    open_database,
)

from hyperdjango.clock import utc_now
from hyperdjango.guard import Require, guard
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, create_table_for_model
from hyperdjango.orgs import OrgPolicy, OrgShape, SystemActor, org_context
from hyperdjango.orgs.context import require_org_id
from hyperdjango.orgs.resource_keys import (
    KeyTransport,
    ResourceKeyAuth,
    ResourceKeyLimit,
    TenantSignedKeyMixin,
    request_resource_key_id,
    resource_key,
)
from hyperdjango.orgs.roles import PERM_ORG_OPERATE
from hyperdjango.response import Response
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()
TABLE = "rk_probe_keys"


class ProbeKey(TenantSignedKeyMixin, TimestampMixin):
    max_active_per_tenant = 4

    class Meta:
        table = TABLE

    class TokenConfig:
        key_display_prefix = "rk_probe_"

    id: int = Field(primary_key=True, auto=True)
    widget: str = Field(default="")


TRANSPORT = KeyTransport(
    prefixes=("/hooks",),
    header="x-routing-key",
    bearer=True,
    basic=True,
    json_field="routing_key",
)


def _refused(build) -> str:
    try:
        build()
    except (TypeError, ValueError) as exc:
        return str(exc)
    return ""


def test_declarations() -> None:
    print("\n── Declarations that would collide with the organization key ──")
    check(
        "a transport may not read Authorization",
        "organization key"
        in _refused(lambda: KeyTransport(("/x",), header="Authorization")),
    )
    check(
        "…nor X-API-Key",
        "organization key"
        in _refused(lambda: KeyTransport(("/x",), header="X-API-Key")),
    )
    check(
        "a transport names somewhere to read",
        _refused(lambda: KeyTransport(("/x",))) != "",
    )
    check(
        "…and paths that are paths",
        _refused(lambda: KeyTransport(("x",), header="x-k")) != ""
        and _refused(lambda: KeyTransport(("/x/",), header="x-k")) != "",
    )

    def declares_keys() -> None:
        class Bad(TenantSignedKeyMixin, TimestampMixin):
            class Meta:
                table = "rk_bad_keys"

            class TokenConfig:
                keys = []
                key_display_prefix = "rk_bad_"

            id: int = Field(primary_key=True, auto=True)

    def org_prefix() -> None:
        class Bad(TenantSignedKeyMixin, TimestampMixin):
            class Meta:
                table = "rk_bad_prefix_keys"

            class TokenConfig:
                key_display_prefix = "sk_org_"

            id: int = Field(primary_key=True, auto=True)

    check("declared signing keys are refused", "signing" in _refused(declares_keys))
    check(
        "the organization key's prefix is refused",
        "prefix" in _refused(org_prefix),
    )


async def run_tests() -> None:
    db = await open_database(DB_URL)
    await create_table_for_model(ProbeKey, db=db)
    surface = None
    try:
        surface = _build(db)
        await _run(surface)
    finally:
        if surface is not None:
            surface.close()
        await db.execute(f"DROP TABLE IF EXISTS {TABLE} CASCADE")
        await close_database(db)


def _build(db):
    surface = build_surface(
        db,
        OrgPolicy.preset(OrgShape.WORKSPACES),
        identities=(ResourceKeyAuth(model=ProbeKey, transport=TRANSPORT),),
    )

    @surface.app.post("/hooks/event")
    @guard(
        resource_key(ProbeKey),
        Require.org_member(),
        Require.org_scope("events.write"),
    )
    async def hook(request):
        user = request.user
        return Response.json(
            {
                "org_id": require_org_id(),
                "key_id": request_resource_key_id(request, ProbeKey),
                "via": user.via.value,
                "username": user.username,
            }
        )

    @surface.app.post("/elsewhere")
    @guard(Require.org_member())
    async def elsewhere(request):
        return Response.json({"org_id": require_org_id()})

    return surface


async def _run(surface) -> None:
    service = surface.service
    maya = await make_user("rk_maya")
    tom = await make_user("rk_tom")
    acme = await service.create_org(maya, "rk-acme", "Acme")
    globex = await service.create_org(tom, "rk-globex", "Globex")
    with org_context(acme.id):
        minted = await ProbeKey.mint(
            by=maya.id,
            scopes="events.write",
            name="monitor",
            widget="api",
            db=surface.db,
        )
        narrow = await ProbeKey.mint(
            by=maya.id, scopes="events.read", widget="api", db=surface.db
        )
    raw = minted.raw_key
    key_id = minted.instance.id

    print("\n── Each declared transport authenticates, as the organization ──")
    client = surface.client()
    by_body = client.post("/hooks/event", json={"routing_key": raw, "x": 1})
    body = by_body.json() if by_body.status == 200 else {}
    check(
        "a JSON body field: 200, in the key's organization, as a service",
        by_body.status == 200
        and body.get("org_id") == acme.id
        and body.get("via") == "service",
        f"{by_body.status} {by_body.text()[:200]}",
    )
    check("…and the handler reads which key", body.get("key_id") == key_id, str(body))
    by_header = client.post("/hooks/event", json={}, headers={"x-routing-key": raw})
    check("a header of its own", by_header.status == 200, by_header.text()[:200])
    basic = base64.b64encode(f"alertmanager:{raw}".encode()).decode()
    by_basic = client.post(
        "/hooks/event", json={}, headers={"authorization": f"Basic {basic}"}
    )
    check("the password of HTTP Basic", by_basic.status == 200, by_basic.text()[:200])
    by_bearer = client.post(
        "/hooks/event", json={}, headers={"authorization": f"Bearer {raw}"}
    )
    check(
        "a bearer token on the transport's paths, past the organization key layer",
        by_bearer.status == 200 and by_bearer.json().get("org_id") == acme.id,
        by_bearer.text()[:200],
    )
    claimed = client.post(
        "/hooks/event",
        json={"routing_key": raw},
        headers={"x-org-id": str(globex.id)},
    )
    check(
        "a header naming another organization does not move the key",
        claimed.status == 200 and claimed.json().get("org_id") == acme.id,
        claimed.text()[:200],
    )

    print("\n── No ambient authority ──")
    anonymous = surface.client().post("/hooks/event", json={})
    check("no key: 401", anonymous.status == 401, anonymous.text()[:200])
    member = surface.client("rk_maya").post("/hooks/event", json={})
    check(
        "a member's session and no key: 401", member.status == 401, member.text()[:200]
    )
    org_key = await service.create_api_key(maya, acme, name="ops", scopes="*")
    with_org_key = surface.key_client(org_key[1]).post("/hooks/event", json={})
    check(
        "an organization API key: 401",
        with_org_key.status == 401,
        with_org_key.text()[:200],
    )
    outside = surface.client().post("/elsewhere", json={"routing_key": raw})
    check(
        "the same body on an undeclared path is not read: anonymous",
        outside.status == 401,
        outside.text()[:200],
    )

    print("\n── Refusals ──")
    forged = surface.client().post(
        "/hooks/event", json={"routing_key": "rk_probe_" + "A" * 40}
    )
    check("a forged key: 401", forged.status == 401, forged.text()[:200])
    scoped_out = surface.client().post(
        "/hooks/event", json={"routing_key": narrow.raw_key}
    )
    check(
        "a key without the route's scope: 403",
        scoped_out.status == 403,
        scoped_out.text()[:200],
    )
    with org_context(acme.id):
        stale = await ProbeKey.mint(
            by=maya.id,
            scopes="events.write",
            expires_at=utc_now() - timedelta(seconds=1),
            db=surface.db,
        )
    expired = surface.client().post("/hooks/event", json={"routing_key": stale.raw_key})
    check("an expired key: 401", expired.status == 401, expired.text()[:200])

    print("\n── Rotation and revocation ──")
    with org_context(acme.id):
        rotated = await ProbeKey.rotate(
            key_id, overlap=timedelta(hours=1), db=surface.db
        )
    assert rotated is not None
    old = surface.client().post("/hooks/event", json={"routing_key": raw})
    new = surface.client().post("/hooks/event", json={"routing_key": rotated.raw_key})
    check(
        "inside the overlap both the old and the new key work",
        old.status == 200 and new.status == 200,
        f"{old.status} {new.status}",
    )
    with org_context(acme.id):
        again = await ProbeKey.rotate(key_id, overlap=timedelta(0), db=surface.db)
    assert again is not None
    gone = surface.client().post("/hooks/event", json={"routing_key": rotated.raw_key})
    current = surface.client().post("/hooks/event", json={"routing_key": again.raw_key})
    check(
        "a rotation with no overlap ends the replaced key at once",
        gone.status == 401 and current.status == 200,
        f"{gone.status} {current.status}",
    )
    with org_context(acme.id):
        revoked = await ProbeKey.revoke(key_id, db=surface.db)
    after = surface.client().post("/hooks/event", json={"routing_key": again.raw_key})
    check(
        "a revoked key is refused on the next request",
        revoked and after.status == 401,
        f"{revoked} {after.status}",
    )

    print("\n── Bounds and tenancy ──")
    with org_context(acme.id):
        # Minted before the bound is reached, for the out-of-service check.
        live = await ProbeKey.mint(by=maya.id, scopes="events.write", db=surface.db)
        limited = ""
        try:
            for _ in range(5):
                await ProbeKey.mint(by=maya.id, scopes="events.write", db=surface.db)
        except ResourceKeyLimit as exc:
            limited = str(exc)
    check("past max_active_per_tenant a mint is refused", limited != "", limited)
    with org_context(globex.id):
        seen = await ProbeKey.objects.using(surface.db).count()
    check("another organization sees none of the keys", seen == 0, str(seen))

    print("\n── An organization out of service ──")
    operator = SystemActor("rk-test", frozenset({PERM_ORG_OPERATE}))
    await service.set_org_active(operator, acme, False, reason="test")
    out = surface.client().post("/hooks/event", json={"routing_key": live.raw_key})
    check(
        "a key of an organization out of service: 403",
        out.status == 403,
        out.text()[:200],
    )


def main() -> bool:
    test_declarations()
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
