"""Peer routers against a real database (FED-1).

Against one database the runner provisions and ``hyper setup`` seeds, in this
process: a peer router is a local asyncio server on 127.0.0.1 serving a
signed identity document the test controls (its keys, rotations and
revocations); the IRX settings let loopback and http through (production
refuses both):

* **propose** — the peer is recorded pending with its router id
  (``irx:<host:port>``, bound to where it was fetched), its keys and its
  organization, audited; proposing it (or its organization) again is 409; a
  document naming another router id is refused and nothing is recorded;
* **lifecycle** — a bilateral peering is not activated without the
  agreement's reference; with it, active; suspended, resumed, ended (each
  audited with its reason); ended is terminal (409);
* **rotation and revocation** — the peer publishes a successor and revokes
  its first key: a refresh records the successor and marks the first key
  revoked; a document that rebinds a recorded kid to another key is refused
  (``key_changed``) and changes nothing;
* **verification** — a token by a kid the router has not seen fetches the
  identity again once and verifies; within ``IRX_KEY_REFETCH_SECONDS`` of a
  fetch an unknown kid is refused without fetching (the server sees no
  request); a token by a revoked kid is refused;
* **refetch discipline** — the pause runs from the last ATTEMPT: with the
  peer's identity answering 500, a token by an unknown kid is refused as
  the token's refusal (``JwsRefused``, never ``IdentityRefused``) naming the
  failed refetch, and the failure is recorded; twenty concurrent tokens by
  unknown kids make ONE fetch; a kid the document stops publishing is
  revoked; an ended peer's recorded keys verify nothing;
* **our identity** — with ``IRX_HOST`` set and a key generated,
  ``GET /.well-known/irx`` serves a document ``verify_identity`` accepts for
  that host; with no key it is 503, with no host 404.

Run: uv run hyper-test marketplace_irx_peers

Measured peak RSS: about 500 MB in the run JSON (one ``hyper setup``
subprocess, then a small pool in this process).
"""

# hyper-test: db_isolated

import asyncio
import os
import sys
from collections.abc import Awaitable
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import (  # noqa: E402
    HyperSetupError,
    hyper_setup,
    service_app,
    service_seed,
)

from hyperdjango.audit import ActivityEvent  # noqa: E402
from hyperdjango.canonical import jcs  # noqa: E402
from hyperdjango.database import Database, set_db  # noqa: E402
from hyperdjango.jws import (  # noqa: E402
    Ed25519Key,
    JwsRefused,
    SigningKeyring,
    generate_key,
)
from hyperdjango.native import fast_json_dumps  # noqa: E402
from hyperdjango.orgs import Organization  # noqa: E402
from hyperdjango.testing import TestClient  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    override_setting,
    run_main,
)
from hyperdjango.types import JSONValue  # noqa: E402

# The service's app installs the routes and the audit this uses.
from services.marketplace.app import app  # noqa: E402
from services.marketplace.federation.identity import (  # noqa: E402
    ALLOW_HTTP,
    ALLOWED_PRIVATE_NETWORKS,
    HOST,
    PURPOSE,
    IdentityRefused,
    verify_identity,
)
from services.marketplace.federation.peers import (  # noqa: E402
    PeerConflict,
    PeerRefused,
    activate_peer,
    end_peer,
    propose_peer,
    refresh_identity,
    resume_peer,
    suspend_peer,
    verify_from_peer,
)
from services.marketplace.models import (  # noqa: E402
    PeerKey,
    PeerRouter,
    PeerState,
    PeerTier,
)

DB_URL = isolated_database_url()
APP = service_app("marketplace")
SEED = service_seed("marketplace")
DAY = timedelta(days=1)


def _seed() -> bool:
    try:
        hyper_setup(
            APP, seed=SEED, drop=True, env={**os.environ, "HYPER_DATABASE_URL": DB_URL}
        )
    except HyperSetupError as exc:
        print(exc)
        return False
    return True


