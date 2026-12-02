#!/usr/bin/env python3
# hyper-test: unit
"""``logger.catch`` decorates with or without parentheses, is a context manager,
and decides what the caller sees.

What was wrong. ``catch`` was a decorator factory with two positional
parameters, ``level`` and ``message``, and nothing else. Three consequences,
all of them silent:

The bare form ``@logger.catch`` — the spelling loguru documents and the one a
reader reaches for first — applied the METHOD to the function, so the decorated
function landed in the ``level`` slot. The result was not an error: it was a
decorator factory returned in place of the function, so the name no longer
referred to anything callable in the way the module meant, and the first thing
that would have been logged carried a function object where a level name goes.
The documentation's answer was to tell readers the parentheses were required.

Every caught exception was swallowed and the call returned ``None``. There was
no ``reraise``, so a decorated function could not both log and fail; no
``default``, so a function returning a list returned ``None`` on failure and
the caller's next line raised somewhere else entirely; no ``exclude``, so a
control-flow exception the caller meant to propagate was eaten; and no
``onerror`` hook.

And it was not a context manager, although the documentation's own heading said
"Works as both a decorator and a context manager" — ``with logger.catch():``
raised ``AttributeError: '__enter__'`` on the line that was supposed to protect
the block.

Why it mattered. A logging decorator that turns every failure into ``None`` is
a decorator that converts a loud failure into a wrong value travelling onward,
which is the failure mode logging exists to prevent.

What this proves. ``@logger.catch``, ``@logger.catch()`` and
``@logger.catch(...)`` all decorate, sync and async; ``with logger.catch(...)``
protects a block; ``reraise=True`` re-raises AFTER logging; ``default`` is what
a swallowed call returns; ``exclude`` lets a type through unlogged; ``onerror``
receives the exception; a narrowed ``exception=`` lets everything else through;
and the record carries the exception with its traceback the way
``logger.exception`` does.

Measured peak RSS: 0.0 MB (below the runner sampler resolution) — one process,
no files, no server, no database.
"""

import asyncio
import contextlib
from collections.abc import Callable

from hyperdjango.logging._core import Core
from hyperdjango.logging._logger import Catcher, Logger
from hyperdjango.logging._record import LogRecord
from hyperdjango.testkit import check, finish, run_main


def _collector() -> tuple[Logger, list[LogRecord]]:
    """A logger with its own Core that keeps every record it emits."""
    core = Core()
    core._rebuild_levels_lookup()
    log = Logger(_core=core)
    records: list[LogRecord] = []
    log.add(
        lambda record, message: records.append(record), level="TRACE", enqueue=False
    )
    return log, records


def check_the_bare_decorator_form_decorates() -> None:
    log, records = _collector()

    @log.catch
    def risky() -> int:
        raise ValueError("boom")

    result = risky()

    check(
        "@logger.catch without parentheses returns the decorated function",
        callable(risky) and not isinstance(risky, Catcher),
        f"risky is {risky!r}",
    )
    check(
        "the bare form catches and logs",
        len(records) == 1,
        f"records were {records!r}",
    )
    check(
        "the bare form logs at the default level, not at the function",
        records[0]["level"].name == "ERROR",
        f"level was {records[0]['level'].name!r}",
    )
    check(
        "the function did not land in the level slot",
        records[0]["message"] == "An error occurred",
        f"message was {records[0]['message']!r}",
    )
    check(
        "the swallowed call returns None by default",
        result is None,
        f"returned {result!r}",
    )


def check_the_called_decorator_forms_decorate() -> None:
    log, records = _collector()

    @log.catch()
    def plain() -> None:
        raise KeyError("k")

    @log.catch(level="CRITICAL", message="Task failed")
    def configured() -> None:
        raise RuntimeError("r")

    plain()
    configured()

    check(
        "@logger.catch() catches",
        len(records) == 2,
        f"records were {records!r}",
    )
    check(
        "level= and message= are honoured",
        (records[1]["level"].name, records[1]["message"])
        == ("CRITICAL", "Task failed"),
        f"record was {records[1]['level'].name!r} / {records[1]['message']!r}",
    )


