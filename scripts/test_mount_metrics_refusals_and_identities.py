"""The one ``/metrics`` audits every refusal and admits a service identity.

What was wrong: when ``/metrics`` became one platform route
(``app.mount_metrics``, rule in ``hyperdjango.telemetry.scrape``), two things
two services had were narrowed away. HyperSecret wrote a ``metrics``/``denied``
access row for every refused scrape -- now a refusal recorded nothing
anywhere, on any service. And HyperSecret and HyperManager admitted a scrape
from a service identity's bearer token -- now only the deployment's scrape
token was a scrape credential.

What the fix is: both restored through ``mount_metrics``, never per service.
Every refusal, on every service, is a ``SecurityEvent.METRICS_SCRAPE_REFUSED``
row in the platform's security log (its detail the bounded ``ScrapeRefusal``)
and a count in ``hyperdjango_telemetry_scrapes_refused_total{reason}``; a
served scrape records nothing. ``identities=`` (beside ``permission=``) admits
an identity of a ``ServiceIdentityAuth`` that holds the ``metrics`` scope,
through the authority's own audited ``gate`` -- so the service's
``metrics``/``denied`` row is written for a refused scrape as before.

What this proves, through a real HyperApp and TestClient on a database:

* each refusal (no credential, a wrong scrape token, an identity without the
  scope, a forged bearer) is the unified 404, one security-log row naming its
  reason, one count under that reason, and one ``metrics``/``denied`` access
  row;
* an identity holding ``metrics`` -- and one holding ``*`` -- is served, and so
  is the scrape token, each recording nothing;
* a revoked identity that held ``metrics`` is refused;
* without ``identities=``, a bearer token is refused as an unknown credential,
  and a signed-in caller without ``permission=`` as not permitted.

# hyper-test: db_isolated
"""

import asyncio

from hyperdjango import HyperApp, Response
from hyperdjango.auth.service_identity import (
    ServiceAccessLog,
    ServiceAccessLogMixin,
    ServiceIdentityAuth,
    ServiceIdentityMixin,
)
from hyperdjango.auth.user import SessionUser
from hyperdjango.database import Database, set_db
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, create_table_for_model
from hyperdjango.security import (
    SecurityEvent,
    SecurityLog,
    SecurityLogEntry,
    set_security_log,
)
from hyperdjango.telemetry.metrics import collect_prometheus_text, enable
from hyperdjango.telemetry.scrape import METRICS_ACTION, METRICS_SCOPE, ScrapeRefusal
from hyperdjango.testing import TestClient
from hyperdjango.testkit import (
    check,
    finish,
    isolated_database_url,
    override_setting,
    run_main,
)

DB_URL = isolated_database_url()

TOKEN = "a-scrape-token-of-24-chars"
SCRAPED = b"# HELP scraped 1\n"
REFUSED_SERIES = "hyperdjango_telemetry_scrapes_refused_total"

IDENTITY_TABLE = "scrape_test_identities"
LOG_TABLE = "scrape_test_access_log"


class Identity(ServiceIdentityMixin, TimestampMixin):
    class Meta:
        table = IDENTITY_TABLE

    class TokenConfig:
        key_display_prefix = "sct_"

    id: int = Field(primary_key=True, auto=True)


class AccessRow(ServiceAccessLogMixin, TimestampMixin):
    class Meta:
        table = LOG_TABLE

    id: int = Field(primary_key=True, auto=True)


async def handler(request) -> Response:
    return Response(body=SCRAPED, content_type="text/plain; version=0.0.4")


def bearer(token: str) -> dict[str, str]:
    return {"authorization": f"Bearer {token}"}


def refused_count(reason: ScrapeRefusal) -> int:
    """The current count under ``reason`` (0 when never counted)."""
    prefix = f'{REFUSED_SERIES}{{reason="{reason.value}"}} '
    for line in collect_prometheus_text().decode().splitlines():
        if line.startswith(prefix):
            return int(float(line[len(prefix) :]))
    return 0


async def refusal_rows(db: Database) -> list[str]:
    """The details of every METRICS_SCRAPE_REFUSED security-log row, oldest
    first."""
    rows = await db.query(
        "SELECT detail FROM hyper_security_log WHERE event = $1 ORDER BY id",
        SecurityEvent.METRICS_SCRAPE_REFUSED.value,
    )
    return [r["detail"] for r in rows]


async def denied_access_rows(db: Database, access: ServiceAccessLog) -> int:
    await access.flush_pending()
    return int(
        await db.query_val(
            f"SELECT count(*) FROM {LOG_TABLE} WHERE action = $1 AND outcome = $2",
            METRICS_ACTION,
            "denied",
        )
    )


