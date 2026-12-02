"""Doctor checks: Performance Readiness."""

import json as _stdlib_json
import os
import platform
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from types import MethodType

from hyperdjango._hyperdjango_native import (
    _template_compile,
    _template_render,
    validate_email,
)
from hyperdjango.conf import get_setting, resolve_thread_count
from hyperdjango.digits import ascii_digits
from hyperdjango.doctor._registry import (
    CheckResult,
    CheckStatus,
    DoctorContext,
    doctor_check,
)
from hyperdjango.doctor._scrape import (
    ensure_scrape,
    labelled_series_values,
    no_scrape_reason,
)
from hyperdjango.immortal_compat import immortal
from hyperdjango.native import fast_json_dumps
from hyperdjango.timedeltas import DeltaStyle, naturaldelta
lazy from hyperdjango import tachyon
lazy from hyperdjango.admin import HyperAdmin


@doctor_check("perf", "json_speed", order=10)
def check_json_speed(ctx: DoctorContext) -> list[CheckResult]:
    """How much faster the native JSON writer is than the standard library's on a
    small object, measured in this process. Informational: always PASS."""
    test_data = {
        "id": 42,
        "name": "Alice",
        "email": "alice@example.com",
        "active": True,
    }
    n = 1000

    start = time.perf_counter_ns()
    for _ in range(n):
        fast_json_dumps(test_data)
    native_ns = (time.perf_counter_ns() - start) / n

    start = time.perf_counter_ns()
    for _ in range(n):
        _stdlib_json.dumps(test_data)
    stdlib_ns = (time.perf_counter_ns() - start) / n

    speedup = stdlib_ns / native_ns if native_ns > 0 else 0
    return [
        CheckResult(
            name="json_speed",
            category="perf",
            status=CheckStatus.PASS,
            message=f"JSON native {speedup:.1f}x faster",
            detail=f"{native_ns:.0f}ns vs {stdlib_ns:.0f}ns (stdlib)",
        )
    ]


@doctor_check("perf", "simd_validation", order=20)
def check_simd_validation(ctx: DoctorContext) -> list[CheckResult]:
    """The native email validator's cost per call, measured in this process.
    Informational: always PASS."""
    n = 1000
    start = time.perf_counter_ns()
    for _ in range(n):
        validate_email("user@example.com")
    ns_per = (time.perf_counter_ns() - start) / n

    return [
        CheckResult(
            name="simd_validation",
            category="perf",
            status=CheckStatus.PASS,
            message=f"SIMD email validation: {ns_per:.0f}ns/call",
        )
    ]


@doctor_check("perf", "template_speed", order=30)
def check_template_speed(ctx: DoctorContext) -> list[CheckResult]:
    """The native template engine's render cost for a small cached template,
    measured in this process. Informational: always PASS."""
    source = "Hello {{ name }}! You have {{ count }} messages."
    n = 1000

    capsule = _template_compile(source, "<bench>")

    start = time.perf_counter_ns()
    for _ in range(n):
        _template_render(capsule, {"name": "Alice", "count": 42})
    render_ns = (time.perf_counter_ns() - start) / n

    return [
        CheckResult(
            name="template_speed",
            category="perf",
            status=CheckStatus.PASS,
            message=f"Template render: {naturaldelta(render_ns / 1_000_000_000, style=DeltaStyle.PRECISE)}/render",
        )
    ]


@doctor_check("perf", "thread_pool_config", order=40)
def check_thread_pool_config(ctx: DoctorContext) -> list[CheckResult]:
    """The server's resolved worker-thread count (THREAD_POOL_SIZE, else derived)
    against the CPU count. WARN when it is below the number of cores."""
    capacity = resolve_thread_count()
    actual = capacity.resolved
    cpu_count = os.cpu_count() or 4

    status = CheckStatus.PASS
    if actual < cpu_count:
        status = CheckStatus.WARN

    return [
        CheckResult(
            name="thread_pool_config",
            category="perf",
            status=status,
            message=f"Thread pool: {actual} threads ({cpu_count} CPU cores)",
            detail=capacity.reason,
            hint=""
            if status == CheckStatus.PASS
            else f"Set HYPER_THREAD_POOL_SIZE={cpu_count * 2}",
        )
    ]


