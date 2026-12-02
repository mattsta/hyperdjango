"""The per-thread state a logging thread keeps in its own native slot.

A record's thread is read off this object, and a record bound for the
background writer is appended to one of its buffers. Both live here, in an
object only its own thread writes, because anything every logging thread
reaches — a shared queue, a shared table of threads — is a serialized section
on the free-threaded build, paid once per record by every thread at once.

This is its own module because the source-only thread-slot fallback in
``_native_compat`` names the type, and ``_core`` — which allocates the slot —
imports ``_native_compat``; the class sits below both.
"""

from __future__ import annotations

import threading
from collections import deque
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from hyperdjango.logging._core import Core
    from hyperdjango.logging._handler import Handler
    from hyperdjango.logging._record import (
        LogRecord,
        RecordFile,
        RecordProcess,
        RecordThread,
    )

#: One record waiting for the writer, in one of two shapes. Unrendered —
#: ``(stamp, record, handlers)``, three members — when the writer was keeping
#: up and renders it itself; rendered and flat —
#: ``(stamp, record, handler, line[, handler, line ...])``, an even length —
#: when the writer was saturated and the logging thread rendered each line.
#: ``stamp`` is the monotonic nanosecond at which the thread appended it.
QueuedRecord = tuple["int | LogRecord | Handler | str | tuple[Handler, ...]", ...]


@dataclass(slots=True, init=False)
class ThreadLog:
    """One thread's Thread object and its record buffers, one per core.

    Built once per thread, the first time that thread logs, and kept in the
    thread's native slot for the life of the thread. ``buffers`` maps a core to
    the deque this thread appends that core's records to; the core holds the
    same deque in its own list, which is how its writer finds it. Only the
    owning thread adds to ``buffers``, and only the owning thread appends to a
    buffer; the writer only takes from the left.

    The constructor is written out (``init=False``): a generated one would
    read the ``buffers`` default factory through a closure cell.
    """

    thread: threading.Thread
    buffers: dict[Core, deque[QueuedRecord]]
    #: True while this thread is inside a drain — the writer's, or its own —
    #: and so possibly inside a sink the drain is calling. Such a thread holds
    #: the drain lock, so it must never wait for a drain: ``complete()`` from
    #: inside a sink returns instead of waiting on itself.
    draining: bool
    #: The record parts this thread's records share while they stay true:
    #: its RecordThread (rebuilt when the thread is renamed), its
    #: RecordProcess (rebuilt when the pid or the process name changes — a
    #: forked child, a renamed process), and a RecordFile with its module name
    #: per source file it logs from. Every record used to allocate all three,
    #: and a record waiting for the writer keeps them alive; built once here,
    #: they are neither per-record allocations nor objects a garbage
    #: collection has to walk per record. Frozen, so sharing them between
    #: records changes nothing a patcher or a sink can see.
    record_thread: RecordThread | None
    record_process: RecordProcess | None
    files: dict[str, tuple[RecordFile, str]]

    def __init__(self, thread: threading.Thread) -> None:
        self.thread = thread
        self.buffers = {}
        self.draining = False
        self.record_thread = None
        self.record_process = None
        self.files = {}