def check_the_record_carries_the_exception() -> None:
    log, records = _collector()

    @log.catch()
    def risky() -> None:
        raise ValueError("boom")

    risky()
    exception = records[0]["exception"]
    check(
        "the record carries the exception type",
        exception.type is ValueError,
        f"exception was {exception!r}",
    )
    check(
        "the record carries the exception value",
        str(exception.value) == "boom",
        f"value was {exception.value!r}",
    )
    check(
        "the record carries the traceback, as logger.exception does",
        exception.traceback is not None and "ValueError: boom" in str(exception),
        f"rendered as {str(exception)!r}",
    )


def check_reraise_reraises_after_logging() -> None:
    log, records = _collector()

    @log.catch(reraise=True)
    def risky() -> None:
        raise TypeError("t")

    raised: BaseException | None = None
    try:
        risky()
    except TypeError as exc:
        raised = exc

    check(
        "reraise=True lets the exception through",
        isinstance(raised, TypeError) and str(raised) == "t",
        f"raised {raised!r}",
    )
    check(
        "reraise=True still logs it first",
        len(records) == 1 and records[0]["exception"].type is TypeError,
        f"records were {records!r}",
    )


def check_default_is_returned_when_the_exception_is_swallowed() -> None:
    log, records = _collector()

    @log.catch(default=[])
    def listing() -> list[int]:
        raise RuntimeError("no rows")

    @log.catch(default=[])
    def working() -> list[int]:
        return [1, 2]

    check(
        "default= is returned on a swallowed exception",
        listing() == [],
        f"returned {listing()!r}",
    )
    check(
        "default= is not returned when nothing raised",
        working() == [1, 2],
        f"returned {working()!r}",
    )
    check(
        "a successful call logs nothing",
        len(records) == 2,
        f"records were {records!r}",
    )


def check_exclude_lets_a_type_through_unlogged() -> None:
    log, records = _collector()

    @log.catch(exclude=KeyError)
    def risky(kind: type[BaseException]) -> None:
        raise kind("x")

    escaped = False
    try:
        risky(KeyError)
    except KeyError:
        escaped = True

    check(
        "an excluded exception propagates",
        escaped,
        "KeyError was swallowed",
    )
    check(
        "an excluded exception is not logged",
        len(records) == 0,
        f"records were {records!r}",
    )

    risky(ValueError)
    check(
        "a non-excluded exception is still caught and logged",
        len(records) == 1 and records[0]["exception"].type is ValueError,
        f"records were {records!r}",
    )


def check_onerror_receives_the_exception() -> None:
    log, records = _collector()
    seen: list[BaseException] = []

    @log.catch(onerror=seen.append, reraise=True)
    def risky() -> None:
        raise OSError("io")

    with contextlib.suppress(OSError):
        risky()

    check(
        "onerror is handed the exception",
        len(seen) == 1 and isinstance(seen[0], OSError) and str(seen[0]) == "io",
        f"onerror saw {seen!r}",
    )
    check(
        "onerror runs alongside the log, not instead of it",
        len(records) == 1,
        f"records were {records!r}",
    )


def check_a_narrowed_exception_type_lets_everything_else_through() -> None:
    log, records = _collector()

    @log.catch(ValueError)
    def risky(kind: type[BaseException]) -> None:
        raise kind("x")

    escaped = False
    try:
        risky(IndexError)
    except IndexError:
        escaped = True

    check(
        "an exception outside the named type propagates",
        escaped and len(records) == 0,
        f"escaped={escaped} records={records!r}",
    )

    risky(ValueError)
    check(
        "the named type is still caught",
        len(records) == 1,
        f"records were {records!r}",
    )


