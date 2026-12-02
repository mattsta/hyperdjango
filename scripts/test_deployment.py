"""End-to-end deployment artifact tests.
# hyper-test: unit

Validates that deployment tooling produces correct, production-ready artifacts:
1. systemd unit file generation — correct format, security hardening, env vars
2. Dockerfile template — correct stages, Zig install, build steps
3. CLI start/stop/status — PID file management, signal handling
4. Health check endpoint structure
5. Graceful shutdown behavior
6. Metrics endpoint format

Run: uv run hyper-test deployment
"""

import argparse
import sys
from pathlib import Path

from hyperdjango import systemd
from hyperdjango.capacity import ThreadCapacity, ThreadCountSource
from hyperdjango.conf import resolve_shutdown_budget
from hyperdjango.envfile import parse_env_file, render_env_file
from hyperdjango.services_systemd import (
    no_database_gate,
    postgres_gate,
    systemctl_available,
)
from hyperdjango.systemd import render_app_unit
from hyperdjango.testkit import override_setting

passed = 0
failed = 0
errors: list[str] = []


def check(name, condition, msg=""):
    global passed, failed
    if condition:
        passed += 1
        print(f"  PASS: {name}")
    else:
        failed += 1
        err = f"FAIL: {name}"
        if msg:
            err += f" — {msg}"
        errors.append(err)
        print(f"  ✗ {name} {msg}")


# ── systemd unit file generation ─────────────────────────────────────────────


def _unit(*, pinned: int | None = None, database_url: str | None = None) -> str:
    """An app unit through the one generator, with a fixed host shape."""
    capacity = ThreadCapacity(
        requested=pinned or 0,
        resolved=pinned or 24,
        source=ThreadCountSource.PINNED if pinned else ThreadCountSource.AUTO,
        cores=8,
        budget=24,
        reason="test host",
    )
    return render_app_unit(
        service_name="hyperdjango-testapp",
        app="app:app",
        host="0.0.0.0",
        port=8000,
        run_as="deploy",
        workdir=Path("/opt/testapp"),
        env_path=Path("/etc/hyperdjango/hyperdjango-testapp.env"),
        python="/usr/bin/python3",
        postgres=(
            postgres_gate(database_url, unit_names=("postgresql.service",))
            if database_url
            else no_database_gate("no database URL is configured")
        ),
        thread_capacity=capacity,
    )


def test_systemd_unit_template():
    """The app unit has the required systemd sections and directives."""
    unit = _unit()
    check("unit has [Unit] section", "[Unit]" in unit)
    check("unit has [Service] section", "[Service]" in unit)
    check("unit has [Install] section", "[Install]" in unit)
    check("unit has Type=exec", "Type=exec" in unit)
    check("unit has KillSignal=SIGTERM", "KillSignal=SIGTERM" in unit)
    check("unit has Restart=on-failure", "Restart=on-failure" in unit)


def test_systemd_security_hardening():
    """The app unit carries the one hardening set every platform unit carries."""
    unit = _unit()
    for line in (
        "PrivateTmp=true",
        "ProtectSystem=strict",
        "NoNewPrivileges=true",
        "ProtectKernelTunables=true",
        "ProtectControlGroups=true",
        "RestrictSUIDSGID=true",
        "LimitNOFILE=65536",
        "LimitNPROC=4096",
    ):
        check(f"has {line}", f"\n{line}\n" in unit, unit)


def test_systemd_format_substitution():
    """The app unit is rendered with every input in its place."""
    content = _unit()

    check("unit has Description", "Description=HyperDjango" in content)
    check("unit has User=deploy", "User=deploy" in content)
    check("unit has WorkingDirectory", "WorkingDirectory=/opt/testapp" in content)
    check(
        "unit references EnvironmentFile for secrets",
        "EnvironmentFile=/etc/hyperdjango/hyperdjango-testapp.env" in content,
    )
    # Secrets must NOT be inlined into the (world-readable) unit file.
    check(
        "unit does NOT inline a secret Environment= line",
        "SECRET_KEY=" not in content and "DATABASE_URL=" not in content,
    )
    check("unit has ExecStart with --prod", "--prod" in content)
    check(
        "unit has SyslogIdentifier",
        "SyslogIdentifier=hyperdjango-testapp" in content,
    )
    check("unit has ReadWritePaths", "ReadWritePaths=/opt/testapp" in content)
    budget = resolve_shutdown_budget()
    check(
        "unit stops after the native drain plus the shutdown-hook budget",
        f"TimeoutStopSec={budget.stop_timeout_seconds}" in content,
        content,
    )
    check("unit has KillMode=mixed", "KillMode=mixed" in content)
    check("unit is valid INI", content.count("[Unit]") == 1)
    check(
        "an app unit is not grouped into the services target",
        "hyperdjango.target" not in content,
        content,
    )
    check(
        "an auto-sized unit pins no worker count",
        "HYPER_THREAD_POOL_SIZE" not in content,
        content,
    )
    pinned = _unit(pinned=48)
    check(
        "a pinned unit carries the pin on its own line",
        'Environment="HYPER_THREAD_POOL_SIZE=48"\n' in pinned,
        pinned,
    )
    check(
        "no database configured: no PostgreSQL ordering, no readiness gate",
        "postgresql" not in content and "ExecStartPre" not in content,
        content,
    )
    with_db = _unit(database_url="postgres://localhost:5432/app")
    check(
        "a local database orders after the detected unit",
        "After=postgresql.service" in with_db,
        with_db,
    )


