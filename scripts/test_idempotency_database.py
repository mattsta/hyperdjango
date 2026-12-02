"""The PostgreSQL idempotency backend: one claim wins, and the store round-trips.

An ``Idempotency-Key`` is only a guarantee if the claim is atomic across every
process: two retries of one payment arriving at two workers at the same instant
must not both be told "you own this key", or the payment runs twice. The claim
is one ``INSERT … ON CONFLICT … DO UPDATE … WHERE <expired or lease over>
RETURNING``; PostgreSQL serialises the conflicting inserts on the primary key,
so exactly one statement gets its own token back and every other one reads the
live row instead.

What this proves, against a live table built from the model:

* the table is LOGGED (crash recovery must not forget which payments ran);
* claim / in-flight / mismatch / complete / replay round-trip the stored
  status, headers and body bytes exactly (NUL and non-UTF-8 bytes included);
* a displaced owner cannot complete or release after a lease takeover;
* an expired key is free again, and ``purge_expired`` removes exactly the
  expired rows;
* eight OS threads released by one barrier, claiming one key twenty times over,
  produce exactly one CLAIMED per key;
* eight threads sending the same keyed POST through a ``HyperApp`` at once run
  the handler exactly once, and every other caller gets 409 or the replay;
* ``hyper idempotency purge`` deletes the expired rows and reports the rest.

Measured peak RSS: 161 MB (run JSON peak_rss_mb).
"""

# hyper-test: db_isolated

import asyncio
import contextlib
import io
import json
import threading
from dataclasses import dataclass, field
from typing import ClassVar

from hyperdjango.app import HyperApp
from hyperdjango.auth.user import SessionUser
from hyperdjango.database import Database
from hyperdjango.idempotency import (
    REPLAYED_HEADER,
    BodyOmitted,
    ClaimOutcome,
    IdempotencyMiddleware,
    StoredResponse,
    make_scope,
)
from hyperdjango.idempotency.database import (
    DatabaseIdempotencyBackend,
    IdempotencyRecord,
    run_idempotency_command,
)
from hyperdjango.middleware.ordering import IdentityEstablisher, MiddlewareOrder
from hyperdjango.models import create_table_for_model
from hyperdjango.request import Request
from hyperdjango.response import Response
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

THREADS = 8
RACE_ROUNDS = 20
FP_A = "a" * 64
FP_B = "b" * 64


