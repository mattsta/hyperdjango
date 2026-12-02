# hyper-test: db_isolated
"""A deactivated meter or account records nothing, in this process and in another.

What was wrong: ``Meter.is_active`` and ``MeterAccount.is_active`` were columns
nothing read. ``record`` and ``record_buffered`` resolved a meter by name into
an id cache and never looked at the flag, and never looked at the account row
at all, so a meter an operator switched off, or the account of a member who
left an organization, kept accruing usage — and billing — as if nothing had
changed. And because the meter id was cached per engine for the life of the
process, even a check against the row would have been answered from a cache no
write ever invalidated.

What the test proves, each through the outcome a caller sees:

- after ``set_account_active(..., False)`` the very next ``record_buffered`` and
  ``record`` for that account raise ``MeterInactiveError`` naming the account,
  in the process that made the change, with a state TTL of an hour — so the
  refusal comes from the after-COMMIT publish, not from a timed re-read;
- the same for ``set_meter_active(..., False)``, naming the meter, and
  reactivating either records again;
- the organization writers — ``deactivate_member_account`` and the
  re-activating ``provision_member_account`` — move the same state;
- a SECOND PROCESS that recorded against an account (so its engine cached the
  account as active) refuses its next record once this process deactivates the
  account, and records again once it is reactivated — the shared generation
  row is what reaches it;
- ``MeteringMiddleware`` still returns the handler's response for a request
  whose account is deactivated, and records nothing for it.

Run: uv run hyper-test metering_inactive
"""

import asyncio
import pathlib
import sys

from hyperdjango.database import Database, set_db
from hyperdjango.metering import (
    DimensionSpec,
    MeterEngine,
    MeterInactiveError,
    MeteringMiddleware,
)
from hyperdjango.orgs.metering import (
    deactivate_member_account,
    member_account,
    provision_member_account,
)
from hyperdjango.response import Response
from hyperdjango.testkit import (
    check,
    event_wait_ceiling,
    finish,
    isolated_database_url,
    override_setting,
    run_main,
)

METER = "inactive_meter"
CHILD_FLAG = "--child"


def _engine(db: Database, state_ttl: float) -> MeterEngine:
    with (
        override_setting("METERING_FLUSH_INTERVAL_SECONDS", 60.0),
        override_setting("METERING_STATE_TTL_SECONDS", state_ttl),
    ):
        return MeterEngine(db)


async def _refusal(call) -> MeterInactiveError | None:
    try:
        await call()
    except MeterInactiveError as exc:
        return exc
    return None


async def _provision(db: Database, account_id: str) -> None:
    await db.execute(
        "INSERT INTO hyper_meter_accounts (account_id) VALUES ($1) "
        "ON CONFLICT (account_id) DO UPDATE SET is_active = TRUE",
        account_id,
    )


# ── This process ──────────────────────────────────────────────────────────


async def test_same_process(db: Database, engine: MeterEngine) -> None:
    await _provision(db, "acct-a")
    await engine.record_buffered(METER, "acct-a", {"requests": 1})

    await engine.set_account_active("acct-a", False)
    refused = await _refusal(
        lambda: engine.record_buffered(METER, "acct-a", {"requests": 1})
    )
    check(
        "a deactivated account is refused on the next buffered record, by name",
        refused is not None
        and refused.subject == "account"
        and refused.name == "acct-a",
        repr(refused),
    )
    refused = await _refusal(lambda: engine.record(METER, "acct-a", {"requests": 1}))
    check(
        "and on the next immediate record",
        refused is not None and refused.subject == "account",
        repr(refused),
    )
    other_id = await engine.record(METER, "acct-other", {"requests": 1})
    check("another account still records", other_id is not None, repr(other_id))

    await engine.set_account_active("acct-a", True)
    event_id = await engine.record(METER, "acct-a", {"requests": 1})
    check("a reactivated account records again", event_id is not None, repr(event_id))

    await engine.set_meter_active(METER, False)
    refused = await _refusal(
        lambda: engine.record_buffered(METER, "acct-other", {"requests": 1})
    )
    check(
        "a deactivated meter is refused for every account, by name",
        refused is not None and refused.subject == "meter" and refused.name == METER,
        repr(refused),
    )
    await engine.set_meter_active(METER, True)
    event_id = await engine.record(METER, "acct-other", {"requests": 1})
    check("a reactivated meter records again", event_id is not None, repr(event_id))

    unknown = ""
    try:
        await engine.set_account_active("never-provisioned", False)
    except ValueError as exc:
        unknown = str(exc)
    check(
        "deactivating an account with no registry row is refused",
        "not provisioned" in unknown,
        unknown or "accepted",
    )


