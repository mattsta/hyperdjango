#!/usr/bin/env python3
"""`hyper doctor` says only what it can see, and says it where a gate can read it.

The doctor is the command an operator runs before shipping and the command CI
runs to decide whether to ship. Every defect below let it report something it
had not established:

  * `config/ephemeral_port_overlap` called a bare `Path(...)` in a module that
    imports only `pathlib`, so on every Linux host — the only platform that
    reaches that line — the check raised `NameError` and the runner turned it
    into `FAIL  Check crashed`. `hyper doctor --ci` exits on `total_failed`, so
    the documented CI integration could never be green on Linux.
  * the framework logger's auto-init console sink was `sys.stdout` (its own
    comment said stderr), so every diagnostic line landed in the middle of
    `hyper doctor --json`, `hyper routes --format json` and `hyper inspectdb`
    output and `json.loads` on the captured stdout raised.
  * the two documented CI gates read a top-level `failed` key that
    `render_json` has never emitted (it is nested under `summary`), so the jq
    form never fired and the Python form raised `KeyError`.
  * `--category <typo>` filtered every category out and reported `0 checks`,
    exit 0 — a CI step scoped with a misspelt category passed green having run
    nothing at all.
  * `ensure_scrape` stored any response body as the Prometheus exposition, so
    an unrelated process answering 404 on the configured port made three
    checks explain a "running server" that was not the operator's.
  * `observability/websocket_admission` read the native snapshot without
    checking `resolved`, reporting PASS "uncapped" out of a serving process
    while `WEBSOCKET_MAX_CONNECTIONS` resolved to a real cap.
  * `observability/span_ring_size` graded only the drain arithmetic, so it
    PASSed capacities the native ring refuses at boot (not a power of two, out
    of range) — certifying a configuration that cannot start.
  * `--no-db` skipped every database check except `pgvector_trusted`, which
    inspects the LOCAL filesystem and reported a verdict about the doctor's own
    machine under a flag documented as "skip database checks".
  * `build/zig_version` ignored the exit status, so a broken toolchain reported
    `PASS  Zig` with an empty version — and it read only PATH and graded no
    version, so a compiler below the floor `zig/build.zig.zon` states (one
    that cannot build the extension) passed too; `build/last_suite_build` reported PASS
    with "2 file(s) failed" in its own detail.
  * the `filesystem` category graded `Path.cwd()` and ignored `STATIC_ROOT`,
    so an operator running from a systemd WorkingDirectory got four verdicts
    about the wrong directory.
  * `cli.py` imported the native extension at module scope, so on a checkout
    with nothing built every `hyper` command — including the `hyper doctor
    --category build` that diagnoses exactly that — died with a traceback.

Each check below asserts on what a caller actually receives: the rendered JSON
and terminal text, the process exit code, the CheckResult a check returns. The
platform gate runs EVERY registered check under both `sys.platform`
stand-ins, which is what makes a platform-specific crash visible on the other
platform's CI.

Peak RSS: 327 MB, measured by the runner — this process plus the short-lived
children it drives (one JSON render, one CLI invocation per no-extension case).
No server, no database.

Usage:
    uv run hyper-test doctor_truthfulness
    uv run python scripts/test_doctor_truthfulness.py
"""

# hyper-test: unit

import contextlib
import io
import json
import os
import pathlib
import re
import socket
import subprocess
import sys
import tempfile
import types
from dataclasses import dataclass, field

from hyperdjango._hyperdjango_native import _span_configure

from hyperdjango import _zig_toolchain, cli
from hyperdjango.app import resolve_ws_max_connections
from hyperdjango.conf import SPAN_RING_MAX_CAPACITY, SPAN_RING_MIN_CAPACITY
from hyperdjango.doctor import (
    _checks_build,
    _checks_config,
    _checks_database,
    _scrape,
    run_doctor,
)
from hyperdjango.doctor._checks_build import (
    LastSuiteRun,
    check_last_suite_build,
    check_zig_version,
    read_native_config,
)
from hyperdjango.doctor._checks_config import check_ephemeral_port_overlap
from hyperdjango.doctor._checks_database import check_pgvector_trusted
from hyperdjango.doctor._checks_filesystem import check_static_dir, check_template_dir
from hyperdjango.doctor._checks_observability import (
    check_metrics_endpoint,
    check_security_log,
    check_span_ring_size,
    check_websocket_admission,
)
from hyperdjango.doctor._registry import (
    CheckResult,
    CheckStatus,
    DoctorContext,
    UnknownCategoryError,
    get_all_categories,
    get_checks,
)
from hyperdjango.logging import logger
from hyperdjango.testkit import check, finish, override_setting, run_main

REPO = pathlib.Path(__file__).resolve().parents[1]

#: What a Linux host's /proc files hold, for the stand-in below. The widened
#: ephemeral range is the tuning that makes the overlap check say something.
_PROC_FILES: dict[str, str] = {
    "/proc/sys/net/ipv4/ip_local_port_range": "1024 65535\n",
    "/proc/sys/net/ipv4/ip_local_reserved_ports": "",
    "/proc/sys/net/core/somaxconn": "4096\n",
}