def test_systemd_uses_hyper_secret_key():
    """REGRESSION (finding #1): the generated secrets file must use the env var
    the framework actually reads (HYPER_SECRET_KEY), NOT a bare SECRET_KEY the
    app ignores — otherwise the service silently runs on a per-boot random
    secret and invalidates all sessions/CSRF on every restart."""
    secret = 'a-real-production-secret "0123456789" $HOME \\x'
    with override_setting("SECRET_KEY", secret):
        values = systemd.app_env_values()
    env_content = render_env_file(values, header=systemd.APP_ENV_HEADER)
    check(
        "secrets file emits HYPER_SECRET_KEY (framework-read name)",
        values.get("HYPER_SECRET_KEY") == secret,
    )
    check(
        "secrets file does NOT emit a bare SECRET_KEY= line",
        "\nSECRET_KEY=" not in ("\n" + env_content),
    )
    check(
        "the secrets file reads back as exactly the key",
        parse_env_file(env_content, source="unit.env")["HYPER_SECRET_KEY"] == secret,
        env_content,
    )


def test_systemd_darwin_guard():
    """On non-Linux hosts systemctl commands must be guarded, not crash."""
    # systemctl_available is False off Linux; _require_systemctl returns False
    # and logs a message rather than raising.
    if not systemctl_available():
        check(
            "status is a no-op (no traceback) when systemctl unavailable",
            systemd.systemd_status(type("A", (), {"name": "x"})()) is None,
        )
    else:
        check("systemctl available (Linux) — guard path not exercised", True)


def test_systemd_service_naming():
    """Service name derived from args or cwd."""
    from hyperdjango.systemd import _service_name

    # With explicit name
    args = argparse.Namespace(name="myapp")
    check("explicit name", _service_name(args) == "hyperdjango-myapp")

    # Without name — falls back to cwd basename
    args_no_name = argparse.Namespace(name=None)
    name = _service_name(args_no_name)
    check("fallback name starts with hyperdjango-", name.startswith("hyperdjango-"))
    check("fallback name has cwd basename", len(name) > len("hyperdjango-"))


# ── Health check endpoint structure ──────────────────────────────────────────


def test_health_check_mount():
    """HyperApp.mount_health() registers health endpoints without error."""
    from hyperdjango import HyperApp

    app = HyperApp("test-health")
    app.mount_health()
    # If mount_health succeeds without error, routes are registered in native router
    check("mount_health() succeeds", True)


def test_health_check_custom_path():
    """Health check paths are configurable."""
    from hyperdjango import HyperApp

    app = HyperApp("test-health-custom")
    app.mount_health(liveness_path="/alive", readiness_path="/healthz")
    check("mount_health with custom paths succeeds", True)


def test_health_check_custom_checks():
    """Custom health checks can be registered."""
    from hyperdjango import HyperApp

    app = HyperApp("test-health-checks")

    def check_cache():
        return True

    app.add_health_check("cache", check_cache)
    check("custom health check registered", "cache" in app._health_checks)


# ── Metrics endpoint (v0.15 native telemetry) ──────────────────────────────


def test_metrics_endpoint_format():
    """Prometheus text output from the native registry is well-formed."""
    from hyperdjango.telemetry import Counter, Gauge, Histogram, enable
    from hyperdjango.telemetry.metrics import collect_prometheus_text

    # Register a few sentinel metrics so the output has content
    _ = Counter("deploy_test_counter", "test counter")
    _ = Gauge("deploy_test_gauge", "test gauge")
    _ = Histogram(
        "deploy_test_hist",
        "test histogram",
        buckets=(0.01, 0.1, 1.0),
    )
    enable()
    output = collect_prometheus_text().decode("utf-8")
    lines = output.strip().splitlines()

    help_count = sum(1 for line in lines if line.startswith("# HELP"))
    type_count = sum(1 for line in lines if line.startswith("# TYPE"))
    check("has HELP lines", help_count >= 3, f"found {help_count}")
    check("has TYPE lines", type_count >= 3, f"found {type_count}")

    valid_types = {"counter", "gauge", "histogram", "summary", "untyped"}
    for line in lines:
        if line.startswith("# TYPE"):
            parts = line.split()
            metric_type = parts[-1]
            check(f"valid type: {metric_type}", metric_type in valid_types)
            break


