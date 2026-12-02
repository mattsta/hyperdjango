# hyper-test: db_isolated
"""An organization's usage report and a spent quota are platform answers, not per-service code.

Every organization-billed service hand-built the same two things. The usage
report: a month window, one ``org_usage`` per dimension, one
``member_usage_breakdown`` per split dimension, a username lookup, a cost —
three copies, one of which remembered to flush the write-behind buffer first
and two that did not, so their reports left out every event since the last
flush. The quota refusal: ``decision = check_quota(...); if not allowed and
action == "reject": raise HTTPException(429, headers={"retry-after": "3600"})``
four times — an hour's Retry-After on a monthly cap, and no RateLimit headers,
so a client told to wait an hour would be refused again for the rest of the
month with nothing saying when it ends. And the organization id: ``current_org()
or 403`` five times.

``orgs.usage_report``, ``metering.enforce_quota`` / ``QuotaExceeded`` and
``orgs.require_org_id`` are now the one implementation. What this proves,
against a real database:

- the report flushes first: usage recorded through the buffer is in it;
- the organization total is the members' sum, a gauge is averaged not summed,
  members carry their usernames and member accounts, and the window is the
  UTC billing month;
- the report prices through a callable, exactly (the organizations layer
  never imports pricing);
- ``enforce_quota`` allows usage that fits, refuses usage that would cross a
  rejecting cap with 429, ``Retry-After`` equal to the time until the month
  resets, and IETF ``RateLimit-Policy`` / ``RateLimit`` naming the capped
  dimension, its limit, its unit and what is left; a caller-chosen status
  (413) carries the same headers; a ``warn`` cap lets the usage through;
- a handler that raises the refusal answers with those headers, and the
  quota-enforcing ``MeteringMiddleware`` answers its refusal the same way;
- ``require_org_id`` answers inside an organization and refuses outside one;
- ``usernames_for`` leaves out ids that name no account.

Run: uv run hyper-test org_usage_report_and_quota_refusal
"""

import asyncio
from datetime import UTC, datetime
from decimal import Decimal

from hyperdjango import HyperApp
from hyperdjango.auth.passwords import hash_password
from hyperdjango.auth.user import User, ensure_rbac_tables, usernames_for
from hyperdjango.database import Database, set_db
from hyperdjango.exceptions import HTTPException
from hyperdjango.metering import (
    BucketSize,
    DimensionSpec,
    MeterEngine,
    MeteringMiddleware,
    QuotaExceeded,
    enforce_quota,
    member_account,
    org_account,
    period_window,
)
from hyperdjango.orgs import org_context, require_org_id, usage_report
from hyperdjango.orgs.metering import provision_member_account, provision_org_account
from hyperdjango.pricing import PriceList
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.token_metering import TOKENS_IN, TOKENS_TOTAL, TokenMeter

DB_URL = isolated_database_url()

ORG_ID = 7301
LLM = TokenMeter(
    "usage_report_llm",
    extra=(DimensionSpec("duration_ms", "gauge", "ms", "avg"),),
)
PRICES = PriceList(
    LLM.rate_card(
        input_per_million=Decimal("0.20"),
        output_per_million=Decimal("0.80"),
        currency="USD",
    ),
)


async def _user(username: str) -> User:
    return await User.objects.create(
        username=username,
        email=f"{username}@example.test",
        password_hash=hash_password("usage-report-password"),
    )


