"""Federation across three routers on their own databases: keys, a hostile peer, deadlines through a chain.

A imports B; B (later) imports C and re-exports it. Each router its own
database, key and identity (``scripts/_irx_routers.py``).

* **rotation with overlap** — B publishes a successor key ahead of its
  switch (its identity lists it before it signs), A folds it in on its
  scheduled refresh, and once it is current B re-issues every ad: A
  verifies them all with the new key and refuses none;
* **revocation** — B takes a third key and revokes the second: once A has
  fetched B's identity again, every import B signed with the revoked key is
  withdrawn and its offer closed (nothing a possibly compromised key signed
  stands);
* **a hostile peer** — entries B's feed carries that no honest router would
  write (a token that is not a JWS, a signed ad of 20 KiB, a signed ad
  pricing a metric A does not know, a signed ad past A's per-peer cap), each
  refused or quarantined by name, the pull never failing; a peer at a
  private address is refused at the proposal;
* **deadlines through a chain** — C's provider stalls; A's call through B
  gives up at A's deadline (504) and A cancels at B; C's request ends at
  the deadline it inherited through B (each hop forwards the deadline it
  received less its overhead, every wait bounded by it) or at B's cancel,
  whichever comes first — never generated to the end;
* **an older origin version** — C re-issues its ads (a newer origin seq)
  and A takes them through B; B then signs a NEW hop around C's OLDER
  version: A refuses it (``stale_origin``) and keeps C's newer one;
* **the origin revokes its key** — C revokes the key its ads were signed
  with: A (which does not peer C) re-fetches C's identity on its identity
  job — C signed the inner layer of A's imports that came through B — and
  withdraws every one of them (``key_revoked`` naming C's key), though the
  outer layer's signer, B, revoked nothing.

Run: uv run hyper-test e2e_irx_keys

Measured peak RSS: about 1.3 GB in the run JSON (this process, three setup
subprocesses, three marketplace servers and the fake provider).
"""

# hyper-test: e2e
# hyper-test-isolation: database  # three routers, three databases
# hyper-test-databases: router_b, router_c

import asyncio
import sys
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _irx_routers import (  # noqa: E402
    DAY,
    FAKE_APP,
    Router,
    acting,
    connect,
    disconnect,
    peer,
)
from _marketplace_e2e import bearer, mint, sign_in  # noqa: E402
from e2e_helper import (  # noqa: E402
    TEST_PORTS,
    AppRunner,
    E2EResponse,
    http_post,
)

from hyperdjango.canonical import jcs  # noqa: E402
from hyperdjango.jws import (  # noqa: E402
    b64url_decode,
    generate_key,
    load_keyring,
    revoke_key,
    strict_json,
)
from hyperdjango.sequences import next_value  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    override_setting,
    run_main,
)
from hyperdjango.testkit.determinism import await_until  # noqa: E402
from hyperdjango.testkit.reads import JSONObject  # noqa: E402
from hyperdjango.types import JSONValue  # noqa: E402
from services.marketplace.federation.export import (  # noqa: E402
    AD_TYPE,
    HOP_TYPE,
    ExportSpec,
    run_exports,
    set_export_policy,
)
from services.marketplace.federation.identity import (  # noqa: E402
    PURPOSE,
    IdentityRefused,
)
from services.marketplace.federation.imports import (  # noqa: E402
    MAX_ADS_PER_PEER,
    import_event,
    run_imports,
)
from services.marketplace.federation.peers import (  # noqa: E402
    FetchBudget,
    propose_peer,
    refresh_due,
    refresh_identity,
)
from services.marketplace.market import set_provider_state  # noqa: E402
from services.marketplace.models import (  # noqa: E402
    PUBLIC_FEED,
    ExportScope,
    FeedEventKind,
    ImportedAd,
    ImportState,
    InferenceRequest,
    IrxAd,
    IrxInboundRequest,
    Offer,
    PeerTier,
    Provider,
    ProviderKind,
    ProviderState,
    RequestState,
)

