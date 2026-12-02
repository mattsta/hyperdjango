"""``logger.add(..., enqueue=)`` is each handler's own delivery mode.

``enqueue`` was documented per handler, but the dispatch was global: once any
handler had started the background writer (the default stderr sink does),
every record went through the writer's buffers, so a handler added with
``enqueue=False`` was not synchronous, and a test reading its capture list
straight after logging read it empty. What this file holds:

- with a queued handler running the writer, a handler added with
  ``enqueue=False`` has every record before the logging call returns, on the
  thread that logged it, from many threads at once;
- the queued handler still gets every record, after ``complete()``, and
  neither handler's order is disturbed (each thread's records arrive in the
  order it logged them);
- a level or filter on the synchronous handler still applies;
- removing the synchronous handler stops its delivery, and a core holding
  only synchronous handlers never starts a writer.

Peak RSS: under 100 MB.

Run: uv run hyper-test logger_handler_enqueue
"""

# hyper-test: unit

from __future__ import annotations

import threading

from hyperdjango.logging import Logger
from hyperdjango.logging._core import Core
from hyperdjango.testkit import check, finish, run_main

THREADS = 8
PER_THREAD = 200


def _fresh() -> Logger:
    core = Core()
    core._rebuild_levels_lookup()
    return Logger(_core=core)


def check_synchronous_beside_queued() -> None:
    log = _fresh()
    queued: list[str] = []
    # Each thread's records as the synchronous sink saw them, keyed by the
    # thread the sink ran on.
    direct: dict[int, list[str]] = {}
    log.add(lambda rec, msg: queued.append(rec["message"]), level="DEBUG")
    log.add(
        lambda rec, msg: direct.setdefault(threading.get_ident(), []).append(
            rec["message"]
        ),
        level="DEBUG",
        enqueue=False,
    )
    check(
        "the queued handler runs the writer",
        log._core.writer_started,
        "no writer",
    )
    late: list[str] = []

    def worker(n: int) -> None:
        me = threading.get_ident()
        for i in range(PER_THREAD):
            message = f"t{n}-{i}"
            log.info(message)
            # Read straight after the call returns: the synchronous sink ran
            # on this thread, so the last record it saw here is this one.
            mine = direct.get(me)
            if not mine or mine[-1] != message:
                late.append(message)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(THREADS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    total = sum(len(v) for v in direct.values())
    check(
        "enqueue=False has every record before the call returns, on its thread",
        not late and total == THREADS * PER_THREAD,
        f"late {late[:5]}, {total} delivered",
    )
    log.complete()
    check(
        "the queued handler gets every record after complete()",
        len(queued) == THREADS * PER_THREAD,
        f"{len(queued)}",
    )
    for name, seen in (
        ("queued", queued),
        ("direct", [m for v in direct.values() for m in v]),
    ):
        orders = {}
        for message in seen:
            thread, index = message[1:].split("-")
            orders.setdefault(thread, []).append(int(index))
        check(
            f"the {name} handler keeps each thread's order",
            all(v == sorted(v) for v in orders.values()),
            "out of order",
        )
    log.shutdown()


def check_level_filter_and_remove() -> None:
    log = _fresh()
    log.add(lambda rec, msg: None, level="DEBUG")
    seen: list[str] = []
    hid = log.add(
        lambda rec, msg: seen.append(rec["message"]),
        level="WARNING",
        filter=lambda rec: "skip" not in rec["message"],
        enqueue=False,
    )
    log.info("below")
    log.warning("kept")
    log.warning("skip me")
    check(
        "a synchronous handler's level and filter still apply",
        seen == ["kept"],
        f"{seen!r}",
    )
    log.remove(hid)
    log.warning("after removal")
    check("a removed synchronous handler gets nothing", seen == ["kept"], f"{seen!r}")
    log.shutdown()


def check_direct_only_core() -> None:
    log = _fresh()
    seen: list[str] = []
    log.add(lambda rec, msg: seen.append(rec["message"]), enqueue=False)
    log.info("one")
    check(
        "a core with only synchronous handlers starts no writer",
        not log._core.writer_started and seen == ["one"],
        f"{log._core.writer_started} {seen!r}",
    )


def main() -> bool:
    check_synchronous_beside_queued()
    check_level_filter_and_remove()
    check_direct_only_core()
    return finish()


if __name__ == "__main__":
    run_main(main)
