"""An operator can see who was refused, and why.

The organizations layer emitted nothing: no metric series, no spans, no
security-log rows and no log lines, across 82 places where it refuses a
request. Two of those refusals are the ones an operator is asked about.

An API-key refusal had four distinct causes — a forged signature, a well-signed
hash matching no live key, an expired key, and a key whose organization was
deactivated — and produced two indistinguishable messages with no trace at all.
The question "a customer's integration started 401ing at 02:00, was it revoked,
expired, or is someone replaying a stale copy" had no answer, and a
credential-stuffing sweep left nothing behind, because a forged key is refused
before any query.

A cross-organization claim — a caller naming an organization they do not belong
to — produced one warning line carrying the path and the reason but no user, no
address and no organization, so it could not be joined to a session. That is
the layer's headline security guarantee, and the event proving it worked was
not recorded anywhere durable.

Run: uv run hyper-test orgs_observability
"""

# hyper-test: db_isolated

import asyncio
from datetime import UTC, datetime, timedelta

from hyperdjango.auth.user import (
    MembershipEntry,
    SessionUser,
    User,
    drop_rbac_tables,
    ensure_rbac_tables,
)
from hyperdjango.database import Database, set_db
from hyperdjango.exceptions import HTTPException
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, create_table_for_model
from hyperdjango.orgs.api_keys import OrgAPIKeyAuth, OrgAPIKeyMixin
from hyperdjango.orgs.models import (
    DEACTIVATED,
    LIFECYCLE,
    Membership,
    Organization,
    drop_org_tables,
    ensure_org_tables,
)
from hyperdjango.orgs.policy import MembershipMode, OrgPolicy, SignupMode
from hyperdjango.orgs.resolver import make_org_resolver
from hyperdjango.request import Request
from hyperdjango.security import SecurityLog, set_security_log
from hyperdjango.signing import SigningKey
from hyperdjango.telemetry import (
    AlwaysSample,
    InMemorySink,
    TelemetryMiddleware,
    Tracer,
)
from hyperdjango.telemetry import metrics as tel_metrics
from hyperdjango.tenancy import TenantResolutionError
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

KEY_TABLE = "orgs_observability_keys"


class ObsKey(OrgAPIKeyMixin, TimestampMixin):
    class Meta:
        table = KEY_TABLE

    class TokenConfig:
        keys = [SigningKey(secret="orgs-observability-secret-0123456789", version=1)]
        key_display_prefix = "sk_obs_"

    id: int = Field(primary_key=True, auto=True)


def _series(name: str) -> dict[str, float]:
    """Every labelled value of one metric, keyed by its result label."""
    out: dict[str, float] = {}
    for line in tel_metrics.collect_prometheus_text().decode().splitlines():
        if not line.startswith(name) or line.startswith("#"):
            continue
        labels, _, value = line.partition(" ")
        result = labels.split('result="', 1)[1].split('"', 1)[0]
        out[result] = out.get(result, 0.0) + float(value)
    return out


async def _echo(request):
    return request


async def _call(mw: OrgAPIKeyAuth, raw: str) -> int:
    request = Request(
        method="GET", path="/", headers={"authorization": f"Bearer {raw}"}
    )
    try:
        await mw(request, _echo)
    except HTTPException as exc:
        return exc.status_code
    return 200


class _Req:
    """A session request carrying only what the resolver reads."""

    api_principal = None

    def __init__(self, user, headers: dict[str, str]) -> None:
        self.user = user
        self.headers = headers
        self.path = "/work"


def _User(orgs: list[MembershipEntry], active: int | None) -> SessionUser:
    """A signed-in caller carrying ``orgs``, acting in ``active``.

    The real SessionUser over a real session dict rather than a stand-in: the
    resolver reads membership through the identity's own typed surface, so a
    stub that reproduces only the attributes it happened to read at the time
    stops being the thing under test the moment that surface grows.
    """
    return SessionUser(
        {
            "id": 7,
            "username": "obs",
            "groups": [],
            "permissions": [],
            "orgs": [entry.to_session() for entry in orgs],
            "orgs_total": len(orgs),
            "active_org_id": active,
            "org_roles": [],
            "org_permissions": [],
        }
    )