class PeerDouble:
    """A peer router on loopback: the identity document it serves (its keys,
    what it revoked, who it says it is) and how many times it was asked."""

    def __init__(self, now: datetime) -> None:
        self.now = now
        self.keys: list[Ed25519Key] = [
            Ed25519Key.generate("p1", now - DAY, now + 30 * DAY)
        ]
        self.revoked: list[str] = []
        self.signer = "p1"
        self.router_id: str | None = None
        self.fetches = 0
        self.failing = False
        self.port = 0
        self._server: asyncio.Server | None = None

    @property
    def host(self) -> str:
        return f"127.0.0.1:{self.port}"

    @property
    def base_url(self) -> str:
        return f"http://{self.host}"

    def key(self, kid: str) -> Ed25519Key:
        return next(k for k in self.keys if k.kid == kid)

    def envelope(self) -> bytes:
        document: dict[str, JSONValue] = {
            "irx": "1.0",
            "router_id": self.router_id or f"irx:{self.host}",
            "name": "Peer double",
            "keys": [k.jwk() for k in self.keys],
            "revoked_kids": list(self.revoked),
            "endpoints": {"feed": f"{self.base_url}/irx/v1/feed"},
            "versions": ["1.0"],
            "contact": "mailto:peering@example.com",
        }
        signer = self.key(self.signer)
        ring = SigningKeyring((signer,), signer.kid)
        signature = ring.sign(jcs(document), at=self.now, detached=True)
        return fast_json_dumps({"document": document, "signature": signature})

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    async def _serve(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        await reader.readline()
        while (await reader.readline()) not in (b"\r\n", b""):
            pass
        self.fetches += 1
        if self.failing:
            writer.write(b"HTTP/1.1 500 Oops\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
            writer.close()
            return
        body = self.envelope()
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
            + f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
            + body
        )
        await writer.drain()
        writer.close()


async def _now(db: Database) -> datetime:
    return await db.query_val("SELECT clock_timestamp()")


async def _raises[E: Exception](kind: type[E], call: Awaitable[object]) -> E | None:
    try:
        await call
    except kind as exc:
        return exc
    return None


async def _rewind(db: Database, peer_id: int) -> None:
    """Put the peer's last identity attempt past the refetch pause instead of
    waiting it out."""
    await db.execute(
        "UPDATE irx_peers SET identity_attempted_at = identity_attempted_at - "
        "interval '1 hour', identity_fetched_at = identity_fetched_at - "
        "interval '1 hour' WHERE id = $1",
        peer_id,
    )


async def _org(db: Database, slug: str) -> Organization:
    return await Organization.objects.using(db).filter(slug=slug).first()


async def _keys(db: Database, peer_id: int) -> dict[str, PeerKey]:
    return {
        k.kid: k for k in await PeerKey.objects.using(db).filter(peer_id=peer_id).all()
    }


async def run_checks(db: Database) -> None:
    double = PeerDouble(await _now(db))
    await double.start()
    try:
        await tour(db, double)
    finally:
        await double.stop()
    await our_identity(db)


async def tour(db: Database, double: PeerDouble) -> None:
    initech = await _org(db, "initech")
    umbrella = await _org(db, "umbrella")

    print("\n== propose ==")
    double.router_id = "irx:someone-else.example.com"
    impostor = await _raises(
        IdentityRefused,
        propose_peer(
            double.base_url, PeerTier.BILATERAL, initech.id, "t", by=None, db=db
        ),
    )
    check(
        "a document naming another router id than where it was fetched is "
        "refused, and nothing is recorded",
        impostor is not None and not await PeerRouter.objects.using(db).exists(),
        repr(impostor),
    )
    double.router_id = None
    peer = await propose_peer(
        double.base_url, PeerTier.BILATERAL, initech.id, "trial", by=None, db=db
    )
    keys = await _keys(db, peer.id)
    again = await _raises(
        PeerConflict,
        propose_peer(
            double.base_url, PeerTier.BILATERAL, umbrella.id, "t", by=None, db=db
        ),
    )
    check(
        "the peer is recorded pending with its router id bound to where it was "
        "fetched, its key and its organization; proposing it again is 409",
        peer.state is PeerState.PENDING
        and peer.router_id == f"irx:{double.host}"
        and peer.org_id == initech.id
        and set(keys) == {"p1"}
        and again is not None,
        repr(again),
    )

    print("\n== lifecycle ==")
    unsigned = await _raises(PeerRefused, activate_peer(peer.id, "go", by=None, db=db))
    active = await activate_peer(peer.id, "go", agreement_ref="MSA-7", by=None, db=db)
    suspended = await suspend_peer(peer.id, "abuse review", by=None, db=db)
    resumed = await resume_peer(peer.id, "cleared", by=None, db=db)
    check(
        "a bilateral peering is not activated without its agreement; with it "
        "active, then suspended and resumed",
        unsigned is not None
        and active.state is PeerState.ACTIVE
        and active.agreement_ref == "MSA-7"
        and suspended.state is PeerState.SUSPENDED
        and resumed.state is PeerState.ACTIVE,
        repr(unsigned),
    )

    print("\n== rotation and revocation ==")
    successor = Ed25519Key.generate("p2", double.now - DAY, double.now + 90 * DAY)
    double.keys.append(successor)
    double.revoked = ["p1"]
    double.signer = "p2"
    await refresh_identity(peer.id, db)
    keys = await _keys(db, peer.id)
    check(
        "a refresh records the successor and marks the first key revoked",
        set(keys) == {"p1", "p2"}
        and keys["p1"].revoked_at is not None
        and keys["p2"].revoked_at is None,
    )
    swapped = Ed25519Key.generate("p2", double.now - DAY, double.now + 90 * DAY)
    real = double.keys[:]
    double.keys = [double.key("p1"), swapped]
    changed = await _raises(IdentityRefused, refresh_identity(peer.id, db))
    double.keys = real
    check(
        "a document rebinding a recorded kid to another key is refused "
        "(key_changed) and changes nothing",
        changed is not None
        and "key_changed" in str(changed)
        and (await _keys(db, peer.id))["p2"].public_jwk == successor.jwk(),
        repr(changed),
    )

    print("\n== verification ==")
    third = Ed25519Key.generate("p3", double.now - DAY, double.now + 90 * DAY)
    double.keys.append(third)
    # The last fetch was just now: put it past the refetch pause instead of
    # waiting it out.
    await _rewind(db, peer.id)
    token = SigningKeyring((third,), "p3").sign(b'{"ad":1}', at=await _now(db))
    fetched = double.fetches
    verified = await verify_from_peer(token, peer.id, db)
    check(
        "a token by a kid not yet seen fetches the identity once and verifies",
        verified.kid == "p3" and double.fetches == fetched + 1,
        f"{verified.kid} {double.fetches - fetched}",
    )
    fourth = Ed25519Key.generate("p4", double.now - DAY, double.now + 90 * DAY)
    double.keys.append(fourth)
    fetched = double.fetches
    with override_setting("IRX_KEY_REFETCH_SECONDS", 3600):
        paused = await _raises(
            JwsRefused,
            verify_from_peer(
                SigningKeyring((fourth,), "p4").sign(b"{}", at=await _now(db)),
                peer.id,
                db,
            ),
        )
    revoked_token = SigningKeyring((double.key("p1"),), "p1").sign(
        b"{}", at=await _now(db)
    )
    revoked = await _raises(JwsRefused, verify_from_peer(revoked_token, peer.id, db))
    check(
        "within the refetch pause an unknown kid is refused without a fetch; a "
        "token by a revoked kid is refused",
        paused is not None and double.fetches == fetched and revoked is not None,
        f"{paused!r} {revoked!r}",
    )

    print("\n== refetch discipline ==")
    await _rewind(db, peer.id)
    double.failing = True
    fetched = double.fetches
    stranger = Ed25519Key.generate("p9", double.now - DAY, double.now + 90 * DAY)
    failed = await _raises(
        JwsRefused,
        verify_from_peer(
            SigningKeyring((stranger,), "p9").sign(b"{}", at=await _now(db)),
            peer.id,
            db,
        ),
    )
    recorded = await PeerRouter.objects.using(db).filter(id=peer.id).first()
    check(
        "an unknown kid while the identity answers 500 is the token's refusal "
        "naming the failed refetch, and the failure is recorded",
        failed is not None
        and "refetch failed" in str(failed)
        and double.fetches == fetched + 1
        and "500" in recorded.identity_failure,
        f"{failed!r} {recorded.identity_failure!r}",
    )
    await _rewind(db, peer.id)
    fetched = double.fetches
    signed_at = await _now(db)
    tokens = [
        SigningKeyring((stranger,), "p9").sign(f'{{"n":{n}}}'.encode(), at=signed_at)
        for n in range(20)
    ]
    flood = await asyncio.gather(
        *(_raises(JwsRefused, verify_from_peer(t, peer.id, db)) for t in tokens)
    )
    check(
        "twenty concurrent tokens by unknown kids are all refused and make one fetch",
        all(r is not None for r in flood) and double.fetches == fetched + 1,
        f"{double.fetches - fetched}",
    )
    double.failing = False
    double.keys = [k for k in double.keys if k.kid != "p3"]
    await refresh_identity(peer.id, db)
    dropped = (await _keys(db, peer.id))["p3"]
    check(
        "a kid the document stops publishing is revoked",
        dropped.revoked_at is not None,
    )

    ended = await end_peer(peer.id, "done", by=None, db=db)
    twice = await _raises(PeerConflict, end_peer(peer.id, "again", by=None, db=db))
    verbs = [
        e.verb
        for e in await ActivityEvent.objects.using(db)
        .filter(verb__startswith="irx.")
        .order_by("id")
        .all()
    ]
    check(
        "ended is terminal (409 again); every verb was audited in order",
        ended.state is PeerState.ENDED
        and twice is not None
        and verbs
        == ["irx.propose", "irx.activate", "irx.suspend", "irx.resume", "irx.end"],
        repr(verbs),
    )
    fetched = double.fetches
    after_end = await _raises(
        JwsRefused,
        verify_from_peer(
            SigningKeyring((double.key("p2"),), "p2").sign(b"{}", at=await _now(db)),
            peer.id,
            db,
        ),
    )
    check(
        "an ended peer's recorded keys verify nothing, and nothing is fetched",
        after_end is not None and double.fetches == fetched,
        repr(after_end),
    )


async def our_identity(db: Database) -> None:
    print("\n== our identity ==")
    client = TestClient(app)
    with override_setting(HOST, ""):
        unset = client.get("/.well-known/irx")
    with override_setting(HOST, "router.example.com"):
        keyless = client.get("/.well-known/irx")
        now = await _now(db)
        await generate_key(
            PURPOSE, "r1", not_before=now - DAY, expires=now + 30 * DAY, db=db
        )
        served = client.get("/.well-known/irx")
    found = (
        verify_identity(served.body, host="router.example.com", at=await _now(db))
        if served.status == 200
        else None
    )
    check(
        "our identity: 404 with no host, 503 with no key, and once a key exists "
        "a document verify_identity accepts for our host, cacheable",
        unset.status == 404
        and keyless.status == 503
        and found is not None
        and found.router_id == "irx:router.example.com"
        and found.signed_by == "r1"
        and "max-age" in served.headers.get("Cache-Control", ""),
        f"{unset.status} {keyless.status} {served.status}",
    )


def main() -> bool:
    check("the database is set up and seeded", _seed())
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    db = Database(DB_URL, max_size=8)
    loop.run_until_complete(db.connect())
    set_db(db)
    try:
        with (
            override_setting(ALLOW_HTTP, True),
            override_setting(ALLOWED_PRIVATE_NETWORKS, ["127.0.0.0/8"]),
        ):
            loop.run_until_complete(run_checks(db))
    finally:
        loop.run_until_complete(db.disconnect())
        loop.close()
    return finish()


if __name__ == "__main__":
    run_main(main)
