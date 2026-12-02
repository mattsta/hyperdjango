#!/usr/bin/env python3
"""What one install_organizations() call wired is answerable, not inferable.

One call installs up to three middlewares, a startup hook, a readiness check, a
login-time session enricher, five guard requirements, optionally a
personal-organization signal receiver, a router of eleven routes and five admin
registrations — and handed back an OrgService with no way to ask which of those
happened. ``hyper routes`` showed the routes. Nothing showed the rest, so "is
quota enforcement on in staging" was a question answered by reading the
service's source and the settings it read at import time.

It now builds an OrgInstallation — frozen, and carrying the EFFECTIVE policy
rather than the object the application passed, since the installer adds the
onboarding exemptions its own mounted routes need — logs one line naming all of
it at install, and exposes it as describe_organizations(app).

The same call had a second gap of the same kind. ``admin=`` with
``mount_routes=False`` is a plausible combination — an application writing its
own routes against OrgService while still wanting the panel — and the installer
handled it by passing an EMPTY switch prefix to the admin, which rendered a
sidebar entry whose every button posts to ``/orgs/{slug}/switch``: a path that
is not mounted. A dead button, offered to an administrator as though it worked,
with no warning anywhere. The switcher is now offered only when there is a
route for it to post to, and ``switch_url_prefix=`` says where that route is for
an application that wrote its own.

This asserts both against real installations: the report matches what was
actually installed in four configurations, and the switcher is offered exactly
when its route exists.

# hyper-test: db_isolated
"""

import asyncio

from hyperdjango import HyperApp
from hyperdjango.admin import HyperAdmin
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.auth.user import drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.metering import MeterEngine
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field
from hyperdjango.orgs import (
    OrgAPIKeyMixin,
    OrgInstallation,
    OrgPolicy,
    Plan,
    PlanRegistry,
    describe_organizations,
    drop_org_tables,
    install_organizations,
    uninstall_organizations,
)
from hyperdjango.signing import SigningKey
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

SECRET = "orgs-install-report-secret-0123456789"
SWITCHER_LINK = "Switch organization"

#: Stands in for a report that was not produced, so every check below reports
#: what it expected instead of the first one raising.
_NOTHING = OrgInstallation(policy=OrgPolicy())


class ReportKey(OrgAPIKeyMixin, TimestampMixin):
    """A concrete key model, so the key middleware is part of an installation."""

    class Meta:
        table = "orgs_install_report_keys"

    class TokenConfig:
        keys = [SigningKey(secret="orgs-install-report-key-secret-0123", version=1)]
        key_display_prefix = "sk_report_"

    id: int = Field(primary_key=True, auto=True)


def _plans() -> PlanRegistry:
    registry = PlanRegistry()
    registry.register(
        Plan(name="free", seats=3, entitlements=frozenset()), default=True
    )
    return registry


def _app(title: str) -> tuple[HyperApp, SessionAuth]:
    app = HyperApp(title=title, database=DB_URL)
    auth = SessionAuth(secret=SECRET)
    app.use(auth)
    return app, auth


