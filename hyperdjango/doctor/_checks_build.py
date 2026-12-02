"""Doctor checks: Build Health, and what the native layer actually holds."""

import importlib.machinery
import json
import shutil
import sys
import sysconfig
from dataclasses import dataclass
from pathlib import Path

import hyperdjango._hyperdjango_native as _native
from hyperdjango._release_target import (
    host_supports_x86_64_v3,
    read_build_target,
    read_macos_minimum,
)
from hyperdjango._zig_toolchain import ZIG_MANIFEST, resolve_zig, zig_floor, zig_version
from hyperdjango.app import resolve_ws_max_connections
from hyperdjango.capacity import cpu_budget
from hyperdjango.conf import (
    DEFAULT_JSON_MAX_DEPTH,
    DEFAULT_LISTEN_BACKLOG,
    DEFAULT_WS_SEND_HIGH_WATER,
    MAX_IDLE_TIMEOUT_MS,
    MAX_JSON_MAX_DEPTH,
    MIN_THREAD_STACK_SIZE,
    get_setting,
    resolve_thread_count,
)
from hyperdjango.doctor._registry import (
    CheckResult,
    CheckStatus,
    DoctorContext,
    doctor_check,
)
from hyperdjango.immortal import immortal, is_immortal
from hyperdjango.native import _tls_get, _tls_set, build_mode, is_release_build
from hyperdjango.threadstate import (
    MAX_THREAD_FLAGS,
    MAX_THREAD_SLOTS,
    allocated_flags,
    allocated_slots,
    thread_slot,
)


@dataclass(slots=True)
class _LifetimeProbe:
    """A fresh object for the lifetime check to pin and to park in a slot.

    Its own type, so the check can never be answered by something the
    interpreter had already pinned — an interned string, a small int, a
    singleton — which would make the check pass while the primitive did
    nothing.
    """

    marker: int = 0


#: The slot the doctor probes with. Allocated at import like any other, so the
#: check costs nothing at diagnosis time and cannot fail by exhausting the array
#: on a process that has run the doctor many times.
_DOCTOR_PROBE_SLOT: int = thread_slot("doctor.lifetime_probe")

# The native worker stack default (zig/src/server.zig DEFAULT_STACK_SIZE, which
# is std.Thread.SpawnConfig.default_stack_size).
NATIVE_DEFAULT_STACK_SIZE = 16 * 1024 * 1024
# zig/src/server.zig DEFAULT_MAX_PENDING_FACTOR — the shed cap when the
# environment names none.
NATIVE_MAX_PENDING_FACTOR = 8


@dataclass(frozen=True, slots=True)
class NativeConfigSnapshot:
    """The configuration the native layer is holding right now.

    ``resolved`` is False until a server has started in this process: before
    that these are the compiled-in defaults and say nothing about what a server
    would run with. Everything else is what ``resolveServerConfig`` decided on
    its one single-threaded pass, corrected afterwards to what the pool
    actually built.
    """

    resolved: bool
    thread_pool_size: int
    thread_stack_size: int
    reactor_count: int
    max_pending: int
    #: None is no limit (`none`), as the setting spells it.
    idle_timeout_ms: int | None
    send_timeout_ms: int
    listen_backlog: int
    tcp_nodelay: bool
    append_slash: bool
    json_max_depth: int
    ws_max_connections: int
    ws_send_high_water: int
    cpu_budget: int
    http_server_model: str
    telemetry_enabled: bool


def _optional_int(value: int | None) -> int | None:
    """A snapshot number that may be None (a knob's no limit)."""
    return None if value is None else int(value)


def read_native_config() -> NativeConfigSnapshot:
    """Read back what the native layer holds.

    The doctor used to report these knobs by reading the same settings the
    settings->native bridge reads, which proves nothing about delivery — nine
    of the fourteen were never exported, so it reported a 128 listen backlog
    for a server listening with 4096. This asks the native layer instead.
    """
    raw = _native._native_config_snapshot()
    return NativeConfigSnapshot(
        resolved=bool(raw["resolved"]),
        thread_pool_size=int(raw["thread_pool_size"]),
        thread_stack_size=int(raw["thread_stack_size"]),
        reactor_count=int(raw["reactor_count"]),
        max_pending=int(raw["max_pending"]),
        idle_timeout_ms=_optional_int(raw["idle_timeout_ms"]),
        send_timeout_ms=int(raw["send_timeout_ms"]),
        listen_backlog=int(raw["listen_backlog"]),
        tcp_nodelay=bool(raw["tcp_nodelay"]),
        append_slash=bool(raw["append_slash"]),
        json_max_depth=int(raw["json_max_depth"]),
        ws_max_connections=int(raw["ws_max_connections"]),
        ws_send_high_water=int(raw["ws_send_high_water"]),
        cpu_budget=int(raw["cpu_budget"]),
        http_server_model=str(raw["http_server_model"]),
        telemetry_enabled=bool(raw["telemetry_enabled"]),
    )


