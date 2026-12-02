"""An expired database session is reported as expired, not as never existing.

A session store answers a lookup with the data or with None, and the None has
two meanings that matter differently. A session id the store never held is
someone presenting a cookie from nowhere — a stale bookmark, a copied header, a
probe. A session the store DID hold and that has aged out is a user whose day
ended. Only the store can tell them apart; the caller sees one None.

The in-memory store has always drawn that line and recorded SESSION_EXPIRED.
The database store could not: it filtered ``expires_at__gt=now`` inside the
query, so an expired row and a missing row came back as the same empty result
set, and separating them would have meant a second query on every anonymous
request. The result was that a deployment answered "how many sessions expired
today" only while it ran on one process in memory — the production
configuration was the one that could not answer.

It now fetches by key alone and judges expiry in Python. Same single round
trip, and the row it holds says which of the two Nones this is. The expired row
is deleted on the way out, so one stale cookie produces one event rather than
one per request.

This test writes three rows — one live, one expired, one never created — and
asserts what the caller gets AND what the audit log holds afterwards.

Run: uv run hyper-test db_session_expiry_event
"""

# hyper-test: db_isolated

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import timedelta

from hyperdjango._hyperdjango_native import _time_utc_datetime as utc_now

from hyperdjango.auth.db_sessions import (
    DatabaseSessionStore,
    HyperSession,
    ensure_session_tables,
)
from hyperdjango.database import Database, set_db
from hyperdjango.security import SecurityEvent, set_security_log
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()


@dataclass(slots=True)
class RecordedEvent:
    """One audit row, as the store asked for it to be written."""

    event: SecurityEvent
    user_id: int | None
    detail: str


@dataclass(slots=True)
class CapturingSecurityLog:
    """An audit log that keeps its rows in memory instead of a table."""

    rows: list[RecordedEvent] = field(default_factory=list)

    async def log(
        self,
        event: SecurityEvent,
        *,
        user_id: int | None = None,
        ip: str | None = None,
        user_agent: str | None = None,
        path: str | None = None,
        detail: str | None = None,
    ) -> None:
        self.rows.append(
            RecordedEvent(event=event, user_id=user_id, detail=detail or "")
        )

    async def log_from_request(
        self,
        event: SecurityEvent,
        request: object,
        *,
        user_id: int | None = None,
        detail: str | None = None,
    ) -> None:
        await self.log(event, user_id=user_id, detail=detail)


async def _write_session(session_id: str, user_id: int, age_seconds: int) -> None:
    """A session row whose expiry is ``age_seconds`` in the future (or past)."""
    await HyperSession(
        session_id=session_id,
        data={"user_id": user_id, "username": f"user{user_id}"},
        user_id=user_id,
        session_hash="",
        expires_at=utc_now() + timedelta(seconds=age_seconds),
    ).save()


def _expiries(log: CapturingSecurityLog) -> list[RecordedEvent]:
    return [row for row in log.rows if row.event is SecurityEvent.SESSION_EXPIRED]


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    log = CapturingSecurityLog()
    # dynamic-attr: SecurityLog is a concrete class whose real write needs a
    # table; the store only ever calls log_from_request on it.
    set_security_log(log)  # type: ignore[arg-type]
    store = DatabaseSessionStore(max_age=3600)
    try:
        await ensure_session_tables(db=db, drop=True)
        await _write_session("live-one", 11, 3600)
        await _write_session("aged-out", 22, -60)

        print("\n── a live session ──")
        data = await store.get("live-one")
        check(
            "a live session returns its data",
            data is not None and data["user_id"] == 11,
            f"data={data!r}",
        )
        check(
            "and records no expiry",
            _expiries(log) == [],
            f"events={_expiries(log)!r}",
        )

        print("\n── a session id the store never held ──")
        log.rows.clear()
        missing = await store.get("never-existed")
        check("an unknown session id returns nothing", missing is None, f"{missing!r}")
        check(
            "and is not reported as an expiry",
            _expiries(log) == [],
            f"events={_expiries(log)!r}",
        )

        print("\n── a session that aged out ──")
        log.rows.clear()
        expired = await store.get("aged-out")
        check("an expired session returns nothing", expired is None, f"{expired!r}")
        check(
            "the expiry is recorded exactly once",
            len(_expiries(log)) == 1,
            f"events={_expiries(log)!r}",
        )
        check(
            "and it names the user whose session ended",
            bool(_expiries(log)) and _expiries(log)[0].user_id == 22,
            f"events={_expiries(log)!r}",
        )

        print("\n── and the stale cookie stops producing events ──")
        log.rows.clear()
        again = await store.get("aged-out")
        check("the second lookup still returns nothing", again is None, f"{again!r}")
        check(
            "but records no second expiry for the same session",
            _expiries(log) == [],
            f"events={_expiries(log)!r}",
        )
        remaining = await HyperSession.objects.filter(session_id="aged-out").count()
        check("the expired row is gone", remaining == 0, f"rows={remaining}")

        print("\n── the live session is untouched by all of it ──")
        still = await store.get("live-one")
        check(
            "the live session still resolves",
            still is not None and still["user_id"] == 11,
            f"data={still!r}",
        )
    finally:
        set_security_log(None)
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
