# hyper-test: db_isolated
"""The organizational layer answers the readiness probe.

What was wrong
--------------
Every service mounts ``/health`` and ``/ready``, and not one of them registered
a check for the organizational layer. ``install_organizations`` builds the
whole layer from a startup hook — the four tables, the seeded role templates,
the API-key table, the metering tables and the declared meter — and a startup
hook that fails part-way through does not stop the process listening. So a
worker whose ``ensure_org_roles`` never ran, or whose meters were never
declared, reported ``{"status": "ok"}`` on ``/ready``, the load balancer put it
in rotation, and every membership write and every ``set_plan`` on it failed.

What this proves
----------------
* After installation the readiness probe reports an ``organizations``
  component, and it is ``ok`` on a correctly prepared database.
* Dropping the membership table flips the SAME probe to ``unhealthy`` with a
  503 and names the component that failed, so the answer changes with the
  facts rather than being a constant.
* Removing the seeded role templates — the half-built shape a failed startup
  hook actually leaves — flips it too, which a "do the tables exist" check
  alone would have missed.
* Liveness is untouched: ``/health`` stays 200 through all of it, because a
  process with a broken layer is not a process to restart.
* ``uninstall_organizations`` takes the component back out, so an application
  built and torn down in one process does not leave a check behind reporting
  on a layer that is gone.

Run: uv run hyper-test orgs_readiness
"""

import asyncio

from hyperdjango import HyperApp
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.auth.user import Group, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.orgs import install_organizations, uninstall_organizations
from hyperdjango.orgs.models import (
    Membership,
    drop_org_tables,
    ensure_org_tables,
)
from hyperdjango.orgs.policy import OrgPolicy
from hyperdjango.orgs.roles import role_group_name
from hyperdjango.orgs.service import (
    ORG_ROLE_PERMISSIONS,
    OrgService,
    ensure_org_roles,
)
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.write_authority import authority_objects

DB_URL = isolated_database_url()

SECRET = "orgs-readiness-test-secret-0123456789"
COMPONENT = "organizations"


def _probe(client: TestClient) -> tuple[int, dict[str, object]]:
    response = client.get("/ready")
    return response.status, response.json()


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)

    app = HyperApp(title="orgs-readiness-fixture", database=DB_URL)
    app._db = db
    app.use(SessionAuth(secret=SECRET))

    try:
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)
        await ensure_org_roles(db)

        install_organizations(
            app, policy=OrgPolicy(require_org=False), mount_routes=False
        )
        app.mount_health()
        client = TestClient(app)

        print("\n── a prepared deployment is ready ──")
        status, body = _probe(client)
        checks = body["checks"]
        check(
            "the readiness probe reports the organizations component",
            COMPONENT in checks,
            str(sorted(checks)),
        )
        check(
            "and it is ok on a prepared database",
            checks.get(COMPONENT) == "ok" and status == 200,
            f"{status} {body}",
        )
        check("liveness is 200", client.get("/health").status == 200)

        print("\n── seeded roles gone: half-built, and it says so ──")
        removed = (
            # authority-write: the half-installed state under test — the seeded
            # role templates gone — is one the organization service never leaves
            await authority_objects(Group, OrgService)
            .using(db)
            .filter(
                name__in=[role_group_name(role) for role in ORG_ROLE_PERMISSIONS],
                tenant_id__isnull=True,
            )
            .delete()
        )
        check("the role templates were actually removed", removed >= 1, str(removed))
        status, body = _probe(client)
        check(
            "readiness flips to unhealthy when the role templates are missing",
            status == 503 and body["checks"].get(COMPONENT) != "ok",
            f"{status} {body}",
        )
        check(
            "liveness is still 200 — the process is alive, just not ready",
            client.get("/health").status == 200,
        )

        await ensure_org_roles(db)
        status, body = _probe(client)
        check(
            "re-seeding the roles makes it ready again",
            status == 200 and body["checks"].get(COMPONENT) == "ok",
            f"{status} {body}",
        )

        print("\n── membership table gone: not ready ──")
        await db.execute(f"DROP TABLE IF EXISTS {Membership._meta.table} CASCADE")
        status, body = _probe(client)
        check(
            "readiness flips to unhealthy when the membership table is dropped",
            status == 503 and body["checks"].get(COMPONENT) != "ok",
            f"{status} {body}",
        )
        check(
            "and the failing component is named",
            body["checks"].get(COMPONENT) in {"unhealthy", "error"},
            str(body["checks"]),
        )
        check(
            "liveness is still 200",
            client.get("/health").status == 200,
        )

        print("\n── uninstalling takes the component back out ──")
        await ensure_org_tables(db)
        check(
            "uninstall reports there was an installation", uninstall_organizations(app)
        )
        status, body = _probe(client)
        check(
            "the organizations component is gone from the probe",
            COMPONENT not in body["checks"],
            str(sorted(body["checks"])),
        )
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