async def test_contract(backend: DatabaseIdempotencyBackend, db: Database) -> None:
    persistence = await db.query_val(
        "SELECT relpersistence::text FROM pg_class "
        "WHERE oid = to_regclass('hyper_idempotency_keys')"
    )
    check(
        "the table is LOGGED, so crash recovery keeps every key",
        persistence == "p",
        repr(persistence),
    )

    scope = make_scope("user:1", "POST", "/charges", "k-contract")
    first = await backend.claim(scope, FP_A, ttl=3600, lease=3600)
    check("a free key is claimed", first.outcome is ClaimOutcome.CLAIMED)
    busy = await backend.claim(scope, FP_A, ttl=3600, lease=3600)
    check(
        "the same request while unfinished is IN_FLIGHT",
        busy.outcome is ClaimOutcome.IN_FLIGHT,
    )
    other = await backend.claim(scope, FP_B, ttl=3600, lease=3600)
    check(
        "a different request on the key is MISMATCH",
        other.outcome is ClaimOutcome.MISMATCH,
    )

    body = b'{"id":1}\x00\xff\xfe raw'
    headers = {"content-type": "application/json", "location": "/charges/1"}
    done = await backend.complete(
        scope, first.token, StoredResponse(201, headers, body), ttl=3600
    )
    check("the owner completes it", done is True)
    replay = await backend.claim(scope, FP_A, ttl=3600, lease=3600)
    stored = replay.stored
    check(
        "a retry is a REPLAY of exactly what was stored",
        replay.outcome is ClaimOutcome.REPLAY
        and stored.status == 201
        and stored.headers == headers
        and stored.body == body
        and stored.body_omitted is BodyOmitted.NONE,
        repr(replay),
    )
    again = await backend.complete(
        scope, first.token, StoredResponse(500, {}, b"x"), ttl=3600
    )
    check("a completed claim cannot be completed twice", again is False)

    omitted_scope = make_scope("user:1", "POST", "/big", "k-omit")
    claim = await backend.claim(omitted_scope, FP_A, ttl=3600, lease=3600)
    await backend.complete(
        omitted_scope,
        claim.token,
        StoredResponse(201, {}, b"", BodyOmitted.SIZE),
        ttl=3600,
    )
    omitted = await backend.claim(omitted_scope, FP_A, ttl=3600, lease=3600)
    check(
        "an omitted body is replayed as omitted, with the reason",
        omitted.stored.body == b"" and omitted.stored.body_omitted is BodyOmitted.SIZE,
        repr(omitted),
    )

    lease_scope = make_scope("user:1", "POST", "/lease", "k-lease")
    stale = await backend.claim(lease_scope, FP_A, ttl=3600, lease=0)
    taken = await backend.claim(lease_scope, FP_A, ttl=3600, lease=3600)
    check(
        "a claim whose lease ended is taken over with a new token",
        taken.outcome is ClaimOutcome.CLAIMED and taken.token != stale.token,
    )
    check(
        "the displaced owner can neither complete nor release it",
        await backend.complete(
            lease_scope, stale.token, StoredResponse(200, {}, b""), 3600
        )
        is False
        and await backend.release(lease_scope, stale.token) is False,
    )
    check(
        "the current owner can release it, freeing the key",
        await backend.release(lease_scope, taken.token) is True
        and (await backend.claim(lease_scope, FP_B, 3600, 3600)).outcome
        is ClaimOutcome.CLAIMED,
    )

    expired_scope = make_scope("user:1", "POST", "/old", "k-old")
    old = await backend.claim(expired_scope, FP_A, ttl=0, lease=3600)
    await backend.complete(
        expired_scope, old.token, StoredResponse(200, {}, b"old"), ttl=0
    )
    fresh = await backend.claim(expired_scope, FP_B, ttl=3600, lease=3600)
    check(
        "an expired key is free again, whatever it was used for",
        fresh.outcome is ClaimOutcome.CLAIMED,
    )
    await backend.complete(
        expired_scope, fresh.token, StoredResponse(200, {}, b""), ttl=0
    )
    counts_before = await backend.counts()
    purged = await backend.purge_expired()
    counts_after = await backend.counts()
    check(
        "purge removes exactly the expired rows",
        purged == counts_before.expired
        and purged >= 1
        and counts_after.expired == 0
        and counts_after.total == counts_before.total - purged,
        f"purged={purged} before={counts_before} after={counts_after}",
    )


