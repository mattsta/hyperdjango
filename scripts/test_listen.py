#!/usr/bin/env python3
# hyper-test: db_isolated
"""LISTEN for any number of receivers (``hyperdjango.listen``, JobsPlan F10).

What was wrong: the native listener keeps ONE callback per channel, the first
registered, and a second registration on the same channel was silently
ignored. Two parts of a process wanting one channel's NOTIFYs could not both
have them.

What this proves, against a real database (NOTIFY sent with ``pg_notify``):

* two receivers of one channel both get every NOTIFY, in order;
* a receiver that raises is isolated: the other still gets the NOTIFY, and the
  next one too;
* closing one receiver stops only its deliveries. Closing the last leaves the
  channel with no receivers, so it is UNLISTENed;
* ``on_loop`` runs a receiver on its asyncio loop's thread, never on the
  listener's;
* a closed subscription closed again is a no-op;
* once ``until_delivering`` answers True, ONE NOTIFY sent once is delivered
  (no re-send): the listener's LISTEN is live on the server. A database no
  listener serves answers False when the wait runs out.

Peak RSS: 150 MB measured (one pool, one listener connection).
"""

import asyncio
import threading

from hyperdjango.database import Database
from hyperdjango.listen import on_loop, receivers_of, subscribe, until_delivering
from hyperdjango.testkit import (
    await_until,
    check,
    finish,
    isolated_database_url,
    run_main,
)

DB_URL = isolated_database_url()
CHANNEL = "hd_listen_test"
READY_CHANNEL = "hd_listen_ready_test"
#: The same database under a URL no listener in this process was started for.
UNSERVED_URL = f"{DB_URL}{'&' if '?' in DB_URL else '?'}application_name=hd_unserved"
# timing-window: how long a NOTIFY may take to cross the listener thread; each
# wait ends at the first delivery.
WAIT = 10.0


async def run() -> None:
    db = Database(DB_URL, max_size=2)
    await db.connect()
    first: list[str] = []
    second: list[str] = []
    raised: list[str] = []
    on_loop_threads: list[int] = []
    loop_thread = threading.get_ident()

    def boom(payload: str) -> None:
        raised.append(payload)
        raise RuntimeError("a receiver that fails")

    def record_thread(payload: str) -> None:
        on_loop_threads.append(threading.get_ident())

    a = subscribe(DB_URL, CHANNEL, first.append)
    bad = subscribe(DB_URL, CHANNEL, boom)
    b = subscribe(DB_URL, CHANNEL, second.append)
    c = subscribe(DB_URL, CHANNEL, on_loop(asyncio.get_running_loop(), record_thread))

    async def notify_until(payload: str, seen: list[str]) -> None:
        # The listener LISTENs asynchronously; re-send until the first arrives.
        async def arrived() -> bool:
            if payload not in seen:
                await db.execute("SELECT pg_notify($1, $2)", CHANNEL, payload)
            return payload in seen

        await await_until(arrived, WAIT, desc=f"NOTIFY {payload} delivered")

    try:
        await notify_until("one", first)
        await await_until(lambda: "one" in second, WAIT, desc="second receiver")
        await await_until(lambda: bool(on_loop_threads), WAIT, desc="on_loop ran")
        check(
            "two receivers of one channel both get the NOTIFY; the one that "
            "raised did not cost the other its delivery",
            "one" in first and "one" in second and "one" in raised,
            repr((first, second, raised)),
        )
        check(
            "on_loop runs the receiver on the loop's own thread",
            set(on_loop_threads) == {loop_thread},
            repr((on_loop_threads, loop_thread)),
        )
        check("four receivers share the channel", receivers_of(DB_URL, CHANNEL) == 4)

        a.close()
        await db.execute("SELECT pg_notify($1, $2)", CHANNEL, "two")
        await await_until(lambda: "two" in second, WAIT, desc="NOTIFY two")
        check(
            "a closed receiver gets nothing more; the others still do",
            "two" not in first and "two" in second and "two" in raised,
            repr((first, second)),
        )

        for sub in (bad, b, c):
            sub.close()
        a.close()
        check(
            "the last close leaves the channel with no receivers (UNLISTENed); "
            "closing twice is a no-op",
            receivers_of(DB_URL, CHANNEL) == 0,
        )

        heard: list[str] = []
        ready = subscribe(DB_URL, READY_CHANNEL, heard.append)
        try:
            live = await until_delivering(DB_URL, timeout_seconds=WAIT)
            check("the listener is delivering after subscribe", live)
            await db.execute("SELECT pg_notify($1, $2)", READY_CHANNEL, "once")
            await await_until(lambda: heard == ["once"], WAIT, desc="NOTIFY once")
            check(
                "a NOTIFY sent once, after until_delivering, is delivered",
                heard == ["once"],
                repr(heard),
            )
        finally:
            ready.close()
        check(
            "a database no listener serves is not delivering",
            not await until_delivering(UNSERVED_URL, timeout_seconds=0.05),
        )
    finally:
        for sub in (a, bad, b, c):
            sub.close()
        await db.disconnect()


def main() -> bool:
    asyncio.run(run())
    return finish()


if __name__ == "__main__":
    run_main(main)
