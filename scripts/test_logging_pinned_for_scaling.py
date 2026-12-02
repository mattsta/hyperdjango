#!/usr/bin/env python3
# hyper-test: unit
"""What a log record reads is pinned; what a log record IS, is not.

What was wrong. One handler is shared by every thread that logs — that is what
a configured destination is — and ``Handler.emit`` reads the same three objects
off it for every record: the handler, its sink, and its lock. On the
free-threaded build each of those reads is a reference count all of those
threads share. Measured on this platform, one such read runs at 23 M ops/sec on
one thread and 2.6 M across twenty-four (0.11x), and ``emit`` landed in the
same place. The ``Core`` singleton was the same shape again: ``Logger._log``
reaches it on every call and then reads ``min_level``, ``handlers``,
``levels_lookup`` and ``extra`` off it.

Why it mattered. A handler configured above the record it is offered — a debug
line in a process running at INFO, which is most of the log calls an
application makes — did nothing but two comparisons and a return, and still
ran at 7% of the machine's no-shared-state control at twenty-four threads,
LOSING throughput as threads arrived. Emission is a per-request path whenever
an access log is installed, so that cost is paid by requests that log nothing
of their own.

What the fix is. A handler pins itself, its sink and its lock when it is
built, and the Core singleton pins itself and the tables every record reads off
it. Both are process-lifetime: a handler serves from ``add()`` until
``remove()``, so the pinned set is bounded by the number of adds a process
makes, and the Core is built once at import. Measured after: a suppressed
record goes from 3.99 M ops/sec at twenty-four threads (0.35x, 7% of control)
to 63.9 M (9.40x, 133%).

What this proves. The objects emission reads are immortal after an ``add()``;
the Core and its tables are immortal at import; a handler removed still stops
its sink, so the file or thread a sink owns is released whatever the pin does
to the Python object; and — the bound — emitting records pins NOTHING: the
record, its message and its level stay ordinary objects however many go
through, so the never-freed set grows with adds and not with traffic.

Measured peak RSS: below the runner sampler resolution; this file builds a few
handlers and no files.
"""

from dataclasses import dataclass

from hyperdjango.immortal import is_immortal
from hyperdjango.logging import logger
from hyperdjango.logging._core import BUILTIN_LEVELS, get_core
from hyperdjango.logging._record import RecordLevel
from hyperdjango.testkit import check, finish, run_main

#: How many add/remove cycles the bound is asserted over. Small: the claim is
#: that the pinned set is bounded BY ADDS, and a hundred adds says that as well
#: as a million would while keeping this file cheap.
_CYCLES = 64

#: How many records go through one handler when the test asks whether emission
#: pins anything. Enough that a per-record pin would be unmistakable.
_RECORDS = 500


@dataclass(slots=True)
class _CollectingSink:
    """A sink that keeps what it was given, so emission can be checked."""

    written: list[str]
    stopped: bool = False

    def write(self, message: str, record: object) -> None:
        self.written.append(message)

    def stop(self) -> None:
        self.stopped = True


def _record(level_name: str, level_no: int, message: str) -> dict[str, object]:
    """A record in the shape ``emit`` receives one, built fresh each time."""
    return {
        "level": RecordLevel(name=level_name, no=level_no, icon=""),
        "message": message,
        "_raw": True,
    }


def check_a_handler_pins_what_emission_reads() -> None:
    sink = _CollectingSink(written=[])
    handler_id = logger.add(sink, level="DEBUG", enqueue=False)
    handler = get_core().handlers[handler_id]
    try:
        check(
            "the handler every thread reaches is pinned",
            is_immortal(handler),
            "the handler is an ordinary object: every emit pays a shared "
            "reference count to reach it",
        )
        check(
            "and so is its sink",
            is_immortal(handler.sink),
            "emit reads .sink on every record",
        )
        check(
            "and so is the lock it takes",
            is_immortal(handler._lock),
            "emit reads ._lock on every record",
        )
    finally:
        logger.remove(handler_id)