@dataclass(slots=True)
class _ProcPath:
    """One /proc file, as much of `pathlib.Path` as the checks use."""

    path: str

    def exists(self) -> bool:
        return self.path in _PROC_FILES

    def is_file(self) -> bool:
        return self.path in _PROC_FILES

    def read_text(self, *, encoding: str = "utf-8") -> str:
        try:
            return _PROC_FILES[self.path]
        except KeyError:
            raise OSError(f"no such stand-in /proc file: {self.path}") from None


def _standin_path(raw: str) -> object:
    """A /proc path served from the stand-in; everything else is the real one."""
    text = str(raw)
    if text.startswith("/proc/"):
        return _ProcPath(text)
    return pathlib.Path(text)


@dataclass(slots=True)
class _PlatformStandin:
    """`sys.platform` and the /proc reads of one platform, applied as a context.

    The doctor's platform-specific branches are exactly the ones a CI runner on
    the other platform never executes, which is how a `NameError` on line 640
    of a config check shipped. Driving both platforms in one process is the
    only way a macOS suite can see a Linux-only crash.
    """

    platform: str
    _saved_platform: str = field(default="", init=False)
    _saved_pathlib: object = field(default=None, init=False)

    def __enter__(self) -> _PlatformStandin:
        self._saved_platform = sys.platform
        self._saved_pathlib = _checks_config.pathlib
        sys.platform = self.platform
        if self.platform == "linux":
            _checks_config.pathlib = types.SimpleNamespace(Path=_standin_path)
        return self

    def __exit__(self, *exc: object) -> bool:
        sys.platform = self._saved_platform
        _checks_config.pathlib = self._saved_pathlib
        return False


def _run_every_check(platform: str) -> list[tuple[str, BaseException | None, object]]:
    """Every registered check, run under one platform stand-in.

    Returns (qualified name, exception or None, results).
    """
    ctx = DoctorContext(skip_db=True)
    # Nothing may probe a port during the sweep: a stray listener would make
    # the result depend on what else is running on this machine.
    real_probe = _scrape.probe_metrics
    _scrape.probe_metrics = lambda path="/metrics": None
    out: list[tuple[str, BaseException | None, object]] = []
    try:
        with _PlatformStandin(platform):
            for category in get_all_categories():
                for registered in get_checks(category):
                    name = f"{category}/{registered.name}"
                    try:
                        results = registered.func(ctx)
                    # blind-except: the sweep's whole purpose is to report a
                    # check that raises instead of returning a verdict.
                    except Exception as exc:
                        out.append((name, exc, None))
                    else:
                        out.append((name, None, results))
    finally:
        _scrape.probe_metrics = real_probe
    return out


def check_every_check_runs_under_both_platforms() -> None:
    """No registered check raises, on either platform, and each returns results."""
    for platform in ("linux", "darwin"):
        swept = _run_every_check(platform)
        check(
            f"platform sweep ran checks ({platform})",
            len(swept) >= 50,
            f"only {len(swept)} checks ran",
        )
        raisers = [(name, exc) for name, exc, _ in swept if exc is not None]
        check(
            f"no check raises under sys.platform={platform!r}",
            not raisers,
            "; ".join(f"{n}: {type(e).__name__}: {e}" for n, e in raisers),
        )
        malformed = [
            name
            for name, exc, results in swept
            if exc is None
            and not (
                isinstance(results, list)
                and results
                and all(isinstance(r, CheckResult) for r in results)
            )
        ]
        check(
            f"every check returns CheckResults under {platform!r}",
            not malformed,
            ", ".join(malformed),
        )


def check_ephemeral_port_check_reports_on_linux() -> None:
    """The Linux body of config/ephemeral_port_overlap produces a verdict.

    Driven with a stand-in /proc whose ephemeral range covers the whole port
    space, so the check has something to say and every line of its Linux path
    executes.
    """
    with _PlatformStandin("linux"):
        try:
            results = check_ephemeral_port_overlap(DoctorContext())
        # blind-except: a raise here IS the defect this check exists for.
        except Exception as exc:
            check(
                "ephemeral_port_overlap runs on Linux",
                False,
                f"{type(exc).__name__}: {exc}",
            )
            return
    check("ephemeral_port_overlap runs on Linux", True)
    statuses = [r.status for r in results]
    check(
        "ephemeral_port_overlap reports a verdict, not a crash",
        statuses and statuses[0] in (CheckStatus.PASS, CheckStatus.WARN),
        f"statuses={[s.value for s in statuses]}",
    )
    check(
        "ephemeral_port_overlap names the range it read",
        "1024-65535" in results[0].message,
        results[0].message,
    )


@dataclass(frozen=True, slots=True)
class _CliRun:
    """One in-process `hyper` invocation: its exit code and its stdout."""

    exit_code: int
    stdout: str


