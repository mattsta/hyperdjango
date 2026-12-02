"""Time a file spent in watched, progressing work is added to its budget.

The runner gives each file a wall-clock budget (240 s for an e2e file) and stops
it when the budget runs out: the budget is how a HUNG file is told apart. But an
e2e file's longest steps are ``hyper setup`` runs, and those are already watched
by a better detector — :func:`hyperdjango.testkit.hyper_setup` stops one only
when it has made no progress for a whole bound (:mod:`stallwatch`), never for
being slow. The two contradicted each other: a Debug full run held its load at
the runner's admission limit for most of its 38 minutes, and there a setup that
takes 4 s alone took 100 s, its time spread evenly over its 166 statements (no
statement longer than a few seconds, no lock waits — each round trip waiting
its turn for a core). ``e2e_metering_api`` provisions twice; 214 s of progress
the setup watcher had accepted used up the file's budget, and the runner killed
the file while its second server was booting, as if it had hung.

So a watched step reports the time it spent making progress here, and the
runner extends that file's deadline by it. The budget still bounds everything
that is not watched — the file's own checks, a server that never answers — and
a watched step that stalls is stopped by its own bound, so no hang can hide
behind the credit.

The credit accrues WHILE the step progresses (:class:`LiveCredit`), not when it
ends. Crediting an attempt only once it finished left one long attempt
unprotected: a full ReleaseSafe run stopped four marketplace files at their
180 s budget, each inside one ``hyper setup`` that the watcher had accepted as
progressing the whole time and that had simply not ended yet — the credit it
had earned was still waiting for an exit that the budget did not wait for. Time
from the step's start up to the last progress the watcher saw is credited as it
is seen; the silence after the last progress is not (a stall is charged, and
its own bound stops it).

The runner names the file through :data:`BUDGET_CREDIT_ENV`; outside the runner
nothing is written.
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Final

__all__ = [
    "BUDGET_CREDIT_ENV",
    "LIVE_CREDIT_STEP_S",
    "LiveCredit",
    "credit_budget",
    "read_budget_credit",
]

#: The file a watched step appends its seconds to. Set by the runner only.
BUDGET_CREDIT_ENV: Final[str] = "HYPER_TEST_BUDGET_CREDIT"

#: Least progressing time :class:`LiveCredit` gathers before it writes a line.
#: The runner re-reads the credit once a second, so crediting more often than
#: that only writes more lines; a setup reports about a thousand steps.
LIVE_CREDIT_STEP_S: Final[float] = 1.0


def credit_budget(seconds: float) -> None:
    """Add ``seconds`` of watched, progressing work to the calling file's budget.

    One line, appended in one write, so steps running on several threads of one
    file never interleave. A no-op outside the runner.
    """
    # env-boundary: the runner's contract with the file it runs, not a setting.
    path = os.environ.get(BUDGET_CREDIT_ENV, "")
    if not path or seconds <= 0:
        return
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, f"{seconds:.3f}\n".encode("ascii"))
    finally:
        os.close(fd)


@dataclass(slots=True)
class LiveCredit:
    """One watched step's credit, written as its progress is seen.

    ``credited_until`` is the instant (``time.monotonic``) up to which the
    step's time has been credited; it starts at the step's start. Each
    :meth:`progressed` at ``now`` — a progress line the watcher just read —
    makes ``[credited_until, now]`` progressing time, and once at least
    ``step_s`` of it has gathered it is credited in one line. :meth:`finished`
    credits the remainder of a step that ended without a stall; a step that
    stalled is never finished, so the quiet interval that ended it is charged.
    """

    credited_until: float
    step_s: float = LIVE_CREDIT_STEP_S
    credited_s: float = 0.0
    #: The latest progress seen and not yet credited.
    seen_until: float = 0.0

    def progressed(self, now: float) -> None:
        """The watcher saw progress at ``now``."""
        self.seen_until = max(self.seen_until, now)
        if self.seen_until - self.credited_until >= self.step_s:
            self._credit_to(self.seen_until)

    def finished(self, now: float) -> None:
        """The step ended at ``now`` without a stall: everything is credited."""
        self._credit_to(now)

    def stalled(self) -> None:
        """The step stalled: credit the progress seen, not the silence after."""
        self._credit_to(self.seen_until)

    def _credit_to(self, until: float) -> None:
        seconds = until - self.credited_until
        if seconds <= 0:
            return
        credit_budget(seconds)
        self.credited_s += seconds
        self.credited_until = until


def read_budget_credit(path: Path) -> float:
    """The seconds credited so far; a line that does not parse credits nothing."""
    try:
        text = path.read_text(encoding="ascii", errors="replace")
    except FileNotFoundError:
        return 0.0
    total = 0.0
    for line in text.splitlines():
        try:
            value = float(line)
        except ValueError:
            continue
        if value > 0 and math.isfinite(value):
            total += value
    return total
