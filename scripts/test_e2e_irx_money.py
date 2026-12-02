"""Federation's money across two routers on their own databases: one generation per key, the credit line, reconciliation.

A imports B (bilateral, 500 bps); B serves from its own deployments behind
one fake provider. Each router its own database, key and identity
(``scripts/_irx_routers.py``). Then:

* **reconciliation across two books** — A's customer's call is served by B
  through the hop; once both routers have rated it, B's statement line for
  it (its receivable from A's organization, in B's database), signed by B
  and verified at A, reconciles with A's payable to B's provider (in A's
  database) — no finding; a line stating another amount is
  ``amount_mismatch``;
* **one generation per key** — the call A forwarded, sent to B again with
  the same idempotency key, is refused 409 at B, which generates nothing
  more;
* **the credit line** — a line with B set at what A owes B is reached: a
  call only B can serve is refused ``peer_credit``, and the same call with
  no provider constraint is served by A's own offers.

Run: uv run hyper-test e2e_irx_money

Measured peak RSS: about 1 GB in the run JSON (this process, two setup
subprocesses, two marketplace servers and the fake provider).
"""

# hyper-test: e2e
# hyper-test-isolation: database  # two routers, two databases
# hyper-test-databases: router_b

import asyncio
import sys
from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _irx_routers import (  # noqa: E402
    FAKE_APP,
    Router,
    acting,
    connect,
    disconnect,
    key_at,
    peer,
)
from _marketplace_e2e import bearer, is_unified, mint, sign_in  # noqa: E402
from e2e_helper import (  # noqa: E402
    TEST_PORTS,
    AppRunner,
    E2EResponse,
    http_post,
)

from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.determinism import await_until  # noqa: E402
from hyperdjango.testkit.reads import JSONObject  # noqa: E402
from services.marketplace.federation.export import (  # noqa: E402
    ExportSpec,
    run_exports,
    set_export_policy,
)
from services.marketplace.federation.imports import run_imports  # noqa: E402
from services.marketplace.federation.peer_credit import (  # noqa: E402
    peer_exposure,
    set_peer_credit,
)
from services.marketplace.federation.statements import (  # noqa: E402
    StatementPage,
    irx_reconcile,
    read_page,
    sign_statement,
    statement_lines,
)
from services.marketplace.models import (  # noqa: E402
    ExportScope,
    InferenceRequest,
    IrxInboundRequest,
    LedgerAccount,
    LedgerEntry,
    Provider,
    ReconFindingKind,
)
from services.marketplace.periods import period_of  # noqa: E402

LLAMA = "meta-llama/llama-3.1-70b"
UPSTREAM = TEST_PORTS["irx_money_upstream"]

A = Router("A", TEST_PORTS["irx_money_a"], isolated_database_url(), UPSTREAM)
B = Router(
    "B", TEST_PORTS["irx_money_b"], isolated_database_url(alias="router_b"), UPSTREAM
)


def _chat(
    router: Router,
    key: str,
    provider: JSONObject | None,
    headers: dict[str, str] | None = None,
) -> E2EResponse:
    body: JSONObject = {
        "model": LLAMA,
        "messages": [{"role": "user", "content": "Say something."}],
    }
    if provider is not None:
        body["provider"] = provider
    return http_post(
        f"{router.url}/v1/chat/completions",
        body,
        headers={**bearer(key), **(headers or {})},
    )


async def _slug() -> str:
    with acting(A) as db:
        provider = (
            await Provider.objects.using(db).filter(id=A.peers["B"].provider_id).first()
        )
        return provider.slug