async def test_every_api_key_outcome_is_distinguishable(
    db: Database, mw: OrgAPIKeyAuth, good: str, expired: str, inactive: str
) -> None:
    """Four causes, four labels — the whole point is telling them apart."""
    tel_metrics.enable()
    before = _series("hyperdjango_org_api_key_auth_total")

    check("a valid key is accepted", await _call(mw, good) == 200)
    check("a forged key is refused", await _call(mw, "sk_obs_not-a-real-key") == 401)
    check("an expired key is refused", await _call(mw, expired) == 401)
    check(
        "a key whose organization is deactivated is refused",
        await _call(mw, inactive) == 403,
    )

    after = _series("hyperdjango_org_api_key_auth_total")
    moved = {
        k: after.get(k, 0.0) - before.get(k, 0.0) for k in set(after) | set(before)
    }
    for result in ("ok", "forged", "expired", "org_inactive"):
        check(
            f"the {result!r} outcome is counted",
            moved.get(result, 0.0) >= 1.0,
            f"deltas={ {k: v for k, v in moved.items() if v} }",
        )


async def test_a_refused_key_is_recorded_durably(
    db: Database, mw: OrgAPIKeyAuth, expired: str
) -> None:
    """A counter says how many; the log says which request, and when."""
    log = SecurityLog(db)
    await log.ensure_table()
    set_security_log(log)
    try:
        before = len(await log.get_recent(limit=50))
        await _call(mw, expired)
        rows = await log.get_recent(limit=50)
    finally:
        set_security_log(None)

    check("a refusal writes a security event", len(rows) > before, f"{len(rows)} rows")
    check(
        "and the row names the cause",
        any("result=expired" in (r.get("detail") or "") for r in rows),
        str([r.get("detail") for r in rows[:4]]),
    )


async def test_a_denied_org_claim_is_counted(db: Database) -> None:
    """A sweep across organization slugs shows here and nowhere else."""
    tel_metrics.enable()
    resolve = make_org_resolver(
        OrgPolicy(membership=MembershipMode.MULTI, signup=SignupMode.OPEN)
    )
    member = _User(
        [MembershipEntry(11, "acme", "Acme", roles=frozenset({"member"}))], 11
    )

    before = _series("hyperdjango_org_resolver_total")
    ref = resolve(_Req(member, {}))
    check("the ordinary request resolves", ref is not None and ref.tenant_id == 11)

    denied = False
    try:
        resolve(_Req(member, {"x-org-id": "globex"}))
    except TenantResolutionError:
        denied = True
    check("a claim on a non-member organization is refused", denied)

    after = _series("hyperdjango_org_resolver_total")
    moved = {
        k: after.get(k, 0.0) - before.get(k, 0.0) for k in set(after) | set(before)
    }
    check(
        "the denial is counted under its own label",
        moved.get("claim_denied", 0.0) >= 1.0,
        f"deltas={ {k: v for k, v in moved.items() if v} }",
    )
    check(
        "and the allowed request is counted separately",
        moved.get("active", 0.0) >= 1.0,
        f"deltas={ {k: v for k, v in moved.items() if v} }",
    )