@dataclass(frozen=True, slots=True)
class KnobComparison:
    """One knob, what the settings asked for, and what the native layer holds."""

    knob: str
    expected: object
    actual: object

    @property
    def agrees(self) -> bool:
        return self.expected == self.actual

    def __str__(self) -> str:
        return (
            f"{self.knob}: settings say {self.expected!r}, native holds {self.actual!r}"
        )


def _expected_thread_stack_size() -> int:
    """The stack the native side applies for a THREAD_STACK_SIZE setting.

    0 means its own default, and a positive value below the native floor is
    raised to it rather than rejected: a stack too small for a real Python call
    chain overflows, which is not a failure a server can report.
    """
    configured = int(get_setting("THREAD_STACK_SIZE") or 0)
    if configured == 0:
        return NATIVE_DEFAULT_STACK_SIZE
    return max(configured, MIN_THREAD_STACK_SIZE)


def _expected_idle_timeout_ms() -> int | None:
    """The idle timeout the native side holds for the IDLE_TIMEOUT_MS setting:
    None (no limit) for None, otherwise the value clamped to the native ceiling."""
    configured = get_setting("IDLE_TIMEOUT_MS")
    if configured is None:
        return None
    return min(int(configured), MAX_IDLE_TIMEOUT_MS)


def compare_native_config(cfg: NativeConfigSnapshot) -> list[KnobComparison]:
    """Every knob the bridge is responsible for, settings against native.

    The expectations apply the native layer's own transformations — the
    clamps and the "0 means my default" readings — because the question is
    whether the value arrived, not whether the two sides use identical
    spellings for "unset".
    """
    json_depth = int(get_setting("JSON_MAX_DEPTH") or DEFAULT_JSON_MAX_DEPTH)
    backlog = int(get_setting("LISTEN_BACKLOG") or 0) or DEFAULT_LISTEN_BACKLOG
    comparisons = [
        KnobComparison(
            "http_server_model",
            str(get_setting("HTTP_SERVER_MODEL") or "threaded").lower(),
            cfg.http_server_model,
        ),
        KnobComparison(
            "thread_stack_size", _expected_thread_stack_size(), cfg.thread_stack_size
        ),
        KnobComparison(
            "cpu_budget",
            cpu_budget(str(get_setting("CPU_BUDGET") or "")),
            cfg.cpu_budget,
        ),
        KnobComparison("listen_backlog", backlog, cfg.listen_backlog),
        KnobComparison(
            "send_timeout_ms",
            min(
                int(get_setting("SEND_TIMEOUT_MS") or 0),
                MAX_IDLE_TIMEOUT_MS,
            ),
            cfg.send_timeout_ms,
        ),
        KnobComparison(
            "idle_timeout_ms", _expected_idle_timeout_ms(), cfg.idle_timeout_ms
        ),
        KnobComparison(
            "tcp_nodelay", bool(get_setting("TCP_NODELAY")), cfg.tcp_nodelay
        ),
        KnobComparison(
            "append_slash", bool(get_setting("APPEND_SLASH")), cfg.append_slash
        ),
        KnobComparison(
            "json_max_depth", min(json_depth, MAX_JSON_MAX_DEPTH), cfg.json_max_depth
        ),
        KnobComparison(
            "ws_send_high_water",
            int(get_setting("WS_SEND_HIGH_WATER") or DEFAULT_WS_SEND_HIGH_WATER),
            cfg.ws_send_high_water,
        ),
        KnobComparison(
            "ws_max_connections", resolve_ws_max_connections(), cfg.ws_max_connections
        ),
    ]
    # The worker count is a ceiling, not a promise: a host that could not give
    # the process every thread serves on the ones it got. So the comparison is
    # "never MORE than was asked for" — a smaller pool is reported by the pool
    # stats check, which owns that difference.
    requested = resolve_thread_count().resolved
    comparisons.append(
        KnobComparison(
            "thread_pool_size", requested, min(cfg.thread_pool_size, requested)
        )
    )
    # The shed cap only exists in the threaded model, and its auto state (0)
    # is a derivation (workers x 8) rather than a copied value; None (`none`,
    # never shed) is the native side's 0.
    named_pending = get_setting("HTTP_MAX_PENDING")
    if cfg.http_server_model == "reactor" or named_pending is None:
        comparisons.append(KnobComparison("max_pending", 0, cfg.max_pending))
    elif int(named_pending) > 0:
        comparisons.append(
            KnobComparison("max_pending", int(named_pending), cfg.max_pending)
        )
    else:
        comparisons.append(
            KnobComparison(
                "max_pending",
                cfg.thread_pool_size * NATIVE_MAX_PENDING_FACTOR,
                cfg.max_pending,
            )
        )
    # A reactor count of 0 means auto, and the snapshot then carries the group
    # count that was actually created — nothing to compare against.
    configured_reactors = int(get_setting("HTTP_REACTOR_COUNT") or 0)
    if configured_reactors > 0 and cfg.http_server_model == "reactor":
        comparisons.append(
            KnobComparison("reactor_count", configured_reactors, cfg.reactor_count)
        )
    return comparisons