LLAMA = "meta-llama/llama-3.1-70b"
UPSTREAM = TEST_PORTS["irx_keys_upstream"]
ROTATION_LEAD = timedelta(seconds=2)
"""How far ahead of its switch B publishes its successor key."""
FIRST_BYTE_MS = 2000
TOTAL_MS = 3000

A = Router(
    "A",
    TEST_PORTS["irx_keys_a"],
    isolated_database_url(),
    UPSTREAM,
    extra_env={
        "HYPER_MARKETPLACE_GATEWAY_FIRST_BYTE_TIMEOUT_MS": str(FIRST_BYTE_MS),
        "HYPER_MARKETPLACE_GATEWAY_TOTAL_TIMEOUT_MS": str(TOTAL_MS),
    },
)
B = Router(
    "B", TEST_PORTS["irx_keys_b"], isolated_database_url(alias="router_b"), UPSTREAM
)
C = Router(
    "C", TEST_PORTS["irx_keys_c"], isolated_database_url(alias="router_c"), UPSTREAM
)


def _chat(key: str, slug: str) -> E2EResponse:
    body: JSONObject = {
        "model": LLAMA,
        "messages": [{"role": "user", "content": "Say something."}],
        "provider": {"only": [slug]},
    }
    return http_post(f"{A.url}/v1/chat/completions", body, headers=bearer(key))


async def _imports(router: Router, peer_name: str) -> list[ImportedAd]:
    with acting(router) as db:
        return (
            await ImportedAd.objects.using(db)
            .filter(peer_id=router.peers[peer_name].id)
            .order_by("id")
            .all()
        )


async def _reissue(router: Router, reason: str, hops: int) -> None:
    """A new public policy (a different hop grant) re-issues every ad."""
    with acting(router) as db:
        await set_export_policy(
            None,
            ExportSpec({}, export_scope=ExportScope.ANYONE, max_hops=hops),
            reason,
            by=None,
            db=db,
        )
        await run_exports(db)


async def _pull(router: Router) -> None:
    with acting(router) as db:
        await run_imports(db)


async def rotation() -> None:
    print("\n== rotation with overlap ==")
    with acting(B) as db:
        now = await db.query_val("SELECT clock_timestamp()")
        switch = now + ROTATION_LEAD
        await generate_key(
            PURPOSE, "B2", not_before=switch, expires=now + 30 * DAY, db=db
        )
    # B's identity publishes its successor before the switch; A folds it in
    # on its scheduled refresh (run here), so when B signs with it A holds it.
    with acting(A) as db:
        await refresh_identity(A.peers["B"].id, db)

    async def switched() -> bool:
        with acting(B) as db:
            return await db.query_val("SELECT clock_timestamp()") >= switch

    # timing-window: the switch is ROTATION_LEAD away by construction; the
    # bound only names a clock that never reaches it.
    await await_until(switched, 30.0, desc="B's new key is current")
    await _reissue(B, "rotated", 3)
    await _pull(A)
    held = await _imports(A, "B")
    active = [h for h in held if h.state is ImportState.ACTIVE]
    check(
        "after B's rotation every re-issued ad verifies at A with the new key; "
        "none refused",
        active
        and all(h.signers[0]["kid"] == "B2" for h in active)
        and not [h for h in held if h.state is ImportState.REFUSED],
        f"{[(h.state.value, h.signers, h.refusal[:40]) for h in held]}",
    )