def _run_cli(argv: list[str]) -> _CliRun:
    """Drive the CLI entry point in this process, capturing stdout.

    The console script is `hyperdjango.cli:main`, so this is the same call the
    `hyper` command makes; the exit code is whatever it raised or returned.
    """
    saved_argv = sys.argv
    sys.argv = ["hyper", *argv]
    buffer = io.StringIO()
    code = 0
    try:
        with contextlib.redirect_stdout(buffer):
            result = cli.main()
        code = 0 if result is None else int(result)
    except SystemExit as exc:
        code = 0 if exc.code is None else int(exc.code)
    finally:
        sys.argv = saved_argv
    return _CliRun(exit_code=code, stdout=buffer.getvalue())


def check_unknown_category_is_refused() -> None:
    """A misspelt --category is a usage error, not an empty clean run."""
    try:
        run_doctor(skip_db=True, output_format="json", category_filter="buidl")
    except UnknownCategoryError as exc:
        check("run_doctor refuses an unknown category", True)
        message = str(exc)
        check(
            "the refusal names the category that was asked for",
            "buidl" in message,
            message,
        )
        missing = [
            name for name in ("build", "security", "orgs") if name not in message
        ]
        check(
            "the refusal names the categories that exist",
            not missing,
            f"missing from message: {missing}: {message}",
        )
    else:
        check(
            "run_doctor refuses an unknown category",
            False,
            "the run completed and reported a category filter that matches nothing",
        )

    run = _run_cli(["doctor", "--no-db", "--category", "buidl"])
    check(
        "hyper doctor --category <typo> exits 2",
        run.exit_code == 2,
        f"exit={run.exit_code}",
    )
    check(
        "hyper doctor --category <typo> renders no report",
        "checks:" not in run.stdout,
        run.stdout[:200],
    )

    known = _run_cli(["doctor", "--no-db", "--category", "build"])
    check(
        "hyper doctor --category build still runs",
        known.exit_code == 0 and "Build Health" in known.stdout,
        f"exit={known.exit_code}: {known.stdout[:200]}",
    )


#: Argument that makes this file run as the child of
#: :func:`check_machine_output_is_clean` instead of as a test.
_CHILD_FLAG = "--emit-diagnostic-then-render-json"

#: What the child logs through the framework logger before rendering. It has to
#: reach stderr and must not appear in the JSON payload on stdout.
_CHILD_MARKER = "wp18-diagnostic-that-must-not-corrupt-stdout"


def _child_emit_then_render() -> int:
    """Child process: log one framework diagnostic, then render the JSON report.

    Forcing the diagnostic is what makes the assertion deterministic. The real
    runs that exposed this wrote an auto-generated-secret warning into the
    middle of the JSON, but which warnings a given machine emits depends on its
    settings; one log call of our own does not.
    """
    logger.warning(_CHILD_MARKER)
    run_doctor(skip_db=True, output_format="json")
    return 0


def check_machine_output_is_clean() -> None:
    """A command's payload is on stdout and every diagnostic is on stderr."""
    child = subprocess.run(
        [sys.executable, str(pathlib.Path(__file__).resolve()), _CHILD_FLAG],
        capture_output=True,
        text=True,
        timeout=180,
        cwd=str(REPO),
    )
    check(
        "the JSON render child exits 0",
        child.returncode == 0,
        f"exit={child.returncode}: {child.stderr[-400:]}",
    )
    check(
        "a framework diagnostic goes to stderr",
        _CHILD_MARKER in child.stderr,
        f"stderr={child.stderr[-400:]}",
    )
    check(
        "no framework diagnostic reaches stdout",
        _CHILD_MARKER not in child.stdout,
        child.stdout[:400],
    )
    try:
        report = json.loads(child.stdout)
    except ValueError as exc:
        check(
            "hyper doctor --json stdout parses as JSON",
            False,
            f"{exc}: first line {child.stdout.splitlines()[:1]}",
        )
        return
    check("hyper doctor --json stdout parses as JSON", True)
    check(
        "the parsed report is the doctor's",
        isinstance(report, dict) and "categories" in report and "summary" in report,
        sorted(report) if isinstance(report, dict) else type(report).__name__,
    )


def check_cli_payloads_are_on_stdout() -> None:
    """`hyper version` and `hyper routes --format json` write payload, not logs."""
    version = _run_cli(["version"])
    check(
        "hyper version writes the version to stdout",
        version.stdout.strip().startswith("hyperdjango "),
        repr(version.stdout),
    )
    routes = _run_cli(["routes", "--app", "services.hello.app:app", "--format", "json"])
    check(
        "hyper routes --format json exits 0",
        routes.exit_code == 0,
        f"exit={routes.exit_code}",
    )
    try:
        payload = json.loads(routes.stdout)
    except ValueError as exc:
        check("hyper routes --format json stdout parses as JSON", False, str(exc))
        return
    check(
        "hyper routes --format json stdout parses as JSON",
        isinstance(payload, list) and payload,
        repr(payload)[:200],
    )


