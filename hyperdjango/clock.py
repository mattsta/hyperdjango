"""The platform's wall clock, as a public name.

Every platform module that asks "what instant is it" reads the native UTC
clock, and applications should read the same one: it is the clock a test moves
(``hyperdjango.testkit.clock.shifted_wall_clock``), so code that reads
``datetime.now(UTC)`` instead keeps real time while the rest of the platform
has moved on, and a test that advances past a trial's end sees half the system
still inside it. It is also cheaper than ``datetime.now``: the native clock
builds the datetime through the C API with no zone lookup.

Three spellings of the one reading, so no caller reaches past it:

* :data:`utc_now` — the instant, an aware UTC ``datetime``.
* :func:`unix_time` — the same instant as float seconds since the epoch, where
  a caller stores or compares ``time.time()``-shaped numbers (an OAuth expiry,
  a signed timestamp, a presence stamp).
* :func:`local_now` — the same instant read on the host's local wall clock,
  aware (it carries the host's offset), for the few readings a person sees in
  local time: a file name, a template's "now".

A DURATION is not a wall-clock question: elapsed time is
``time.monotonic()``, which no test moves and the OS never steps.
``tests/test_wall_clock_through_the_platform.py`` refuses every other route to
the wall clock (``datetime.now``, ``datetime.utcnow``, ``time.time``) outside
this module and the bootstrap tools that run before the extension exists.

The native functions themselves are private names of the extension; this
module is the one public route to them.
"""

from __future__ import annotations

from datetime import datetime

from hyperdjango._hyperdjango_native import _time_unix_seconds, _time_utc_datetime
from hyperdjango.immortal import immortal

__all__ = ["local_now", "unix_time", "utc_now"]

#: A timezone-aware UTC ``datetime`` for now, PINNED: read on request paths
#: from every thread.
utc_now = immortal(_time_utc_datetime)

#: Seconds since the epoch on the platform clock -- ``time.time()``'s shape,
#: moved by the test clock like :data:`utc_now` -- PINNED, and one C call: a
#: component handed its clock as a function reference (``LocMemCache(clock=)``,
#: ``FileSink.clock``, the XFetch draw) calls it per operation, as it called
#: ``time.time``.
unix_time = immortal(_time_unix_seconds)


def local_now() -> datetime:
    """The platform clock's instant on the host's local wall clock, aware.

    ``astimezone()`` with no zone reads libc's ``localtime``, the zone
    ``datetime.now()`` reads — but of the platform's instant, so a test that
    moves the clock moves this reading too.
    """
    return _time_utc_datetime().astimezone()