async def revocation() -> None:
    print("\n== revocation ==")
    before = [h for h in await _imports(A, "B") if h.state is ImportState.ACTIVE]
    with acting(B) as db:
        now = await db.query_val("SELECT clock_timestamp()")
        await generate_key(PURPOSE, "B3", not_before=now, expires=now + 30 * DAY, db=db)
        await revoke_key(PURPOSE, "B2", reason="compromised", db=db)
    with acting(A) as db:
        await refresh_identity(A.peers["B"].id, db)
        await run_imports(db)
        open_offers = (
            await Offer.objects.using(db)
            .filter(id__in=[h.offer_id for h in before])
            .current()
            .count()
        )
    after = {h.ad_id: h for h in await _imports(A, "B")}
    check(
        "B revokes the key its ads were signed with: once A fetched B's identity "
        "again, each such import is withdrawn and its offer closed",
        before
        and all(
            after[h.ad_id].state is ImportState.WITHDRAWN
            and after[h.ad_id].refusal.startswith("key_revoked: ")
            for h in before
        )
        and open_offers == 0,
        f"{[(a.state.value, a.refusal) for a in after.values()]} {open_offers}",
    )
    await _reissue(B, "signed again", 2)
    await _pull(A)


async def _append(db, ad_id: str, token: str) -> None:
    """An entry on B's public feed, as B's exporter appends one (the next
    gapless seq) — what a hostile router could put there."""
    seq = await next_value("irx_feed", PUBLIC_FEED, db=db)
    await db.execute(
        "INSERT INTO irx_feed_entries (feed, seq, kind, ad_id, jws, created_at, "
        "updated_at) VALUES ($1, $2, 'upsert', $3, $4, clock_timestamp(), "
        "clock_timestamp())",
        PUBLIC_FEED,
        seq,
        ad_id,
        token,
    )


async def hostile() -> None:
    print("\n== a hostile peer ==")
    with acting(B) as db:
        at = await db.query_val("SELECT clock_timestamp()")
        ring = await load_keyring(PURPOSE, at, db)
        sample = (
            await IrxAd.objects.using(db)
            .filter(feed=PUBLIC_FEED, withdrawn=False)
            .order_by("id")
            .first()
        )
        base = strict_json(b64url_decode(sample.jws.split(".")[1]), "ad")

        def signed(name: str, **changes: JSONValue) -> tuple[str, str]:
            ad_id = f"{B.router_id}/ad/hostile-{name}"
            body = {
                **base,
                "ad_id": ad_id,
                "seq": 10_000_000 + len(name),
                "issued_at": at.isoformat(),
                "expires_at": (at + timedelta(hours=6)).isoformat(),
                **changes,
            }
            return ad_id, ring.sign(jcs(body), at=at, headers={"typ": AD_TYPE})

        entries = {
            "garbled": (f"{B.router_id}/ad/hostile-garbled", "not.a.jws"),
            "oversized": signed("oversized", padding="x" * (20 * 1024)),
            "unknown": signed(
                "unknown",
                prices=[{"metric": "tokens_zz", "amount": "1", "per": "1000000"}],
            ),
            "superscript": signed(
                "superscript",
                attributes={
                    **base["attributes"],
                    "prompt_retention": {"v": "bounded:²", "att": "self"},
                },
            ),
            "capped": signed("capped"),
        }
        for ad_id, token in entries.values():
            await _append(db, ad_id, token)
    active = len([h for h in await _imports(A, "B") if h.state is ImportState.ACTIVE])
    failures: tuple[str, ...] = ()
    with acting(A) as db, override_setting(MAX_ADS_PER_PEER, active):
        run = await run_imports(db)
        failures = run.failures
    rows = {h.ad_id: h for h in await _imports(A, "B")}

    def seen(name: str) -> tuple[str, str]:
        row = rows.get(entries[name][0])
        return ("", "") if row is None else (row.state.value, row.refusal)

    check(
        "each hostile entry is refused or quarantined by name, and the pull "
        "never fails: not a JWS (signature), 20 KiB (bounds), an unknown metric "
        "(quarantined), a superscript retention day (bounds, not a ValueError), "
        "one past the per-peer cap (peer_cap)",
        not failures
        and seen("garbled")[0] == "refused"
        and seen("garbled")[1].startswith("signature")
        and seen("oversized")[0] == "refused"
        and seen("oversized")[1].startswith("bounds")
        and seen("unknown")[0] == "quarantined"
        and seen("unknown")[1].startswith("metric")
        and seen("superscript")[0] == "refused"
        and seen("superscript")[1].startswith("bounds")
        and seen("capped") == ("refused", "peer_cap"),
        f"{failures} {[seen(n) for n in entries]}",
    )
    # B's own feed table holds ad ids of at most 200 characters; a hostile
    # router's feed need not. Two such events handed to A directly: each is
    # refused by name, no row, no collision on a shared prefix.
    long_ids = [f"{B.router_id}/ad/{'x' * 250}{end}" for end in "ab"]
    with acting(A) as db:
        taken = [
            await import_event(
                A.peers["B"],
                FeedEventKind.UPSERT,
                ad_id,
                "not.a.jws",
                db,
                budget=FetchBudget.from_settings(),
            )
            for ad_id in long_ids
        ]
        rows = await ImportedAd.objects.using(db).filter(ad_id__in=long_ids).count()
    check(
        "two ad ids past 200 characters sharing their first 200 are each refused "
        "by name: no row, no collision",
        taken == [ImportState.REFUSED, ImportState.REFUSED] and rows == 0,
        f"{taken} {rows}",
    )
    with acting(A) as db:
        try:
            await propose_peer(
                "http://10.0.0.1:9", PeerTier.COMMUNITY, 1, "hostile", by=None, db=db
            )
            refused = ""
        except IdentityRefused as exc:
            refused = str(exc)
    check(
        "a peer at a private address is refused at the proposal (the target "
        "policy: nothing is dialled there)",
        refused != "",
        refused,
    )