async def test_usage_report(engine: MeterEngine, alice: User, bob: User) -> None:
    await engine.record_buffered(
        LLM.name,
        member_account(alice.id, ORG_ID),
        LLM.event(1000, 250, duration_ms=100),
    )
    await engine.record_buffered(
        LLM.name, member_account(bob.id, ORG_ID), LLM.event(3000, 0, duration_ms=300)
    )

    report = await usage_report(engine, ORG_ID, LLM.name, LLM.dimensions)
    payload = report.to_json(cost=lambda usage: PRICES.cost(usage).to_json())

    check(
        "usage recorded through the buffer is in the report (it flushes first)",
        payload["usage"][TOKENS_IN] == 4000.0,
        str(payload["usage"]),
    )
    check(
        "the organization total is the members' sum",
        payload["usage"][TOKENS_TOTAL] == 4250.0
        and sum(m["usage"][TOKENS_TOTAL] for m in payload["members"]) == 4250.0,
        str(payload),
    )
    check(
        "a gauge is averaged, not summed",
        payload["usage"]["duration_ms"] == 200.0,
        str(payload["usage"]["duration_ms"]),
    )
    members = {m["username"]: m for m in payload["members"]}
    check(
        "each member is named and reported under their member account",
        set(members) == {"alice", "bob"}
        and members["alice"]["account_id"] == member_account(alice.id, ORG_ID)
        and members["alice"]["usage"][TOKENS_TOTAL] == 1250.0,
        str(payload["members"]),
    )
    check(
        "a gauge is not split per member by default",
        "duration_ms" not in members["alice"]["usage"],
        str(members["alice"]["usage"]),
    )
    window = period_window(BucketSize.MONTHLY)
    check(
        "the window is the UTC billing month",
        payload["start"] == window.start.isoformat()
        and payload["end"] == window.end.isoformat()
        and payload["period"] == "monthly"
        and payload["account_id"] == org_account(ORG_ID),
        f"{payload['start']} .. {payload['end']}",
    )
    lines = {line["dimension"]: line for line in payload["cost"]["lines"]}
    check(
        "the organization's cost is exact: 4,000 input tokens at 0.20 per million",
        lines[TOKENS_IN]["amount"] == "0.0008"
        and lines[TOKENS_IN]["quantity"] == "4000",
        str(lines),
    )
    check(
        "and each member's is priced from their own usage",
        members["alice"]["cost"]["amount"] == "0.0004",
        str(members["alice"]["cost"]),
    )
    check(
        "without a costing callable the report carries no cost",
        "cost" not in report.to_json(),
        str(report.to_json().keys()),
    )
    try:
        await usage_report(
            engine, ORG_ID, LLM.name, LLM.dimensions, member_dimensions=("nope",)
        )
        unknown = "accepted"
    except ValueError as exc:
        unknown = str(exc)
    check(
        "a member dimension the report does not cover is refused",
        "nope" in unknown,
        unknown,
    )


