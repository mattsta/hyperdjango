"""
Log record attribute types.

All record components are dataclasses with __format__ for use in format templates.
RecordException supports pickling for multiprocessing safety.
"""

import traceback as _traceback
import types
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TypedDict

from hyperdjango.immortal_compat import immortal
from hyperdjango.logging._native_compat import pin_class
from hyperdjango.types import LogExtra

#: ``object.__setattr__``, pinned, for the written constructors below. Every
#: record builds four frozen objects, and a frozen dataclass's GENERATED
#: constructor reaches this function — and each field default — through a
#: closure cell of the wrapper that compiled it: one cell per class, shared by
#: every thread that logs, which does not parallelise however immortal its
#: contents. So these classes declare ``init=False`` and write their own
#: constructor against this module-level pinned name.
_object_setattr = immortal(object.__setattr__)


@dataclass(frozen=True, init=False)
class RecordLevel:
    """Log level in a record. Formats as name by default."""

    name: str
    no: int
    icon: str = ""

    def __init__(self, name: str, no: int, icon: str = "") -> None:
        _object_setattr(self, "name", name)
        _object_setattr(self, "no", no)
        _object_setattr(self, "icon", icon)

    def __str__(self):
        return self.name

    def __format__(self, spec):
        return format(self.name, spec)

    def __eq__(self, other):
        if isinstance(other, RecordLevel):
            return self.no == other.no
        if isinstance(other, str):
            return self.name == other
        if isinstance(other, int):
            return self.no == other
        return NotImplemented

    def __hash__(self):
        return hash(self.no)


@dataclass(frozen=True, init=False)
class RecordFile:
    """Source file info. Formats as basename by default."""

    name: str
    path: str

    def __init__(self, name: str, path: str) -> None:
        _object_setattr(self, "name", name)
        _object_setattr(self, "path", path)

    def __str__(self):
        return self.name

    def __format__(self, spec):
        return format(self.name, spec)


@dataclass(frozen=True, init=False)
class RecordThread:
    """Thread info. Formats as ID by default."""

    id: int
    name: str

    def __init__(self, id: int, name: str) -> None:  # noqa: A002 — the field is named id
        _object_setattr(self, "id", id)
        _object_setattr(self, "name", name)

    def __str__(self):
        return str(self.id)

    def __format__(self, spec):
        return format(self.id, spec)


@dataclass(frozen=True, init=False)
class RecordProcess:
    """Process info. Formats as PID by default."""

    id: int
    name: str

    def __init__(self, id: int, name: str) -> None:  # noqa: A002 — the field is named id
        _object_setattr(self, "id", id)
        _object_setattr(self, "name", name)

    def __str__(self):
        return str(self.id)

    def __format__(self, spec):
        return format(self.id, spec)


@dataclass
class RecordException:
    """Exception info attached to a log record.

    Formats as full traceback string. Supports pickling by stripping
    the traceback object (which is not picklable).
    """

    type: type | None
    value: BaseException | None
    traceback: types.TracebackType | None

    def __str__(self):
        if self.type is None:
            return ""
        return "".join(
            _traceback.format_exception(self.type, self.value, self.traceback)
        )

    def __bool__(self):
        return self.type is not None

    def __reduce__(self):
        # Strip the (unpicklable) traceback object; `type` and `value` are
        # plain attributes and pickle directly. (If `value` itself is an
        # unpicklable exception that surfaces in the pickler, not here.)
        return (RecordException, (self.type, self.value, None))


# Empty singleton for records without exceptions. PINNED: every record that
# carries no exception stores this one object, so every serving thread that
# logs takes a reference on it — an ordinary object here is a reference count
# all of them contend for, once per record.
NO_EXCEPTION = immortal(RecordException(type=None, value=None, traceback=None))

# PINNED, class and MRO: `Logger._log` allocates a RecordFile, a RecordLevel, a
# RecordProcess and a RecordThread for every record, and allocating an
# instance of a heap type takes a reference on the type. Ordinary classes here
# are reference counts every thread that logs shares, several per record. They
# are built once at import and never replaced.
for _record_type in (
    RecordLevel,
    RecordFile,
    RecordThread,
    RecordProcess,
    RecordException,
):
    pin_class(_record_type)


class LogRecord(TypedDict, total=False, closed=True):
    """Typed dict for log records passed through handlers and sinks.

    CLOSED (PEP 728): a record's own keys are exactly these; what a caller
    binds goes under ``extra``, never beside them.
    """

    level: RecordLevel
    file: RecordFile
    function: str
    line: int
    message: str
    module: str
    name: str
    thread: RecordThread
    process: RecordProcess
    time: datetime
    elapsed: timedelta
    exception: RecordException
    extra: LogExtra
    #: Set by ``opt(raw=True)``: the message IS the line, so the handler
    #: emits it as given and applies no format template. Every handler reads
    #: it on every record, which makes it part of what a record is rather
    #: than a key two files happen to agree about.
    _raw: bool