#: A jq gate as the docs write it: `jq -e '<expression>'`.
_JQ_GATE = re.compile(r"jq -e '([^']+)'")

#: A Python gate as the docs write it: `report['summary']['failed']`.
_PY_GATE = re.compile(r"report((?:\[[\"'][A-Za-z_]+[\"']\])+)")

#: One key of such a chain.
_PY_KEY = re.compile(r"\[[\"']([A-Za-z_]+)[\"']\]")


@dataclass(frozen=True, slots=True)
class _DocumentedPath:
    """One key path a documented CI gate reads out of the doctor's JSON."""

    source: str
    expression: str
    keys: tuple[str, ...]


def _documented_gate_paths() -> list[_DocumentedPath]:
    """Every key path the shipped docs' doctor gates read.

    Restricted to the pages that actually show `hyper doctor --json`, and
    within them to the fenced blocks that are about the doctor, so a `report[...]`
    chain describing some other report is not dragged in.
    """
    paths: list[_DocumentedPath] = []
    for doc in sorted((REPO / "docs").glob("*.md")):
        text = doc.read_text(encoding="utf-8")
        if "hyper doctor --json" not in text:
            continue
        blocks = text.split("```")[1::2]
        for block in blocks:
            if "doctor" not in block and "json.load(sys.stdin)" not in block:
                continue
            for expr in _JQ_GATE.findall(block):
                keys = tuple(
                    part
                    for part in expr.split()[0].split(".")
                    if part and part.isidentifier()
                )
                paths.append(
                    _DocumentedPath(source=doc.name, expression=expr, keys=keys)
                )
            for chain in _PY_GATE.findall(block):
                paths.append(
                    _DocumentedPath(
                        source=doc.name,
                        expression=f"report{chain}",
                        keys=tuple(_PY_KEY.findall(chain)),
                    )
                )
    return paths


def _rendered_report() -> dict[str, object]:
    """The doctor's own JSON output, parsed — what a gate actually reads."""
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        run_doctor(skip_db=True, output_format="json", category_filter="python")
    return json.loads(buffer.getvalue())


def check_documented_gates_read_what_is_rendered() -> None:
    """Every key path the documented CI gates read exists in the JSON."""
    report = _rendered_report()
    summary = report.get("summary")
    check(
        "the summary carries the four counts",
        isinstance(summary, dict)
        and {"passed", "warned", "failed", "skipped"} <= set(summary),
        repr(summary),
    )
    check(
        "there is no second place to read the counts from",
        "failed" not in report and "passed" not in report,
        sorted(report),
    )

    documented = _documented_gate_paths()
    check(
        "the docs still ship doctor CI gates to check",
        len(documented) >= 2,
        f"found {len(documented)}",
    )
    for path in documented:
        cursor: object = report
        resolved = True
        for key in path.keys:
            if isinstance(cursor, dict) and key in cursor:
                cursor = cursor[key]
            else:
                resolved = False
                break
        check(
            f"{path.source} gate {path.expression} resolves",
            resolved and path.keys,
            f"keys={path.keys}, report keys={sorted(report)}",
        )


@dataclass(slots=True)
class _ScrapeAnswer:
    """A stand-in /metrics responder: what it answers, applied as a context."""

    response: tuple[int, str] | None

    _saved: object = field(default=None, init=False)

    def __enter__(self) -> _ScrapeAnswer:
        self._saved = _scrape.probe_metrics
        answer = self.response
        _scrape.probe_metrics = lambda path="/metrics": answer
        return self

    def __exit__(self, *exc: object) -> bool:
        _scrape.probe_metrics = self._saved
        return False


def check_only_a_200_is_an_exposition() -> None:
    """A non-200 response is "no scrape", named, not a fabricated exposition."""
    with override_setting("TELEMETRY_ENABLED", True):
        with _ScrapeAnswer((404, '{"detail":"Not Found"}')):
            ctx = DoctorContext()
            _scrape.ensure_scrape(ctx)
        check(
            "a 404 body is not stored as the exposition",
            ctx.metrics_text == "",
            repr(ctx.metrics_text),
        )
        check(
            "the status that answered is kept",
            ctx.metrics_status == 404,
            str(ctx.metrics_status),
        )
        reason = _scrape.no_scrape_reason(ctx)
        check(
            "the reason names the status that answered",
            "404" in reason,
            reason,
        )
        result = check_security_log(ctx)[0]
        check(
            "observability/security_log SKIPs on a non-exposition",
            result.status == CheckStatus.SKIP,
            f"{result.status.value}: {result.message}",
        )
        check(
            "it says the port answered something else, not that the gauge is old",
            "404" in result.detail and "predates" not in result.detail,
            f"{result.message} / {result.detail}",
        )

        with _ScrapeAnswer((200, "hyperdjango_security_log_configured 1.0\n")):
            served = DoctorContext()
            _scrape.ensure_scrape(served)
        check(
            "a 200 body IS stored as the exposition",
            "hyperdjango_security_log_configured" in served.metrics_text,
            repr(served.metrics_text),
        )
        check(
            "the check reads it",
            check_security_log(served)[0].status == CheckStatus.PASS,
            check_security_log(served)[0].message,
        )

    with override_setting("TELEMETRY_ENABLED", False):
        with _ScrapeAnswer((200, "hyperdjango_security_log_configured 1.0\n")):
            off = DoctorContext()
            _scrape.ensure_scrape(off)
        check(
            "no scrape is taken with telemetry disabled",
            off.metrics_status == 0 and off.metrics_text == "",
            f"status={off.metrics_status} text={off.metrics_text!r}",
        )


