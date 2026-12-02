"""What the parallel test lane costs in memory, and what it is allowed to cost.

The runner sizes its lanes by CPU: so many unit files at once, so many database
files, so many end-to-end files, all derived from ``os.cpu_count()``. Nothing in
that calculation knows what a file WEIGHS. An e2e file starts a native server
with a 24-thread pool, a PostgreSQL connection pool, a template cache and a
static cache; a dozen of those plus the runner plus a sibling checkout doing the
same thing is a workload measured in gigabytes, arrived at by a scheduler that
only ever counted cores. A machine short of memory does not fail the way a
machine short of CPU does — it swaps, then it kills, and what the kernel reaps
is whichever process happens to be resident and large, which on a developer box
running this suite is as likely to be the database as a test.

So the lane is admitted against memory too, and the run reports what it used.

Two measurements make that possible, and both come from the kernel with no
third-party dependency:

- :func:`read_host_memory` — how much the host has and how much of it is
  reclaimable right now (``vm_stat``'s free, inactive, speculative and
  purgeable pages on macOS; ``MemAvailable`` on Linux, which is the kernel's
  own estimate of the same thing).
- :class:`RssSampler` — the peak resident footprint of each test file, counted
  over the file's whole process subtree, because the memory an e2e file costs
  is mostly in the server it spawned rather than in the Python process the
  runner started. One ``ps`` per tick covers every tracked file at once.

:class:`MemoryAdmission` turns the two into a decision. Its threshold is the
suite's own measurements rather than a number written down once: twice the
median peak observed so far, floored at :data:`FLOOR_MIN_FREE_MB`, so a run of
light files admits freely and a run of heavy ones keeps a heavy file's worth of
headroom in front of the next start. ``HYPER_TEST_MIN_FREE_MB`` overrides it.
Nothing is ever refused outright: a file waits, and is admitted anyway once the
wait budget is spent, because a runner that deadlocks waiting for memory to
appear is worse than one that oversubscribes it. A file is also admitted
immediately whenever nothing else is running, since there is then nothing left
to wait for.

Admission decides whether a file STARTS. It has nothing to say about one that
has already started and is still growing, and a file that grows without bound
takes the host with it: a single fuzz file was observed holding twenty
gigabytes, at which point the machine is swapping and the kernel is picking
something to kill — as likely the database as the test. So the sampler that
records each file's peak also enforces a ceiling on it: :data:`MAX_RSS_ENV`
(default :data:`DEFAULT_MAX_RSS_MB`, never below :data:`MIN_MAX_RSS_MB`), which
a file may raise for itself with a ``hyper-test-max-rss-mb`` marker, capped at
half the host's memory because a test wanting more than that has stopped being
a test. :meth:`RssSampler.sample` reports the breach; the runner kills the
file's process group and counts the file as failed.
"""

# hyper-test-scans: scratch

from __future__ import annotations

import asyncio
import os
import pathlib
import re
import resource
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from statistics import median

from hyperdjango.digits import ascii_digits

#: Never require less headroom than this, whatever the observed peaks say.
FLOOR_MIN_FREE_MB = 1024

#: Headroom is this multiple of the median observed per-file peak.
HEADROOM_MULTIPLE = 2.0

#: Override for the threshold, in megabytes.
MIN_FREE_ENV = "HYPER_TEST_MIN_FREE_MB"

#: How long one file may be held back before it is admitted anyway.
ADMISSION_WAIT_BUDGET_S = 90.0

#: Gap between two reads of host memory while a file waits. Also the interval
#: at which a running file's subtree is measured against its ceiling.
ADMISSION_POLL_S = 0.5

#: Resident megabytes one file's whole process subtree may hold before the
#: runner kills it. Four gigabytes is far above anything in this suite — the
#: heaviest observed file is under one — and far below the point at which a
#: developer machine is in trouble.
DEFAULT_MAX_RSS_MB = 4096

