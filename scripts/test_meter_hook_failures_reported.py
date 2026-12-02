"""A meter hook that raises is reported, not suppressed.

``MeterEngine.record()`` announces one recorded event through two extension
mechanisms, three lines apart. The signal goes out with ``send_robust`` and any
failing receiver is logged loudly, with its traceback — that is what
``log_robust_responses`` exists for, and its docstring says so. The hook loop
above it wrapped every call in ``suppress(Exception)``: one event, two ways to
extend it, opposite error disciplines.

The silent one is where the framework's own quota enforcement lives. The only
``MeterHook`` subclass the platform ships is ``QuotaEnforcementHook``, and its
job is to check quotas. A quota check that raised — a missing quota row, a
database blip, a bug in a plan projection — was therefore indistinguishable
from "under quota": a silent ALLOW, with nothing in the log and no counter
anywhere to notice it. Metering emitted no telemetry of its own either, so the
only visible symptom was an allow rate that looked healthy.

Every hook dispatch now goes through one helper that logs the failure with the
hook's class name and traceback and counts it on
``hyperdjango_meter_hook_failures_total{hook}``, then carries on to the next
hook. The event is still recorded and the caller still gets its id — a hook
announces something that already happened and must not be able to undo it.

This test registers a raising hook alongside a working one and asserts the
outcome: the event id comes back, the row is in the table, the second hook
still ran, the log holds a record naming the failing hook with its traceback,
and the counter moved.

Run: uv run hyper-test meter_hook_failures_reported
"""

# hyper-test: db_isolated

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

from hyperdjango.database import Database, set_db
from hyperdjango.logging import logger
from hyperdjango.metering import (
    DimensionSpec,
    MeterEngine,
    MeterHook,
    MeterHookContext,
)
from hyperdjango.telemetry import metrics as _tel_metrics
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

_FAILURE_TEXT = "the quota table is not there"


class RaisingHook(MeterHook):
    """A hook whose check fails, the way a quota check against a missing row does."""

    async def on_event(self, ctx: MeterHookContext) -> None:
        raise RuntimeError(_FAILURE_TEXT)


@dataclass(slots=True)
class WitnessHook(MeterHook):
    """A second consumer, to prove the first one's failure did not cancel it."""

    seen: list[int] = field(default_factory=list)

    async def on_event(self, ctx: MeterHookContext) -> None:
        self.seen.append(ctx.event_id)


def _failure_count() -> float:
    """What the hook-failure counter says for the raising hook right now."""
    text = _tel_metrics.collect_prometheus_text().decode("utf-8")
    for line in text.splitlines():
        if line.startswith("hyperdjango_meter_hook_failures_total{") and (
            'hook="RaisingHook"' in line
        ):
            return float(line.rsplit(" ", 1)[1])
    return 0.0


async def run_tests() -> None:
    db = Database(DB_URL, max_size=3)
    await db.connect()
    set_db(db)
    records: list[tuple[dict, str]] = []
    handler_id = logger.add(
        lambda rec, msg: records.append((rec, str(msg))), level="ERROR", enqueue=False
    )
    try:
        engine = MeterEngine(db)
        await engine.ensure_tables()
        await engine.define_meter(
            "api", [DimensionSpec("requests", "counter", "requests", "sum")]
        )

        witness = WitnessHook()
        engine.register_hook(RaisingHook())
        engine.register_hook(witness)

        _tel_metrics.enable()
        before = _failure_count()

        event_id = await engine.record("api", "acct-1", {"requests": 1.0})
        logger.complete()

        print("\n── the event is recorded regardless ──")
        check(
            "record() returns the new event id",
            isinstance(event_id, int) and event_id > 0,
            f"event_id={event_id!r}",
        )
        stored = await db.query_val(
            "SELECT count(*) FROM hyper_meter_events WHERE account_id = $1", "acct-1"
        )
        check("and the row is in the table", stored == 1, f"rows={stored}")

        print("\n── and the failure reaches every reporter ──")
        check(
            "the hook after the failing one still ran",
            witness.seen == [event_id],
            f"seen={witness.seen!r}",
        )
        reported = [msg for _rec, msg in records if "RaisingHook" in msg]
        check(
            "the failure is logged, naming the hook",
            len(reported) == 1,
            f"{len(reported)} matching records of {len(records)}",
        )
        check(
            "the record carries the traceback",
            bool(reported) and _FAILURE_TEXT in reported[0],
            f"record={reported[0] if reported else None!r}",
        )
        check(
            "and the failure is counted",
            _failure_count() == before + 1,
            f"before={before} after={_failure_count()}",
        )
    finally:
        logger.remove(handler_id)
        await db.execute("DELETE FROM hyper_meter_events WHERE account_id = 'acct-1'")
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
