"""Capture what pyjobby logs, for a test to assert on.

PyJobby logs through the platform logger (``hyperdjango.logging``). The
capture is a synchronous handler (``enqueue=False``): each line is in the
list before the call that logged it returns, on whichever thread logged it,
while the stderr sink stays on the background writer. Neither pytest's
``caplog`` (stdlib logging) nor an in-process command run's ``stderr``
(``testkit.invoke_command``; the platform's stderr sink is bound at import)
sees these lines; this is the one capture
every pyjobby test uses.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from hyperdjango.logging import logger


@contextmanager
def captured_log(level: str = "DEBUG") -> Iterator[list[str]]:
    """The messages logged at or above ``level`` while the block runs, each
    as its message text (with the sink's trailing newline)."""
    lines: list[str] = []
    handler = logger.add(
        lambda _record, message: lines.append(message),
        level=level,
        format="{message}",
        enqueue=False,
    )
    try:
        yield lines
    finally:
        logger.remove(handler)