async def reconciliation(key: str) -> tuple[str, IrxInboundRequest]:
    print("\n== reconciliation across two books ==")
    served = _chat(A, key, {"only": [await _slug()]})
    uid = served.headers.get("x-marketplace-request", "")
    with acting(B) as db:
        row = (
            await IrxInboundRequest.objects.using(db)
            .filter(peer_request_id=uid)
            .first()
        )

    async def rated() -> bool:
        with acting(A) as db:
            ours = await InferenceRequest.objects.using(db).filter(uid=uid).first()
            owed = (
                await LedgerEntry.objects.using(db)
                .filter(request_id=ours.id, account=LedgerAccount.PROVIDER_PAYABLE)
                .exists()
            )
        with acting(B) as db:
            theirs = (
                await InferenceRequest.objects.using(db)
                .filter(uid=row.request_uid)
                .first()
            )
            billed = (
                await LedgerEntry.objects.using(db)
                .filter(request_id=theirs.id, account=LedgerAccount.CUSTOMER_RECEIVABLE)
                .exists()
            )
        return owed and billed

    # timing-window: each router's rater rates within seconds; the bound only
    # names a rating that never comes.
    await await_until(rated, 60.0, desc="both routers rated the call")
    with acting(B) as db:
        period = period_of(await db.query_val("SELECT clock_timestamp()"))
        b_view = B.peers["A"]
        lines, _next = await statement_lines(b_view, "USD", period, "", db)
        honest = await sign_statement(b_view, "USD", period, lines, None, db)
        tampered = await sign_statement(
            b_view,
            "USD",
            period,
            [
                {**line, "amount": str(Decimal(str(line["amount"])) + 1)}
                for line in lines
            ],
            None,
            db,
        )

    async def reconcile(token: str) -> Mapping[ReconFindingKind, int]:
        with acting(A) as db:
            page = await read_page(A.peers["B"], token, "USD", period, db)

            async def fetch(asked: date, _cursor: str | None) -> StatementPage | None:
                return page if asked == period else None

            return (
                await irx_reconcile(A.peers["B"], "USD", period, fetch, db)
            ).findings

    clean = await reconcile(honest)
    mismatch = await reconcile(tampered)
    check(
        "B's receivable from A's organization (B's book) reconciles with A's "
        "payable to B's provider (A's book): no finding; another amount is "
        "amount_mismatch",
        served.status == 200
        and uid in {str(line["irx_request_id"]) for line in lines}
        and not clean
        and mismatch == {ReconFindingKind.AMOUNT_MISMATCH: 1},
        f"{served.status} {clean} {mismatch} {lines}",
    )
    return uid, row


async def idempotency(uid: str, row: IrxInboundRequest) -> None:
    print("\n== one generation per key ==")
    replayed = _chat(
        B,
        await key_at(B, A),
        None,
        {
            "IRX-Request-Id": uid,
            "IRX-Path": A.router_id,
            "IRX-Hop-Limit": "0",
            "Idempotency-Key": row.idempotency_key,
        },
    )
    with acting(B) as db:
        taken = await IrxInboundRequest.objects.using(db).count()
    check(
        "the forwarded call sent to B again with the same idempotency key is "
        "409, and B generated nothing more",
        is_unified(replayed, 409) and taken == 1,
        f"{replayed.status} {replayed.body[:200]} {taken}",
    )


async def credit(key: str) -> None:
    print("\n== the credit line ==")
    with acting(A) as db:
        at = await db.query_val("SELECT clock_timestamp()")
        owed = (await peer_exposure(A.peers["B"], "USD", at, db)).owed
        await set_peer_credit(
            A.peers["B"].id, "USD", owed, by=None, reason="prepaid, spent", db=db
        )
    refused = _chat(A, key, {"only": [await _slug()]})
    local = _chat(A, key, None)
    check(
        "at the line, a call only B can serve is peer_credit (409), and the same "
        "call with no provider constraint is served by A's own offers",
        owed > 0
        and is_unified(refused, 409)
        and "peer_credit" in refused.body
        and local.status == 200
        and local.headers.get("x-marketplace-provider") != await _slug(),
        f"{owed} {refused.status} {refused.body[:200]} {local.status} "
        f"{local.headers.get('x-marketplace-provider')}",
    )


async def tour(key: str) -> None:
    for router in (A, B):
        await connect(router)
    try:
        with acting(B) as db:
            await set_export_policy(
                None,
                ExportSpec({}, export_scope=ExportScope.ANYONE),
                "public",
                by=None,
                db=db,
            )
            await run_exports(db)
        await peer(A, B, markup_bps=500)
        with acting(A) as db:
            await run_imports(db)
        uid, row = await reconciliation(key)
        await idempotency(uid, row)
        await credit(key)
    finally:
        for router in (A, B):
            await disconnect(router)


def main() -> bool:
    for router in (A, B):
        failed = router.seed()
        check(
            f"router {router.name}'s database is set up and seeded", not failed, failed
        )
    with (
        AppRunner(FAKE_APP, port=UPSTREAM, readiness_path="/health"),
        A.serve(),
        B.serve(),
    ):
        key = mint(sign_in(A.url, "cara"), "initech", "irx").raw
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(tour(key))
        finally:
            loop.close()
    return finish()


if __name__ == "__main__":
    run_main(main)
