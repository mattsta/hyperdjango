#!/usr/bin/env python3
# hyper-test: unit
"""``logger.add()`` refuses a file policy the sink it builds cannot apply.

What was wrong. ``add()`` accepts ``rotation``, ``retention`` and
``compression`` on every call, but consumes them at exactly one site: the
branch that constructs a ``FileSink`` from a path. Every other sink form — a
stream, ``"json"``, a callable, a stdlib handler, a sink instance the caller
built — reached its own branch, which never looked at the three arguments. So
``logger.add(sys.stderr, rotation="10 MB")`` returned a handler id and the
policy was dropped on the floor.

Why it mattered. The three arguments are the ones an operator reaches for to
bound a log's growth on a host. A call that is accepted and does nothing reads
exactly like a call that works: no exception, no warning, a handler id back.
The same silence covers a ``FileSink`` instance passed with a rotation the
caller expects ``add()`` to apply — ``add()`` installs the instance as given
and the policy belongs to the constructor that was never told it.

What this proves. Each of the three arguments is refused, by name, for every
sink form ``add()`` does not build a FileSink for, and the refusal names the
sink form too; a path still accepts all three and the constructed sink carries
them; and a refused call registers nothing — the handler table is as it was.

Measured peak RSS: below the runner sampler resolution; this file builds a few
handlers and one file in a temporary directory.
"""

import contextlib
import io
import logging
import sys
import tempfile
from pathlib import Path

from hyperdjango.logging import ConsoleSink, FileSink, JsonSink, logger
from hyperdjango.logging._core import get_core
from hyperdjango.logging._logger import SinkArgument
from hyperdjango.testkit import check, finish, run_main

#: One entry per sink form ``add()`` does NOT build a FileSink for, with the
#: words the refusal must use for it.
_NON_FILE_SINKS: tuple[tuple[str, SinkArgument, str], ...] = (
    ("stderr", sys.stderr, "console sink"),
    ("stdout", sys.stdout, "console sink"),
    ("none", None, "console sink"),
    ("json-string", "json", "JSON sink"),
    ("stringio", io.StringIO(), "file-like object"),
    (
        "console-instance",
        ConsoleSink(stream=io.StringIO(), colorize=False),
        "ConsoleSink",
    ),
    ("json-instance", JsonSink(stream=io.StringIO()), "JsonSink"),
    ("file-instance", None, "FileSink"),  # filled in by the caller with a path
    ("stdlib", logging.StreamHandler(io.StringIO()), "stdlib handler bridge"),
    ("callable", lambda record, message: None, "callable sink"),
)

_POLICIES: tuple[tuple[str, str | int], ...] = (
    ("rotation", "10 MB"),
    ("retention", 7),
    ("compression", "gz"),
)


def _add_refused(sink: SinkArgument, argument: str, value: str | int) -> str:
    """Call ``add()`` with one policy argument; return the message, or ``""``."""
    kwargs: dict[str, str | int] = {argument: value}
    try:
        handler_id = logger.add(sink, enqueue=False, **kwargs)
    except ValueError as exc:
        return str(exc)
    logger.remove(handler_id)
    return ""


def check_every_non_file_sink_form_refuses_every_policy_argument() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        instance = FileSink(path=str(Path(tmp) / "instance.log"))
        for label, sink, words in _NON_FILE_SINKS:
            target = instance if label == "file-instance" else sink
            for argument, value in _POLICIES:
                message = _add_refused(target, argument, value)
                check(
                    f"add({label}, {argument}=) is refused",
                    message != "",
                    f"accepted and dropped {argument} for {label}",
                )
                check(
                    f"add({label}, {argument}=) names the argument",
                    argument in message,
                    f"message did not name {argument}: {message}",
                )
                check(
                    f"add({label}, {argument}=) names the sink form",
                    words in message,
                    f"message did not name the sink form {words!r}: {message}",
                )
        instance.stop()


def check_several_policies_are_all_named() -> None:
    try:
        logger.add(sys.stderr, rotation="10 MB", compression="gz", enqueue=False)
    except ValueError as exc:
        message = str(exc)
    else:
        message = ""
    check(
        "two policies both named",
        "rotation" in message and "compression" in message,
        message,
    )
    check("the policy not passed is not named", "retention" not in message, message)


def check_a_refused_add_registers_nothing() -> None:
    core = get_core()
    before = set(core.handlers)
    with contextlib.suppress(ValueError):
        logger.add(sys.stderr, rotation="10 MB", enqueue=False)
    check(
        "refused add() leaves the handler table as it was",
        set(core.handlers) == before,
        f"handlers changed: {set(core.handlers) - before}",
    )


def check_a_path_still_takes_all_three() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "app.log"
        handler_id = logger.add(
            str(path),
            rotation="10 MB",
            retention=7,
            compression="gz",
            enqueue=False,
        )
        core = get_core()
        handler = core.handlers[handler_id]
        sink = handler.sink
        check(
            "a path builds a FileSink",
            isinstance(sink, FileSink),
            f"{type(sink).__name__}",
        )
        check(
            "the path sink carries the rotation it was given",
            sink.rotation == "10 MB",
            f"rotation={sink.rotation!r}",
        )
        check(
            "the path sink carries the retention it was given",
            sink.retention == 7,
            f"retention={sink.retention!r}",
        )
        check(
            "the path sink carries the compression it was given",
            sink.compression == "gz",
            f"compression={sink.compression!r}",
        )
        logger.remove(handler_id)


def check_a_path_without_a_policy_is_untouched() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        handler_id = logger.add(str(Path(tmp) / "plain.log"), enqueue=False)
        sink = get_core().handlers[handler_id].sink
        check(
            "a path with no policy rotates on nothing",
            isinstance(sink, FileSink) and sink.rotation is None,
            f"unexpected rotation {sink.rotation!r}",
        )
        logger.remove(handler_id)


def main() -> int:
    check_every_non_file_sink_form_refuses_every_policy_argument()
    check_several_policies_are_all_named()
    check_a_refused_add_registers_nothing()
    check_a_path_still_takes_all_three()
    check_a_path_without_a_policy_is_untouched()
    return finish()


if __name__ == "__main__":
    run_main(main)
