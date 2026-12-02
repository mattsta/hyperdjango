"""Native log accelerators with source-only fallbacks — the bootstrap boundary.

``hyperdjango.logging`` sits on the import spine of the bootstrap tools: the
build front-end that PRODUCES the native extension (``hyper-build``), the test
runner, and the source-invariant gates that run where no compiled extension
can exist (the CI lint job, sdist builds, a fresh checkout). Those tools must
import cleanly before the extension is built, so this module is the ONE place
that touches the native extension on logging's behalf: it binds the
accelerated helpers when the extension is importable, and semantically
identical Python implementations when it is not — chosen once at import time,
never per call. The rest of the framework's runtime may hard-require the
native extension; logging must not.

Each fallback mirrors its Zig twin in ``zig/src/log_helpers.zig`` and
``zig/src/time_ops.zig`` exactly; a semantic change on either side must land
on both.

The per-thread flag below is the same boundary for a different reason. A
handler's re-entrancy guard is per (thread, handler) and the platform's answer
to that is a native thread flag — ``hyperdjango.threadstate`` over a Zig
``threadlocal`` array — which is not importable before the extension exists.
The source form is the same contract on a thread-id-keyed set: correct, and
slow in a way that matters only where there is no extension to be fast with.
The per-thread object slot a record reads its thread and its writer buffer
from, and ``pin_class``
for the record types every record allocates, cross the same boundary the same
way.
"""

import threading
from dataclasses import dataclass, field

from hyperdjango.logging._threadlog import ThreadLog

try:
    from hyperdjango._hyperdjango_native import _log_basename as log_basename
    from hyperdjango._hyperdjango_native import _log_module_name as log_module_name
    from hyperdjango._hyperdjango_native import _log_timestamp_iso as log_timestamp_iso
    from hyperdjango._hyperdjango_native import _time_strftime as log_format_time
    from hyperdjango._hyperdjango_native import _time_unix_seconds as unix_time
    from hyperdjango._hyperdjango_native import _time_utc_datetime as utc_now
    from hyperdjango._hyperdjango_native import json_dumps_native as json_dumps
except ImportError:
    import json as _json
    from datetime import UTC as _UTC
    from datetime import datetime as _datetime

    def log_basename(path: str) -> str:
        """Substring after the last ``/`` or ``\\`` (whole path when neither
        occurs) — mirrors ``log_helpers.log_basename``."""
        cut = max(path.rfind("/"), path.rfind("\\")) + 1
        return path[cut:]

    def log_format_time(value: _datetime, spec: str) -> str | None:
        """No native formatter: ``None`` sends the caller to
        ``format(value, spec)`` — mirrors ``time_ops.time_strftime`` for
        every value and spec it declines."""
        return None

    def log_module_name(name: str) -> str:
        """Strip from the LAST dot (``foo.bar.py`` → ``foo.bar``; no dot →
        unchanged) — mirrors ``log_helpers.log_module_name``."""
        dot = name.rfind(".")
        return name if dot < 0 else name[:dot]

    def log_timestamp_iso() -> None:
        """No native timestamp available. Returning ``None`` (not bytes)
        routes JsonSink's existing non-bytes branch to the record's own
        ``time.isoformat()``."""
        return None

    def utc_now() -> _datetime:
        """Aware UTC now — mirrors ``time_ops.time_utc_datetime``.

        Identical in value to the native form; it differs only in taking libc's
        process-global calendar mutex, which is why the native one exists. Every
        log record stamps itself, so this is one of the busiest clock reads in a
        serving process.
        """
        return _datetime.now(_UTC)

    def unix_time() -> float:
        """Epoch seconds — mirrors ``time_ops.time_unix_seconds``: the same
        instant :func:`utc_now` reads, as a float."""
        return utc_now().timestamp()

    def json_dumps(obj: object) -> str:
        return _json.dumps(obj, default=str)


