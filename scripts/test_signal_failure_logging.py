"""A failing signal receiver leaves a record that names it and carries its traceback.

``Signal.send_robust`` never raises: a receiver that fails has its exception
captured as its response, and the caller hands the responses to
``log_robust_responses`` to surface every failure loudly. That helper is the
only thing standing between a raising receiver and silence.

It used to take the caller's logger and format ``%``-style, which is the stdlib
convention. The platform logger formats with ``str.format``, so a caller that
passed it got the literal template — ``signal %r receiver %r raised %s`` — with
the receiver, the exception and the traceback all dropped. A metering signal
receiver that raised left no usable record at all. The helper now emits on the
platform logger itself, with its convention, and takes no logger to get wrong.

Assertions are on what reaches a sink: the receiver's name, the exception's
type, and a traceback.

Run: uv run hyper-test signal_failure_logging
"""

# hyper-test: unit

import asyncio

from hyperdjango.logging import logger
from hyperdjango.signals import Signal, log_robust_responses
from hyperdjango.testkit import check, finish, run_main


class _ReceiverFailed(RuntimeError):
    """A distinctive exception type, so the assertion cannot match by accident."""


async def _fine(sender, **kwargs) -> str:
    return "ok"


async def _explodes(sender, **kwargs) -> None:
    raise _ReceiverFailed("the receiver could not handle the event")


def _capture() -> tuple[list[tuple[dict, str]], int]:
    """Record every (record, formatted message) the platform logger emits."""
    seen: list[tuple[dict, str]] = []
    handler_id = logger.add(
        lambda rec, msg: seen.append((rec, msg)), level="ERROR", enqueue=False
    )
    return seen, handler_id


def _drive() -> tuple[int, list[tuple[dict, str]]]:
    """Fire a signal with one good and one failing receiver; return what was logged."""
    signal = Signal("probe_signal")
    signal.connect(_fine)
    signal.connect(_explodes)
    seen, handler_id = _capture()
    try:
        responses = asyncio.run(signal.send_robust(sender=None))
        failures = log_robust_responses(responses, "probe_signal")
        logger.complete()
    finally:
        logger.remove(handler_id)
        signal.disconnect(_fine)
        signal.disconnect(_explodes)
    return failures, seen


def test_the_failure_is_counted_and_the_good_receiver_is_not() -> None:
    failures, _ = _drive()
    check("exactly one receiver failed", failures == 1, f"failures={failures}")


def test_the_record_names_the_receiver_and_the_exception() -> None:
    """The template must be filled, not emitted verbatim."""
    _, seen = _drive()
    messages = [msg for _rec, msg in seen if "probe_signal" in msg]
    check("a record was emitted for the signal", messages, str([m for _, m in seen]))
    text = "\n".join(messages)
    check(
        "the record names the receiver",
        "_explodes" in text,
        f"got: {text[:200]!r} — the template was emitted with its arguments dropped",
    )
    check(
        "and the exception type",
        "_ReceiverFailed" in text,
        f"got: {text[:200]!r}",
    )
    check(
        "and no unfilled format markers survive",
        "%r" not in text and "%s" not in text and "{signal" not in text,
        f"got: {text[:200]!r}",
    )


def test_the_traceback_is_attached() -> None:
    """A name without a traceback is a symptom without a cause."""
    _, seen = _drive()
    joined = "\n".join(msg for _rec, msg in seen)
    has_exc = any(rec.get("exception") is not None for rec, _msg in seen) or (
        "Traceback" in joined and "the receiver could not handle the event" in joined
    )
    check(
        "the failing receiver's traceback reaches the sink",
        has_exc,
        "the exception was named but its traceback was dropped",
    )


def main() -> bool:
    print("\n── a raising receiver is loud ──")
    test_the_failure_is_counted_and_the_good_receiver_is_not()
    test_the_record_names_the_receiver_and_the_exception()
    test_the_traceback_is_attached()
    return finish()


if __name__ == "__main__":
    run_main(main)
