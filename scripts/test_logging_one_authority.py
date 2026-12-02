"""Every log line reaches the platform's sinks, whichever logger emitted it.

The platform ships its own logging package, and most modules use it. Eighteen
others log through the stdlib — as does every third-party library an
application imports. ``install_stdlib_intercept`` exists to route the second
into the first, and nothing called it.

So those lines never reached the JSON sink, never carried the trace id the
auto-correlation patcher injects, and never reached file rotation or retention.
An operator who configured the platform logger did not control them and could
not join them to a trace. That is the failure this closes: not a style
difference, but half the process logging somewhere the operator is not looking.

The bridge is installed by the one startup sequence, so every serving path gets
it, and it covers libraries — the larger half, which no per-module change could
have reached.

Run: uv run hyper-test logging_one_authority
"""

# hyper-test: unit

import asyncio
import logging as stdlib_logging

from hyperdjango.app import HyperApp
from hyperdjango.conf import DEFAULTS
from hyperdjango.logging import logger
from hyperdjango.testkit import check, finish, run_main

# The startup sequence refuses an application with no secret outside DEBUG,
# which is correct and is not what this file is testing.
DEFAULTS["SECRET_KEY"] = "logging-one-authority-secret-0123456789"


def _booted() -> HyperApp:
    """An application that has run the one startup sequence."""
    app = HyperApp()
    asyncio.run(app.startup())
    return app


def _settled(records: list[dict], needle: str) -> list[dict]:
    """The captured records matching ``needle``, after the writer has drained.

    Delivery is asynchronous — the core hands records to a background writer —
    so reading the list without waiting races it. ``complete()`` is the
    logger's own "everything queued has been written" barrier, which is what
    makes this deterministic rather than a sleep.
    """
    logger.complete()
    return [r for r in records if needle in str(r)]


def _capture() -> tuple[list[dict], int]:
    """Record what the global platform logger emits, and how to stop.

    The global logger, not an isolated one: the bridge routes stdlib records
    into exactly that, so an isolated core would prove nothing.
    """
    records: list[dict] = []
    handler_id = logger.add(
        lambda rec, msg: records.append(rec), level="DEBUG", enqueue=False
    )
    return records, handler_id


def test_a_stdlib_line_reaches_the_platform_sinks() -> None:
    """The whole point: a getLogger() call is not invisible."""
    _booted()
    records, handler_id = _capture()
    try:
        stdlib_logging.getLogger("hyperdjango.probe.subsystem").warning(
            "a line from a module that uses the stdlib logger"
        )
        messages = _settled(records, "stdlib logger")
    finally:
        logger.remove(handler_id)

    check(
        "a stdlib log line reaches the platform's sinks",
        messages,
        "the line went to the stdlib root handler and nowhere the operator "
        "configured — no JSON, no trace correlation, no rotation",
    )


def test_a_third_party_library_line_is_captured_too() -> None:
    """The half no per-module migration could reach."""
    _booted()
    records, handler_id = _capture()
    try:
        stdlib_logging.getLogger("some_third_party_client").error(
            "a line from a library the application imported"
        )
        messages = _settled(records, "library the application")
    finally:
        logger.remove(handler_id)

    check(
        "a library's log line reaches the platform's sinks",
        messages,
        "every dependency logs somewhere the operator cannot see",
    )


def test_the_bridge_is_idempotent() -> None:
    """Booting twice must not double every line."""
    app = _booted()
    asyncio.run(app.startup())
    records, handler_id = _capture()
    try:
        stdlib_logging.getLogger("hyperdjango.probe.twice").warning("emitted once")
        count = len(_settled(records, "emitted once"))
    finally:
        logger.remove(handler_id)

    check(
        "a line appears once after two boots",
        count == 1,
        f"appeared {count} times — the handler was attached more than once",
    )


def test_the_platform_logger_still_works_directly() -> None:
    """The bridge must not disturb the path most modules already use."""
    _booted()
    records, handler_id = _capture()
    try:
        logger.info("a line from a module using the platform logger")
        direct = _settled(records, "platform logger")
    finally:
        logger.remove(handler_id)

    check("a direct platform line is recorded once", len(direct) == 1, str(direct))


def main() -> bool:
    print("\n── stdlib lines are not invisible ──")
    test_a_stdlib_line_reaches_the_platform_sinks()
    test_a_third_party_library_line_is_captured_too()
    print("\n── and nothing else changed ──")
    test_the_bridge_is_idempotent()
    test_the_platform_logger_still_works_directly()
    return finish()


if __name__ == "__main__":
    run_main(main)