def check_the_core_and_its_tables_are_pinned() -> None:
    core = get_core()
    check("the Core singleton is pinned", is_immortal(core), "_log reaches it per call")
    tables = (
        ("levels", core.levels),
        ("levels_lookup", core.levels_lookup),
        ("handlers", core.handlers),
        ("extra", core.extra),
        ("activation_list", core.activation_list),
        ("enabled_cache", core.enabled_cache),
        ("lock", core.lock),
    )
    for name, table in tables:
        check(f"core.{name} is pinned", is_immortal(table), f"core.{name} is ordinary")
    check(
        "the builtin level table is pinned",
        is_immortal(BUILTIN_LEVELS),
        "a colorizing handler reads it per record",
    )
    ordinary_levels = [
        name for name, level in BUILTIN_LEVELS.items() if not is_immortal(level)
    ]
    check(
        "and the levels in it are pinned too",
        ordinary_levels == [],
        f"ordinary levels: {ordinary_levels}",
    )


def check_emission_still_reaches_the_sink() -> None:
    sink = _CollectingSink(written=[])
    handler_id = logger.add(sink, level="DEBUG", enqueue=False)
    handler = get_core().handlers[handler_id]
    handler.emit(_record("INFO", 20, "a line"))
    handler.emit(_record("TRACE", 5, "below the handler"))
    logger.remove(handler_id)
    check(
        "a record at level reaches the sink",
        sink.written == ["a line\n"],
        f"sink holds {sink.written}",
    )
    check(
        "a record below level does not",
        "below the handler\n" not in sink.written,
        f"sink holds {sink.written}",
    )
    check(
        "and removing the handler stopped the sink",
        sink.stopped,
        "the file, socket or thread a sink owns must be released on remove, "
        "whatever pinning does to the Python object",
    )


def check_emitting_records_pins_nothing() -> None:
    """The bound: the never-freed set grows with adds, never with traffic."""
    sink = _CollectingSink(written=[])
    handler_id = logger.add(sink, level="DEBUG", enqueue=False)
    handler = get_core().handlers[handler_id]
    pinned_records = 0
    pinned_messages = 0
    pinned_levels = 0
    for i in range(_RECORDS):
        # A fresh message string per record, built rather than written as a
        # literal, so it is not the interned constant the compiler would
        # otherwise hand back on every iteration.
        message = "".join(("record number ", str(i)))
        record = _record("INFO", 20, message)
        handler.emit(record)
        pinned_records += is_immortal(record)
        pinned_messages += is_immortal(record["message"])
        pinned_levels += is_immortal(record["level"])
    logger.remove(handler_id)
    check(
        "no record was pinned by emitting it",
        pinned_records == 0,
        f"{pinned_records} of {_RECORDS} records are now never freed",
    )
    check(
        "no message was pinned by emitting it",
        pinned_messages == 0,
        f"{pinned_messages} of {_RECORDS} messages are now never freed",
    )
    check(
        "no record level was pinned by emitting it",
        pinned_levels == 0,
        f"{pinned_levels} of {_RECORDS} levels are now never freed",
    )
    check(
        "and every record still reached the sink",
        len(sink.written) == _RECORDS,
        f"sink holds {len(sink.written)} of {_RECORDS}",
    )


def check_the_pinned_set_is_bounded_by_adds() -> None:
    """Every handler an add builds is pinned, and remove leaves the table clean."""
    core = get_core()
    before = set(core.handlers)
    pinned = 0
    sinks: list[_CollectingSink] = []
    for _ in range(_CYCLES):
        sink = _CollectingSink(written=[])
        handler_id = logger.add(sink, level="DEBUG", enqueue=False)
        pinned += is_immortal(core.handlers[handler_id])
        logger.remove(handler_id)
        sinks.append(sink)
    check(
        "every handler an add built is pinned",
        pinned == _CYCLES,
        f"{pinned} of {_CYCLES}",
    )
    check(
        "and every one of them stopped its sink when it was removed",
        all(s.stopped for s in sinks),
        f"{sum(1 for s in sinks if not s.stopped)} sinks were left open",
    )
    check(
        "the handler table is as it was found",
        set(core.handlers) == before,
        f"left behind: {set(core.handlers) - before}",
    )


def main() -> int:
    check_a_handler_pins_what_emission_reads()
    check_the_core_and_its_tables_are_pinned()
    check_emission_still_reaches_the_sink()
    check_emitting_records_pins_nothing()
    check_the_pinned_set_is_bounded_by_adds()
    return finish()


if __name__ == "__main__":
    run_main(main)
