"""Federation's doctor checks, each made to fire by the fault it exists to catch.

Against one database the runner provisions and ``hyper setup`` seeds, each
check's ``read_*`` is called directly after the fault is written:

* ``irx_signing_key`` — not a router: PASS; a router with no key: FAIL (its
  hint names the purpose the router signs with); a key
  expiring in three days with no successor: WARN; a successor published:
  PASS;
* ``irx_import_lag`` — an imported peer whose feed was last read 20 minutes
  ago: WARN naming it;
* ``irx_quarantined`` — an ad quarantined two hours: WARN naming its model;
* ``irx_peer_credit`` — a line of 0 (what is owed has reached it): WARN;
* ``irx_reconcile_findings`` — a finding of the latest period: WARN;
* ``irx_receipts`` — a receipt that did not verify, today: WARN;
* ``irx_payable_drift`` — a payable balance row written around its journal's
  triggers: FAIL.

Run: uv run hyper-test marketplace_irx_checks

Measured peak RSS: about 500 MB in the run JSON (one setup subprocess, then
a small pool in this process).
"""

# hyper-test: db_isolated

import asyncio
import os
import sys
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import (  # noqa: E402
    HyperSetupError,
    hyper_setup,
    service_app,
    service_seed,
)

import services.marketplace.app  # noqa: E402, F401
from hyperdjango.database import Database, set_db  # noqa: E402
from hyperdjango.doctor import CheckStatus  # noqa: E402
from hyperdjango.jws import generate_key  # noqa: E402
from hyperdjango.orgs import Organization  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    override_setting,
    run_main,
)
from hyperdjango.write_authority import authority_objects  # noqa: E402
from services.marketplace.federation import (  # noqa: E402
    imports,
    peers,
    receipts,
    statements,
)
from services.marketplace.federation.checks import (  # noqa: E402
    read_import_lag,
    read_payable_drift,
    read_peer_credit,
    read_quarantined,
    read_receipts,
    read_reconcile_findings,
    read_signing_key,
)
from services.marketplace.federation.identity import HOST, PURPOSE  # noqa: E402
from services.marketplace.federation.peer_credit import set_peer_credit  # noqa: E402
from services.marketplace.models import (  # noqa: E402
    ImportedAd,
    ImportState,
    IrxImportPosition,
    IrxReconFinding,
    PeerRouter,
    PeerState,
    PeerTier,
    Provider,
    ReceiptStatus,
    ReconFindingKind,
    UsageReceipt,
)

DB_URL = isolated_database_url()
APP = service_app("marketplace")
SEED = service_seed("marketplace")
ROUTER = "router.example.com"
ORPHAN_ORG = 987_654
"""An organization id with no lines: its balance row can only have been
written around the triggers (the peer's own would change what it owes)."""


def _seed() -> bool:
    try:
        hyper_setup(
            APP, seed=SEED, drop=True, env={**os.environ, "HYPER_DATABASE_URL": DB_URL}
        )
    except HyperSetupError as exc:
        print(exc)
        return False
    return True


async def signing_key(db: Database) -> None:
    print("\n== irx_signing_key ==")
    outside = await read_signing_key(db)
    with override_setting(HOST, ROUTER):
        keyless = await read_signing_key(db)
        now = await db.query_val("SELECT clock_timestamp()")
        await generate_key(
            PURPOSE,
            "r1",
            not_before=now - timedelta(days=1),
            expires=now + timedelta(days=3),
            db=db,
        )
        expiring = await read_signing_key(db)
        await generate_key(
            PURPOSE,
            "r2",
            not_before=now + timedelta(days=2),
            expires=now + timedelta(days=60),
            db=db,
        )
        succeeded = await read_signing_key(db)
    check(
        "not a router: PASS; no key: FAIL; expiring in three days with no "
        "successor: WARN; a successor published: PASS",
        (outside.status, keyless.status, expiring.status, succeeded.status)
        == (CheckStatus.PASS, CheckStatus.FAIL, CheckStatus.WARN, CheckStatus.PASS)
        and f'generate_key("{PURPOSE}"' in (keyless.hint or ""),
        f"{outside.status} {keyless.status} {expiring.status} {succeeded.status}",
    )


async def imported_peer(db: Database) -> PeerRouter:
    """An active peer this router imports from (a seeded provider stands
    for its provider row) — the rows the checks read."""
    org = await Organization.objects.using(db).filter(slug="umbrella").first()
    provider = await Provider.objects.using(db).filter(slug="globex").first()
    await (
        authority_objects(PeerRouter, peers)
        .using(db)
        .bulk_create(
            [
                PeerRouter(
                    router_id="irx:peer.example",
                    base_url="https://peer.example",
                    tier=PeerTier.BILATERAL,
                    org_id=org.id,
                    state=PeerState.ACTIVE,
                    provider_id=provider.id,
                )
            ]
        )
    )
    return (
        await PeerRouter.objects.using(db).filter(router_id="irx:peer.example").first()
    )


