# hyper-test: db_isolated
"""Tests for hyperdjango.orgs.metering — organization metering accounts.

Proves against a real database:
  1. The three account id shapes and a parse round-trip; foreign strings are
     refused rather than guessed at
  2. Provisioning is idempotent, links a member account to its organization,
     and never erases a display name it was not given
  3. Eight concurrent provisionings of the same account produce one row and
     no error
  3b. ``ensure_org_meters`` is idempotent, agrees with the installer's meter
     name, and leaves the meter immediately usable for quotas and events
  4. resolve_account precedence: API key with a creating user, API key
     without one, session user in an organization, user with no organization,
     anonymous — on BOTH Request construction paths
  5. Member events roll up into org_usage, and an organization quota rejects a
     member's request end to end through MeteringMiddleware
  6. member_usage_breakdown is keyed by user id, includes a member with no
     usage, and keeps a deactivated member's history in both views

Run: uv run hyper-test orgs_metering
"""

import asyncio
from datetime import UTC, datetime, timedelta

from hyperdjango.keybuilder import injective_join
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

METER = "om_test_requests"

_METERING_TABLES = (
    "hyper_meter_event_values",
    "hyper_meter_events",
    "hyper_meter_aggregates",
    "hyper_meter_quotas",
    "hyper_meter_accounts",
    "hyper_meter_dimensions",
    "hyper_meters",
)


def _fails(fn, *args) -> Exception | None:
    """Call ``fn`` and return the exception it raised, or None."""
    try:
        fn(*args)
    except Exception as exc:
        return exc
    return None