@doctor_check("build", "native_config", order=50)
def check_native_config(ctx: DoctorContext) -> list[CheckResult]:
    """Report the configuration the native layer holds, not the one Python sent.

    Every knob the Zig side reads is published by the settings->native bridge,
    so a value set in Django settings reaches the server. This is the read-back
    half: without it a doctor run could only repeat the settings it had just
    read, which is exactly how nine knobs stayed unexported for as long as they
    did while being reported as the running configuration.
    """
    cfg = read_native_config()
    if not cfg.resolved:
        return [
            CheckResult(
                name="native_config",
                category="build",
                status=CheckStatus.SKIP,
                message="No native server started in this process",
                detail=(
                    "The native layer holds its compiled-in defaults until a "
                    "server starts, so there is nothing to read back. Run this "
                    "check against a process that is serving."
                ),
            )
        ]
    comparisons = compare_native_config(cfg)
    disagreements = [cmp for cmp in comparisons if not cmp.agrees]
    if disagreements:
        return [
            CheckResult(
                name="native_config",
                category="build",
                status=CheckStatus.FAIL,
                message=(
                    f"{len(disagreements)} of {len(comparisons)} native knobs "
                    "do not match the settings that configured them"
                ),
                detail="; ".join(str(cmp) for cmp in disagreements),
                hint=(
                    "The settings->native bridge (app._export_native_config) "
                    "runs at server start; a knob that disagrees was changed "
                    "after it, or is not carried by the bridge at all."
                ),
            )
        ]
    return [
        CheckResult(
            name="native_config",
            category="build",
            status=CheckStatus.PASS,
            message=f"All {len(comparisons)} native knobs match their settings",
            detail=(
                f"{cfg.http_server_model} model, {cfg.thread_pool_size} worker(s), "
                f"backlog {cfg.listen_backlog}, idle "
                f"{'none' if cfg.idle_timeout_ms is None else f'{cfg.idle_timeout_ms}ms'}, "
                f"send {cfg.send_timeout_ms}ms, JSON depth {cfg.json_max_depth}"
            ),
        )
    ]


#: The inventories the two bounds scanners maintain with `--write-allowlist`.
#: Reading them costs two file opens; rescanning the Zig and Python trees would
#: cost more than the doctor's whole budget, and the files ARE the audit record
#: — each is committed alongside every change that moves it.
BOUNDS_ALLOWLISTS: tuple[tuple[str, Path, str], ...] = (
    (
        "native",
        Path(__file__).resolve().parent.parent.parent
        / "scripts"
        / "native_bounds_allowlist.json",
        "scripts/check_native_bounds.py",
    ),
    (
        "python",
        Path(__file__).resolve().parent.parent.parent
        / "scripts"
        / "python_bounds_allowlist.json",
        "scripts/check_python_bounds.py",
    ),
)