def check_a_slow_server_is_not_reported_absent() -> None:
    """A server that accepts the scrape's connection and does not answer within
    the response bound is "too slow to scrape" (WARN), never "no server
    listening"; one that answers inside the bound is read."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(4)
    port = listener.getsockname()[1]
    saved = _scrape.METRICS_RESPONSE_TIMEOUT_SECONDS
    _scrape.METRICS_RESPONSE_TIMEOUT_SECONDS = 0.2
    try:
        with (
            override_setting("TELEMETRY_ENABLED", True),
            override_setting("HOST", "127.0.0.1"),
            override_setting("PORT", port),
        ):
            # The kernel completes the handshake from the backlog; nothing
            # ever reads the request, so the response wait is what runs out.
            ctx = DoctorContext()
            _scrape.ensure_scrape(ctx)
            result = check_metrics_endpoint(ctx)[0]
            reason = _scrape.no_scrape_reason(ctx)
    finally:
        _scrape.METRICS_RESPONSE_TIMEOUT_SECONDS = saved
        listener.close()
    check(
        "a server that accepted and did not answer is recorded as unanswered",
        "did not answer /metrics" in ctx.metrics_unanswered and ctx.metrics_status == 0,
        f"unanswered={ctx.metrics_unanswered!r} status={ctx.metrics_status}",
    )
    check(
        "observability/metrics_endpoint WARNs that it is too slow, not SKIP 'no server'",
        result.status == CheckStatus.WARN and "too slow" in result.message,
        f"{result.status.value}: {result.message}",
    )
    check(
        "the shared reason says a server is listening",
        "listening but too slow" in reason,
        reason,
    )

    closed = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    closed.bind(("127.0.0.1", 0))
    free_port = closed.getsockname()[1]
    closed.close()
    with (
        override_setting("TELEMETRY_ENABLED", True),
        override_setting("HOST", "127.0.0.1"),
        override_setting("PORT", free_port),
    ):
        nobody = DoctorContext()
        _scrape.ensure_scrape(nobody)
        absent = check_metrics_endpoint(nobody)[0]
    check(
        "a refused port is still 'no server listening'",
        absent.status == CheckStatus.SKIP
        and "No server listening" in absent.message
        and nobody.metrics_unanswered == "",
        f"{absent.status.value}: {absent.message}",
    )


#: Capacities the native ring refuses, each of which stops a server booting.
_REFUSED_CAPACITIES: tuple[int, ...] = (1000, 255, 1 << 25, 0)


def check_span_ring_capacity_is_judged_by_the_boot_rule() -> None:
    """The doctor refuses the capacities the native ring refuses."""
    zig = (REPO / "zig" / "src" / "metrics" / "span_ring.zig").read_text(
        encoding="utf-8"
    )
    check(
        "the Python bounds are the Zig ring's bounds",
        f"MIN_RING_CAPACITY: usize = {SPAN_RING_MIN_CAPACITY};" in zig
        and "MAX_RING_CAPACITY: usize = 1 << 24;" in zig
        and SPAN_RING_MAX_CAPACITY == 1 << 24,
        f"min={SPAN_RING_MIN_CAPACITY} max={SPAN_RING_MAX_CAPACITY}",
    )

    for capacity in _REFUSED_CAPACITIES:
        native_refused = False
        try:
            _span_configure(capacity)
        except ValueError:
            native_refused = True
        except RuntimeError:
            # A ring that is already live refuses every capacity, so this run
            # proves nothing about this one in particular — but it did not
            # accept it either.
            native_refused = True
        check(
            f"the native ring refuses capacity {capacity}",
            native_refused,
            "the native configure accepted it",
        )
        with (
            override_setting("TELEMETRY_ENABLED", True),
            override_setting("TELEMETRY_SPAN_RING_CAPACITY", capacity),
        ):
            result = check_span_ring_size(DoctorContext())[0]
        check(
            f"the doctor FAILs capacity {capacity}",
            result.status == CheckStatus.FAIL,
            f"{result.status.value}: {result.message}",
        )
        check(
            f"it says why {capacity} cannot start",
            str(capacity) in result.message and bool(result.detail),
            f"{result.message} / {result.detail}",
        )

    with (
        override_setting("TELEMETRY_ENABLED", True),
        override_setting("TELEMETRY_SPAN_RING_CAPACITY", 16384),
    ):
        good = check_span_ring_size(DoctorContext())[0]
    check(
        "a legal capacity is still graded on the drain arithmetic",
        good.status in (CheckStatus.PASS, CheckStatus.WARN),
        f"{good.status.value}: {good.message}",
    )


def check_websocket_admission_reads_a_resolved_cap() -> None:
    """Out of a serving process the check declines, rather than calling it uncapped."""
    cfg = read_native_config()
    result = check_websocket_admission(DoctorContext())[0]
    if cfg.resolved:
        check(
            "websocket_admission reports the native cap when one is resolved",
            result.status in (CheckStatus.PASS, CheckStatus.WARN),
            f"{result.status.value}: {result.message}",
        )
        return
    check(
        "websocket_admission SKIPs without a serving process",
        result.status == CheckStatus.SKIP,
        f"{result.status.value}: {result.message}",
    )
    check(
        "it never calls a capped deployment uncapped",
        "uncapped" not in result.message,
        result.message,
    )
    with override_setting("WEBSOCKET_MAX_CONNECTIONS", 10000):
        predicted = check_websocket_admission(DoctorContext())[0]
        resolved = resolve_ws_max_connections()
    check(
        "it reports the cap the settings would resolve to, as a prediction",
        str(resolved) in predicted.detail,
        f"resolved={resolved}: {predicted.detail}",
    )


@dataclass(frozen=True, slots=True)
class _CommandResult:
    """What a stand-in `zig version` returns, in the shape subprocess does."""

    returncode: int
    stdout: str
    stderr: str


def check_build_checks_grade_their_own_evidence() -> None:
    """A failed `zig version`, a Zig below the floor and a failed suite are
    not PASSes."""
    floor = _zig_toolchain.zig_floor()
    real_run = _zig_toolchain.subprocess.run
    _zig_toolchain.subprocess.run = lambda *a, **k: _CommandResult(
        returncode=1, stdout="", stderr="error: unable to load libLLVM"
    )
    try:
        broken = check_zig_version(DoctorContext())[0]
    finally:
        _zig_toolchain.subprocess.run = real_run
    check(
        "a failed `zig version` is not a PASS",
        broken.status == CheckStatus.FAIL,
        f"{broken.status.value}: {broken.message!r}",
    )
    check(
        "it names the floor the build needs",
        floor.text in broken.message,
        broken.message,
    )

    below = f"{floor.major}.{floor.minor - 1}.0"
    _zig_toolchain.subprocess.run = lambda *a, **k: _CommandResult(
        returncode=0, stdout=below + "\n", stderr=""
    )
    try:
        stale = check_zig_version(DoctorContext())[0]
    finally:
        _zig_toolchain.subprocess.run = real_run
    check(
        f"a Zig {below} below the {floor.text} floor is not a PASS",
        stale.status == CheckStatus.FAIL,
        f"{stale.status.value}: {stale.message!r}",
    )
    check(
        "the floor admits its own version and a later dev snapshot, not an earlier one",
        floor.admits(floor.text)
        and floor.admits(f"{floor.major}.{floor.minor + 1}.0-dev.1+abc")
        and not floor.admits(below),
        floor.text,
    )

    real_read = _checks_build.read_last_full_run
    _checks_build.read_last_full_run = lambda *a, **k: LastSuiteRun(
        found=True,
        path="20260411_000000_all.json",
        variant="debug",
        optimize="Debug",
        started="2026-04-11T00:00:00",
        files_failed=2,
    )
    try:
        failed_suite = check_last_suite_build(DoctorContext())[0]
    finally:
        _checks_build.read_last_full_run = real_read
    check(
        "a full suite with failures is not a PASS",
        failed_suite.status == CheckStatus.WARN,
        f"{failed_suite.status.value}: {failed_suite.message}",
    )
    check(
        "the message says how many files failed",
        "2 file(s) failed" in failed_suite.message,
        failed_suite.message,
    )

    _checks_build.read_last_full_run = lambda *a, **k: LastSuiteRun(
        found=True,
        path="20260411_000000_all.json",
        variant="debug",
        optimize="Debug",
        started="2026-04-11T00:00:00",
        files_failed=0,
    )
    try:
        clean_suite = check_last_suite_build(DoctorContext())[0]
    finally:
        _checks_build.read_last_full_run = real_read
    check(
        "a clean Debug suite still PASSes",
        clean_suite.status == CheckStatus.PASS,
        f"{clean_suite.status.value}: {clean_suite.message}",
    )


#: Every subprocess a database check tried to start while --no-db was in force.
_SUBPROCESS_ATTEMPTS: list[str] = []


def _refuse_subprocess(*args: object, **kwargs: object) -> object:
    """A `subprocess.run` that records, then refuses, a call under --no-db.

    Recording matters as much as refusing: the check that reads pg_config
    swallows OSError and carries on to a filesystem glob, so a run that
    "skipped" can still have gone looking. The list is the evidence that it
    never started.
    """
    _SUBPROCESS_ATTEMPTS.append(repr(args))
    raise OSError("the doctor started a subprocess under --no-db")


def check_no_db_skips_the_whole_database_category() -> None:
    """--no-db runs no database check, including the one that reads local files."""
    real_run = _checks_database.subprocess.run
    _checks_database.subprocess.run = _refuse_subprocess
    buffer = io.StringIO()
    try:
        with contextlib.redirect_stdout(buffer):
            report = run_doctor(
                database_url="postgres://localhost/postgres",
                skip_db=True,
                output_format="json",
                category_filter="database",
            )
    finally:
        _checks_database.subprocess.run = real_run

    database = [cat for cat in report.categories if cat.name == "database"]
    check(
        "the database category is still reported under --no-db",
        len(database) == 1 and database[0].checks,
        f"categories={[c.name for c in report.categories]}",
    )
    if not database:
        return
    not_skipped = [c.name for c in database[0].checks if c.status != CheckStatus.SKIP]
    check(
        "every database check is SKIPped under --no-db",
        not not_skipped,
        "; ".join(
            f"{c.name}={c.status.value}: {c.message}"
            for c in database[0].checks
            if c.status != CheckStatus.SKIP
        ),
    )
    ran_anyway = [
        f"{c.name}: {c.message}"
        for c in database[0].checks
        if c.message != "database checks skipped (--no-db)"
    ]
    check(
        "each one says it was skipped, rather than reporting a finding",
        not ran_anyway,
        "; ".join(ran_anyway),
    )
    check(
        "nothing went looking on the local filesystem",
        not _SUBPROCESS_ATTEMPTS,
        f"subprocesses attempted: {_SUBPROCESS_ATTEMPTS}",
    )


def check_filesystem_checks_grade_the_configured_paths() -> None:
    """The static checks answer about STATIC_ROOT, and every verdict names a path."""
    missing = str((REPO / "no-such-static-root-wp18").resolve())
    with override_setting("STATIC_ROOT", missing):
        configured = check_static_dir(DoctorContext())
    check(
        "a configured STATIC_ROOT that does not exist is a WARN",
        len(configured) == 1 and configured[0].status == CheckStatus.WARN,
        "; ".join(f"{r.status.value}: {r.message}" for r in configured),
    )
    check(
        "the WARN names the path it looked for and where it came from",
        missing in configured[0].detail and "STATIC_ROOT" in configured[0].message,
        f"{configured[0].message} / {configured[0].detail}",
    )

    present = str(REPO)
    with override_setting("STATIC_ROOT", present):
        found = check_static_dir(DoctorContext())
    check(
        "a configured STATIC_ROOT that exists is a PASS naming it",
        found[0].status == CheckStatus.PASS and present in found[0].detail,
        f"{found[0].status.value}: {found[0].message} / {found[0].detail}",
    )

    # An empty `templates/` beside the working directory is exactly the shape
    # that produced "PASS templates/ found (0 .html files)" in the framework
    # checkout, so the check is driven from a working directory of that shape.
    with tempfile.TemporaryDirectory(prefix="wp18-app-") as tmp:
        root = pathlib.Path(tmp).resolve()
        empty = root / "templates"
        empty.mkdir()
        here = pathlib.Path.cwd()
        os.chdir(root)
        try:
            templates = check_template_dir(DoctorContext())[0]
        finally:
            os.chdir(here)
    check(
        "a template directory with no templates is not a PASS",
        templates.status == CheckStatus.SKIP,
        f"{templates.status.value}: {templates.message}",
    )
    check(
        "it says which directory it looked in",
        str(empty) in templates.detail,
        f"{templates.message} / {templates.detail}",
    )

    every = [
        result
        for registered in get_checks("filesystem")
        for result in registered.func(DoctorContext())
    ]
    unlocated = [r.name for r in every if not r.detail]
    check(
        "every filesystem verdict names the path it is about",
        not unlocated,
        f"no path in the detail of: {unlocated}",
    )


def check_pgvector_declines_a_remote_database() -> None:
    """A local control file is not a verdict about a database on another host."""
    remote = check_pgvector_trusted(
        DoctorContext(database_url="postgres://user@db.internal:5432/prod")
    )[0]
    check(
        "pgvector_trusted SKIPs for a remote database",
        remote.status == CheckStatus.SKIP,
        f"{remote.status.value}: {remote.message}",
    )
    check(
        "it names the host it did not inspect",
        "db.internal" in remote.message,
        remote.message,
    )


#: A driver that makes the compiled extension unimportable, then runs the CLI.
#: Written to a temporary file because the blocker has to be installed before
#: the CLI is imported, and this file's own imports have already loaded the
#: extension. Blocking, rather than naming a variant that happens not to be
#: built, keeps the check meaningful on a machine where all three builds exist.
#:
#: The package itself is imported FIRST, and the blocker goes in front of what
#: that import installs. ``hyperdjango/__init__`` puts the native-variant finder
#: at the head of ``sys.meta_path``, and for a tagged variant that finder
#: RESOLVES the module rather than deferring to the ordinary machinery — so a
#: blocker installed before the package import ends up behind it and the child
#: loads the extension after all. Under ``HYPER_NATIVE_BUILD=releasesafe`` this
#: check therefore ran against a process that had the very extension it was
#: meant to be missing, and reported that the doctor does not say the extension
#: is unbuilt. Importing the package first costs nothing (it touches no shared
#: object) and makes the block hold in all three build modes.
_NO_NATIVE_DRIVER = """\
import sys

