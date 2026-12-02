"""Admission against the host's run queue — the CPU half of starting a file.

The runner sizes each lane from memory and caps it at a CPU-derived count, but
neither number looks at what the host is actually running. A lane width is a
count of files, and a file is not one runnable thread: an e2e file is a test
process, a native server with a 24-thread pool and the PostgreSQL backends both
of them open; a db file is a test process and its backends. So a full run on a
ten-core host fills every lane and puts eighty-odd runnable threads on ten
cores (load average 82 was measured under the Debug build). Nothing in the run
fails for a reason of its own at that point — every wait gets eight times
longer, and the ones with a ceiling (a connect budget, a ``hyper setup``
attempt, the file's own timeout) are reached by work that is merely queued.

:class:`LoadAdmission` holds a file back BEFORE it starts while the one-minute
load average is above ``max_load_per_core`` times the usable cores
(``HYPER_TEST_MAX_LOAD_PER_CORE``, default :data:`DEFAULT_MAX_LOAD_PER_CORE`).
It is the brake INSIDE the host's lanes (``testkit.hostlanes``), which are
what divide the host among runners; the load average cannot do that — it lags
by tens of seconds and is the same number for every runner. Its progress is
guaranteed by what it waits on, not by a clock:

* nothing of this run in flight → admitted at once (the load is not this run's
  to wait out, and a run that waits on somebody else's load makes no progress);
* the load average unreadable → admitted at once;
* otherwise the file waits until the load is under the limit or this run's
  files in flight have ended — they are running, so they end. There is no
  ceiling after which a file is started anyway: a hold that gave up after
  sixty seconds started its file into exactly the overload it was holding it
  from, and the DDL-heavy files started that way were the ones killed at their
  setup ceilings.

Held files are released at most one per :data:`RELEASE_SPACING_S` once the
load is under the limit: the average reacts to a new file only over tens of
seconds, so releasing every held file on the first reading under the limit
would recreate the very burst the hold exists to prevent.

The hold happens before the file's clock starts, so a file is never charged
for it against its own timeout.
"""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import Callable
from dataclasses import dataclass

#: Environment override: runnable threads allowed per usable core before new
#: files are held. A decimal; zero or negative disables the hold.
MAX_LOAD_PER_CORE_ENV = "HYPER_TEST_MAX_LOAD_PER_CORE"

#: Three runnable threads per core: well above what a run needs to keep every
#: core busy (a file waiting on PostgreSQL is not runnable), well below the
#: eight-per-core the Debug full run reached with nothing to stop it.
DEFAULT_MAX_LOAD_PER_CORE = 3.0

#: Environment override for the per-core limit of a GENTLE run
#: (``hyper-test --affected`` or ``--gentle``): iteration that leaves the host
#: usable for whatever else it is doing.
GENTLE_MAX_LOAD_PER_CORE_ENV = "HYPER_TEST_GENTLE_MAX_LOAD_PER_CORE"

#: One runnable thread per core: a gentle run adds files only while the host
#: has a core to spare for each, so an editor, a browser and a build beside it
#: stay responsive. The full run's default above is unchanged.
DEFAULT_GENTLE_MAX_LOAD_PER_CORE = 1.0

#: Gap between two readings of the load average while a file is held.
LOAD_POLL_S = 0.5

#: Minimum gap between two releases of held files.
RELEASE_SPACING_S = 1.0


def read_load_average() -> float:
    """The host's one-minute load average; 0.0 when it cannot be read."""
    try:
        return os.getloadavg()[0]
    except OSError:
        return 0.0


def usable_cores() -> int:
    """Cores this process may run on (affinity-aware where the OS says)."""
    return os.process_cpu_count() or os.cpu_count() or 1


def max_load_per_core() -> float:
    """The configured per-core limit; the default when unset or unparseable."""
    # env-boundary: suite-local runner knob, not a framework setting.
    raw = os.environ.get(MAX_LOAD_PER_CORE_ENV, "").strip()
    if not raw:
        return DEFAULT_MAX_LOAD_PER_CORE
    try:
        return float(raw)
    except ValueError:
        return DEFAULT_MAX_LOAD_PER_CORE


def gentle_max_load_per_core() -> float:
    """The per-core limit of a gentle run; its default when unset or
    unparseable."""
    # env-boundary: suite-local runner knob, not a framework setting.
    raw = os.environ.get(GENTLE_MAX_LOAD_PER_CORE_ENV, "").strip()
    if not raw:
        return DEFAULT_GENTLE_MAX_LOAD_PER_CORE
    try:
        return float(raw)
    except ValueError:
        return DEFAULT_GENTLE_MAX_LOAD_PER_CORE


@dataclass(frozen=True, slots=True)
class LoadDecision:
    """Why one file started when it did, as far as the run queue is concerned."""

    admitted: bool
    waited_s: float
    load: float
    limit: float
    reason: str


@dataclass(slots=True)
class LoadAdmission:
    """Holds a file back while the host's run queue is over the limit.

    ``reader``, ``cores`` and ``per_core`` are injectable so the policy is
    exercised without arranging a loaded host; ``clock`` so a hold's length
    is measured without waiting for it.
    """

    reader: Callable[[], float] = read_load_average
    cores: int = 0
    per_core: float | None = None
    poll_s: float = LOAD_POLL_S
    spacing_s: float = RELEASE_SPACING_S
    held_back: int = 0
    total_waited_s: float = 0.0
    longest_wait_s: float = 0.0
    last_release: float = 0.0

    def limit(self) -> float:
        """The load average above which a new file is held; 0.0 = no hold."""
        per_core = self.per_core if self.per_core is not None else max_load_per_core()
        if per_core <= 0.0:
            return 0.0
        return per_core * (self.cores or usable_cores())

    def check(self, *, in_flight: int) -> LoadDecision:
        """Whether a file may start right now, without waiting."""
        limit = self.limit()
        load = self.reader()
        if limit <= 0.0:
            return LoadDecision(True, 0.0, load, limit, "load admission is disabled")
        if in_flight <= 0:
            return LoadDecision(
                True, 0.0, load, limit, "nothing of this run is running"
            )
        if load <= 0.0:
            return LoadDecision(
                True, 0.0, load, limit, "the load average is unreadable"
            )
        if load <= limit:
            return LoadDecision(True, 0.0, load, limit, "the load is under the limit")
        return LoadDecision(False, 0.0, load, limit, "the load is over the limit")

    async def await_capacity(
        self,
        in_flight: Callable[[], int],
        clock: Callable[[], float] = time.monotonic,
    ) -> LoadDecision:
        """Wait until a file may start, and say how long that took.

        Returns an admitted decision once the load is under the limit or
        nothing of this run is in flight — never on a timer.
        """
        started = clock()
        decision = self.check(in_flight=in_flight())
        if decision.admitted:
            return decision
        self.held_back += 1
        while True:
            await asyncio.sleep(self.poll_s)
            now = clock()
            waited = now - started
            decision = self.check(in_flight=in_flight())
            if decision.admitted and now - self.last_release >= self.spacing_s:
                self.total_waited_s += waited
                self.longest_wait_s = max(self.longest_wait_s, waited)
                self.last_release = now
                return LoadDecision(
                    True, waited, decision.load, decision.limit, decision.reason
                )
