"""Per-attempt logs: the lines a job logs while an attempt of it runs.

A job logs through the platform logger (``from hyperdjango.logging import
logger``; ``self.log`` on a :class:`~hyperdjango.jobs.pj.Job` is that logger
bound to the job's id and attempt). While an attempt runs, every record logged
inside it -- in the job's task, in a coroutine it awaits, on the job thread a
synchronous task runs on, at ``JOB_ENGINE_LOG_LEVEL`` or above -- is ALSO kept as
that attempt's log, beside wherever the process's own sinks send it:

* the worker binds an :class:`AttemptLog` to the attempt's context (the
  context the task and its job thread run in) before the task starts, and one
  handler on the platform logger, installed once per process
  (:func:`install_capture`, ``enqueue=False`` so it runs on the thread that
  logged, inside that context), appends the record to it;
* the lines are buffered in the worker and written to ``jorb_log`` (job,
  attempt, seq) every ``JOB_ENGINE_LOG_FLUSH_INTERVAL_SECONDS`` and when the
  attempt ends -- a crashed attempt keeps what was written;
* an attempt keeps its newest ``JOB_ENGINE_LOG_MAX_LINES_PER_ATTEMPT`` lines, each
  at most :data:`MAX_LINE_CHARS` characters: past the cap the OLDEST are
  dropped, in the buffer and in the table. ``seq`` is dense from 1, so the
  lines dropped are exactly ``min(seq) - 1`` -- the counted marker every
  reader shows (:class:`AttemptLogPage`), never a row of its own;
* the lines are deleted with the job (the foreign key cascades), and a job
  that never terminates has its lines aged out at the job retention window
  (``monitor.sweep_job_logs``).

Read them with ``hyper jobs jobs logs ID [--attempt N] [--follow]``,
``GET /api/jobs/{id}/logs?attempt=``, the job's page on the front, or
:meth:`~hyperdjango.jobs.admin_api.AdminAPI.get_job_logs`.
"""

from __future__ import annotations

import asyncio
import threading
from collections import deque
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from typing import Final

from hyperdjango.clock import utc_now
from hyperdjango.conf import get_setting
from hyperdjango.database import Database
from hyperdjango.db import DatabaseError
from hyperdjango.logging import LogRecord, get_core, logger

from .metrics import ATTEMPT_LOG_LINES_DROPPED, ATTEMPT_LOG_WRITE_FAILURES

#: The longest line kept, in characters: a record's message with its
#: traceback. A longer one is cut to this and marked (``… [cut: N chars]``).
#: A line is a job's output, which is any length.
MAX_LINE_CHARS: Final = 8192

#: The most attempts one read of a job's logs summarises (newest first): a
#: durable job woken for months has an attempt per wake.
MAX_ATTEMPTS_LISTED: Final = 100

#: The lines one read answers unless the reader asks for another page size
#: (at most ``REQUEST_MAX_LIMIT``, :data:`hyperdjango.limits.PAGE_LIMIT`); a
#: reader continues from a page's ``next_after``.
DEFAULT_LINES_PER_READ: Final = 500


@dataclass(frozen=True, slots=True)
class LogLine:
    """One line of an attempt's log."""

    seq: int
    level: str
    message: str
    logged_at: datetime

    def to_json(self) -> dict[str, str | int]:
        return {
            "seq": self.seq,
            "level": self.level,
            "message": self.message,
            "logged_at": self.logged_at.isoformat(),
        }


def bounded_line(text: str) -> str:
    """``text`` at most :data:`MAX_LINE_CHARS` characters, a cut one saying
    how much was cut."""
    if len(text) <= MAX_LINE_CHARS:
        return text
    marker = f"… [cut: {len(text) - MAX_LINE_CHARS} chars]"
    return text[: MAX_LINE_CHARS - len(marker)] + marker


#: Lines written for one attempt, in one statement. ($1 job, $2 attempt,
#: $3 seqs, $4 levels, $5 messages, $6 instants)
INSERT_LINES_SQL: Final = """
    INSERT INTO jorb_log (job_id, attempt, seq, level, message, logged_at)
    SELECT $1, $2, line.seq, line.level, line.message, line.logged_at
      FROM UNNEST($3::bigint[], $4::text[], $5::text[], $6::timestamptz[])
           AS line(seq, level, message, logged_at)
"""

#: The attempt's lines older than the newest it keeps, by its primary key.
#: ($1 job, $2 attempt, $3 the last seq dropped)
DROP_OLDEST_SQL: Final = """
    DELETE FROM jorb_log WHERE job_id = $1 AND attempt = $2 AND seq <= $3
"""


