#!/usr/bin/env python3
# hyper-test: e2e
"""End-to-end proof that OrgAPIKeyAuth sets request.api_principal on BOTH paths.

The dual-dispatch history in this repo is that a middleware verified only
through the ASGI path ships broken on the native Zig serving path (or the
reverse), because the two construct the Request object differently. This file
drives one app, with one organization API key, twice:

  1. over real HTTP against the native server (AppRunner subprocess), and
  2. in process through the ASGI-side TestClient,

and asserts the handler sees the same principal — organization, creating user,
scopes and organization roles — both times.

The schema comes from ``hyper setup``, the way an operator provisions it, so
the tables this runs against are the ones the model definitions describe rather
than the ones a package-internal DDL helper happens to build.

Usage:
    uv run hyper-test orgs_api_keys_e2e
    DATABASE_URL=... uv run python scripts/test_orgs_api_keys_e2e.py
"""

import asyncio
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import TEST_PORTS, AppRunner, http_get  # noqa: E402

from hyperdjango import HyperApp  # noqa: E402
from hyperdjango.auth.permissions import PermissionChecker  # noqa: E402
from hyperdjango.auth.user import User  # noqa: E402
from hyperdjango.database import Database, set_db  # noqa: E402
from hyperdjango.mixins import TimestampMixin  # noqa: E402
from hyperdjango.models import Field  # noqa: E402
from hyperdjango.orgs.api_keys import OrgAPIKeyAuth, OrgAPIKeyMixin  # noqa: E402
from hyperdjango.orgs.models import Membership, Organization  # noqa: E402
from hyperdjango.signing import SigningKey  # noqa: E402
from hyperdjango.tenantref import TenantKey
from hyperdjango.testing import TestClient  # noqa: E402
from hyperdjango.testkit import (
    check,
    finish,
    hyper_setup,
    isolated_database_url,
    run_main,
)  # noqa: E402
from hyperdjango.testkit.reads import (  # noqa: E402
    JSONObject,
    field,
    nullable_obj,
    strs,
)

PORT = TEST_PORTS["orgs_api_keys"]
# env-boundary: suite-local database locator, the same one every e2e file
# resolves, not a framework configuration read.
DB_URL = isolated_database_url()
TABLE = "oak_e2e_keys"
ROLE = "org-admin"
USERNAME = "e2e-member"
ORG_SLUG = "e2e-org"

SELF = "test_orgs_api_keys_e2e"


class OrgKey(OrgAPIKeyMixin, TimestampMixin):
    """The application's concrete organization key model."""

    class Meta:
        table = TABLE

    class TokenConfig:
        keys = [SigningKey(secret="org-api-key-e2e-secret-0123456789", version=1)]
        key_display_prefix = "sk_oake_"

    id: int = Field(primary_key=True, auto=True)


# ── App under test ───────────────────────────────────────────────────────────
# OrgAPIKeyAuth is installed ahead of any tenant resolution, exactly as
# documented: it states who the caller is, the resolver decides what the
# request is scoped to.
app = HyperApp(title="orgs-api-key-fixture", database=DB_URL)
app.use(OrgAPIKeyAuth(model=OrgKey))


@app.get("/_ready")
async def ready(request):
    return {"ok": True}


@app.get("/whoami")
async def whoami(request):
    """Report the principal the middleware established, or that there is none."""
    principal = request.api_principal
    if principal is None:
        return {"principal": None}
    return {
        "principal": {
            "org_id": principal.org_id,
            "user_id": principal.user_id,
            "scopes": sorted(principal.scopes),
            "via": principal.via,
            "org_roles": sorted(principal.org_roles),
        }
    }


async def seed(db) -> None:
    """The fixture ``hyper setup --seed`` runs: one member, one organization.

    The API key is NOT minted here: a raw key exists only at creation and this
    runs in the provisioning subprocess, so the key is minted by the test
    process against the rows this leaves behind.
    """
    user = await User.objects.using(db).create(
        username=USERNAME, email="e2e@example.com", password_hash="x"
    )
    # authority-write: a fixture organization; this file tests keys end to end, not how one is created
    org = await Organization.objects.using(db).create(slug=ORG_SLUG, name="E2E Org")
    # A key acts as its creator, and only while the creator is an ACTIVE
    # member: without a membership row the key is refused.
    # authority-write: fixture seeding the key creator's active membership; key verification needs a live creator and the test is not about membership writes
    await Membership.objects.using(db).create(user_id=user.id, org_id=org.id)
    checker = PermissionChecker(db)
    group = await checker.ensure_group(ROLE, tenant=TenantKey.org(org.id))
    await checker.grant_role(user.id, group, tenant=TenantKey.org(org.id))


