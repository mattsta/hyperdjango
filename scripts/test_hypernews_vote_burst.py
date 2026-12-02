"""HyperNews vote-burst detection is the platform rate limiter's, and it is
recorded in the platform's security log.

What was wrong. The rapid-fire check wrote a row to its own UNLOGGED table
(``hn_vote_rate_log``) on every vote and then counted that account's rows in
the last ten seconds — a second rate limiter, hand-built on the database,
beside the platform backend every other per-account limit in the service
already used: two extra queries per vote, a table to sweep, and a limit whose
state lived somewhere no other limiter looks. When it did fire it called
``SecurityLog.log(...)`` on the class — an instance method, so the call raised
``TypeError`` and the vote answered 500 instead of 429 — and the service never
configured a security log at all (ring detection had the same call).

What this proves. ``check_rapid_fire`` admits exactly RAPID_FIRE_THRESHOLD
votes from one account inside the window and refuses the next with 429
"Voting too fast"; the refusal is written to the process's configured
``SecurityLog`` as a ``suspicious_input`` event naming the account; another
account's budget is untouched; and no model declares the old table any more.

# hyper-test: unit
"""

import asyncio
from dataclasses import dataclass, field

from hyperdjango import HTTPException
from hyperdjango.models import _model_registry
from hyperdjango.security import (
    SecurityEvent,
    SecurityLog,
    set_security_log,
)
from hyperdjango.testkit import check, finish, run_main
from services.hypernews.voting import RAPID_FIRE_THRESHOLD, check_rapid_fire

BURSTER = 910001
BYSTANDER = 910002

SecurityParam = str | int | None


@dataclass(slots=True)
class RecordingDatabase:
    """Stands in for the database a SecurityLog writes its rows to."""

    writes: list[tuple[str, tuple[SecurityParam, ...]]] = field(default_factory=list)

    async def execute(self, sql: str, *params: SecurityParam) -> int:
        self.writes.append((sql, params))
        return 1


async def _refusal(uid: int) -> HTTPException | None:
    try:
        await check_rapid_fire(uid)
    except HTTPException as exc:
        return exc
    return None


async def _burst(db: RecordingDatabase) -> list[HTTPException | None]:
    set_security_log(SecurityLog(db))
    try:
        outcomes = [await _refusal(BURSTER) for _ in range(RAPID_FIRE_THRESHOLD + 1)]
        # The write is scheduled on this loop; let it run (a few turns, no clock).
        for _ in range(16):
            if db.writes:
                break
            await asyncio.sleep(0)
        return outcomes
    finally:
        set_security_log(None)


def main() -> bool:
    db = RecordingDatabase()
    outcomes = asyncio.run(_burst(db))
    admitted, refused = outcomes[:-1], outcomes[-1]
    check(
        "the threshold's worth of votes is admitted",
        all(r is None for r in admitted),
        admitted,
    )
    check(
        "the next vote in the window is refused with 429",
        refused is not None and refused.status_code == 429,
        refused,
    )
    check(
        "and says why",
        refused is not None and refused.detail == "Voting too fast",
        refused,
    )
    rows = [params for sql, params in db.writes if "hyper_security_log" in sql]
    check("the refusal is written to the security log", len(rows) == 1, db.writes)
    if rows:
        event, user_id = rows[0][0], rows[0][1]
        check(
            "as a suspicious_input event naming the account",
            event == SecurityEvent.SUSPICIOUS_INPUT.value and user_id == BURSTER,
            rows[0],
        )
    check("another account is unaffected", asyncio.run(_refusal(BYSTANDER)) is None)
    tables = {model._meta.table for model in _model_registry.values()}
    check("no model declares hn_vote_rate_log", "hn_vote_rate_log" not in tables)
    return finish()


if __name__ == "__main__":
    run_main(main)