async def deadlines(key: str) -> None:
    print("\n== deadlines through a chain ==")
    with acting(C) as db:
        await set_export_policy(
            None,
            ExportSpec({}, export_scope=ExportScope.ANYONE),
            "public",
            by=None,
            db=db,
        )
        await run_exports(db)
    await peer(B, C)
    with acting(B) as db:
        await run_imports(db)
        for provider in (
            await Provider.objects.using(db).filter(kind=ProviderKind.DIRECT).all()
        ):
            await set_provider_state(provider.id, ProviderState.PAUSED, db=db)
        await set_export_policy(
            None,
            ExportSpec({}, export_scope=ExportScope.ANYONE, include_transit=True),
            "transit",
            by=None,
            db=db,
        )
        await run_exports(db)
    await _pull(A)
    http_post(
        f"http://127.0.0.1:{UPSTREAM}/_script/acme/us-east",
        {"default": {"mode": "stall", "stall_ms": 8000}, "queue": []},
    ).expect(200)
    with acting(A) as db:
        slug = (
            await Provider.objects.using(db).filter(id=A.peers["B"].provider_id).first()
        ).slug
    answered = _chat(key, slug)
    uid = answered.headers.get("x-marketplace-request", "")

    async def state(
        router: Router, peer_request: str
    ) -> tuple[str, RequestState | None]:
        with acting(router) as db:
            row = (
                await IrxInboundRequest.objects.using(db)
                .filter(peer_request_id=peer_request)
                .first()
            )
            if row is None or not row.request_uid:
                return "", None
            request = (
                await InferenceRequest.objects.using(db)
                .filter(uid=row.request_uid)
                .first()
            )
            return row.request_uid, request.state

    with acting(A) as db:
        ours = await InferenceRequest.objects.using(db).order_by("-id").first()
    b_uid, at_b = await state(B, uid or ours.uid)

    async def given_up() -> bool:
        _c, at_c = await state(C, b_uid)
        return at_c is not None and at_c not in (
            RequestState.QUEUED,
            RequestState.RUNNING,
        )

    # timing-window: B gives up at the deadline A sent (seconds); the bound
    # only names a cancel that never reaches C.
    await await_until(given_up, 30.0, desc="C's request given up by B")
    _c_uid, at_c = await state(C, b_uid)
    check(
        "A's call through B gives up at A's deadline (504): B's request is "
        "cancelled by A, and C's ends at the deadline it inherited through B "
        "(its own timeout) or at B's cancel, whichever came first — never "
        "generated to the end",
        answered.status == 504
        and at_b is RequestState.CANCELLED
        and at_c in (RequestState.FAILED, RequestState.CANCELLED),
        f"{answered.status} {answered.body[:200]} {at_b} {at_c}",
    )