def _child_env() -> dict[str, str]:
    """The environment a child process needs to import this file by name."""
    scripts_dir = str(Path(__file__).resolve().parent)
    # env-boundary: making this file importable in a subprocess is a process
    # invocation concern, not a framework configuration read.
    existing = os.environ.get("PYTHONPATH", "")
    env = dict(os.environ)
    env["PYTHONPATH"] = scripts_dir + (os.pathsep + existing if existing else "")
    env["DATABASE_URL"] = DB_URL
    return env


def provision() -> None:
    """Create the schema from the model definitions and seed it."""
    hyper_setup(f"{SELF}:app", seed=f"{SELF}:seed", drop=True, env=_child_env())


async def _mint() -> tuple[Database, int, int, str]:
    """Open the key the test calls with; return (db, org_id, user_id, raw_key)."""
    db = Database(DB_URL, max_size=3)
    await db.connect()
    set_db(db)
    user = await User.objects.using(db).filter(username=USERNAME).first()
    org = await Organization.objects.using(db).filter(slug=ORG_SLUG).first()
    result = await OrgKey.generate(
        org_id=org.id, created_by_user_id=user.id, name="e2e", scopes="read,write"
    )
    return db, org.id, user.id, result.raw_key


def _check_principal(
    label: str, payload: JSONObject, org_id: int, user_id: int
) -> None:
    principal = nullable_obj(payload, "principal")
    check(f"{label}: principal present", principal is not None, repr(payload))
    if principal is None:
        return
    check(
        f"{label}: organization",
        field(principal, "org_id", int) == org_id,
        repr(principal),
    )
    check(f"{label}: creating user", field(principal, "user_id", int) == user_id)
    check(f"{label}: scopes", strs(principal, "scopes") == ["read", "write"])
    check(f"{label}: via", field(principal, "via", str) == "api_key")
    check(f"{label}: org roles", strs(principal, "org_roles") == [ROLE])


def _run_native(org_id: int, user_id: int, raw_key: str) -> None:
    """Drive the native serving path over real HTTP."""
    env = _child_env()
    with AppRunner(
        f"{SELF}:app",
        port=PORT,
        env={"PYTHONPATH": env["PYTHONPATH"], "DATABASE_URL": DB_URL},
    ) as runner:
        r = http_get(
            runner.url("/whoami"), headers={"Authorization": f"Bearer {raw_key}"}
        )
        check("native: 200", r.status == 200, f"status={r.status} body={r.body!r}")
        if r.status == 200:
            _check_principal("native", r.expect(200), org_id, user_id)

        # X-API-Key reaches the same principal on the native path.
        alt = http_get(runner.url("/whoami"), headers={"X-API-Key": raw_key})
        check("native alt-header: 200", alt.status == 200, f"status={alt.status}")
        if alt.status == 200:
            _check_principal("native alt-header", alt.expect(200), org_id, user_id)

        # No key: the request is served, with no principal — never a 500.
        none = http_get(runner.url("/whoami"))
        check("native keyless: 200", none.status == 200, f"status={none.status}")
        if none.status == 200:
            check(
                "native keyless: no principal",
                nullable_obj(none.expect(200), "principal") is None,
            )

        # A forged key fails closed on the native path.
        bad = http_get(
            runner.url("/whoami"),
            headers={"Authorization": "Bearer sk_oake_" + "A" * 48},
        )
        check("native forged key: 401", bad.status == 401, f"status={bad.status}")


def _run_asgi(org_id: int, user_id: int, raw_key: str) -> None:
    """Drive the same app through the in-process ASGI-side TestClient."""
    client = TestClient(app)
    resp = client.get("/whoami", headers={"authorization": f"Bearer {raw_key}"})
    check("asgi: 200", resp.status == 200, f"status={resp.status}")
    if resp.status == 200:
        _check_principal("asgi", resp.json(), org_id, user_id)

    keyless = client.get("/whoami")
    check("asgi keyless: 200", keyless.status == 200)
    if keyless.status == 200:
        check(
            "asgi keyless: no principal",
            nullable_obj(keyless.json(), "principal") is None,
        )

    forged = client.get(
        "/whoami", headers={"authorization": "Bearer sk_oake_" + "A" * 48}
    )
    check("asgi forged key: 401", forged.status == 401, f"status={forged.status}")


def _main() -> bool:
    provision()
    db, org_id, user_id, raw_key = asyncio.run(_mint())
    try:
        _run_native(org_id, user_id, raw_key)
        _run_asgi(org_id, user_id, raw_key)
    finally:
        asyncio.run(db.disconnect())
    return finish()


if __name__ == "__main__":
    run_main(_main)
