#!/usr/bin/env python3
# hyper-test: unit
"""A deadline sweeper is wired to an application by one rule: ``install(app)``.

What was wrong. Every application that ran a ``DeadlineSweeper`` started it
in a startup hook of its own and registered its readiness check under a name
it chose (HyperPager's "deadline_sweeper"), so the name an operator reads on
``/ready`` was each application's spelling, and an application that forgot
the check served a sweeper nobody probed. The channel layer and job queues
already report under platform names.

What the fix is. ``DeadlineSweeper.install(app)`` starts the sweeper with the
app (which puts it on the shutdown path) and registers its ``is_running`` on
the readiness route as ``DEADLINE_SWEEPER_READINESS`` (``deadline_sweeper``).

What this proves: after ``install`` the app's readiness checks hold
``deadline_sweeper`` bound to that sweeper's ``is_running``; the startup hook
``install`` registered starts the sweeper (and nothing starts it before); the
name is the platform constant.

Measured peak RSS: ~90 MB.
"""

import asyncio
from dataclasses import dataclass

from hyperdjango import HyperApp
from hyperdjango.database import Database
from hyperdjango.deadlines import DEADLINE_SWEEPER_READINESS, DeadlineSweeper
from hyperdjango.testkit import check, finish, run_main


@dataclass(slots=True, weakref_slot=False, eq=False)
class RecordingSweeper(DeadlineSweeper):
    """A sweeper whose start is recorded instead of starting a thread."""

    starts: int = 0

    def start(self) -> None:
        self.starts += 1


def main() -> bool:
    app = HyperApp(title="deadline-sweeper-install")
    # Never connected: the recording sweeper runs no sweep.
    sweeper = RecordingSweeper(Database("postgresql://localhost/unused"))
    hooks_before = len(app._on_startup)
    sweeper.install(app)

    check(
        "the readiness name is the platform's deadline_sweeper",
        DEADLINE_SWEEPER_READINESS == "deadline_sweeper",
    )
    registered = app._health_checks.get(DEADLINE_SWEEPER_READINESS)
    check(
        "install registers the sweeper's is_running as that readiness check",
        registered == sweeper.is_running,
        repr(registered),
    )
    added = app._on_startup[hooks_before:]
    check("install adds one startup hook", len(added) == 1, repr(added))
    check("nothing starts the sweeper before the app starts", sweeper.starts == 0)
    for hook in added:
        asyncio.run(hook())
    check("the startup hook starts the sweeper", sweeper.starts == 1)
    return finish()


if __name__ == "__main__":
    run_main(main)