@dataclass(frozen=True, slots=True)
class BoundsInventory:
    """What the last recorded bounds scan of one half found, by exposure."""

    half: str
    scanner: str
    present: bool
    high: int
    medium: int
    low: int
    #: Sites found only by following a request-derived value one call hop into
    #: a parameter. Reported, not yet refused — the number that says how much
    #: of the request path the direct-taint counts above were not asking about.
    one_hop: int = 0

    @property
    def total(self) -> int:
        return self.high + self.medium + self.low


def read_bounds_inventory(half: str, path: Path, scanner: str) -> BoundsInventory:
    """The recorded inventory of one half, or `present=False` when absent."""
    if not path.is_file():
        return BoundsInventory(
            half=half, scanner=scanner, present=False, high=0, medium=0, low=0
        )
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        entries = raw["entries"]
    except OSError, ValueError, KeyError:
        # blind-except: a malformed or unreadable inventory is reported as
        # absent rather than failing the whole doctor run over a scanner
        # artefact; the gate in tests/ is what enforces its shape.
        return BoundsInventory(
            half=half, scanner=scanner, present=False, high=0, medium=0, low=0
        )
    counts = {"high": 0, "medium": 0, "low": 0}
    for value in entries.values():
        exposure = str(value.get("exposure", "low"))
        counts[exposure] = counts.get(exposure, 0) + int(value.get("count", 1))
    one_hop = raw.get("one_hop")
    return BoundsInventory(
        half=half,
        scanner=scanner,
        present=True,
        high=counts["high"],
        medium=counts["medium"],
        low=counts["low"],
        one_hop=int(one_hop["unsatisfied"]) if isinstance(one_hop, dict) else 0,
    )


@dataclass(frozen=True, slots=True)
class ProofCoverage:
    """How many bounds proofs there are, and how many anything exercises."""

    total: int
    naming_a_constant: int
    exercised: int

    @property
    def unverified(self) -> int:
        """Names a constant, and no driver reaches it."""
        return self.naming_a_constant - self.exercised


def read_proof_coverage() -> ProofCoverage:
    """The recorded proof counts, summed across both halves.

    Read from the allowlists rather than recomputed: scanning both trees for
    comments costs seconds and the doctor has milliseconds. The gates re-derive
    the numbers from the sources on every run, so what is read here cannot be
    stale without something else already being red.
    """
    total = naming = exercised = 0
    for _half, path, _scanner in BOUNDS_ALLOWLISTS:
        if not path.is_file():
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            record = raw["proofs"]
            total += int(record["total"])
            naming += int(record["naming_a_constant"])
            exercised += int(record["exercised"])
        except OSError, ValueError, KeyError, TypeError:
            # blind-except: a half with no recorded proof block contributes
            # nothing rather than failing the check that reads the other.
            continue
    return ProofCoverage(total=total, naming_a_constant=naming, exercised=exercised)


def read_bounds_inventories() -> list[BoundsInventory]:
    """Both halves of the bounds record, native first."""
    return [
        read_bounds_inventory(half, path, scanner)
        for half, path, scanner in BOUNDS_ALLOWLISTS
    ]


@doctor_check("build", "bounds", order=25)
def check_bounds(ctx: DoctorContext) -> list[CheckResult]:
    """How much of the platform a request can still reach unbounded.

    All input is user controlled and can be anything at any time anywhere. In
    the native layer that means a fixed buffer sized for the input a function
    expected, one request away from being written past. In Python it means a
    number a client chose — a limit, an offset, a count, a term — that the
    process then obeys. Both scanners inventory their half ranked by whether a
    request can reach the site, and this reports both, so the count surfaces
    without anyone having to remember either command — which is the difference
    between an audit and a habit.
    """
    inventories = read_bounds_inventories()
    recorded = [inv for inv in inventories if inv.present]
    if not recorded:
        return [
            CheckResult(
                name="bounds",
                category="build",
                status=CheckStatus.SKIP,
                message="Bounds inventory not available",
                detail="scripts/*_bounds_allowlist.json are absent (installed package)",
            )
        ]
    detail = "; ".join(
        f"{inv.half} {inv.high} high, {inv.medium} medium, {inv.low} low"
        + (f", {inv.one_hop} one-hop (reported, not gated)" if inv.one_hop else "")
        + f" — uv run python {inv.scanner} --report"
        for inv in recorded
    )
    # Every zero above rests on proofs the gates accepted on sight. Say how many
    # there are, and how many of the ones naming a constant anything actually
    # exceeds by one — the difference is the part of the claim still taken on
    # trust, and an operator reading "no unbounded sites" should see it.
    proofs = read_proof_coverage()
    if proofs.total:
        detail += (
            f"; proofs {proofs.total}, {proofs.exercised} exercised, "
            f"{proofs.unverified} unverified — uv run hyper-test bounds_proofs"
        )
    unbounded = [inv for inv in recorded if inv.high]
    if unbounded:
        return [
            CheckResult(
                name="bounds",
                category="build",
                status=CheckStatus.WARN,
                message=(
                    ", ".join(f"{inv.high} {inv.half} site(s)" for inv in unbounded)
                    + " reachable from a request with no bound recorded"
                ),
                detail=detail,
            )
        ]
    return [
        CheckResult(
            name="bounds",
            category="build",
            status=CheckStatus.PASS,
            message="No high-exposure native or Python sites without a bound",
            detail=detail,
        )
    ]


