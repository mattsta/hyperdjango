"""Claiming through the worker's own statement, for contention tests."""

from __future__ import annotations

from typing import Any

from hyperdjango.database import Database
from hyperdjango.jobs.pj import STMTS
from hyperdjango.locks import advisory_key_sql

#: The advisory key jorb_claim() serialises a queue on, computed in the
#: calling session's schema. Built from the platform's key (hyperdjango.locks)
#: here, not read from the schema's function: a test that computed it by
#: calling the schema's own code could not notice the schema locking the
#: wrong thing.
CLAIM_LOCK_KEY = "SELECT " + advisory_key_sql("'jorb_claim:' || $1::text")

#: The worker host a test claim records (``jorb.worker_host``).
CLAIM_HOST = "test-claimer"


async def claim_once(
    conn: Database,
    queue: str,
    *,
    pid: int = 4242,
    worker_id: int | None = None,
    app_version: str | None = None,
) -> dict[str, Any] | None:
    """Claim one job on ``queue`` through the REAL claim statement the worker
    uses (bumping run_epoch and attempts); ``None`` when nothing was
    claimable.

    ``pid`` is what the claim records as ``worker_pid`` -- how racing
    claimers in one process tell themselves apart. ``worker_id`` is the
    ``jorb_worker`` row recorded as ``worker_id`` (none by default).
    """
    return await conn.query_one(
        STMTS["claim"],
        pid,
        CLAIM_HOST,
        queue,
        ["test"],
        1000,
        worker_id,
        app_version,
    )