#: The ceiling can be lowered, but not below this: a limit small enough to kill
#: an ordinary file would turn the guard into the thing that breaks the suite.
MIN_MAX_RSS_MB = 512

#: A file may raise its own ceiling no further than this share of host memory.
#: A test that needs more than half the machine is not a test the machine can
#: run alongside anything else, including the runner measuring it.
MAX_RSS_HOST_SHARE = 0.5

#: Override for the ceiling, in megabytes.
MAX_RSS_ENV = "HYPER_TEST_MAX_RSS_MB"

#: The RUN's ceiling: the live resident total of every file in flight. A lane
#: sized by CPU lets a hundred moderate files add up to the whole host; this
#: is the number that stops them adding up.
RUN_BUDGET_ENV = "HYPER_TEST_MAX_TOTAL_RSS_MB"
RUN_BUDGET_HOST_SHARE = 0.25
#: The budget as a share of the host instead (a decimal in (0, 1]), for a host
#: dedicated to the run: CI sets 0.75 -- GitHub's runners differ in memory
#: (16 GB Linux, 7 GB macOS), so a share fits both where megabytes cannot, and
#: the quarter a shared developer machine keeps would stop files on a runner
#: nothing else is using. RUN_BUDGET_ENV (megabytes) wins when both are set.
RUN_BUDGET_SHARE_ENV = "HYPER_TEST_MAX_TOTAL_RSS_SHARE"
RUN_BUDGET_FLOOR_MB = 4096

#: What a file of each kind costs before this run has measured any: the
#: closing run's medians, rounded up. Replaced by history as soon as it exists.
KIND_DEFAULT_MB: frozendict[str, int] = frozendict(
    {
        "e2e": 700,
        "db_isolated": 400,
        "db_django": 400,
        "db_shared": 400,
        "unit": 200,
    }
)
DEFAULT_EXPECTED_MB = 300

_MB = 1024 * 1024


@dataclass(frozen=True, slots=True)
class HostMemory:
    """The host's memory as the kernel reports it, in megabytes."""

    total_mb: int
    free_mb: int


#: Anything that can answer "how much memory does this host have free".
FreeMemoryReader = Callable[[], HostMemory]