@doctor_check("build", "native_extension", order=10)
def check_native_extension(ctx: DoctorContext) -> list[CheckResult]:
    """The native extension this process loaded: its file, the TLS library
    the database driver is linked against, the target it was compiled for
    (CPU level and, on macOS, the release it states as its minimum, from the
    record the binary carries), and whether this host's CPU runs that level.

    FAIL when the extension is compiled for x86-64-v3 and this host lacks a
    v3 feature (AVX2, FMA, BMI1/2, F16C, MOVBE, LZCNT): its first such
    instruction is an illegal-instruction crash. ``--json`` carries the target
    in ``detail`` and the CPU model as ``metric_value``."""
    so_path = Path(_native.__file__)
    data = so_path.read_bytes()
    size_mb = len(data) / (1024 * 1024)
    target = read_build_target(data)
    minimum = read_macos_minimum(data)
    v3 = host_supports_x86_64_v3()
    target_text = target.text if target is not None else "target not recorded"
    if minimum is not None:
        target_text += f", macOS minimum {'.'.join(str(n) for n in minimum)}"
    host_text = (
        "host CPU: not x86_64"
        if v3 is None
        else f"host CPU {'supports' if v3 else 'LACKS'} x86-64-v3"
    )
    # The TLS library the PostgreSQL driver is linked against: the one whose
    # security updates its connections depend on.
    detail = (
        f"{so_path.name} ({size_mb:.1f} MB), database TLS: {_native._tls_version()}; "
        f"built for {target_text}; {host_text}"
    )
    if target is not None and target.cpu == "x86_64_v3" and v3 is False:
        return [
            CheckResult(
                name="native_extension",
                category="build",
                status=CheckStatus.FAIL,
                message="The native extension is compiled for x86-64-v3 and this "
                "CPU does not run it",
                detail=detail,
                hint="Build it here (`uv run hyper-build`, which targets the host's "
                "CPU), or install it on an x86-64-v3 host (Haswell or newer)",
                metric_value=target.cpu,
            )
        ]
    return [
        CheckResult(
            name="native_extension",
            category="build",
            status=CheckStatus.PASS,
            message="Native extension loaded",
            detail=detail,
            metric_value=target.cpu if target is not None else "",
        )
    ]


@doctor_check("build", "build_mode", order=20)
def check_build_mode(ctx: DoctorContext) -> list[CheckResult]:
    """Which optimisation mode the loaded extension was built in. WARN for a
    Debug or other non-release build: correct, but far slower than the
    ReleaseFast/ReleaseSafe a deployment serves with."""
    if is_release_build:
        return [
            CheckResult(
                name="build_mode",
                category="build",
                status=CheckStatus.PASS,
                # The mode the extension reports, not "ReleaseFast" assumed from
                # a boolean: ReleaseSafe is a release too, and an operator
                # comparing numbers against ReleaseFast needs to know which one
                # is running.
                message=f"Release build ({build_mode})",
            )
        ]
    return [
        CheckResult(
            name="build_mode",
            category="build",
            status=CheckStatus.WARN,
            message=f"{build_mode} build detected",
            hint="Run: uv run hyper-build --install",
        )
    ]


#: Where the runner writes one JSON summary per run.
TEST_RUN_DIR = Path(__file__).resolve().parent.parent.parent / "logs" / "test_runs"


@dataclass(frozen=True, slots=True)
class LastSuiteRun:
    """The newest FULL suite run recorded on this machine, if there is one."""

    found: bool
    path: str
    variant: str
    optimize: str
    started: str
    files_failed: int


