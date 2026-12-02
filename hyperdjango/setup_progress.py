"""``hyper setup`` writes its progress to a file when it is asked to.

The test harness runs ``hyper setup`` before every end-to-end suite, and has
to tell a setup that is slow from one that has stopped. Elapsed time cannot:
inside a full parallel suite every statement is slower, and a setup of
hyperticket was killed at a 76 s ceiling in the middle of a DDL batch that was
running, not waiting. So when :data:`SETUP_PROGRESS_ENV` names a file, the
command appends one line to it for each step it takes — each phase, and each
statement it sends to the database, written as the statement starts — and the
harness (:mod:`hyperdjango.testkit.dbsetup`) stops the command only when the
file stops growing. The last line is the step it was inside.

With the variable unset nothing is opened, installed or written.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass
from typing import Final

#: The variable naming the progress file. Set by the test harness only.
SETUP_PROGRESS_ENV: Final[str] = "HYPER_SETUP_PROGRESS"

#: Longest line one step writes: enough to name a statement, never its whole
#: text (a DDL batch runs to kilobytes).
MAX_MARK_CHARS: Final[int] = 200


@dataclass(slots=True)
class SetupProgress:
    """The open progress file of one ``hyper setup``."""

    fd: int

    @classmethod
    def from_environment(cls) -> SetupProgress | None:
        """The progress file the harness asked for, or None."""
        # env-boundary: the test harness's contract with the `hyper setup`
        # it runs, not a framework setting.
        path = os.environ.get(SETUP_PROGRESS_ENV, "")
        if not path:
            return None
        return cls(os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600))

    def mark(self, step: str) -> None:
        """Record one step: a single line, appended in one write."""
        text = " ".join(step[: MAX_MARK_CHARS * 2].split())[:MAX_MARK_CHARS]
        os.write(self.fd, f"{text}\n".encode("utf-8", "replace"))

    def statement[P, R](self, execute: Callable[[str, P], R], sql: str, params: P) -> R:
        """An ``execute_wrapper``: mark each statement as it is sent."""
        self.mark(f"sql {sql}")
        return execute(sql, params)