async def test_org_writers(engine: MeterEngine) -> None:
    account = member_account(7, 3)
    await provision_member_account(7, 3)
    await engine.record_buffered(METER, account, {"requests": 1})

    await deactivate_member_account(7, 3)
    refused = await _refusal(
        lambda: engine.record_buffered(METER, account, {"requests": 1})
    )
    check(
        "a member who left is refused on the next record",
        refused is not None and refused.name == account,
        repr(refused),
    )
    await provision_member_account(7, 3)
    event_id = await engine.record(METER, account, {"requests": 1})
    check("re-adding the member records again", event_id is not None)


async def test_middleware_serves_a_deactivated_account(engine: MeterEngine) -> None:
    await engine.set_account_active("acct-a", False)
    before = engine.buffer_depth()
    middleware = MeteringMiddleware(
        engine=engine, meter_name=METER, account_resolver=lambda _r: "acct-a"
    )

    async def handler(_request: str) -> Response:
        return Response.text("served")

    response = await middleware("request", handler)
    check(
        "the middleware returns the handler's response for a deactivated account",
        response.status == 200 and response.body == b"served",
        f"{response.status} {response.body!r}",
    )
    check(
        "and buffers nothing for it",
        engine.buffer_depth() == before,
        f"{before} -> {engine.buffer_depth()}",
    )
    await engine.set_account_active("acct-a", True)


# ── Another process ───────────────────────────────────────────────────────


async def _child(db_url: str) -> None:
    """The other process: record, wait for the parent's change, record again.

    Its state TTL is 0, so every record re-reads the shared generation; the
    engine's cached "active" answer for the account is what it would keep
    serving without the generation.
    """
    db = Database(db_url, max_size=2)
    await db.connect()
    set_db(db)
    engine = _engine(db, 0.0)
    loop = asyncio.get_running_loop()
    try:
        for _round in range(3):
            line = await loop.run_in_executor(None, sys.stdin.readline)
            if not line.strip():
                break
            refused = await _refusal(
                lambda: engine.record_buffered(METER, "acct-b", {"requests": 1})
            )
            print("refused" if refused is not None else "recorded", flush=True)
    finally:
        engine.shutdown()
        await db.disconnect()


async def test_second_process(db: Database, engine: MeterEngine, db_url: str) -> None:
    await _provision(db, "acct-b")
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        pathlib.Path(__file__).resolve(),
        CHILD_FLAG,
        db_url,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )

    async def step() -> str:
        child.stdin.write(b"go\n")
        await child.stdin.drain()
        line = await asyncio.wait_for(
            child.stdout.readline(), event_wait_ceiling(share=0.5)
        )
        return line.decode().strip()

    try:
        first = await step()
        check(
            "the other process records while the account is active",
            first == "recorded",
            first,
        )
        await engine.set_account_active("acct-b", False)
        second = await step()
        check(
            "the other process refuses once this one deactivates the account",
            second == "refused",
            second,
        )
        await engine.set_account_active("acct-b", True)
        third = await step()
        check(
            "and records again once this one reactivates it",
            third == "recorded",
            third,
        )
    finally:
        child.stdin.close()
        await asyncio.wait_for(child.wait(), event_wait_ceiling(share=0.5))
    check(
        "the other process exited cleanly",
        child.returncode == 0,
        repr(child.returncode),
    )


async def run_tests() -> None:
    db_url = isolated_database_url()
    db = Database(db_url, max_size=4)
    await db.connect()
    set_db(db)
    # A state TTL of an hour: nothing here may depend on the timed re-read.
    engine = _engine(db, 3600.0)
    try:
        await engine.ensure_tables()
        for table in (
            "hyper_meter_event_values",
            "hyper_meter_events",
            "hyper_meter_aggregates",
            "hyper_meter_accounts",
        ):
            await db.execute(f"DELETE FROM {table}")
        await engine.define_meter(
            METER, [DimensionSpec("requests", "counter", "req", "sum")]
        )
        print("\n── this process ──")
        await test_same_process(db, engine)
        await test_org_writers(engine)
        await test_middleware_serves_a_deactivated_account(engine)
        print("\n── another process ──")
        await test_second_process(db, engine, db_url)
    finally:
        engine.shutdown()
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == CHILD_FLAG:
        asyncio.run(_child(sys.argv[2]))
        sys.exit(0)
    run_main(main)