async def test_a_resolved_org_reaches_the_span() -> None:
    """ "Show me every slow request for acme" needs the organization on the trace.

    The HTTP span carried method, route, status, peer address and user agent,
    and nothing anywhere put the organization on it — so a trace store could
    not be partitioned by the one thing the whole layer exists to isolate, and
    the trace of a refused cross-organization claim could not be found at all.
    """
    tel_metrics.enable()
    resolve = make_org_resolver(
        OrgPolicy(membership=MembershipMode.MULTI, signup=SignupMode.OPEN)
    )
    member = _User(
        [MembershipEntry(4242, "acme", "Acme", roles=frozenset({"member"}))], 4242
    )

    sink = InMemorySink()
    tracer = Tracer("orgs-observability", sampler=AlwaysSample())
    middleware = TelemetryMiddleware(
        tracer=tracer, sinks=[sink], drain_interval_seconds=600.0
    )
    denied = False
    try:
        with tracer.start_span("GET /work"):
            resolve(_Req(member, {}))
        with tracer.start_span("GET /other"):
            try:
                resolve(_Req(member, {"x-org-id": "globex"}))
            except TenantResolutionError:
                denied = True
        middleware.drain_now()
    finally:
        middleware.shutdown()

    resolved = [s for s in sink.spans if s["name"] == "GET /work"]
    check("the request span was recorded", len(resolved) == 1, str(sink.spans))
    attrs = resolved[0].get("attributes", {}) if resolved else {}
    check(
        # The span arena stores every attribute as packed text, so the drained
        # value is the rendered integer.
        "and it carries the organization the request resolved to",
        attrs.get("org.id") == "4242",
        f"attributes={attrs}",
    )

    check("the cross-organization claim is refused", denied)
    refused = [s for s in sink.spans if s["name"] == "GET /other"]
    events = [e["name"] for e in (refused[0].get("events", []) if refused else [])]
    check(
        "and the refusal is on the trace, not only in a counter",
        "org.claim_denied" in events,
        f"events={events}",
    )


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        await db.execute(f"DROP TABLE IF EXISTS {KEY_TABLE} CASCADE")
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)
        await create_table_for_model(ObsKey, db=db)

        user = await User.objects.create(
            username="obs", email="obs@example.test", password_hash="x"
        )
        # authority-write: fixture organizations; this file tests observability, not how one is created
        live = await Organization.objects.create(slug="live", name="Live")
        # authority-write: a fixture organization; this file tests observability, not how one is created
        dead = await Organization.objects.create(slug="dead", name="Dead")
        # A key acts as its creator, and only while the creator is an ACTIVE
        # member: without a membership row the key is refused.
        # authority-write: fixture seeding the key creator's active membership; key verification needs a live creator and the test is not about membership writes
        await Membership.objects.create(user_id=user.id, org_id=live.id)
        # authority-write: fixture seeding the key creator's active membership; key verification needs a live creator and the test is not about membership writes
        await Membership.objects.create(user_id=user.id, org_id=dead.id)

        good = (
            await ObsKey.generate(
                org_id=live.id, created_by_user_id=user.id, name="good", db=db
            )
        ).raw_key
        expired_res = await ObsKey.generate(
            org_id=live.id, created_by_user_id=user.id, name="expired", db=db
        )
        await (
            ObsKey.objects.using(db)
            .filter(id=expired_res.instance.id)
            .update(expires_at=datetime.now(UTC) - timedelta(days=1))
        )
        inactive = (
            await ObsKey.generate(
                org_id=dead.id, created_by_user_id=user.id, name="inactive", db=db
            )
        ).raw_key
        # authority-write: the lifecycle event is written directly so the doctor's count is tested against an out-of-service organization on its own
        await dead.set_status(LIFECYCLE, DEACTIVATED, reason="probe", db=db)

        mw = OrgAPIKeyAuth(model=ObsKey, db=db, touch=False, cache_ttl_seconds=60.0)

        print("\n── API-key outcomes ──")
        await test_every_api_key_outcome_is_distinguishable(
            db, mw, good, expired_res.raw_key, inactive
        )
        await test_a_refused_key_is_recorded_durably(db, mw, expired_res.raw_key)

        print("\n── cross-organization claims ──")
        await test_a_denied_org_claim_is_counted(db)

        print("\n── the organization on the trace ──")
        await test_a_resolved_org_reaches_the_span()

        await db.execute(f"DROP TABLE IF EXISTS {KEY_TABLE} CASCADE")
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
