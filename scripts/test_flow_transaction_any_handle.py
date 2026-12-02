"""An announcement made inside a transaction waits for it, on whichever handle it is open.

What was wrong: ``transaction_db()`` with no handle named — what a task
enqueue, a channel publish, a signal, a notification and ``defer_effect`` ask
when they do not hold the connection the write went through — looked only at
the process default ``Database``. A transaction opened on any other handle (a
script's own ``Database(url)`` beside the application's, a router-chosen or
per-tenant pool) was invisible to it unless every call passed ``using=`` /
``db=``. So a job enqueued inside ``async with other.transaction():``
was written through the queue's handle in autocommit — a row that stayed when
the transaction rolled back — and a channel message went out to subscribers
before COMMIT and was never taken back by a ROLLBACK.

What the fix is: ``Database.transaction()`` (and ``atomic()``, which is it)
records the handle in a per-flow ``ContextVar`` for the block's life, and
``transaction_db()`` with no handle answers with the innermost one of this
flow's transactions that is still open, then the process default.

What this proves, with the default handle and a second handle on the same
database: a task enqueued inside a transaction on the second handle without
``using=`` is absent after ROLLBACK and a row after COMMIT; a channel message
published inside it is not delivered before COMMIT, is delivered at COMMIT and
is never delivered after ROLLBACK; ``defer_effect`` runs at COMMIT and not on
ROLLBACK; ``transaction_db()`` names the second handle inside its block, the
outer handle again once the inner block is done (also from the inner block's
own commit callbacks), and nothing outside every block.

# hyper-test: db_isolated
"""

import asyncio

from hyperdjango.channels import InMemoryChannelLayer, Message
from hyperdjango.database import Database, defer_effect, set_db, transaction_db
from hyperdjango.jobs import Job, schema
from hyperdjango.jobs.queue import JobQueue
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()
LOOP = asyncio.new_event_loop()


class Rollback(Exception):
    """Raised inside a transaction to roll it back."""


class Deliver(Job):
    """The job; never run here — only its row is under test."""

    def task(self, label: str) -> str:
        return label


async def rows_for(db: Database, job_id: int) -> int:
    return int(await db.query_val("SELECT count(*) FROM jorb WHERE id = $1", job_id))


async def scenario() -> None:
    default = Database(DB_URL, max_size=4)
    await default.connect()
    set_db(default)
    other = Database(DB_URL, max_size=4)
    await other.connect()
    try:
        await schema.install(default)
        queue = JobQueue(default, name="flow-transaction")

        # ── A job enqueue rides the other handle's transaction ──────────
        rolled_back = 0
        try:
            async with other.transaction():
                rolled_back = await queue.enqueue(Deliver, label="rolled back")
                raise Rollback
        except Rollback:
            pass
        check(
            "a job enqueued in a transaction on a non-default handle, without "
            "using=, is absent after ROLLBACK",
            rolled_back != 0 and await rows_for(default, rolled_back) == 0,
            rolled_back,
        )
        async with other.transaction():
            committed = await queue.enqueue(Deliver, label="committed")
        check(
            "and a row after COMMIT",
            await rows_for(default, committed) == 1,
        )
        # A queue built on a handle this process never connected (a script's
        # own Database beside the application's) writes on the open
        # transaction's connection, never through its own handle.
        unopened = JobQueue(Database(DB_URL), name="flow-transaction")
        async with other.transaction():
            through_other = await unopened.enqueue(Deliver, label="unopened")
        check(
            "a queue whose own handle was never connected enqueues on the open "
            "transaction's connection",
            await rows_for(default, through_other) == 1,
        )

        # ── A channel publish waits for the other handle's COMMIT ───────
        channel = InMemoryChannelLayer().channel("flow-transaction")
        seen: list[str] = []

        def on_message(message: Message) -> None:
            seen.append(str(message.data))

        channel.subscribe(on_message)
        try:
            async with other.transaction():
                await channel.publish("dropped")
                raise Rollback
        except Rollback:
            pass
        check("a message published before a ROLLBACK is never delivered", seen == [])
        async with other.transaction():
            await channel.publish("kept")
            before_commit = list(seen)
        check(
            "a message published inside the transaction is not delivered before COMMIT",
            before_commit == [],
            f"{before_commit}",
        )
        check("and is delivered at COMMIT", seen == ["kept"], f"{seen}")

        # ── defer_effect with no handle ─────────────────────────────────
        ran: list[str] = []
        try:
            async with other.atomic():
                await defer_effect(lambda: ran.append("rolled back"))
                raise Rollback
        except Rollback:
            pass
        async with other.atomic():
            await defer_effect(lambda: ran.append("committed"))
            inside = list(ran)
        check(
            "defer_effect waits for the flow's transaction on the other handle",
            inside == [] and ran == ["committed"],
            f"{inside} {ran}",
        )

        # ── Which transaction the flow is in ────────────────────────────
        answers: dict[str, Database | None] = {}

        def from_inner_commit() -> None:
            answers["inner commit callback"] = transaction_db()

        async with default.transaction():
            answers["outer"] = transaction_db()
            async with other.transaction():
                answers["inner"] = transaction_db()
                other.on_commit(from_inner_commit)
            answers["after inner"] = transaction_db()
        answers["outside"] = transaction_db()
        check(
            "transaction_db() names the innermost open handle",
            answers["outer"] is default and answers["inner"] is other,
        )
        check(
            "and the outer one once the inner block is done, also from the "
            "inner block's commit callbacks",
            answers["after inner"] is default
            and answers["inner commit callback"] is default,
        )
        check("and nothing outside every block", answers["outside"] is None)
        check(
            "a handle named explicitly is asked about itself",
            transaction_db(other) is None,
        )
    finally:
        await other.disconnect()
        await default.disconnect()


def main() -> bool:
    LOOP.run_until_complete(scenario())
    return finish()


if __name__ == "__main__":
    run_main(main)