@doctor_check("perf", "cpufreq_governor", order=120)
def check_cpufreq_governor(ctx: DoctorContext) -> list[CheckResult]:
    """Non-`performance` cpufreq governors (schedutil/powersave) let
    partially-loaded cores idle near minimum frequency, which shows up as
    inconsistent latency under bursty load and non-monotonic scaling in
    benchmarks (observed: throughput swinging by several times at a fixed configuration).
    Deliberate for power-managed hosts — hence WARN with context, not FAIL."""
    gov_path = Path("/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor")
    try:
        gov = gov_path.read_text(encoding="ascii").strip()
    except OSError:
        return [
            CheckResult(
                name="cpufreq_governor",
                category="perf",
                status=CheckStatus.SKIP,
                message="cpufreq governor not inspectable (non-Linux / no cpufreq)",
            )
        ]
    ok = gov == "performance"
    return [
        CheckResult(
            name="cpufreq_governor",
            category="perf",
            status=CheckStatus.PASS if ok else CheckStatus.WARN,
            message=f"cpufreq governor: {gov}",
            hint=(
                ""
                if ok
                else "for consistent latency / benchmarking: echo performance | "
                "sudo tee /sys/devices/system/cpu/cpu*/cpufreq/scaling_governor"
            ),
        )
    ]


# ── macOS filesystem-event daemon ─────────────────────────────────────────
#
# `fseventsd` records every filesystem event on every mounted volume so that
# Spotlight, Time Machine and file-watching applications can replay them. It
# keeps that history in memory, the memory system compresses it, and NOTHING
# reclaims it while the daemon lives — the footprint only ever grows, at a rate
# set by how much filesystem churn the machine sees.
#
# A developer machine running this project is a heavy churn source: each full
# test run creates and drops hundreds of PostgreSQL databases (a directory of
# some three hundred files each, inside the data directory fseventsd watches)
# and writes the run's logs. Dozens of runs a day across several checkouts is
# hundreds of thousands of events a day. Observed end state on one machine
# after seven weeks: fseventsd holding 56 GB compressed, the swap file at 57 of
# 58 GB, and the host one allocation away from the 64 GB at which it dies —
# recovered only by killing PostgreSQL by hand.
#
# The remedy is a daemon restart, which costs nothing but a Spotlight re-scan
# of recent changes. This check exists so the number is seen before the host
# reaches the edge, because nothing else on macOS reports it.
#
# It costs roughly a second: `top` walks every process to build its header
# whether or not the output is narrowed, and it is the only tool that reports a
# compressed footprint without root. Every other platform skips instantly, and
# `hyper doctor --category <other>` leaves it out.

#: The daemon, by the name `top` prints in its COMMAND column.
FSEVENTSD_COMMAND = "fseventsd"

#: What to do about it. A restart drops the accumulated history; the daemon
#: comes straight back and rebuilds only what it needs.
FSEVENTSD_RESTART_HINT = "sudo launchctl kickstart -k system/com.apple.fseventsd"

#: Seconds to wait for the sample before giving up on it. A doctor check must
#: never be the reason a command hangs.
_TOP_TIMEOUT_S = 5.0

#: `top`'s memory columns: an integer or decimal followed by a unit letter.
_TOP_SIZE_RE = immortal(re.compile(r"^(\d+(?:\.\d+)?)\s*([BKMGT])?\Z", re.IGNORECASE))

#: Megabytes per unit, as `top` means them (binary multiples).
_TOP_UNIT_MB: frozendict[str, float] = frozendict(
    {
        "B": 1.0 / (1024 * 1024),
        "K": 1.0 / 1024,
        "M": 1.0,
        "G": 1024.0,
        "T": 1024.0 * 1024.0,
    }
)


@dataclass(frozen=True, slots=True)
class FseventsdFootprint:
    """What a `top` sample says the filesystem-event daemon is holding."""

    #: True when the sample contained a row for the daemon at all.
    found: bool
    #: The daemon's process id, or 0 when it was not found.
    pid: int
    #: Compressed megabytes, as `top` reported them.
    compressed_mb: float
    #: The CMPRS field verbatim, so a value this parser cannot read is still
    #: reported to a human rather than silently becoming zero.
    raw: str


#: The answer for a host where the sample was never taken.
_NO_FOOTPRINT = FseventsdFootprint(found=False, pid=0, compressed_mb=0.0, raw="")


def parse_top_size_mb(field: str) -> float:
    """Megabytes from one of `top`'s memory fields (``0B``, ``56G``, ``1.2G``).

    Returns a negative number for a field this cannot read, so a caller can
    tell "the daemon holds nothing" from "the column said something new".
    """
    match = _TOP_SIZE_RE.match(field.strip())
    if match is None:
        return -1.0
    unit = (match.group(2) or "B").upper()
    return float(match.group(1)) * _TOP_UNIT_MB[unit]


