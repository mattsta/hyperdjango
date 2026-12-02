"""Count the round trips a piece of code makes to PostgreSQL.

Every call into the native driver's statement entry points is one round trip
to the server — a statement, a pipeline, a multi-statement script alike. On
a quiet machine a round trip costs tens of microseconds and nobody counts
them; on a busy host each one waits for the client and the server process to
be scheduled in turn, so a path's wall time there is its round-trip COUNT
times that wait. A count is therefore a condition a test can hold a path to,
where a wall-clock bound would only measure the host.

:func:`watch_wire_calls` replaces the driver entry points the ``Database``
methods and the migration introspection call, for the duration of a
``with`` block, with wrappers that report each call to an observer and then
make it. :class:`WireLog` is the observer most callers want: it keeps every
statement in order.

Test infrastructure only: it rebinds module attributes, so it belongs in a
test or a measurement script, never on a serving path.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from types import ModuleType

import hyperdjango.database as _database
import hyperdjango.migrations as _migrations

#: The driver entry points that each make one round trip, by the module that
#: binds them, with the position of the SQL text in their arguments (-1: the
#: call carries several statements and no single text).
_ENTRY_POINTS: tuple[tuple[ModuleType, str, int], ...] = (
    (_database, "_db_execute", 1),
    (_database, "_db_query", 1),
    (_database, "_db_query_dicts", 1),
    (_database, "_db_query_json", 1),
    (_database, "_db_conn_execute", 1),
    (_database, "_db_exec_many", 1),
    (_database, "_db_pipeline", -1),
    (_migrations, "_db_query", 1),
)

_TX_WORDS = ("BEGIN", "COMMIT", "ROLLBACK", "SAVEPOINT", "RELEASE")


@dataclass(frozen=True, slots=True)
class WireCall:
    """One round trip: its statement text, how long it took, and whether the
    server refused it (the error's first line), or ``""``."""

    sql: str
    seconds: float
    error: str

    @property
    def is_transaction_control(self) -> bool:
        return self.sql.lstrip()[:10].upper().startswith(_TX_WORDS)


@dataclass(slots=True)
class WireLog:
    """Every round trip seen while watching, in order."""

    calls: list[WireCall] = field(default_factory=list)

    def __call__(self, call: WireCall) -> None:
        self.calls.append(call)

    @property
    def count(self) -> int:
        return len(self.calls)

    def clear(self) -> None:
        self.calls.clear()


def _wrap[**P, R](
    fn: Callable[P, R], sql_at: int, observer: Callable[[WireCall], None]
) -> Callable[P, R]:
    def wrapped(*args: P.args, **kwargs: P.kwargs) -> R:
        sql = args[sql_at] if 0 <= sql_at < len(args) else ""
        text = sql if isinstance(sql, str) else ""
        start = time.perf_counter()
        error = ""
        try:
            return fn(*args, **kwargs)
        except RuntimeError as exc:
            error = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
            raise
        finally:
            observer(WireCall(text, time.perf_counter() - start, error))

    return wrapped


@contextmanager
def watch_wire_calls(observer: Callable[[WireCall], None]) -> Iterator[None]:
    """Report every driver round trip made inside the block to ``observer``.

    Nests: an inner block's wrappers call the outer block's, so both
    observers see every call. The bindings are put back on exit, however the
    block ends.
    """
    saved: list[tuple[ModuleType, str, Callable[..., object]]] = []
    try:
        for module, name, sql_at in _ENTRY_POINTS:
            # dynamic-attr: the entry points are module attributes bound by name at import; rebinding them by that name is the only way to route every caller through the counter
            original = getattr(module, name)
            saved.append((module, name, original))
            # dynamic-attr: see above — the same name is rebound to the wrapper
            setattr(module, name, _wrap(original, sql_at, observer))
        yield
    finally:
        for module, name, original in reversed(saved):
            # dynamic-attr: restores the binding replaced above
            setattr(module, name, original)
