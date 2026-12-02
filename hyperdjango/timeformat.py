"""``format(value, spec)`` for a date or datetime, written natively.

``strftime`` — ``dt.strftime(spec)``, ``format(dt, spec)``, an f-string
``{dt:%Y-%m-%d}`` — builds a time tuple, finds ``time.strftime`` through the
import system and runs libc ``strftime``, per call, on objects every thread
shares: a timestamp rendered that way on twenty-four threads measured 3 % of
the machine's control. A relative day, a date filter, a version stamp on the
``/version`` endpoint are that call once per rendered value.

:func:`strftime_text` hands the value and spec to the native formatter
(``time_ops.strftimeNative``, the one the logging package's time fields use),
which writes an exact ``datetime`` or ``date`` for the numeric directives
``%Y %m %d %H %I %M %S %f %y %j %w``, the names ``%a %A %b %B %p`` and the
offset ``%z`` with no call into the object. The names are the C locale's
English ones — what ``strftime`` writes in a process that never sets
``LC_TIME``; the interpreter sets only ``LC_CTYPE`` at startup, and the
platform localises through its own i18n (``formats``, ``i18n``), never libc's.

Anything the native formatter declines — a subclass, a year outside
1000..9999, another directive (``%Z``, ``%c``, ...), a tzinfo whose
``utcoffset`` raises — is formatted by the object, here and only here, so
every spec answers or refuses exactly as ``format(value, spec)`` does. This
module is that one fallback; request-path modules call it instead of
``strftime`` (``tests/test_no_stdlib_time_formatting_on_request_paths.py``).

Two readings a rendered date needs sit beside it, native for the same reason:
:func:`local_today` (``date.today()`` without libc's zone lock per call) and
:func:`utc_offset_micros` (``dt.utcoffset()`` as an int, a fixed-offset zone
read with nothing written).
"""

from datetime import date, datetime

from hyperdjango._hyperdjango_native import (
    _time_local_today,
    _time_strftime,
    _time_utcoffset_us,
)
from hyperdjango.immortal import immortal

__all__ = ["local_today", "strftime_text", "utc_offset_micros"]

#: The native formatter, PINNED: called once per rendered value, from every
#: thread that renders one.
_native_strftime = immortal(_time_strftime)


def strftime_text(value: date, spec: str) -> str:
    """``format(value, spec)`` — natively where the formatter writes it."""
    text = _native_strftime(value, spec)
    if text is not None:
        return text
    return format(value, spec)


#: The native local date, PINNED: ``date.today()`` from the once-a-second
#: local time the template engine's ``strftime_now`` writes from.
_native_local_today = immortal(_time_local_today)

#: The native UTC offset reader, PINNED.
_native_utcoffset_us = immortal(_time_utcoffset_us)


def local_today() -> date:
    """``date.today()``, without libc's zone lock on every call.

    ``date.today()`` runs ``localtime_r`` per call, which consults the zone
    under a process-wide lock: a relative day rendered on 24 threads read 9 %
    of the machine's control. The native clock keeps each thread's local time
    for the second it last asked about and recomputes when the second rolls, so
    the date turns over at local midnight and follows a zone change
    (``TZ`` + ``time.tzset()``) within one second.
    """
    return _native_local_today()


def utc_offset_micros(value: datetime) -> int | None:
    """``value.utcoffset()`` in microseconds, or None when ``value`` is naive
    or its tzinfo states no offset.

    A ``datetime.timezone`` — the fixed offsets the database driver decodes
    into, one pinned zone per offset shared by every thread — is read from the
    zone with nothing written; ``utcoffset()`` handed every caller a new
    reference to the zone's one timedelta and found the method by a name built
    per call. Any other tzinfo is asked through its method, with its refusals.
    TypeError for anything that is not a datetime.
    """
    return _native_utcoffset_us(value)