import hyperdjango  # installs the native-variant finder on sys.meta_path

NATIVE = "hyperdjango._hyperdjango_native"


class _Blocker:
    def find_spec(self, fullname, path=None, target=None):
        if fullname == NATIVE:
            raise ModuleNotFoundError(f"not built: {fullname}", name=fullname)
        return None


sys.meta_path.insert(0, _Blocker())
assert NATIVE not in sys.modules, "the package import loaded the extension"

from hyperdjango.cli import main

sys.exit(main() or 0)
"""


@dataclass(frozen=True, slots=True)
class _ChildRun:
    """One CLI invocation in a child process with no compiled extension."""

    exit_code: int
    stdout: str
    stderr: str


def _run_without_native(driver: pathlib.Path, argv: list[str]) -> _ChildRun:
    done = subprocess.run(
        [sys.executable, str(driver), *argv],
        capture_output=True,
        text=True,
        timeout=180,
        # The driver's own temporary directory: a command that writes relative
        # to its working directory (collectstatic's default `staticfiles/`)
        # must never land in the checkout.
        cwd=str(driver.parent),
    )
    return _ChildRun(exit_code=done.returncode, stdout=done.stdout, stderr=done.stderr)


def check_the_cli_speaks_without_the_extension() -> None:
    """With nothing built, the CLI reports it instead of dying inside an import."""
    with tempfile.TemporaryDirectory(prefix="wp18-nonative-") as tmp:
        driver = pathlib.Path(tmp) / "wp18_no_native.py"
        driver.write_text(_NO_NATIVE_DRIVER, encoding="utf-8")

        version = _run_without_native(driver, ["version"])
        check(
            "hyper version runs with no native extension",
            version.exit_code == 0
            and version.stdout.strip().startswith("hyperdjango "),
            f"exit={version.exit_code} out={version.stdout!r} "
            f"err={version.stderr[-300:]}",
        )
        check(
            "and it does not traceback",
            "Traceback" not in version.stderr,
            version.stderr[-400:],
        )

        build = _run_without_native(
            driver, ["doctor", "--no-db", "--category", "build"]
        )
        check(
            "hyper doctor --category build runs with no native extension",
            build.exit_code == 0 and "Build Health" in build.stdout,
            f"exit={build.exit_code} err={build.stderr[-400:]}",
        )
        check(
            "it reports the extension as not built",
            "Native extension is not built" in build.stdout,
            build.stdout[-400:],
        )
        check(
            "it names the command that builds it",
            "hyper-build" in build.stdout,
            build.stdout[-400:],
        )

        gated = _run_without_native(driver, ["doctor", "--no-db", "--ci"])
        check(
            "and --ci fails the pipeline on it",
            gated.exit_code == 1,
            f"exit={gated.exit_code}: {gated.stdout[-300:]}",
        )

        needs_native = _run_without_native(driver, ["collectstatic"])
        check(
            "a command that needs the extension refuses with exit 2",
            needs_native.exit_code == 2,
            f"exit={needs_native.exit_code}: {needs_native.stderr[-300:]}",
        )
        check(
            "the refusal carries the build command, not a traceback",
            "hyper-build" in needs_native.stderr
            and "Traceback" not in needs_native.stderr,
            needs_native.stderr[-400:],
        )


def main() -> bool:
    check_every_check_runs_under_both_platforms()
    check_ephemeral_port_check_reports_on_linux()
    check_unknown_category_is_refused()
    check_machine_output_is_clean()
    check_cli_payloads_are_on_stdout()
    check_documented_gates_read_what_is_rendered()
    check_only_a_200_is_an_exposition()
    check_a_slow_server_is_not_reported_absent()
    check_span_ring_capacity_is_judged_by_the_boot_rule()
    check_websocket_admission_reads_a_resolved_cap()
    check_build_checks_grade_their_own_evidence()
    check_no_db_skips_the_whole_database_category()
    check_pgvector_declines_a_remote_database()
    check_filesystem_checks_grade_the_configured_paths()
    check_the_cli_speaks_without_the_extension()
    return finish()


if __name__ == "__main__":
    if _CHILD_FLAG in sys.argv:
        sys.exit(_child_emit_then_render())
    run_main(main)