def race_claims(backend: DatabaseIdempotencyBackend) -> None:
    barrier = threading.Barrier(THREADS)
    outcomes: list[list[ClaimOutcome]] = [[] for _ in range(RACE_ROUNDS)]
    lock = threading.Lock()
    failures: list[str] = []

    def worker() -> None:
        async def run() -> None:
            for round_index in range(RACE_ROUNDS):
                scope = make_scope("user:9", "POST", "/race", f"race-{round_index}")
                barrier.wait()
                claim = await backend.claim(scope, FP_A, ttl=3600, lease=3600)
                with lock:
                    outcomes[round_index].append(claim.outcome)

        try:
            asyncio.run(run())
        # blind-except: a worker's failure is recorded and asserted on below; raising in a thread would lose it
        except Exception as exc:
            failures.append(repr(exc))
            barrier.abort()

    threads = [threading.Thread(target=worker) for _ in range(THREADS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    check("no racing worker failed", not failures, repr(failures))
    winners = [sum(o is ClaimOutcome.CLAIMED for o in rnd) for rnd in outcomes]
    check(
        f"{THREADS} threads x {RACE_ROUNDS} keys: exactly one claim wins each key",
        winners == [1] * RACE_ROUNDS,
        repr(winners),
    )
    check(
        "every loser was told the key is in flight",
        all(
            sorted(o.value for o in rnd)
            == sorted(["claimed"] + ["in_flight"] * (THREADS - 1))
            for rnd in outcomes
        ),
        repr(outcomes[:2]),
    )


@dataclass(slots=True, eq=False)
class FixedIdentity(IdentityEstablisher):
    middleware_order: ClassVar[MiddlewareOrder] = MiddlewareOrder(
        reason="test identity"
    )

    async def __call__(self, request, call_next):
        request.user = SessionUser({"id": 42, "username": "payer"})
        return await call_next(request)


@dataclass(slots=True)
class Executions:
    count: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)


def race_through_app(backend: DatabaseIdempotencyBackend) -> None:
    executions = Executions()
    app = HyperApp("idempotency-db-race")
    app.use(FixedIdentity())
    app.use(IdempotencyMiddleware(backend=backend))

    @app.post("/payments")
    async def pay(request):
        with executions.lock:
            executions.count += 1
        return Response.json({"paid": True}, 201)

    def request_for(key: str) -> Request:
        return Request(
            method="POST",
            path="/payments",
            headers={"content-type": "application/json", "idempotency-key": key},
            body=b'{"amount": 100}',
        )

    warm = asyncio.run(app.handle(request_for("warm-up")))
    check("the app serves a keyed payment", warm.status == 201, str(warm.status))
    executions.count = 0

    barrier = threading.Barrier(THREADS)
    statuses: list[tuple[int, bool]] = []
    lock = threading.Lock()

    def worker() -> None:
        barrier.wait()
        response = asyncio.run(app.handle(request_for("pay-once")))
        with lock:
            statuses.append((response.status, REPLAYED_HEADER in response.headers))

    threads = [threading.Thread(target=worker) for _ in range(THREADS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    check(
        f"{THREADS} simultaneous identical payments run the handler exactly once",
        executions.count == 1,
        f"executions={executions.count}",
    )
    originals = [s for s in statuses if s == (201, False)]
    others_ok = all(
        s in ((201, True), (409, False)) for s in statuses if s != (201, False)
    )
    check(
        "one caller got the original; every other got the replay or 409",
        len(statuses) == THREADS and len(originals) == 1 and others_ok,
        repr(statuses),
    )
    after = asyncio.run(app.handle(request_for("pay-once")))
    check(
        "a retry after the race is the replay",
        after.status == 201
        and after.headers.get(REPLAYED_HEADER) == "true"
        and executions.count == 1,
        f"{after.status} {after.headers}",
    )


async def test_operator_purge(backend: DatabaseIdempotencyBackend) -> None:
    """``hyper idempotency purge`` removes expired rows and reports the counts."""
    scope = make_scope("user:3", "POST", "/cli", "k-cli")
    claim = await backend.claim(scope, FP_A, ttl=3600, lease=3600)
    await backend.complete(scope, claim.token, StoredResponse(200, {}, b""), ttl=0)
    before = await backend.counts()
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = await run_idempotency_command("purge", DB_URL, as_json=True)
    report = json.loads(out.getvalue())
    check(
        "the purge verb removes the expired rows and reports what remains",
        code == 0
        and report["purged"] == before.expired
        and report["purged"] >= 1
        and report["expired"] == 0
        and report["total"] == before.total - before.expired,
        f"code={code} report={report} before={before}",
    )


async def setup(db: Database) -> None:
    await db.connect()
    await create_table_for_model(IdempotencyRecord, db=db, drop=True)


def main() -> bool:
    # Each OS thread that queries pins one pool connection for as long as the
    # process lives (the native pool's thread-owned slot), and this file starts
    # two fresh sets of THREADS threads after the main thread, so the pool must
    # hold all of them at once or the last threads are refused a connection.
    db = Database(DB_URL, max_size=2 * THREADS + 8)
    asyncio.run(setup(db))
    backend = DatabaseIdempotencyBackend(db=db)
    try:
        print("\n── backend contract ──")
        asyncio.run(test_contract(backend, db))
        print("\n── concurrent claims ──")
        race_claims(backend)
        print("\n── concurrent requests ──")
        race_through_app(backend)
        print("\n── operator verb ──")
        asyncio.run(test_operator_purge(backend))
    finally:
        asyncio.run(db.disconnect())
    return finish()


if __name__ == "__main__":
    run_main(main)