@dataclass(slots=True, eq=False)
class AttemptLog:
    """One attempt's log, buffered in the worker running it.

    Lines arrive on whatever thread the job logged on (its task's loop, its
    job thread), so the buffer is behind its own lock -- one per attempt,
    never shared between attempts. ``seq`` is assigned as a line arrives,
    dense from 1; the buffer keeps the newest ``max_lines`` of what has not
    been written yet (a deque that drops the oldest), and a write deletes the
    attempt's rows the cap no longer keeps."""

    job_id: int
    attempt: int
    max_lines: int
    _pending: deque[LogLine] = field(init=False)
    _next_seq: int = field(default=1, init=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False)
    #: Serialises the periodic write, the one before the outcome and the
    #: final one.
    _writing: asyncio.Lock = field(default_factory=asyncio.Lock, init=False)

    def __post_init__(self) -> None:
        self._pending = deque(maxlen=self.max_lines)

    def append(self, level: str, message: str, logged_at: datetime) -> None:
        """Keep one line (any thread)."""
        with self._lock:
            seq = self._next_seq
            self._next_seq = seq + 1
            dropping = len(self._pending) == self.max_lines
            self._pending.append(LogLine(seq, level, bounded_line(message), logged_at))
        if dropping:
            ATTEMPT_LOG_LINES_DROPPED.inc()

    def _take(self) -> tuple[list[LogLine], int]:
        with self._lock:
            lines = list(self._pending)
            self._pending.clear()
            return lines, self._next_seq - 1

    async def write(self, database: Database) -> int:
        """Write the buffered lines, and drop the rows past the cap; how many
        were written. A write that raises (the job row is gone, the database
        refused) loses those lines, is counted and logged once -- never the
        attempt's failure. Shielded: a caller cancelled mid-write (the
        worker's writer stopping) never cuts the statement off with the lines
        it took."""
        async with self._writing:
            lines, last_seq = self._take()
            if not lines:
                return 0
            return await asyncio.shield(self._store(database, lines, last_seq))

    async def _store(
        self, database: Database, lines: list[LogLine], last_seq: int
    ) -> int:
        try:
            async with database.transaction():
                await database.execute(
                    INSERT_LINES_SQL,
                    self.job_id,
                    self.attempt,
                    [line.seq for line in lines],
                    [line.level for line in lines],
                    [line.message for line in lines],
                    [line.logged_at for line in lines],
                )
                if last_seq > self.max_lines:
                    await database.execute(
                        DROP_OLDEST_SQL,
                        self.job_id,
                        self.attempt,
                        last_seq - self.max_lines,
                    )
        except DatabaseError as refused:
            ATTEMPT_LOG_WRITE_FAILURES.inc()
            logger.warning(
                "[job {}] attempt {}: {} log line(s) not written: {}",
                self.job_id,
                self.attempt,
                len(lines),
                refused,
            )
            return 0
        return len(lines)

    def note(self, level: str, message: str) -> None:
        """Keep a line the WORKER says about the attempt (how it failed),
        beside what the job logged."""
        self.append(level, message, utc_now())


#: The attempt log of the attempt running in this context: set by the worker
#: in the attempt's context, read by the capturing handler.
_ATTEMPT_LOG: ContextVar[AttemptLog | None] = ContextVar(
    "hyperdjango_jobs_attempt_log", default=None
)


def bind_attempt_log(log: AttemptLog | None) -> None:
    """Make ``log`` the context's attempt log (the worker, inside the
    attempt's context, before the task starts)."""
    _ATTEMPT_LOG.set(log)


def current_attempt_log() -> AttemptLog | None:
    """The attempt log of the attempt running in this context, if any."""
    return _ATTEMPT_LOG.get()


def new_attempt_log(job_id: int, attempt: int) -> AttemptLog:
    """An attempt log for ``job_id``'s attempt ``attempt``, capped at
    ``JOB_ENGINE_LOG_MAX_LINES_PER_ATTEMPT``."""
    return AttemptLog(
        job_id=job_id,
        attempt=attempt,
        max_lines=int(get_setting("JOB_ENGINE_LOG_MAX_LINES_PER_ATTEMPT")),
    )


class AttemptLogSink:
    """The capturing handler's sink: appends the record to the attempt log
    bound to the context that logged it. Its ``write`` is safe from any
    thread (each attempt log has its own lock), so the handler need not
    serialise writers."""

    serializes = True

    def write(self, message: str, record: LogRecord) -> None:
        log = _ATTEMPT_LOG.get()
        if log is not None:
            log.append(record["level"].name, message.rstrip("\n"), record["time"])

    def stop(self) -> None:
        return None


def _in_an_attempt(record: LogRecord) -> bool:
    """The handler's filter: only records logged inside an attempt."""
    return _ATTEMPT_LOG.get() is not None