def _total_mb() -> int:
    """Physical memory, from ``sysconf`` — no subprocess, no dependency."""
    try:
        pages = os.sysconf("SC_PHYS_PAGES")
        page_size = os.sysconf("SC_PAGE_SIZE")
    except ValueError, OSError:
        return 0
    return int(pages * page_size // _MB)


def _darwin_free_mb() -> int:
    """Reclaimable pages from ``vm_stat``.

    Free alone understates what is available by a wide margin on macOS: the
    inactive, speculative and purgeable lists are all pages the kernel hands
    out on demand, and a box that reads as "200 MB free" routinely has twenty
    gigabytes in them.
    """
    try:
        out = subprocess.run(
            ["vm_stat"], capture_output=True, text=True, timeout=5, check=False
        )
    except OSError, subprocess.TimeoutExpired:
        return 0
    page_size = 4096
    wanted = ("Pages free", "Pages inactive", "Pages speculative", "Pages purgeable")
    pages = 0
    for line in out.stdout.splitlines():
        if line.startswith("Mach Virtual Memory Statistics") and "page size of" in line:
            digits = "".join(
                ch for ch in line.split("page size of")[1] if ascii_digits(ch)
            )
            if digits:
                page_size = int(digits)
            continue
        name, _, value = line.partition(":")
        if name.strip() in wanted:
            pages += int(value.strip().rstrip(".") or 0)
    return int(pages * page_size // _MB)


def _linux_free_mb() -> int:
    """``MemAvailable``: the kernel's own estimate of what a new process gets."""
    try:
        with pathlib.Path("/proc/meminfo").open() as fh:
            for line in fh:
                name, _, value = line.partition(":")
                if name == "MemAvailable":
                    return int(value.split()[0]) // 1024
    except OSError, ValueError, IndexError:
        return 0
    return 0


def read_host_memory() -> HostMemory:
    """How much memory this host has, and how much of it is available now.

    ``free_mb`` of zero means the platform could not be read; callers treat
    that as "no opinion" and admit, because a runner that cannot measure
    memory must not therefore refuse to run tests.
    """
    free = _darwin_free_mb() if sys.platform == "darwin" else _linux_free_mb()
    return HostMemory(total_mb=_total_mb(), free_mb=free)


#: What a self-capping file allows on top of its budget for the threads it (and
#: the native module) start: each one's stack and TLS block, and the allocator
#: arena it gets, all charged to RLIMIT_DATA as VIRTUAL memory before a byte of
#: it is touched. Sixty-four threads at 16 MiB each.
SELF_CAP_THREAD_HEADROOM_BYTES = 64 * 16 * _MB


def _own_data_bytes() -> int:
    """This process's VmData (what Linux charges RLIMIT_DATA with), or 0."""
    try:
        with pathlib.Path("/proc/self/status").open() as fh:
            for line in fh:
                name, _, value = line.partition(":")
                if name == "VmData":
                    return int(value.split()[0]) * 1024
    except OSError, ValueError, IndexError:
        return 0
    return 0


def cap_own_data(budget_bytes: int) -> int:
    """Cap this process's data growth at ``budget_bytes`` past where it stands.

    For a test file that builds large inputs and wants a runaway refused by
    the kernel as a MemoryError rather than noticed by the runner's sampler.
    The cap is RELATIVE: RLIMIT_DATA = the process's current VmData + the
    budget + :data:`SELF_CAP_THREAD_HEADROOM_BYTES`. An absolute cap counts
    the interpreter's own reservations and every thread's stack against the
    input budget -- on Linux, which enforces it, that refused thread starts
    (the native module's TLS block, a watchdog thread) long before any input
    grew. Never raised past an existing hard limit.

    Linux only: macOS does not apply RLIMIT_DATA to mmap and refuses to lower
    it, so there the runner's sampler is the whole guard. Returns the soft
    limit installed, 0 when none was.
    """
    if not sys.platform.startswith("linux"):
        return 0
    baseline = _own_data_bytes()
    if baseline == 0:
        return 0
    limit = baseline + budget_bytes + SELF_CAP_THREAD_HEADROOM_BYTES
    _soft, hard = resource.getrlimit(resource.RLIMIT_DATA)
    if hard != resource.RLIM_INFINITY:
        limit = min(limit, hard)
    try:
        resource.setrlimit(resource.RLIMIT_DATA, (limit, hard))
    except ValueError, OSError:
        # blind-except: a container or policy may refuse the cap; the
        # runner's sampler still holds the file to its ceiling.
        return 0
    return limit


@dataclass(frozen=True, slots=True)
class ProcessTree:
    """One ``ps`` snapshot: resident size per pid, and each pid's parent."""

    rss_kb: dict[int, int]
    parent: dict[int, int]

    def subtree_mb(self, root: int) -> float:
        """Resident megabytes held by ``root`` and everything under it."""
        if root not in self.rss_kb:
            return 0.0
        children: dict[int, list[int]] = {}
        for pid, ppid in self.parent.items():
            children.setdefault(ppid, []).append(pid)
        total_kb = 0
        stack = [root]
        seen: set[int] = set()
        while stack:
            pid = stack.pop()
            if pid in seen:
                continue
            seen.add(pid)
            total_kb += self.rss_kb.get(pid, 0)
            stack.extend(children.get(pid, ()))
        return total_kb / 1024.0


def read_process_tree() -> ProcessTree:
    """Every process's resident size and parent, in one ``ps`` call."""
    try:
        out = subprocess.run(
            ["ps", "-axo", "pid=,ppid=,rss="],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except OSError, subprocess.TimeoutExpired:
        return ProcessTree(rss_kb={}, parent={})
    rss_kb: dict[int, int] = {}
    parent: dict[int, int] = {}
    for line in out.stdout.splitlines():
        parts = line.split()
        if len(parts) != 3 or not all(ascii_digits(p.lstrip("-")) for p in parts):
            continue
        pid, ppid, rss = int(parts[0]), int(parts[1]), int(parts[2])
        rss_kb[pid] = rss
        parent[pid] = ppid
    return ProcessTree(rss_kb=rss_kb, parent=parent)


def default_max_rss_mb() -> int:
    """The ceiling a file gets when it declares none of its own."""
    # env-boundary: suite-local runner knob, not a framework setting.
    raw = os.environ.get(MAX_RSS_ENV, "").strip()
    if ascii_digits(raw) and int(raw) > 0:
        return max(MIN_MAX_RSS_MB, int(raw))
    return DEFAULT_MAX_RSS_MB


def resolve_max_rss_mb(declared_mb: int, *, host_total_mb: int = 0) -> int:
    """The ceiling one file actually runs under.

    A file that declares nothing gets the run's default. A file that declares a
    ceiling gets it, never below :data:`MIN_MAX_RSS_MB` and never above
    :data:`MAX_RSS_HOST_SHARE` of the host: a declaration is a statement about
    what a test needs, not permission to take the machine, and a host that
    cannot be measured (``host_total_mb`` of zero) simply has no share to
    apply.
    """
    ceiling = declared_mb if declared_mb > 0 else default_max_rss_mb()
    ceiling = max(MIN_MAX_RSS_MB, ceiling)
    if host_total_mb > 0:
        ceiling = min(
            ceiling, max(MIN_MAX_RSS_MB, int(host_total_mb * MAX_RSS_HOST_SHARE))
        )
    return ceiling


@dataclass(frozen=True, slots=True)
class RssBreach:
    """A file whose subtree grew past the ceiling it was given."""

    name: str
    peak_mb: float
    limit_mb: int
    reason: str = "ceiling"

    def describe(self) -> str:
        if self.reason == "run budget":
            return (
                f"resident set at {self.peak_mb:.0f} MB while the run's live "
                f"total passed its {self.limit_mb} MB budget — the heaviest "
                "file in flight is stopped so the host is not"
            )
        return (
            f"resident set reached {self.peak_mb:.0f} MB, past the "
            f"{self.limit_mb} MB ceiling"
        )


@dataclass(slots=True)
class RssSampler:
    """Peak resident footprint per tracked file, over its whole subtree.

    A file is tracked by the pid the runner spawned for it. Everything that pid
    started counts toward it, which is the only way an e2e file's real cost is
    attributed to the file rather than to the server it happens to run.

    The same snapshot enforces each file's ceiling. A file over it is reported
    ONCE, through :meth:`take_breaches`, and then left alone: the caller kills
    it, and a kill takes a moment to land, so re-reporting the same file on the
    next tick would ask for it to be killed again and again while it dies.
    """

    roots: dict[str, int] = field(default_factory=dict)
    peaks: dict[str, float] = field(default_factory=dict)
    limits: dict[str, int] = field(default_factory=dict)
    samples: dict[str, int] = field(default_factory=dict)
    latest: dict[str, float] = field(default_factory=dict)
    peak_live_total_mb: float = 0.0
    reader: Callable[[], ProcessTree] = read_process_tree
    #: The latest snapshot, kept so the processes other runners run on this
    #: host can be measured from it without a second ``ps``.
    last_tree: ProcessTree | None = None
    _pending_breaches: list[RssBreach] = field(default_factory=list)
    _reported: set[str] = field(default_factory=set)

    def track(self, name: str, pid: int, limit_mb: int = 0) -> None:
        self.roots[name] = pid
        self.peaks.setdefault(name, 0.0)
        self.samples.setdefault(name, 0)
        self.limits[name] = limit_mb
        self._reported.discard(name)

    def untrack(self, name: str) -> float:
        """Stop following ``name``; return the peak it reached."""
        self.roots.pop(name, None)
        self.limits.pop(name, None)
        self._reported.discard(name)
        return self.peaks.get(name, 0.0)

    def sample(self) -> None:
        """One snapshot, taken and applied to every tracked file."""
        if not self.roots:
            return
        self.apply(self.reader())

    def apply(self, tree: ProcessTree) -> None:
        """Apply a snapshot taken elsewhere to every tracked file.

        The runner reads the process table on a worker thread and applies it
        here on the event-loop thread, the one thread that tracks and untracks
        files: every dict this sampler keeps is written and iterated by that
        thread alone, so none is ever read while another thread resizes it.
        """
        self.last_tree = tree
        for name, pid in list(self.roots.items()):
            mb = tree.subtree_mb(pid)
            self.latest[name] = mb
            self.samples[name] = self.samples.get(name, 0) + 1
            if mb > self.peaks.get(name, 0.0):
                self.peaks[name] = mb
            limit = self.limits.get(name, 0)
            if limit > 0 and mb > limit and name not in self._reported:
                self._reported.add(name)
                self._pending_breaches.append(
                    RssBreach(name=name, peak_mb=mb, limit_mb=limit)
                )

    def sample_count(self, name: str) -> int:
        """How many snapshots covered ``name`` while it ran.

        Zero means the file began and ended between two ticks, so its reported
        peak of zero is "never measured" and not "used no memory". Telling the
        two apart matters: three runs of a file were read as a broken sampler
        when every one of them had finished in under 350 milliseconds.
        """
        return self.samples.get(name, 0)

    def take_breaches(self) -> list[RssBreach]:
        """Every ceiling breach seen since the last call, and clear them."""
        breaches = self._pending_breaches
        self._pending_breaches = []
        return breaches

    def peak_mb(self, name: str) -> float:
        """The peak ``name`` reached, tracked or not."""
        return self.peaks.get(name, 0.0)

    def heaviest(self, limit: int) -> list[tuple[str, float]]:
        ranked = sorted(self.peaks.items(), key=lambda kv: kv[1], reverse=True)
        return [(n, mb) for n, mb in ranked[:limit] if mb > 0.0]

    def note_live_total(self) -> float:
        """The live total of this snapshot, kept as the run's peak if it is one.

        This is the number the run budget is judged against, so it is the
        number the summary must show: a run whose peak stayed under the budget
        proves the lanes were right; one that touched it says so.
        """
        live = self.live_total_mb()
        if live > self.peak_live_total_mb:
            self.peak_live_total_mb = live
        return live

    def live_total_mb(self) -> float:
        """What every file in flight holds right now, from the last snapshot."""
        return sum(self.latest.get(name, 0.0) for name in self.roots)

    def breach_heaviest_live(self, budget_mb: int) -> bool:
        """Report the heaviest live file as a run-budget breach, once.

        Called when the live total is past the run's budget. One file per
        tick: the kill takes a moment to land and the next snapshot decides
        whether another is needed.
        """
        candidates = [
            (self.latest.get(name, 0.0), name)
            for name in self.roots
            if name not in self._reported
        ]
        if not candidates:
            return False
        mb, name = max(candidates)
        self._reported.add(name)
        self._pending_breaches.append(
            RssBreach(name=name, peak_mb=mb, limit_mb=budget_mb, reason="run budget")
        )
        return True

    def total_peak_mb(self) -> float:
        """The heaviest single moment this run is known to have cost.

        The sum of per-file peaks, which overstates a run whose heavy files
        never overlapped and understates nothing — the number a person reads to
        decide whether the lane was too wide.
        """
        return sum(self.peaks.values())


def load_peak_history(logs_dir: pathlib.Path) -> dict[str, float]:
    """Per-file peaks from the newest full-run summary, by file name.

    The runner writes every file's ``peak_rss_mb`` into its run JSON; the next
    run reads them back so a file's cost is known BEFORE it starts, which is
    what lets admission add it to the live total instead of discovering it.
    """
    try:
        candidates = sorted(
            logs_dir.glob("*_all.json"), key=lambda p: p.stat().st_mtime
        )
    except OSError:
        return {}
    for path in reversed(candidates):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        peaks: dict[str, float] = {}
        for match in re.finditer(
            r'"name":\s*"([A-Za-z0-9_:.-]+)"[^{}]*?"peak_rss_mb":\s*([0-9.]+)', text
        ):
            value = float(match.group(2))
            if value > 0.0:
                peaks[match.group(1)] = value
        if peaks:
            return peaks
    return {}


def run_budget_share() -> float:
    """The share of the host the run budget is: RUN_BUDGET_SHARE_ENV when it is
    a decimal in (0, 1], else RUN_BUDGET_HOST_SHARE."""
    # env-boundary: suite-local runner knob, not a framework setting.
    raw = os.environ.get(RUN_BUDGET_SHARE_ENV, "").strip()
    try:
        share = float(raw) if raw else RUN_BUDGET_HOST_SHARE
    except ValueError:
        return RUN_BUDGET_HOST_SHARE
    return share if 0.0 < share <= 1.0 else RUN_BUDGET_HOST_SHARE


@dataclass(slots=True)
class RunBudget:
    """The run's live-memory ceiling and what each file is expected to cost."""

    limit_mb: int
    history: dict[str, float] = field(default_factory=dict)
    observed: list[float] = field(default_factory=list)

    @classmethod
    def from_host(cls, host_total_mb: int, history: dict[str, float]) -> RunBudget:
        # env-boundary: suite-local runner knobs, not framework settings.
        raw = os.environ.get(RUN_BUDGET_ENV, "").strip()
        if ascii_digits(raw) and int(raw) > 0:
            return cls(limit_mb=int(raw), history=dict(history))
        share = run_budget_share()
        sized = int(host_total_mb * share) if host_total_mb > 0 else 0
        return cls(limit_mb=max(RUN_BUDGET_FLOOR_MB, sized), history=dict(history))

    def expected_mb(self, name: str, kind: str = "") -> float:
        """What starting ``name`` is expected to add to the live total."""
        known = self.history.get(name)
        if known is not None:
            return known
        if self.observed:
            return float(median(self.observed))
        return float(KIND_DEFAULT_MB.get(kind, DEFAULT_EXPECTED_MB))

    def record(self, name: str, peak_mb: float) -> None:
        if peak_mb > 0.0:
            self.history[name] = peak_mb
            self.observed.append(peak_mb)

    def median_for_kind(self, kind: str) -> float:
        return float(KIND_DEFAULT_MB.get(kind, DEFAULT_EXPECTED_MB))


def lanes_for(
    cpu_default: int, budget_mb: int, expected_mb: float, share: float
) -> int:
    """How many files of one kind may run at once: the memory answer, capped
    by the CPU answer. ``share`` is the fraction of the run budget this kind
    may hold when every lane is full."""
    if budget_mb <= 0 or expected_mb <= 0.0:
        return max(1, cpu_default)
    by_memory = int(budget_mb * share // expected_mb)
    return max(1, min(cpu_default, by_memory))


@dataclass(slots=True)
class AdmissionDecision:
    """Why one file started when it did."""

    admitted: bool
    waited_s: float
    free_mb: int
    threshold_mb: int
    reason: str


@dataclass(slots=True)
class MemoryAdmission:
    """Holds a file back while the host is short of memory.

    ``reader`` is injected so the policy can be exercised without arranging a
    low-memory machine, and so a platform that cannot report memory can be
    handled by answering zero rather than by special-casing it here.
    """

    reader: FreeMemoryReader = read_host_memory
    floor_mb: int = FLOOR_MIN_FREE_MB
    observed_peaks: list[float] = field(default_factory=list)
    wait_budget_s: float = ADMISSION_WAIT_BUDGET_S
    held_back: int = 0
    total_waited_s: float = 0.0
    budget: RunBudget | None = None
    live_total: Callable[[], float] = lambda: 0.0

    def record_peak(self, peak_mb: float) -> None:
        """Teach the policy what a file of this suite actually costs."""
        if peak_mb > 0.0:
            self.observed_peaks.append(peak_mb)

    def threshold_mb(self) -> int:
        """Headroom a new file must find, in megabytes."""
        # env-boundary: suite-local runner knob, not a framework setting.
        raw = os.environ.get(MIN_FREE_ENV, "").strip()
        if ascii_digits(raw) and int(raw) > 0:
            return int(raw)
        if not self.observed_peaks:
            return self.floor_mb
        return max(self.floor_mb, int(median(self.observed_peaks) * HEADROOM_MULTIPLE))

    def check(self, *, in_flight: int, expected_mb: float = 0.0) -> AdmissionDecision:
        """Whether a file may start right now, without waiting."""
        threshold = self.threshold_mb()
        host = self.reader()
        if in_flight <= 0:
            return AdmissionDecision(
                True, 0.0, host.free_mb, threshold, "nothing else is running"
            )
        if self.budget is not None:
            live = self.live_total()
            if live + expected_mb > self.budget.limit_mb:
                return AdmissionDecision(
                    False,
                    0.0,
                    host.free_mb,
                    threshold,
                    f"run budget: {live:.0f} MB in flight + {expected_mb:.0f} MB "
                    f"expected would pass {self.budget.limit_mb} MB",
                )
        if host.free_mb <= 0:
            return AdmissionDecision(
                True, 0.0, host.free_mb, threshold, "host memory is unreadable"
            )
        if host.free_mb >= threshold:
            return AdmissionDecision(
                True, 0.0, host.free_mb, threshold, "free memory is above the threshold"
            )
        return AdmissionDecision(
            False, 0.0, host.free_mb, threshold, "free memory is below the threshold"
        )

    async def await_headroom(
        self, in_flight: Callable[[], int], expected_mb: float = 0.0
    ) -> AdmissionDecision:
        """Wait until a file may start, and say how long that took.

        Always returns an admitted decision. The wait ends when the host has
        the headroom, or when the budget is spent — a suite that stalls forever
        waiting for memory to appear has turned a slow run into no run at all,
        and the run's own summary is where an oversubscribed lane should be
        argued about, not a deadlock.
        """
        started = time.monotonic()
        decision = self.check(in_flight=in_flight(), expected_mb=expected_mb)
        if decision.admitted:
            return decision
        self.held_back += 1
        while True:
            waited = time.monotonic() - started
            # A file held by the RUN budget is waiting for files that are
            # running to finish — they will — so the wait cap does not apply
            # while anything is in flight; it applies to host-memory waits,
            # which nothing in this run can promise to end.
            budget_wait = decision.reason.startswith("run budget") and in_flight() > 0
            if waited >= self.wait_budget_s and not budget_wait:
                self.total_waited_s += waited
                return AdmissionDecision(
                    True,
                    waited,
                    decision.free_mb,
                    decision.threshold_mb,
                    "admitted anyway: the wait budget is spent",
                )
            await asyncio.sleep(ADMISSION_POLL_S)
            decision = self.check(in_flight=in_flight(), expected_mb=expected_mb)
            if decision.admitted:
                waited = time.monotonic() - started
                self.total_waited_s += waited
                return AdmissionDecision(
                    True,
                    waited,
                    decision.free_mb,
                    decision.threshold_mb,
                    decision.reason,
                )