def parse_fseventsd_footprint(top_output: str) -> FseventsdFootprint:
    """Find the daemon's row in `top -stats pid,cmprs,command` output.

    Matched on the COMMAND column being exactly the daemon's name, never on a
    substring of the line: a process whose arguments merely mention fseventsd
    is not the daemon, and reporting its memory as the daemon's would send a
    reader to restart something that was never the problem.
    """
    for line in top_output.splitlines():
        parts = line.split()
        if len(parts) < 3 or parts[-1] != FSEVENTSD_COMMAND:
            continue
        if not ascii_digits(parts[0]):
            continue
        return FseventsdFootprint(
            found=True,
            pid=int(parts[0]),
            compressed_mb=parse_top_size_mb(parts[1]),
            raw=parts[1],
        )
    return FseventsdFootprint(found=False, pid=0, compressed_mb=0.0, raw="")


def read_top_sample() -> str:
    """One `top` sample of every process's compressed footprint.

    Returns "" when the sample cannot be taken, which the caller reports as a
    skip — a diagnostic that cannot read its source says so rather than
    guessing.
    """
    try:
        completed = subprocess.run(
            ["top", "-l", "1", "-stats", "pid,cmprs,command"],
            capture_output=True,
            text=True,
            timeout=_TOP_TIMEOUT_S,
        )
    except OSError, subprocess.SubprocessError:
        return ""
    return completed.stdout if completed.returncode == 0 else ""


def evaluate_fseventsd(
    footprint: FseventsdFootprint,
    *,
    threshold_mb: int,
    system: str,
) -> CheckResult:
    """Turn one sample into the check's verdict. Pure, so it can be driven."""
    if system != "Darwin":
        return CheckResult(
            name="fseventsd",
            category="perf",
            status=CheckStatus.SKIP,
            message=f"fseventsd is a macOS daemon; this host is {system or 'unknown'}",
        )
    if not footprint.found:
        return CheckResult(
            name="fseventsd",
            category="perf",
            status=CheckStatus.SKIP,
            message="fseventsd not reported by top",
            detail="the daemon is not running, or top could not be sampled",
        )
    if footprint.compressed_mb < 0:
        return CheckResult(
            name="fseventsd",
            category="perf",
            status=CheckStatus.SKIP,
            message=f"fseventsd CMPRS not readable: {footprint.raw!r}",
            detail="top reported a memory format this check does not understand",
        )
    gb = footprint.compressed_mb / 1024
    over = footprint.compressed_mb > threshold_mb
    return CheckResult(
        name="fseventsd",
        category="perf",
        status=CheckStatus.WARN if over else CheckStatus.PASS,
        message=f"fseventsd compressed footprint: {gb:.1f} GB (pid {footprint.pid})",
        detail=(
            f"threshold {threshold_mb} MB (DOCTOR_FSEVENTSD_WARN_MB). "
            "The daemon accumulates filesystem-event history and never gives "
            "it back; heavy test runs fill it, and a full swap file takes the "
            "host down."
            if over
            else f"threshold {threshold_mb} MB (DOCTOR_FSEVENTSD_WARN_MB)"
        ),
        hint=FSEVENTSD_RESTART_HINT if over else "",
        metric_value=f"{footprint.compressed_mb:.0f}",
    )


@doctor_check("perf", "fseventsd", order=130)
def check_fseventsd(ctx: DoctorContext) -> list[CheckResult]:
    """Warn when macOS's filesystem-event daemon has hoarded memory.

    Costs about a second on macOS — `top` walks every process to build its
    header — and nothing anywhere else.
    """
    system = platform.system()
    if system != "Darwin":
        return [evaluate_fseventsd(_NO_FOOTPRINT, threshold_mb=0, system=system)]
    threshold_mb = int(get_setting("DOCTOR_FSEVENTSD_WARN_MB"))
    footprint = parse_fseventsd_footprint(read_top_sample())
    return [evaluate_fseventsd(footprint, threshold_mb=threshold_mb, system=system)]


#: The series the build-once sampler publishes: each cache's refused stores.
BUILDONCE_OVERFLOWED_SERIES = "hyperdjango_buildonce_overflowed"


def evaluate_buildonce(overflowed: dict[str, float]) -> CheckResult:
    """The verdict on a running server's build-once caches, by name.

    A cache that has refused a store is full: every key past its cap is
    rebuilt on every request, which is the slow path the cache exists to
    remove. Its entries are pinned and never evicted, so the only remedies
    are a capacity sized for the live set and not admitting values that stop
    being live — both the owner's, so the warning names the cache.
    """
    full = {name: int(count) for name, count in overflowed.items() if count > 0}
    if full:
        listed = ", ".join(f"{name} ({count})" for name, count in sorted(full.items()))
        return CheckResult(
            name="buildonce",
            category="perf",
            status=CheckStatus.WARN,
            message=f"BuildOnceCache full, stores refused: {listed}",
            detail=(
                "Each refused store is a value rebuilt on every request for a "
                "key past the cap. Entries are pinned for the process, so the "
                "cache cannot evict to make room."
            ),
            hint=(
                "Raise the cache's declared capacity to cover its live set, "
                "and stop put()ting values built from rows no longer served"
            ),
            metric_value=str(sum(full.values())),
        )
    return CheckResult(
        name="buildonce",
        category="perf",
        status=CheckStatus.PASS,
        message=f"{len(overflowed)} BuildOnceCache(s), none full",
        metric_value="0",
    )