#: The capturing handler's id on the process's logger, once installed.
_CAPTURE: dict[str, int] = {}
_CAPTURE_LOCK: Final = threading.Lock()


def install_capture() -> int:
    """Install the capturing handler on the platform logger, once per
    process (again if an application's ``logger.remove()`` took it); its
    handler id. Called by a worker as it starts an attempt: a process that
    never runs a job never captures anything."""
    with _CAPTURE_LOCK:
        held = _CAPTURE.get("handler")
        if held is not None and held in get_core().handlers:
            return held
        handler = logger.add(
            AttemptLogSink(),
            level=str(get_setting("JOB_ENGINE_LOG_LEVEL")),
            format="{message}",
            filter=_in_an_attempt,
            colorize=False,
            enqueue=False,
        )
        _CAPTURE["handler"] = handler
        return handler


# =============================================================================
# Reading
# =============================================================================

#: The attempts of a job that have lines, newest first, each with its line
#: count and its first and last seq. ($1 job, $2 at most)
ATTEMPTS_SQL: Final = """
    SELECT attempt, count(*) AS lines, min(seq) AS first_seq, max(seq) AS last_seq
      FROM jorb_log
     WHERE job_id = $1
     GROUP BY attempt
     ORDER BY attempt DESC
     LIMIT $2
"""

#: One attempt's lines after a seq, in order. ($1 job, $2 attempt, $3 after,
#: $4 at most)
LINES_SQL: Final = """
    SELECT seq, level, message, logged_at
      FROM jorb_log
     WHERE job_id = $1 AND attempt = $2 AND seq > $3
     ORDER BY seq
     LIMIT $4
"""


@dataclass(frozen=True, slots=True)
class AttemptSummary:
    """One attempt that logged: how many lines it keeps, and how many earlier
    ones the cap dropped."""

    attempt: int
    lines: int
    dropped: int

    def to_json(self) -> dict[str, int]:
        return {"attempt": self.attempt, "lines": self.lines, "dropped": self.dropped}


@dataclass(frozen=True, slots=True)
class AttemptLogPage:
    """One read of a job's logs, a ledger read from a position: the attempt
    read (None: the job has logged nothing), the attempts that logged (newest
    first), how many of that attempt's earliest lines were dropped, its lines
    past ``after`` under ``entries``, and ``next_after`` -- the seq to read
    from next (the last entry's, or ``after`` itself when nothing new was
    logged), which a follower passes back and never moves backwards."""

    job_id: int
    attempt: int | None
    attempts: tuple[AttemptSummary, ...]
    dropped: int
    entries: tuple[LogLine, ...]
    next_after: int

    def to_json(self) -> dict[str, object]:
        return {
            "job_id": self.job_id,
            "attempt": self.attempt,
            "attempts": [summary.to_json() for summary in self.attempts],
            "dropped": self.dropped,
            "entries": [line.to_json() for line in self.entries],
            "next_after": self.next_after,
        }


async def read_attempt_log(
    database: Database,
    job_id: int,
    *,
    attempt: int | None = None,
    after: int = 0,
    limit: int = DEFAULT_LINES_PER_READ,
) -> AttemptLogPage:
    """``job_id``'s log for ``attempt`` (None: its newest attempt that
    logged), the lines whose seq is past ``after``, at most ``limit``."""
    summaries = tuple(
        AttemptSummary(
            attempt=int(row["attempt"]),
            lines=int(row["lines"]),
            dropped=int(row["first_seq"]) - 1,
        )
        for row in await database.query(ATTEMPTS_SQL, job_id, MAX_ATTEMPTS_LISTED)
    )
    chosen = attempt
    if chosen is None and summaries:
        chosen = summaries[0].attempt
    if chosen is None:
        return AttemptLogPage(job_id, None, summaries, 0, (), after)
    dropped = next((s.dropped for s in summaries if s.attempt == chosen), 0)
    rows = await database.query(LINES_SQL, job_id, chosen, after, limit)
    entries = tuple(
        LogLine(
            seq=int(row["seq"]),
            level=row["level"],
            message=row["message"],
            logged_at=row["logged_at"],
        )
        for row in rows
    )
    return AttemptLogPage(
        job_id=job_id,
        attempt=chosen,
        attempts=summaries,
        dropped=dropped,
        entries=entries,
        next_after=entries[-1].seq if entries else after,
    )


__all__ = [
    "MAX_ATTEMPTS_LISTED",
    "DEFAULT_LINES_PER_READ",
    "MAX_LINE_CHARS",
    "AttemptLog",
    "AttemptLogPage",
    "AttemptLogSink",
    "AttemptSummary",
    "LogLine",
    "bind_attempt_log",
    "bounded_line",
    "current_attempt_log",
    "install_capture",
    "new_attempt_log",
    "read_attempt_log",
]