async def main() -> bool:
    import hyperdjango.orgs as orgs_package
    from hyperdjango.app import HyperApp
    from hyperdjango.auth.user import AnonymousUser, SessionUser
    from hyperdjango.database import Database, set_db
    from hyperdjango.metering import (
        DimensionSpec,
        MeterAccount,
        MeterEngine,
        MeteringMiddleware,
    )
    from hyperdjango.orgs.metering import (
        HTTP_REQUESTS_METER,
        AccountRef,
        deactivate_member_account,
        ensure_org_meters,
        member_account,
        member_usage_breakdown,
        org_account,
        org_usage,
        parse_account,
        provision_member_account,
        provision_org_account,
        resolve_account,
        user_account,
    )
    from hyperdjango.orgs.principal import OrgPrincipal
    from hyperdjango.request import Request
    from hyperdjango.response import Response
    from hyperdjango.testing import TestClient

    db = Database(DB_URL, max_size=10)
    await db.connect()
    set_db(db)

    engine = MeterEngine(db)
    await engine.ensure_tables()
    for table in _METERING_TABLES:
        await db.execute(f"DELETE FROM {table}")
    await engine.define_meter(
        METER, [DimensionSpec("requests", "counter", "req", "sum")]
    )

    org = 7
    alice, bob, carol = 11, 12, 13
    # Monthly aggregates are stamped at the start of the month, so the report
    # window has to reach back past it, not just past "now".
    window_start = datetime.now(UTC) - timedelta(days=90)
    window_end = datetime.now(UTC) + timedelta(days=1)

    try:
        print("\n── Account ids ──")
        # The ids are a length-prefixed join of their components, so a
        # component that ever stops being an integer cannot collide with a
        # boundary. The shapes are asserted through the same encoder the
        # readers decode with, not as opaque literals.
        check(
            "organization id shape",
            org_account(org) == injective_join(("org", "7")),
            org_account(org),
        )
        check(
            "member id shape",
            member_account(alice, org) == injective_join(("user", "11", "org", "7")),
            member_account(alice, org),
        )
        check(
            "organization-less user id shape",
            user_account(alice) == injective_join(("user", "11")),
            user_account(alice),
        )
        check(
            "a component carrying the separator cannot forge another identity",
            injective_join(("user", "11|3", "org", "7"))
            != injective_join(("user", "11", "3", "org", "7")),
        )
        check(
            "a member id is not a user id",
            member_account(alice, org) != user_account(alice),
        )

        check(
            "organization id round-trips",
            parse_account(org_account(org)) == AccountRef("org", org, None),
        )
        check(
            "member id round-trips",
            parse_account(member_account(alice, org))
            == AccountRef("member", org, alice),
        )
        check(
            "user id round-trips",
            parse_account(user_account(alice)) == AccountRef("user", None, alice),
        )
        for foreign in ("acme", "org:acme", "user:11:team:3", "org:7:extra", ""):
            check(
                f"a foreign account id is refused: {foreign!r}",
                isinstance(_fails(parse_account, foreign), ValueError),
            )

        print("\n── Provisioning ──")
        org_acct = await provision_org_account(org, display_name="Acme")
        check("organization account created", org_acct.account_id == org_account(org))
        check("organization account type", org_acct.account_type.value == "org")
        check(
            "organization account is its own root", org_acct.parent_account_id is None
        )
        check("organization account carries the tenant", org_acct.tenant_id == org)

        member_acct = await provision_member_account(alice, org, display_name="Alice")
        check(
            "member account created",
            member_acct.account_id == member_account(alice, org),
        )
        check("member account type", member_acct.account_type.value == "user")
        check(
            "member account parented to the organization",
            member_acct.parent_account_id == org_account(org),
        )
        check("member account carries the tenant", member_acct.tenant_id == org)

        again = await provision_org_account(org)
        check("re-provisioning returns the same row", again.id == org_acct.id)
        check("re-provisioning keeps the display name", again.display_name == "Acme")
        check(
            "re-provisioning creates no second row",
            await MeterAccount.objects.filter(account_id=org_account(org)).count() == 1,
        )
        renamed = await provision_org_account(org, display_name="Acme Inc")
        check("a supplied display name is written", renamed.display_name == "Acme Inc")

        print("\n── Concurrent provisioning of one account ──")
        results = await asyncio.gather(
            *(provision_member_account(bob, org) for _ in range(8)),
            return_exceptions=True,
        )
        errors = [r for r in results if isinstance(r, BaseException)]
        check("no concurrent provisioning raised", not errors, repr(errors[:1]))
        check(
            "concurrent provisioning produced exactly one row",
            await MeterAccount.objects.filter(
                account_id=member_account(bob, org)
            ).count()
            == 1,
        )

        print("\n── ensure_org_meters ──")
        check(
            "the installer and the helper name the same meter",
            orgs_package.HTTP_REQUESTS_METER == HTTP_REQUESTS_METER,
            f"{orgs_package.HTTP_REQUESTS_METER!r} != {HTTP_REQUESTS_METER!r}",
        )

        await ensure_org_meters(engine)
        await ensure_org_meters(engine)
        defined = await db.query_one(
            "SELECT COUNT(*) AS n FROM hyper_meters WHERE name = $1",
            HTTP_REQUESTS_METER,
        )
        check(
            "the helper is idempotent — one meter row after two calls",
            defined["n"] == 1,
            f"{defined['n']} rows",
        )
        dims = await db.query(
            "SELECT d.name FROM hyper_meter_dimensions d "
            "JOIN hyper_meters m ON m.id = d.meter_id WHERE m.name = $1",
            HTTP_REQUESTS_METER,
        )
        check(
            "it declares the requests dimension exactly once",
            [row["name"] for row in dims] == ["requests"],
            str([row["name"] for row in dims]),
        )

        # Usable, not merely present: a quota can be set on it and an event
        # recorded against it — which is what set_plan needs and what fails
        # with "Meter not found" when nobody declared the meter.
        await engine.set_quota(
            org_account(org), HTTP_REQUESTS_METER, "requests", "monthly", 10.0
        )
        await engine.record(HTTP_REQUESTS_METER, org_account(org), {"requests": 1})
        served = await engine.query_hierarchy(
            HTTP_REQUESTS_METER,
            org_account(org),
            "requests",
            "monthly",
            window_start,
            window_end,
        )
        check(
            "the meter is usable right after the helper runs",
            served.value_sum == 1.0,
            f"sum={served.value_sum}",
        )

        print("\n── resolve_account precedence ──")
        key_req = Request(method="GET", path="/")
        key_req.api_principal = OrgPrincipal(
            org_id=org, user_id=alice, scopes=frozenset({"*"}), via="api_key"
        )
        check(
            "an API key with a creating user meters that member",
            resolve_account(key_req) == member_account(alice, org),
        )

        svc_req = Request(method="GET", path="/")
        svc_req.api_principal = OrgPrincipal(
            org_id=org, user_id=None, scopes=frozenset(), via="api_key"
        )
        check(
            "an API key with no creating user meters the organization",
            resolve_account(svc_req) == org_account(org),
        )

        # A principal wins over the session user: the key pins the organization.
        both_req = Request(method="GET", path="/")
        both_req.user = SessionUser({"id": carol, "active_org_id": 99})
        both_req.api_principal = svc_req.api_principal
        check(
            "the principal takes precedence over the session user",
            resolve_account(both_req) == org_account(org),
        )

        member_req = Request(method="GET", path="/")
        member_req.user = SessionUser({"id": alice, "active_org_id": org})
        check(
            "a session user in an organization meters as a member",
            resolve_account(member_req) == member_account(alice, org),
        )

        solo_req = Request(method="GET", path="/")
        solo_req.user = SessionUser({"id": carol})
        check(
            "a user with no organization meters as itself",
            resolve_account(solo_req) == user_account(carol),
        )

        anon_req = Request(method="GET", path="/")
        anon_req.user = AnonymousUser()
        check("an anonymous user meters nothing", resolve_account(anon_req) is None)
        check(
            "a request with no user at all meters nothing",
            resolve_account(Request(method="GET", path="/")) is None,
        )

        asgi_req = Request.from_asgi(
            {
                "type": "http",
                "method": "GET",
                "path": "/",
                "headers": [],
                "query_string": b"",
            }
        )
        asgi_req.user = SessionUser({"id": alice, "active_org_id": org})
        check(
            "an ASGI-constructed request resolves identically",
            resolve_account(asgi_req) == member_account(alice, org),
        )

        print("\n── Rollup ──")
        await engine.record(METER, member_account(alice, org), {"requests": 3})
        await engine.record(METER, member_account(bob, org), {"requests": 2})
        await engine.record(METER, org_account(org), {"requests": 1})
        # A user outside the organization must not leak into its total.
        await engine.record(METER, user_account(carol), {"requests": 100})

        total = await org_usage(
            engine, org, METER, "requests", "monthly", window_start, window_end
        )
        check(
            "member usage rolls up to the organization",
            total.value_sum == 6.0,
            f"sum={total.value_sum}",
        )

        breakdown = await member_usage_breakdown(
            engine, org, METER, "requests", "monthly", window_start, window_end
        )
        check("breakdown is keyed by user id", set(breakdown) == {alice, bob})
        check("alice's usage", breakdown[alice].value_sum == 3.0)
        check("bob's usage", breakdown[bob].value_sum == 2.0)

        await provision_member_account(carol, org)
        idle = await member_usage_breakdown(
            engine, org, METER, "requests", "monthly", window_start, window_end
        )
        check("a member with no usage is present", carol in idle)
        check("a member with no usage reads zero", idle[carol].value_sum == 0.0)
        check(
            "the organization-less account of that same user is not counted",
            idle[carol].value_sum == 0.0
            and (
                await org_usage(
                    engine, org, METER, "requests", "monthly", window_start, window_end
                )
            ).value_sum
            == 6.0,
        )

        print("\n── A departed member keeps their history ──")
        await deactivate_member_account(bob, org, db=db)
        deactivated = await MeterAccount.objects.filter(
            account_id=member_account(bob, org)
        ).first()
        check("the member account is inactive", deactivated.is_active is False)
        after = await org_usage(
            engine, org, METER, "requests", "monthly", window_start, window_end
        )
        check(
            "the organization total is unchanged",
            after.value_sum == 6.0,
            f"sum={after.value_sum}",
        )
        after_breakdown = await member_usage_breakdown(
            engine, org, METER, "requests", "monthly", window_start, window_end
        )
        check(
            "the departed member is left out of the default breakdown",
            bob not in after_breakdown,
            str(sorted(after_breakdown)),
        )
        check(
            "the members who are still here are unaffected",
            alice in after_breakdown and carol in after_breakdown,
            str(sorted(after_breakdown)),
        )
        history = await member_usage_breakdown(
            engine,
            org,
            METER,
            "requests",
            "monthly",
            window_start,
            window_end,
            include_inactive=True,
        )
        check("include_inactive brings the departed member back", bob in history)
        check("with their usage intact", history[bob].value_sum == 2.0)
        check(
            "and the organization total counted it all along",
            after.value_sum == 6.0,
            f"sum={after.value_sum}",
        )
        # Deactivating a member who never had an account. The check that
        # matters is that it is a NO-OP, not that it does not raise: this file
        # would have errored out on the call, so an assertion of `True` says
        # only that the line was reached. A call that created a row, wrote
        # garbage into one, or deactivated somebody ELSE's account would have
        # passed it just as happily.
        accounts_before = await MeterAccount.objects.count()
        active_before = await MeterAccount.objects.filter(is_active=True).count()
        await deactivate_member_account(99999, org, db=db)
        check(
            "deactivating an unprovisioned account creates no account",
            await MeterAccount.objects.count() == accounts_before,
            f"{await MeterAccount.objects.count()} vs {accounts_before}",
        )
        check(
            "and deactivates nobody else's",
            await MeterAccount.objects.filter(is_active=True).count() == active_before,
            f"{await MeterAccount.objects.filter(is_active=True).count()} "
            f"vs {active_before}",
        )

        print("\n── MeteringMiddleware end to end ──")
        quota_org = 21
        quota_member = 31
        await provision_org_account(quota_org, display_name="Quota Co")
        await provision_member_account(quota_member, quota_org)
        await engine.set_quota(
            org_account(quota_org), METER, "requests", "monthly", 2, action="reject"
        )

        async def as_member(request, call_next):
            request.user = SessionUser({"id": quota_member, "active_org_id": quota_org})
            return await call_next(request)

        app = HyperApp(debug=False)
        app.use(as_member)
        app.use(
            MeteringMiddleware(engine=engine, meter_name=METER, quota_enforced=True)
        )

        @app.get("/ping")
        async def ping(request):
            return Response.json({"ok": True})

        client = TestClient(app)
        check("first member request allowed", client.get("/ping").status == 200)
        check("second member request allowed", client.get("/ping").status == 200)
        third = client.get("/ping")
        check(
            "the organization quota rejects the member's third request",
            third.status == 429,
            f"status={third.status}",
        )
        # The middleware buffers; a read of written rows has to flush first.
        await engine.flush_buffer()
        recorded = await org_usage(
            engine, quota_org, METER, "requests", "monthly", window_start, window_end
        )
        check(
            "the rejected request was not recorded",
            recorded.value_sum == 2.0,
            f"sum={recorded.value_sum}",
        )
        member_side = await member_usage_breakdown(
            engine, quota_org, METER, "requests", "monthly", window_start, window_end
        )
        check(
            "the middleware recorded against the member account",
            member_side.get(quota_member) is not None
            and member_side[quota_member].value_sum == 2.0,
        )

        print(f"\n{'=' * 50}")
        return finish()
    finally:
        for table in _METERING_TABLES:
            await db.execute(f"DELETE FROM {table}")
        await db.disconnect()


def _main() -> bool:
    return asyncio.run(main())


if __name__ == "__main__":
    run_main(_main)