def check_it_is_a_context_manager() -> None:
    log, records = _collector()

    with log.catch(message="block failed"):
        raise ValueError("inside")

    check(
        "with logger.catch() swallows and logs",
        len(records) == 1 and records[0]["message"] == "block failed",
        f"records were {records!r}",
    )
    check(
        "the block's exception reaches the record",
        records[0]["exception"].type is ValueError,
        f"exception was {records[0]['exception']!r}",
    )

    reached_end = False
    with log.catch():
        reached_end = True
    check(
        "a block that does not raise runs to the end and logs nothing",
        reached_end and len(records) == 1,
        f"reached_end={reached_end} records={records!r}",
    )

    escaped = False
    try:
        with log.catch(reraise=True):
            raise RuntimeError("through")
    except RuntimeError:
        escaped = True
    check(
        "with reraise=True the block's exception propagates after logging",
        escaped and len(records) == 2,
        f"escaped={escaped} records={records!r}",
    )


def check_async_functions_get_the_same_answers() -> None:
    log, records = _collector()

    @log.catch
    async def bare() -> None:
        raise RuntimeError("a")

    @log.catch(level="CRITICAL", message="Task crashed", default="fallback")
    async def configured() -> str:
        raise RuntimeError("b")

    @log.catch(reraise=True)
    async def reraising() -> None:
        raise TypeError("c")

    check(
        "the bare form decorates a coroutine function",
        asyncio.run(bare()) is None and len(records) == 1,
        f"records were {records!r}",
    )
    check(
        "default= is returned from an async call",
        asyncio.run(configured()) == "fallback",
        "async default was not returned",
    )
    check(
        "level= and message= are honoured on an async call",
        (records[1]["level"].name, records[1]["message"])
        == ("CRITICAL", "Task crashed"),
        f"record was {records[1]!r}",
    )

    escaped = False
    try:
        asyncio.run(reraising())
    except TypeError:
        escaped = True
    check(
        "reraise=True propagates out of an async call",
        escaped and len(records) == 3,
        f"escaped={escaped} records={records!r}",
    )


def check_the_record_names_the_call_site() -> None:
    log, records = _collector()

    @log.catch()
    def risky() -> None:
        raise ValueError("boom")

    risky()
    caller = check_the_record_names_the_call_site.__name__
    check(
        "a decorated call is attributed to the frame that called it",
        records[0]["function"] == caller,
        f"attributed to {records[0]['function']!r}",
    )

    with log.catch():
        raise ValueError("block")
    check(
        "a with block is attributed to the frame holding it",
        records[1]["function"] == caller,
        f"attributed to {records[1]['function']!r}",
    )


def _run(step: Callable[[], None]) -> None:
    """Run one group, reporting a raise as a failed check rather than a crash.

    A missing part of this API does not fail an assertion, it raises —
    ``TypeError`` when the bare decorator form is not recognised,
    ``AttributeError`` when the object is not a context manager. Turning that
    into a named failure keeps every remaining group running, so one reverted
    line shows the whole shape of what it broke.
    """
    try:
        step()
    # blind-except: the step's own checks already report what they measured; an
    # exception escaping one is itself the finding, recorded and moved past.
    except BaseException as exc:
        check(f"{step.__name__} runs to the end", False, f"raised {exc!r}")


def main() -> int:
    for step in (
        check_the_bare_decorator_form_decorates,
        check_the_called_decorator_forms_decorate,
        check_the_record_carries_the_exception,
        check_reraise_reraises_after_logging,
        check_default_is_returned_when_the_exception_is_swallowed,
        check_exclude_lets_a_type_through_unlogged,
        check_onerror_receives_the_exception,
        check_a_narrowed_exception_type_lets_everything_else_through,
        check_it_is_a_context_manager,
        check_async_functions_get_the_same_answers,
        check_the_record_names_the_call_site,
    ):
        _run(step)
    return finish()


if __name__ == "__main__":
    run_main(main)