async def with_identities(db: Database) -> None:
    print("\n── identities=: a service identity holding `metrics` scrapes ──")

    async def grants(identity_id: int) -> frozenset[str]:
        return frozenset()

    access = ServiceAccessLog(AccessRow, flush_interval_seconds=60.0, flush_batch=1000)
    auth: ServiceIdentityAuth[Identity, frozenset[str]] = ServiceIdentityAuth(
        Identity, grants=grants, access_log=access, cache_ttl_seconds=30.0
    )
    app = HyperApp(title="scrape-identities", debug=False, database=DB_URL)
    app.mount_metrics(handler, identities=auth)
    client = TestClient(app)

    scraper = await Identity.mint("service:scraper", METRICS_SCOPE)
    star = await Identity.mint("service:star", "*")
    reader = await Identity.mint("service:reader", "read")
    retired = await Identity.mint("service:retired", METRICS_SCOPE)
    await Identity.revoke("service:retired")

    with (
        override_setting("TELEMETRY_SCRAPE_TOKEN", TOKEN),
        override_setting("DEBUG", False),
    ):
        refusals = {
            ScrapeRefusal.NO_CREDENTIAL: {},
            ScrapeRefusal.WRONG_TOKEN: {"authorization": f"Scrape {TOKEN}x"},
            ScrapeRefusal.IDENTITY_REFUSED: bearer(reader.raw_key),
        }
        for reason, headers in refusals.items():
            counted = refused_count(reason)
            logged = len(await refusal_rows(db))
            denied = await denied_access_rows(db, access)
            response = client.get("/metrics", headers=headers)
            rows = await refusal_rows(db)
            check(
                f"{reason.value}: the 404, one security-log row naming the "
                "reason, one count, one metrics/denied access row",
                response.status == 404
                and rows[logged:] == [f"reason={reason.value}"]
                and refused_count(reason) == counted + 1
                and await denied_access_rows(db, access) == denied + 1,
                repr((response.status, rows[logged:], refused_count(reason))),
            )

        for label, headers in {
            "a forged bearer": bearer("sct_forged_not_a_token"),
            "a revoked identity that held `metrics`": bearer(retired.raw_key),
        }.items():
            counted = refused_count(ScrapeRefusal.IDENTITY_REFUSED)
            response = client.get("/metrics", headers=headers)
            check(
                f"{label} is refused as an identity",
                response.status == 404
                and refused_count(ScrapeRefusal.IDENTITY_REFUSED) == counted + 1,
                repr(response.status),
            )

        logged = len(await refusal_rows(db))
        denied = await denied_access_rows(db, access)
        served = {
            "an identity holding `metrics`": client.get(
                "/metrics", headers=bearer(scraper.raw_key)
            ),
            "an identity holding `*`": client.get(
                "/metrics", headers=bearer(star.raw_key)
            ),
            "the scrape token": client.get(
                "/metrics", headers={"authorization": f"Scrape {TOKEN}"}
            ),
        }
        for label, response in served.items():
            check(
                f"{label} is served the exposition",
                response.status == 200 and response.body == SCRAPED,
                repr((response.status, response.body[:60])),
            )
        check(
            "a served scrape records nothing (no security-log row, no denial)",
            len(await refusal_rows(db)) == logged
            and await denied_access_rows(db, access) == denied,
        )


async def without_identities(db: Database) -> None:
    print("\n── without identities=: the other refusals ──")
    app = HyperApp(title="scrape-plain", debug=False, database=DB_URL)

    async def sign_in(request, call_next):
        held = request.headers.get("x-test-permissions")
        if held is not None:
            request.user = SessionUser(
                {"id": 7, "username": "ops", "permissions": held.split(",")}
            )
        return await call_next(request)

    app.use(sign_in)
    app.mount_metrics(handler, permission="telemetry.read")
    client = TestClient(app)
    with (
        override_setting("TELEMETRY_SCRAPE_TOKEN", TOKEN),
        override_setting("DEBUG", False),
    ):
        cases = {
            ScrapeRefusal.UNKNOWN_CREDENTIAL: bearer("anything"),
            ScrapeRefusal.NOT_PERMITTED: {"x-test-permissions": "other.read"},
        }
        for reason, headers in cases.items():
            counted = refused_count(reason)
            logged = len(await refusal_rows(db))
            response = client.get("/metrics", headers=headers)
            check(
                f"{reason.value}: the 404, recorded under its reason",
                response.status == 404
                and (await refusal_rows(db))[logged:] == [f"reason={reason.value}"]
                and refused_count(reason) == counted + 1,
                repr(response.status),
            )
        holder = client.get(
            "/metrics", headers={"x-test-permissions": "telemetry.read"}
        )
        check("the permission holder is still served", holder.status == 200)


async def run_tests() -> None:
    enable()
    db = Database(DB_URL, max_size=6)
    await db.connect()
    set_db(db)
    try:
        for table in (IDENTITY_TABLE, LOG_TABLE, "hyper_security_log"):
            await db.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
        await create_table_for_model(Identity, db=db)
        await create_table_for_model(AccessRow, db=db)
        await create_table_for_model(SecurityLogEntry, db=db)
        set_security_log(SecurityLog(db))
        await with_identities(db)
        await without_identities(db)
    finally:
        set_security_log(None)
        for table in (IDENTITY_TABLE, LOG_TABLE, "hyper_security_log"):
            await db.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
