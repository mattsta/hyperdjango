"""Count the database round trips a client call actually makes.

Some defects are invisible by reading and invisible in a pass/fail result: a
waiter that spins at 4 Hz returns exactly the same answer as one that sleeps on
a notification, only slower and at a cost paid by the database rather than by
the test. The only way that shows up is by counting.

Counting is done at the CLIENT boundary, not in the database. `pg_stat_statements`
is an extension that may not be installed, and the database-wide counters are
useless here anyway: a live worker heartbeating and a machine polling its own
mailbox produce far more traffic than the thing under test, so any shared
counter is swamped by noise it cannot separate.

The boundary is the platform's own instrumentation point,
``Database.execute_wrapper``: every statement the client's Database runs for
THIS flow (this task, and any task it starts inside the block) passes through
the counter, whichever verb or transaction issued it -- so there is no list of
forwarded methods to fall out of date. A statement another flow sends on the
same Database (a live worker, the LISTEN dispatcher, a sibling test task) is
not counted, and nothing outside the block is.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field

from hyperdjango.jobs.client import JobClient
from hyperdjango.where import BindValue


@dataclass(slots=True)
class QueryCounter:
    """An ``execute_wrapper`` that counts the statements it lets through and
    keeps their text, so an over-budget assertion can say what was sent."""

    calls: int = 0
    statements: list[str] = field(default_factory=list)

    def __call__[R](
        self,
        execute: Callable[[str, Sequence[BindValue]], R],
        sql: str,
        params: Sequence[BindValue],
    ) -> R:
        self.calls += 1
        self.statements.append(sql)
        return execute(sql, params)


@contextlib.contextmanager
def counted_client(client: JobClient) -> Iterator[QueryCounter]:
    """Count every statement the client's Database runs for this flow while
    the block is open.

        with counted_client(client) as counter:
            await handle.wait_for_state("shipped", timeout=6)
        assert counter.calls < 12, counter.statements
    """
    counter = QueryCounter()
    with client.db.execute_wrapper(counter):
        yield counter
