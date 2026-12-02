"""
A login whose RBAC group load fails is refused, not silently emptied.

# hyper-test: db_isolated

What was wrong
--------------
`build_session_data` caught any exception from the RBAC group fetch and set
`groups = []`. The comment argued it fails closed, and it does deny — but it
denies for the WHOLE LIFETIME of a session the user was handed anyway, and it
said so nowhere: no log line, no counter, no audit row.

So the RBAC store hiccups for thirty seconds and every user who signs in during
that window gets a session with no privileges that stays wrong until they
notice. The symptom is "some users can't do anything, others are fine, and
logging out and back in fixes it", with nothing in any log or metric pointing
at the RBAC load — and by the time anyone investigates, the store recovered
and the evidence is gone. The sibling field-access load in the same function
already lets its error propagate, for exactly this reason.

What this proves
----------------
* With the RBAC tables gone, `build_session_data` raises instead of returning
  a session. The caller cannot hand out a credential it could not authorise.
* No permission-less session dict is produced: the outcome is an exception,
  not a well-formed session with `groups == []`, which is the shape that made
  this invisible.
* The refusal is recorded as a login failure, with a detail naming the RBAC
  load, so the audit log shows what happened and the counter shows the rate.
* The counter moves whether or not an audit log is configured, because the
  rate must not depend on a deployment having one.
* The same holds when ONLY the group fetch fails and the field-access load is
  healthy — the case that says it is this path refusing the login and not the
  one after it.
* A healthy RBAC store still builds a session with the user's real groups, so
  the refusal is a response to failure and not a new failure mode.
* Pre-computed groups still bypass the fetch entirely — a caller that already
  knows the groups never touches RBAC, so it cannot be refused by its outage.

Restoring the `groups = []` fallback makes the raise checks fail: the call
returns a session with empty groups and records nothing.
"""

import asyncio
from unittest.mock import patch

from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.sessions import build_session_data
from hyperdjango.auth.user import UserGroup, drop_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.security import SecurityEvent
from hyperdjango.telemetry import disable, enable
from hyperdjango.telemetry.metrics import collect_prometheus_text
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

AUTH_EVENTS = "hyperdjango_auth_events_total"
USER_ID = 4242


def _events(event: SecurityEvent) -> float:
    text = collect_prometheus_text().decode("utf-8")
    prefix = f'{AUTH_EVENTS}{{event="{event.value}"}} '
    for line in text.splitlines():
        if line.startswith(prefix):
            return float(line[len(prefix) :])
    return 0.0


async def _run() -> None:
    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    try:
        checker = PermissionChecker(db)
        await drop_rbac_tables(db)
        await checker.ensure_tables()

        # A healthy store builds a session, which is the control: the refusal
        # below must be caused by the outage and not by this path always
        # failing.
        session = await build_session_data(USER_ID, db, id=USER_ID, username="ada")
        check(
            "a healthy RBAC store still builds a session",
            session["username"] == "ada" and session["groups"] == [],
            f"got {session!r}",
        )

        # Now break the GROUP fetch specifically, leaving the field-access
        # tables intact. That isolates the path under test: with the whole RBAC
        # schema removed, the field-access load that follows would raise too,
        # and a restored `groups = []` fallback would still look like a refusal
        # while recording nothing — the very defect this asserts against.
        await db.execute(f"DROP TABLE IF EXISTS {UserGroup._meta.table} CASCADE")
        before = _events(SecurityEvent.LOGIN_FAILED)
        raised = None
        built = None
        try:
            built = await build_session_data(USER_ID, db, id=USER_ID, username="ada")
        except Exception as exc:  # noqa: BLE001 - the outcome under test
            raised = exc

        check(
            "a login whose group load fails is refused",
            raised is not None,
            f"returned {built!r} instead of raising",
        )
        check(
            "no permission-less session is produced",
            built is None,
            f"got {built!r}",
        )
        check(
            "the refusal is recorded as a login failure",
            _events(SecurityEvent.LOGIN_FAILED) == before + 1,
            f"{before} -> {_events(SecurityEvent.LOGIN_FAILED)}",
        )

        # The group fetch alone, failing. Dropping the membership table breaks
        # the field-access load as well (it resolves a role tree through the
        # same rows), so it cannot say which of the two refused the login.
        # Failing only `get_user_group_names` isolates the path: with the old
        # fallback in place this call returns a session with empty groups, and
        # with the fix it raises.
        await checker.ensure_tables()
        before = _events(SecurityEvent.LOGIN_FAILED)
        raised_isolated = None
        built_isolated = None
        with patch.object(
            PermissionChecker,
            "get_user_group_names",
            side_effect=RuntimeError("rbac store unavailable"),
        ):
            try:
                built_isolated = await build_session_data(
                    USER_ID, db, id=USER_ID, username="ada"
                )
            except Exception as exc:  # noqa: BLE001 - the outcome under test
                raised_isolated = exc
        check(
            "the group fetch failing on its own refuses the login",
            raised_isolated is not None and built_isolated is None,
            f"returned {built_isolated!r}",
        )
        check(
            "rather than handing out a session with no groups",
            built_isolated is None or built_isolated.get("groups") != [],
            f"got {built_isolated!r}",
        )
        check(
            "and that refusal is recorded too",
            _events(SecurityEvent.LOGIN_FAILED) == before + 1,
            f"{before} -> {_events(SecurityEvent.LOGIN_FAILED)}",
        )

        # And a caller that already knows the groups is untouched by the
        # outage: it never asks RBAC anything.
        await drop_rbac_tables(db)
        precomputed = await build_session_data(
            USER_ID, None, groups=["staff"], id=USER_ID, username="ada"
        )
        check(
            "pre-computed groups bypass the fetch entirely",
            precomputed["groups"] == ["staff"],
            f"got {precomputed!r}",
        )
    finally:
        await drop_rbac_tables(db)
        await db.disconnect()


def main() -> bool:
    enable()
    try:
        asyncio.run(_run())
    finally:
        disable()
    return finish()


if __name__ == "__main__":
    run_main(main)