def _nav_labels(admin: HyperAdmin) -> list[str]:
    """The sidebar entries the admin offers, as an administrator sees them."""
    return [link.label for link in admin._nav_links]


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)

        print("\n── The full shape ──")
        full, _ = _app("report-full")
        full._db = db
        full_admin = HyperAdmin(full, prefix="/admin", secret_key=SECRET)
        engine = MeterEngine(db)
        install_organizations(
            full,
            policy=OrgPolicy(require_org=False),
            plans=_plans(),
            api_key_model=ReportKey,
            meter_engine=engine,
            admin=full_admin,
            routes_prefix="/api",
        )
        reported = describe_organizations(full)
        check("an installed application has a report", reported is not None)
        # A missing report must fail as the checks below, naming what each
        # expected, rather than as an AttributeError three lines down.
        wired = reported if reported is not None else _NOTHING
        check(
            "naming the middleware it installed, in request order",
            wired.middleware
            == ("OrgAPIKeyAuth", "TenantMiddleware", "MeteringMiddleware"),
            str(wired.middleware),
        )
        installed = [type(mw).__name__ for mw in full._middleware._middleware]
        check(
            "which is what the application really carries",
            installed == ["SessionAuth", *wired.middleware],
            str(installed),
        )
        check(
            "it counts the routes it mounted, where it mounted them",
            wired.routes_mounted > 0 and wired.routes_prefix == "/api",
            f"{wired.routes_mounted}@{wired.routes_prefix}",
        )
        check(
            "and that is how many the router gained",
            # /api/orgs/…, and the deletion and export routes (/api/org-…) that
            # stay outside the claim path; the four /invites routes are neither.
            len([r for r in full.router.routes() if "/api/org" in str(r)])
            >= wired.routes_mounted - 4,
            str(wired.routes_mounted),
        )
        check("it says the admin was registered", wired.admin is True)
        check("with a switcher, since the switch route is mounted", wired.switcher)
        check(
            "it names the readiness component",
            wired.health_check == "organizations",
            wired.health_check,
        )
        check("it says plans were supplied", wired.plans is True)
        check("and that usage is metered", wired.metered is True)
        check(
            "the policy is the EFFECTIVE one, with the onboarding exemptions",
            "/api/orgs/" in wired.policy.exempt_paths
            and "/api/invites/" in wired.policy.exempt_paths,
            str(wired.policy.exempt_paths),
        )
        summary = wired.summary()
        for fragment in ("middleware=", "routes=", "admin=", "readiness=", "plans="):
            check(f"the log line states {fragment}", fragment in summary, summary)
        check(
            "the switcher is in the admin sidebar",
            SWITCHER_LINK in _nav_labels(full_admin),
            str(_nav_labels(full_admin)),
        )
        uninstall_organizations(full)
        check(
            "and an uninstalled application has no report",
            describe_organizations(full) is None,
        )

        print("\n── The bare shape ──")
        bare, _ = _app("report-bare")
        bare._db = db
        install_organizations(
            bare, policy=OrgPolicy(require_org=False), mount_routes=False
        )
        lean = describe_organizations(bare) or _NOTHING
        check(
            "with no key model, only the tenant resolver is installed",
            lean.middleware == ("TenantMiddleware",),
            str(lean.middleware),
        )
        check(
            "no routes are reported when none were mounted",
            lean.routes_mounted == 0 and lean.routes_prefix == "",
            f"{lean.routes_mounted}@{lean.routes_prefix}",
        )
        check("no admin", lean.admin is False and lean.switcher is False)
        check("no plans", lean.plans is False)
        check("no metering, and so no enforcement", not lean.metered)
        check(
            "and its summary says so rather than omitting it",
            "routes=none" in lean.summary() and "metering=off" in lean.summary(),
            lean.summary(),
        )
        uninstall_organizations(bare)

        print("\n── An admin with no routes to switch through ──")
        no_routes, _ = _app("report-admin-only")
        no_routes._db = db
        admin_only = HyperAdmin(no_routes, prefix="/admin", secret_key=SECRET)
        install_organizations(
            no_routes,
            policy=OrgPolicy(require_org=False),
            admin=admin_only,
            mount_routes=False,
        )
        offered = describe_organizations(no_routes) or _NOTHING
        check("the admin is still registered", offered.admin is True)
        check(
            "but no switcher is offered, because nothing would answer it",
            offered.switcher is False,
        )
        check(
            "so the sidebar has no dead entry",
            SWITCHER_LINK not in _nav_labels(admin_only),
            str(_nav_labels(admin_only)),
        )
        uninstall_organizations(no_routes)

        print("\n── An application that wrote its own switch route ──")
        own, _ = _app("report-own-switch")
        own._db = db
        own_admin = HyperAdmin(own, prefix="/admin", secret_key=SECRET)
        install_organizations(
            own,
            policy=OrgPolicy(require_org=False),
            admin=own_admin,
            mount_routes=False,
            switch_url_prefix="/account",
        )
        named = describe_organizations(own) or _NOTHING
        check(
            "naming where its switch route lives brings the switcher back",
            named.switcher is True,
        )
        check(
            "and the sidebar offers it again",
            SWITCHER_LINK in _nav_labels(own_admin),
            str(_nav_labels(own_admin)),
        )
        uninstall_organizations(own)
    finally:
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