async def imports_behind(db: Database, peer: PeerRouter) -> None:
    print("\n== irx_import_lag / irx_quarantined ==")
    now = await db.query_val("SELECT clock_timestamp()")
    await (
        authority_objects(IrxImportPosition, imports)
        .using(db)
        .bulk_create(
            [
                IrxImportPosition(
                    peer_id=peer.id, seen=3, read_at=now - timedelta(minutes=20)
                )
            ]
        )
    )
    await (
        authority_objects(ImportedAd, imports)
        .using(db)
        .bulk_create(
            [
                ImportedAd(
                    peer_id=peer.id,
                    ad_id="irx:peer.example/ad/q",
                    origin_router_id=peer.router_id,
                    origin_seq=1,
                    peer_model="vendor/unknown-model",
                    jws="x.y.z",
                    state=ImportState.QUARANTINED,
                    refusal="model: no catalog model for 'vendor/unknown-model'",
                    expires_at=now + timedelta(hours=4),
                )
            ]
        )
    )
    await db.execute(
        "UPDATE irx_imported_ads SET updated_at = clock_timestamp() - interval '2 hours'"
    )
    lag = await read_import_lag(db)
    quarantined = await read_quarantined(db)
    check(
        "a peer feed unread for 20 minutes is WARN naming it; an ad quarantined "
        "two hours is WARN naming its model",
        lag.status is CheckStatus.WARN
        and "irx:peer.example" in (lag.detail or "")
        and quarantined.status is CheckStatus.WARN
        and "vendor/unknown-model" in (quarantined.hint or ""),
        f"{lag.status} {lag.detail} {quarantined.status} {quarantined.hint}",
    )


async def money(db: Database, peer: PeerRouter) -> None:
    print(
        "\n== irx_peer_credit / irx_reconcile_findings / irx_receipts / irx_payable_drift =="
    )
    clean = [
        await read_peer_credit(db),
        await read_reconcile_findings(db),
        await read_receipts(db),
        await read_payable_drift(db),
    ]
    await set_peer_credit(peer.id, "USD", Decimal(0), by=None, reason="spent", db=db)
    await (
        authority_objects(IrxReconFinding, statements)
        .using(db)
        .bulk_create(
            [
                IrxReconFinding(
                    peer_id=peer.id,
                    currency="USD",
                    period_start=date(2026, 9, 1),
                    request_uid="req_x",
                    kind=ReconFindingKind.MISSING_HERE,
                    theirs=Decimal("1.5"),
                )
            ]
        )
    )
    await (
        authority_objects(UsageReceipt, receipts)
        .using(db)
        .bulk_create(
            [
                UsageReceipt(
                    request_uid="req_y",
                    peer_id=peer.id,
                    peer_request_uid="",
                    finality="",
                    status=ReceiptStatus.INVALID,
                    refusal="signature: unknown_key",
                    digest="d" * 64,
                    jws="x.y.z",
                )
            ]
        )
    )
    await db.execute(
        "INSERT INTO mkt_payable_balances (org_id, currency, shard, balance, "
        "created_at, updated_at) VALUES ($1, 'USD', 0, 42, clock_timestamp(), "
        "clock_timestamp())",
        ORPHAN_ORG,
    )
    found = [
        await read_peer_credit(db),
        await read_reconcile_findings(db),
        await read_receipts(db),
        await read_payable_drift(db),
    ]
    check(
        "all four PASS on a clean book; then a reached line, a finding, an "
        "invalid receipt and a balance written around its triggers each fire",
        all(c.status is CheckStatus.PASS for c in clean)
        and [c.status for c in found]
        == [CheckStatus.WARN, CheckStatus.WARN, CheckStatus.WARN, CheckStatus.FAIL],
        f"{[c.status for c in clean]} {[c.status for c in found]}",
    )


async def run_checks(db: Database) -> None:
    await signing_key(db)
    peer = await imported_peer(db)
    await imports_behind(db, peer)
    await money(db, peer)


def main() -> bool:
    check("the database is set up and seeded", _seed())
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    db = Database(DB_URL, max_size=4)
    loop.run_until_complete(db.connect())
    set_db(db)
    try:
        loop.run_until_complete(run_checks(db))
    finally:
        loop.run_until_complete(db.disconnect())
        loop.close()
    return finish()


if __name__ == "__main__":
    run_main(main)