async def _from_c() -> list[ImportedAd]:
    return [
        h
        for h in await _imports(A, "B")
        if h.state is ImportState.ACTIVE and h.origin_router_id == C.router_id
    ]


async def stale_origin() -> None:
    print("\n== an older origin version ==")
    held = (await _from_c())[0]
    with acting(B) as db:
        old = (
            await IrxAd.objects.using(db)
            .filter(feed=PUBLIC_FEED, ad_id=held.ad_id, withdrawn=False)
            .first()
        )
    await _reissue(C, "reissued", 3)
    with acting(B) as db:
        await run_imports(db)
        await run_exports(db)
    await _pull(A)
    newer = next(h for h in await _from_c() if h.ad_id == held.ad_id)
    with acting(B) as db:
        at = await db.query_val("SELECT clock_timestamp()")
        ring = await load_keyring(PURPOSE, at, db)
        layer = strict_json(b64url_decode(old.jws.split(".")[1]), "hop")
        layer["hop"] = {**layer["hop"], "seq": 20_000_000, "issued_at": at.isoformat()}
        await _append(
            db, held.ad_id, ring.sign(jcs(layer), at=at, headers={"typ": HOP_TYPE})
        )
    await _pull(A)
    after = next(h for h in await _from_c() if h.ad_id == held.ad_id)
    check(
        "a new hop of B around C's older version is refused (stale_origin): A "
        "keeps C's newer version",
        newer.origin_seq > held.origin_seq
        and after.origin_seq == newer.origin_seq
        and after.jws == newer.jws,
        f"{held.origin_seq} {newer.origin_seq} {after.origin_seq}",
    )


async def origin_revocation() -> None:
    print("\n== the origin revokes its key ==")
    before = await _from_c()
    with acting(C) as db:
        now = await db.query_val("SELECT clock_timestamp()")
        await generate_key(PURPOSE, "C2", not_before=now, expires=now + 30 * DAY, db=db)
        await revoke_key(PURPOSE, "C1", reason="compromised", db=db)
    with acting(A) as db:
        # Past the identity's age instead of waiting it out.
        await db.execute(
            "UPDATE irx_remote_routers SET fetched_at = fetched_at - interval '1 day'"
        )
        await refresh_due(db)
        await run_imports(db)
    after = {h.ad_id: h for h in await _imports(A, "B")}
    check(
        "C revokes the key that signed the inner layer of A's imports through B: "
        "A re-fetches C's identity and withdraws each (key_revoked naming C1)",
        before
        and all(
            after[h.ad_id].state is ImportState.WITHDRAWN
            and after[h.ad_id].refusal == f"key_revoked: {C.router_id} C1"
            for h in before
        ),
        f"{[(a.state.value, a.refusal) for a in after.values()]}",
    )


async def tour(key: str) -> None:
    for router in (A, B, C):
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
        await peer(A, B)
        await _pull(A)
        await rotation()
        await revocation()
        await hostile()
        await deadlines(key)
        await stale_origin()
        await origin_revocation()
    finally:
        for router in (A, B, C):
            await disconnect(router)


def main() -> bool:
    for router in (A, B, C):
        failed = router.seed()
        check(
            f"router {router.name}'s database is set up and seeded", not failed, failed
        )
    with (
        AppRunner(FAKE_APP, port=UPSTREAM, readiness_path="/health"),
        A.serve(),
        B.serve(),
        C.serve(),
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