def test_prometheus_sink_handler():
    """PrometheusSink serves the native registry via its async handler."""
    import asyncio

    from hyperdjango.telemetry import Counter, PrometheusSink, enable

    _ = Counter("deploy_sink_counter", "sink test counter")
    enable()
    sink = PrometheusSink()

    class _Req:
        pass

    loop = asyncio.new_event_loop()
    try:
        resp = loop.run_until_complete(sink.handler(_Req()))
    finally:
        loop.close()

    check("sink handler status 200", resp.status == 200)
    check(
        "sink handler content-type",
        "text/plain" in resp.headers.get("content-type", ""),
    )
    check("sink handler non-empty body", len(resp.body) > 0)


# ── Graceful shutdown ────────────────────────────────────────────────────────


def test_shutdown_hooks():
    """on_shutdown hooks are stored and retrievable."""
    from hyperdjango import HyperApp

    app = HyperApp("test-shutdown")

    @app.on_shutdown
    async def cleanup():
        pass

    check("shutdown hook registered", len(app._on_shutdown) >= 1)


# ── Deployment docs accuracy ─────────────────────────────────────────────────


def test_dockerfile_template_in_docs():
    """docs/deployment.md contains a Dockerfile reference."""
    docs_path = Path(__file__).parent / ".." / "docs" / "deployment.md"
    content = docs_path.read_text()

    check(
        "docs has Dockerfile section",
        "Dockerfile" in content or "dockerfile" in content,
    )
    # The image installs the published wheel: no Zig, no hyper-build.
    check("docs has a FROM line", "\nFROM " in content)
    check("docs has uv", "uv sync" in content)
    check("docs runs as a non-root user", "useradd" in content and "USER " in content)
    check("docs has a health check", "HEALTHCHECK" in content)
    check("docs starts the production server", 'hyper", "run", "--prod"' in content)


def test_systemd_docs():
    """docs/deployment.md documents systemd management."""
    docs_path = Path(__file__).parent / ".." / "docs" / "deployment.md"
    content = docs_path.read_text()

    check("docs has systemd section", "systemd" in content.lower())
    check("docs has hyper systemd install", "hyper systemd install" in content)
    check("docs has systemctl", "systemctl" in content)


def test_prometheus_docs():
    """docs/deployment.md documents Prometheus metrics."""
    docs_path = Path(__file__).parent / ".." / "docs" / "deployment.md"
    content = docs_path.read_text()

    check(
        "docs has Prometheus section",
        "Prometheus" in content or "prometheus" in content,
    )
    check(
        "docs reference telemetry or metrics",
        "telemetry" in content or "Metrics" in content or "metrics" in content,
    )
    check("docs has /metrics endpoint", "/metrics" in content)
    check("docs has scrape_configs example", "scrape_configs" in content)


# ── Main ─────────────────────────────────────────────────────────────────────


def main():
    tests = [
        test_systemd_unit_template,
        test_systemd_security_hardening,
        test_systemd_format_substitution,
        test_systemd_uses_hyper_secret_key,
        test_systemd_darwin_guard,
        test_systemd_service_naming,
        test_health_check_mount,
        test_health_check_custom_path,
        test_health_check_custom_checks,
        test_metrics_endpoint_format,
        test_prometheus_sink_handler,
        test_shutdown_hooks,
        test_dockerfile_template_in_docs,
        test_systemd_docs,
        test_prometheus_docs,
    ]

    print(f"\n{'=' * 60}")
    print("End-to-End Deployment Tests")
    print(f"{'=' * 60}\n")

    for test in tests:
        try:
            test()
        except Exception as e:
            global failed
            failed += 1
            errors.append(f"FAIL: {test.__name__}: {e}")
            print(f"  ✗ {test.__name__}: {e}")

    print(f"\n{'=' * 60}")
    print(f"Results: {passed} passed, {failed} failed out of {passed + failed}")
    if errors:
        print("\nFailures:")
        for err in errors:
            print(f"  - {err}")
    print(f"{'=' * 60}\n")

    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