def read_last_full_run(run_dir: Path = TEST_RUN_DIR) -> LastSuiteRun:
    """The newest run summary that ran the WHOLE suite, newest file first.

    A pattern-filtered run is skipped: "the suite last ran under Debug" is only
    true of a run that ran the suite. Summaries written before the runner
    recorded a build mode are skipped for the same reason — they cannot answer
    the question, and defaulting them to production would put the answer people
    most need to doubt into the mouth of a run that never gave it.
    """
    absent = LastSuiteRun(
        found=False, path="", variant="", optimize="", started="", files_failed=0
    )
    if not run_dir.is_dir():
        return absent
    for path in sorted(run_dir.glob("*.json"), reverse=True):
        try:
            run = json.loads(path.read_text(encoding="utf-8"))["run"]
            if not run.get("full") or "native_build" not in run:
                continue
            return LastSuiteRun(
                found=True,
                path=path.name,
                variant=str(run["native_build"]),
                optimize=str(run.get("native_optimize", "")),
                started=str(run.get("started", "")),
                files_failed=int(run.get("totals", {}).get("files_failed", 0)),
            )
        except OSError, ValueError, KeyError, TypeError:
            # blind-except: a truncated or half-written summary (a run killed
            # mid-write) is one file to skip, not a reason to fail the check
            # that reads the others.
            continue
    return absent


@doctor_check("build", "last_suite_build", order=22)
def check_last_suite_build(ctx: DoctorContext) -> list[CheckResult]:
    """Which native build the suite was last run in full against.

    ReleaseFast compiles Zig's bounds, overflow and illegal-behaviour checks
    out, so a green full suite under it is silent about every one of them — an
    index past the end of a fixed buffer writes what it lands on and the run
    still passes. That is not a reason to stop running the production build; it
    is a reason for the mode to be part of the record rather than an assumption,
    so "the suite passes" can be read as the narrower claim it is.
    """
    last = read_last_full_run()
    if not last.found:
        return [
            CheckResult(
                name="last_suite_build",
                category="build",
                status=CheckStatus.SKIP,
                message="No full suite run recorded on this machine",
                detail="uv run hyper-test [--build=debug] writes logs/test_runs/*.json",
            )
        ]
    detail = f"{last.path} started {last.started}, {last.files_failed} file(s) failed"
    if last.files_failed:
        # The record this check reads carries the failure count, and grading
        # only the optimize mode meant reporting PASS "Last full suite ran
        # under Debug" with "2 file(s) failed" in the very same line. A reader
        # scanning the PASS column has to be able to trust it.
        return [
            CheckResult(
                name="last_suite_build",
                category="build",
                status=CheckStatus.WARN,
                message=(
                    f"Last full suite ran under {last.optimize} and "
                    f"{last.files_failed} file(s) failed"
                ),
                detail=detail,
                hint="Re-run the suite and fix the failures before shipping",
            )
        ]
    if last.variant == "release":
        return [
            CheckResult(
                name="last_suite_build",
                category="build",
                status=CheckStatus.WARN,
                message=(
                    f"Last full suite ran under {last.optimize} — Zig's bounds, "
                    "overflow and UB checks were compiled out"
                ),
                detail=detail,
                hint=(
                    "Run: uv run hyper-build --debug && uv run hyper-test --build=debug"
                ),
            )
        ]
    return [
        CheckResult(
            name="last_suite_build",
            category="build",
            status=CheckStatus.PASS,
            message=f"Last full suite ran under {last.optimize}",
            detail=detail,
        )
    ]


@doctor_check("build", "abi_match", order=30)
def check_abi_match(ctx: DoctorContext) -> list[CheckResult]:
    """Whether the extension's file is built for this interpreter's ABI (its
    extension suffix). FAIL on a mismatch: rebuild with
    `uv run hyper-build`."""
    so_name = Path(_native.__file__).name
    expected_suffix = importlib.machinery.EXTENSION_SUFFIXES[0]
    soabi = sysconfig.get_config_var("SOABI") or ""

    if expected_suffix in so_name:
        return [
            CheckResult(
                name="abi_match",
                category="build",
                status=CheckStatus.PASS,
                message=f"ABI matches Python {sys.version_info.major}.{sys.version_info.minor}",
                detail=soabi,
            )
        ]
    return [
        CheckResult(
            name="abi_match",
            category="build",
            status=CheckStatus.FAIL,
            message=f"ABI mismatch: {so_name} vs expected {expected_suffix}",
            hint="Rebuild: uv run hyper-build",
        )
    ]