@doctor_check("perf", "buildonce", order=140)
def check_buildonce(ctx: DoctorContext) -> list[CheckResult]:
    """Whether a running server's build-once caches have refused a store.

    Read from the server's scrape: the caches live in the serving process,
    never in the doctor's.
    """
    ensure_scrape(ctx)
    if not ctx.metrics_text:
        return [
            CheckResult(
                name="buildonce",
                category="perf",
                status=CheckStatus.SKIP,
                message="No scrape to read BuildOnceCache fill from",
                detail=no_scrape_reason(ctx),
            )
        ]
    return [
        evaluate_buildonce(
            labelled_series_values(
                ctx.metrics_text, BUILDONCE_OVERFLOWED_SERIES, "cache"
            )
        )
    ]


@doctor_check("perf", "sampling_profiler", order=150)
def check_sampling_profiler(ctx: DoctorContext) -> list[CheckResult]:
    """Whether Tachyon (CPython 3.15's sampling profiler) can attach to a
    process on this host — what `hyper profile attach` and
    scripts/profile_live_server.py need. See hyperdjango.tachyon."""
    refusal = tachyon.attach_refusal()
    if refusal:
        return [
            CheckResult(
                name="sampling_profiler",
                category="perf",
                status=CheckStatus.WARN,
                message="Tachyon cannot attach to a running process on this host",
                detail=refusal,
                hint="`hyper profile attach <pid>` needs the permission named above",
            )
        ]
    return [
        CheckResult(
            name="sampling_profiler",
            category="perf",
            status=CheckStatus.PASS,
            message=(
                "Tachyon can attach (macOS: entitlement-signed interpreter copy; "
                "Linux: ptrace allowed)"
            ),
        )
    ]


#: How many unindexed search columns the result names before summarising.
_ADMIN_SEARCH_GAPS_SHOWN = 12


def _admins_of(app) -> list[HyperAdmin]:
    """The HyperAdmin panels mounted on ``app``: each registers its pages as
    its own bound methods, so the router's handlers name them — no attribute
    on the application, and every panel a prefix mounts is found."""
    panels: dict[int, HyperAdmin] = {}
    for route in app.router.routes():
        handler = route.handler
        if isinstance(handler, MethodType) and isinstance(handler.__self__, HyperAdmin):
            panels[id(handler.__self__)] = handler.__self__
    return list(panels.values())


@doctor_check("perf", "admin_search_indexes", order=160)
def check_admin_search_indexes(ctx: DoctorContext) -> list[CheckResult]:
    """Admin changelist search columns with no trigram index declared.

    The changelist searches every searchable column (by default every ``str``
    field) with ``col::text ILIKE '%q%'``, which only a ``gin_trgm_ops`` index
    can serve. A WARN, not a FAIL: on a small table the scan is nothing. It is
    the doctor's question rather than a boot warning because the default search
    set is every text field, so a boot warning would fire on nearly every app.
    """
    if ctx.app is None:
        return [
            CheckResult(
                name="admin_search_indexes",
                category="perf",
                status=CheckStatus.SKIP,
                message="No application named (--app)",
            )
        ]
    panels = _admins_of(ctx.app)
    if not panels:
        return [
            CheckResult(
                name="admin_search_indexes",
                category="perf",
                status=CheckStatus.SKIP,
                message="The application mounts no HyperAdmin",
            )
        ]
    gaps = [gap for panel in panels for gap in panel.unindexed_search_columns()]
    if not gaps:
        return [
            CheckResult(
                name="admin_search_indexes",
                category="perf",
                status=CheckStatus.PASS,
                message="Every admin search column has a trigram index declared",
            )
        ]
    named = ", ".join(f"{g.model}.{g.column}" for g in gaps[:_ADMIN_SEARCH_GAPS_SHOWN])
    more = len(gaps) - _ADMIN_SEARCH_GAPS_SHOWN
    return [
        CheckResult(
            name="admin_search_indexes",
            category="perf",
            status=CheckStatus.WARN,
            message=(
                f"{len(gaps)} admin search column(s) scan their table on every "
                "search (no trigram index declared)"
            ),
            detail=named + (f", and {more} more" if more > 0 else ""),
            hint=(
                "declare Meta.search with a trigram part, or Index(fields=(col,), "
                'using="gin", opclasses=("gin_trgm_ops",)); or narrow the '
                "model's search_fields to the columns worth searching"
            ),
        )
    ]