async def test_enforce_quota(engine: MeterEngine, alice: User) -> None:
    account = member_account(alice.id, ORG_ID)
    await engine.set_quota(
        org_account(ORG_ID), LLM.name, TOKENS_TOTAL, "monthly", 5000.0, action="reject"
    )

    fits = await enforce_quota(engine, account, LLM.name, TOKENS_TOTAL, amount=500.0)
    check(
        "usage that fits under the organization's cap is allowed",
        fits.allowed and fits.remaining == 750.0,
        f"{fits.allowed} {fits.remaining}",
    )

    before = datetime.now(UTC)
    try:
        await enforce_quota(engine, account, LLM.name, TOKENS_TOTAL, amount=1000.0)
        refusal: QuotaExceeded | None = None
    except QuotaExceeded as exc:
        refusal = exc
    after = datetime.now(UTC)
    check("usage that would cross a rejecting cap is refused", refusal is not None)
    if refusal is None:
        return
    window = period_window(BucketSize.MONTHLY, after)
    retry = int(refusal.headers["retry-after"])
    check(
        "with 429, and Retry-After the time until the month resets (not an hour)",
        refusal.status_code == 429
        and window.seconds_until_end(after)
        <= retry
        <= window.seconds_until_end(before),
        f"{refusal.status_code} {retry}",
    )
    policy = refusal.headers["ratelimit-policy"]
    check(
        "RateLimit-Policy names the capped dimension, its limit, the period and the unit",
        policy
        == f'"{LLM.name}.{TOKENS_TOTAL}";q=5000;w={window.length_seconds};qu="tokens"',
        policy,
    )
    check(
        "RateLimit reports what is left and when it resets",
        refusal.headers["ratelimit"] == f'"{LLM.name}.{TOKENS_TOTAL}";r=750;t={retry}',
        refusal.headers["ratelimit"],
    )
    check(
        "the detail says which cap and when it resets",
        TOKENS_TOTAL in refusal.detail and window.end.isoformat() in refusal.detail,
        refusal.detail,
    )

    try:
        await enforce_quota(
            engine, account, LLM.name, TOKENS_TOTAL, amount=1000.0, status=413
        )
        payload_status = 0
        payload_headers: dict[str, str] = {}
    except QuotaExceeded as exc:
        payload_status = exc.status_code
        payload_headers = exc.headers
    check(
        "a caller refusing a payload names its own status and keeps the headers",
        payload_status == 413 and "retry-after" in payload_headers,
        f"{payload_status} {sorted(payload_headers)}",
    )

    app = HyperApp(title="quota-refusal")

    @app.post("/spend")
    async def spend(request):
        await enforce_quota(engine, account, LLM.name, TOKENS_TOTAL, amount=1000.0)
        return {"ok": True}

    response = TestClient(app).post("/spend", json={})
    headers = {k.lower(): v for k, v in response.headers.items()}
    check(
        "a handler that raises the refusal answers 429 with its headers",
        response.status == 429
        and "retry-after" in headers
        and headers.get("ratelimit-policy") == policy,
        f"{response.status} {sorted(headers)}",
    )

    guarded = HyperApp(title="quota-middleware")
    guarded.use(
        MeteringMiddleware(
            engine=engine,
            meter_name=LLM.name,
            account_resolver=lambda request: account,
            quota_enforced=True,
            quota_dimension=TOKENS_TOTAL,
            quota_amount=1000.0,
        )
    )

    @guarded.post("/complete")
    async def complete(request):
        return {"ok": True}

    refused = TestClient(guarded).post("/complete", json={})
    refused_headers = {k.lower(): v for k, v in refused.headers.items()}
    check(
        "the quota-enforcing middleware refuses with the same headers",
        refused.status == 429 and refused_headers.get("ratelimit-policy") == policy,
        f"{refused.status} {sorted(refused_headers)}",
    )

    await engine.set_quota(
        org_account(ORG_ID), LLM.name, TOKENS_TOTAL, "monthly", 5000.0, action="warn"
    )
    warned = await enforce_quota(engine, account, LLM.name, TOKENS_TOTAL, amount=1000.0)
    check(
        "a warn cap lets usage past it through, reported as over",
        not warned.allowed and warned.action == "warn",
        f"{warned.allowed} {warned.action}",
    )


async def test_require_org_id() -> None:
    try:
        require_org_id()
        outside = 0
    except HTTPException as exc:
        outside = exc.status_code
    check("outside an organization the request is refused with 403", outside == 403)
    with org_context(ORG_ID):
        inside = require_org_id()
    check("inside one, its id is the answer", inside == ORG_ID, str(inside))


async def test_usernames_for(alice: User) -> None:
    names = await usernames_for([alice.id, alice.id, 987_654_321])
    check(
        "usernames_for names each account once and leaves out ids with none",
        names == {alice.id: "alice"},
        str(names),
    )
    check("no ids, no query, no names", await usernames_for([]) == {})


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    engine = MeterEngine(db)
    try:
        await ensure_rbac_tables(db)
        await engine.ensure_tables()
        await LLM.ensure(engine)
        alice = await _user("alice")
        bob = await _user("bob")
        await provision_org_account(ORG_ID, display_name="Usage Report Org", db=db)
        await provision_member_account(alice.id, ORG_ID, db=db)
        await provision_member_account(bob.id, ORG_ID, db=db)

        print("\n── usage report ──")
        await test_usage_report(engine, alice, bob)
        print("\n── quota refusal ──")
        await test_enforce_quota(engine, alice)
        print("\n── organization id ──")
        await test_require_org_id()
        print("\n── usernames ──")
        await test_usernames_for(alice)
    finally:
        engine.shutdown()
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