@dataclass(slots=True)
class _SourceThreadFlags:
    """The thread-flag contract, in source, for a build with no extension.

    One ``(thread id, index)`` in ``held`` is one thread standing inside one
    flag. A set rather than a per-thread object because there is no per-thread
    object to hang it on here and no reason to want one: this runs in the
    build front-end and the source-invariant gates, single-threaded, a handful
    of records. The native form reaches a ``threadlocal`` array and touches
    nothing shared at all, which is the whole reason it exists.

    ``free`` is what makes a long-lived native-less process — the test runner
    is one — able to add and remove handlers without walking the index space
    off, matching ``threadstate.release_thread_flag``.
    """

    cursor: int = 0
    free: list[int] = field(default_factory=list)
    held: set[tuple[int, int]] = field(default_factory=set)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def allocate(self, name: str) -> int:
        """Bind ``name`` to an index. No ceiling: there is no array to overrun."""
        with self.lock:
            if self.free:
                return self.free.pop()
            index = self.cursor
            self.cursor += 1
            return index

    def release(self, index: int) -> None:
        with self.lock:
            if index in self.free:
                raise ValueError(
                    f"release_thread_flag: index {index} is not allocated. "
                    f"Releasing an index nobody holds would hand it out twice."
                )
            self.free.append(index)

    def enter(self, index: int) -> bool:
        """True when this thread took the flag, False when it already held it."""
        key = (threading.get_ident(), index)
        with self.lock:
            if key in self.held:
                return False
            self.held.add(key)
            return True

    def exit(self, index: int) -> None:
        with self.lock:
            self.held.discard((threading.get_ident(), index))


@dataclass(slots=True)
class _SourceThreadSlots:
    """The thread-slot contract, in source, for a build with no extension.

    One entry per (thread id, slot index). The same reasoning as
    :class:`_SourceThreadFlags`: a bootstrap tool logs a handful of records on
    one thread, and correctness is all this form owes.
    """

    cursor: int = 0
    values: dict[tuple[int, int], ThreadLog] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def allocate(self, name: str) -> int:
        with self.lock:
            index = self.cursor
            self.cursor += 1
            return index

    def get(self, index: int) -> ThreadLog | None:
        return self.values.get((threading.get_ident(), index))

    def set(self, index: int, value: ThreadLog | None) -> None:
        """Bind ``value`` to this thread's slot; ``None`` clears it, as the
        native ``_tls_set`` does."""
        key = (threading.get_ident(), index)
        with self.lock:
            if value is None:
                self.values.pop(key, None)
            else:
                self.values[key] = value


def _pin_nothing(cls: type) -> None:
    """No extension, nothing to pin with: a bootstrap tool has no request path."""


try:
    from hyperdjango._hyperdjango_native import _tls_flag_enter as thread_flag_enter
    from hyperdjango._hyperdjango_native import _tls_flag_exit as thread_flag_exit
    from hyperdjango._hyperdjango_native import _tls_get as thread_slot_get
    from hyperdjango._hyperdjango_native import _tls_set as thread_slot_set
    from hyperdjango.immortal import pin_class
    from hyperdjango.threadstate import release_thread_flag
    from hyperdjango.threadstate import thread_flag as allocate_thread_flag
    from hyperdjango.threadstate import thread_slot as allocate_thread_slot
except ImportError, AttributeError:
    # No usable extension. ImportError: none is built (a fresh checkout, the
    # lint job). AttributeError: one exists but was built from older source
    # and lacks a name hyperdjango.native binds — the state hyper-build is in
    # the moment before it replaces the file, reached here through
    # hyperdjango.threadstate → hyperdjango.immortal → hyperdjango.native.
    _SOURCE_FLAGS = _SourceThreadFlags()
    allocate_thread_flag = _SOURCE_FLAGS.allocate
    release_thread_flag = _SOURCE_FLAGS.release
    thread_flag_enter = _SOURCE_FLAGS.enter
    thread_flag_exit = _SOURCE_FLAGS.exit
    _SOURCE_SLOTS = _SourceThreadSlots()
    allocate_thread_slot = _SOURCE_SLOTS.allocate
    thread_slot_get = _SOURCE_SLOTS.get
    thread_slot_set = _SOURCE_SLOTS.set
    pin_class = _pin_nothing