@doctor_check("build", "lifetime", order=27)
def check_lifetime_primitives(ctx: DoctorContext) -> list[CheckResult]:
    """Do the two lifetime primitives still work on THIS build, right now.

    Both are single native calls whose whole value is a property of the running
    interpreter — that pinning an object stops it being reference counted, and
    that a thread slot is the calling thread's own. A build that loaded, that
    passes every other check in this category, and that silently fails either of
    those is the worst shape this platform can be in: every per-request path
    built on them stays correct and none of them scales, so nothing fails and
    only a throughput graph eventually says so.

    This therefore RUNS the primitives rather than inspecting them. It pins a
    fresh object and asks whether it is pinned, and it round-trips an object
    through a thread slot — the two facts everything above them rests on,
    checked at the moment somebody is asking what is wrong.
    """
    probe = _LifetimeProbe()
    if not is_immortal(immortal(probe)):
        return [
            CheckResult(
                name="lifetime",
                category="build",
                status=CheckStatus.FAIL,
                message="Pinning an object did not make it immortal",
                detail=(
                    "hyperdjango.immortal.immortal() returned and is_immortal() "
                    "still answers False for the same object, so every "
                    "process-lifetime table is being read through a reference "
                    "count all threads contend for."
                ),
                hint="Rebuild the native extension: uv run hyper-build",
            )
        ]

    slot = _DOCTOR_PROBE_SLOT
    _tls_set(slot, probe)
    held = _tls_get(slot)
    _tls_set(slot, None)
    if held is not probe:
        return [
            CheckResult(
                name="lifetime",
                category="build",
                status=CheckStatus.FAIL,
                message="A thread slot did not return what was put in it",
                detail=(
                    f"set then get on slot {slot} returned {held!r}; per-thread "
                    f"state is not being kept per thread."
                ),
                hint="Rebuild the native extension: uv run hyper-build",
            )
        ]

    return [
        CheckResult(
            name="lifetime",
            category="build",
            status=CheckStatus.PASS,
            message="Immortal pinning and native thread slots both work",
            detail=(
                f"{len(allocated_slots())}/{MAX_THREAD_SLOTS} thread slots and "
                f"{len(allocated_flags())}/{MAX_THREAD_FLAGS} thread flags "
                f"allocated"
            ),
        )
    ]


@doctor_check("build", "zig_version", order=40)
def check_zig_version(ctx: DoctorContext) -> list[CheckResult]:
    """Which Zig `hyper-build` would build with, measured against the floor
    `zig/build.zig.zon` states — or why there is none.

    The compiler is resolved exactly as the build resolves it
    (`_zig_toolchain.resolve_zig`: HYPER_ZIG, PATH, the repo-local toolchains,
    ~/.zig). A binary that does not run, or reports a version below the floor,
    is no compiler: reporting it as healthy is a broken toolchain called
    healthy in the category whose whole subject is build health. Without the
    `zig/` source tree (an installed wheel) there is nothing to build, so the
    check skips.
    """
    if not ZIG_MANIFEST.is_file():
        return [
            CheckResult(
                name="zig_version",
                category="build",
                status=CheckStatus.SKIP,
                message="No zig/ source tree beside the package: nothing to build",
            )
        ]
    floor = zig_floor()
    zig = resolve_zig()
    if zig is None:
        on_path = shutil.which("zig")
        found = zig_version(on_path) if on_path else None
        return [
            CheckResult(
                name="zig_version",
                category="build",
                status=CheckStatus.FAIL,
                message=f"No Zig >= {floor.text} found",
                detail=(
                    f"`zig` on PATH ({on_path}) reports {found}"
                    if found
                    else "checked HYPER_ZIG, PATH, .toolchain/zig*/, zig-*/, ~/.zig"
                ),
                hint=(
                    f"Install Zig {floor.text} (the floor zig/build.zig.zon states) "
                    "or run `make bootstrap`, which downloads the pinned one into "
                    ".toolchain/; the native extension cannot be built without it."
                ),
            )
        ]
    return [
        CheckResult(
            name="zig_version",
            category="build",
            status=CheckStatus.PASS,
            message=f"Zig {zig_version(zig)} (floor {floor.text})",
            detail=zig,
        )
    ]
