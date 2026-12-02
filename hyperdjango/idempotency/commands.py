"""``hyper idempotency status|purge`` -- the Idempotency-Key store's housekeeping.

Registered by importing this module (``hyperdjango.commands.
PLATFORM_COMMAND_GROUPS`` names it for the ``idempotency`` group). An
expired row is already invisible to every claim, so purging is housekeeping,
run from cron or a scheduled job at whatever cadence keeps the table small;
it deletes, so it asks first (``-y/--yes`` answers for a script).
"""

import asyncio

from hyperdjango.cliflags import confirm_destructive
from hyperdjango.commands import (
    DatabaseOption,
    JsonFlag,
    YesFlag,
    command,
    command_group,
    echo,
)
from hyperdjango.conf import resolve_database_url
from hyperdjango.logging import logger
lazy from hyperdjango.idempotency.database import run_idempotency_command

#: The group's first word: ``hyper idempotency <verb>``.
GROUP = "idempotency"

# Its help is PLATFORM_COMMAND_GROUPS["idempotency"]'s, the one `hyper --help` shows.
command_group(GROUP)


def _database_url(database: str | None) -> str:
    """``--database``, else ``DATABASE_URL``; neither ends the run, exit 1."""
    url = database or resolve_database_url()
    if not url:
        logger.error("No database URL. Pass --database or set DATABASE_URL.")
        raise SystemExit(1)
    return url


@command(name=f"{GROUP} status")
def idempotency_status(
    database: DatabaseOption = None, as_json: JsonFlag = False
) -> int:
    """Rows held, how many expired, how many still in flight"""
    return asyncio.run(
        run_idempotency_command("status", _database_url(database), as_json)
    )


@command(name=f"{GROUP} purge", destructive=True)
def idempotency_purge(
    database: DatabaseOption = None,
    as_json: JsonFlag = False,
    yes: YesFlag = False,
) -> int:
    """Delete the expired rows"""
    url = _database_url(database)
    if not confirm_destructive("Delete the expired Idempotency-Key rows?", yes=yes):
        echo("Cancelled")
        return 0
    return asyncio.run(run_idempotency_command("purge", url, as_json))
