"""TELEMETRY_ENABLED governs the native half of the metric system too.

The setting gated the Python metric facade — `Counter.inc` and friends check a
module-level `_enabled` and short-circuit, which is the documented "zero cost
when disabled" design — and reached nothing on the other side of the boundary.
`server.zig` registered three counters of its own on the first worker thread's
start and bumped them on every response, regardless, and
`_metric_registry_write_prometheus` exports the whole Zig registry, so the
scrape served them.

Two things were wrong with that, and both are about a scrape that contradicts
itself. A process that configures telemetry partway through its life produces
ONE exposition holding TWO epochs: native series carrying every response since
boot, beside Python series starting at zero, with nothing in the output saying
so. And the setting's stated contract — disabled by default, zero cost when off
— was simply false here: three atomic increments per response happened whether
an operator had asked for telemetry or not.

The flag now travels to Zig on the same settings bridge every other native knob
uses, and gates REGISTRATION: with telemetry off no native counter is created,
so its pointer stays null, the null check the serving path already performs
skips it, and the registry has no native series for a scrape to print.

This starts a real native server twice — once with telemetry off, once on — and
reads the scrape each time:

  1. off: the native series are absent from the exposition entirely, and stay
     absent after traffic;
  2. on: they are present, and they MOVE when requests are served — so the gate
     cannot be satisfied by breaking the counters;
  3. the native config snapshot reports the gate the server resolved, which is
     what the doctor reads.

# hyper-test: e2e
"""

import os
from pathlib import Path

from e2e_helper import TEST_PORTS, AppRunner, http_get
from hyperdjango._hyperdjango_native import (
    _metric_registry_write_prometheus,
    _native_config_snapshot,
)

from hyperdjango import HyperApp, Response
from hyperdjango.telemetry import configure_from_settings
from hyperdjango.testkit import check, finish, run_main

PORT_OFF = TEST_PORTS["native_telemetry_gate_off"]
PORT_ON = TEST_PORTS["native_telemetry_gate_on"]

#: The series server.zig registers for itself. Absent means "not registered".
NATIVE_SERIES = "hyperdjango_native_responses_total"

app = HyperApp(title="native-telemetry-gate-fixture")


@app.get("/_ready")
async def ready(request):
    return Response.json({"ready": True})


@app.get("/ping")
async def ping(request):
    return Response.json({"pong": True})


@app.get("/native-config")
async def native_config(request):
    snapshot = _native_config_snapshot()
    return Response.json(
        {
            "resolved": bool(snapshot["resolved"]),
            "telemetry_enabled": bool(snapshot["telemetry_enabled"]),
        }
    )


@app.get("/metrics")
async def metrics(request):
    """The raw Zig registry, on both runs.

    Reading the registry directly rather than the configured exporter is the
    point: it is the exposition the native counters would reach, so "absent from
    here" means "never registered", not "an exporter declined to print it".
    """
    return Response.text(_metric_registry_write_prometheus().decode())


# Configured for its side effects — with telemetry on this installs the
# middleware and the sinks; with it off it returns None and installs nothing.
_telemetry = configure_from_settings(app)


def _series_value(body: str, name: str) -> float | None:
    prefix = name + " "
    for line in body.splitlines():
        if line.startswith(prefix):
            try:
                return float(line[len(prefix) :])
            except ValueError:
                return None
    return None


def _run_off(base: str) -> None:
    for _ in range(3):
        http_get(f"{base}/ping")
    scrape = http_get(f"{base}/metrics")
    check(
        "telemetry off: the scrape is served",
        scrape.status == 200,
        str(scrape.status),
    )
    body = scrape.body
    check(
        "telemetry off: the native response counter is not in the exposition",
        NATIVE_SERIES not in body,
        body[:400],
    )
    config = http_get(f"{base}/native-config").json
    check(
        "telemetry off: the server resolved the gate closed",
        config["resolved"] and config["telemetry_enabled"] is False,
        repr(config),
    )


def _run_on(base: str) -> None:
    http_get(f"{base}/ping")
    first = _series_value(http_get(f"{base}/metrics").body, NATIVE_SERIES)
    check(
        "telemetry on: the native response counter is in the exposition",
        first is not None,
        "the series is absent",
    )
    if first is None:
        return
    for _ in range(5):
        http_get(f"{base}/ping")
    second = _series_value(http_get(f"{base}/metrics").body, NATIVE_SERIES)
    check(
        "telemetry on: and it counts the responses served",
        second is not None and second > first,
        f"{first} -> {second}",
    )
    config = http_get(f"{base}/native-config").json
    check(
        "telemetry on: the server resolved the gate open",
        config["resolved"] and config["telemetry_enabled"] is True,
        repr(config),
    )


def main() -> bool:
    scripts_dir = str(Path(__file__).resolve().parent)
    # env-boundary: building the subprocess's import path, not a config read.
    existing = os.environ.get("PYTHONPATH", "")
    pythonpath = scripts_dir + (os.pathsep + existing if existing else "")

    print("\n── telemetry off ──")
    with AppRunner(
        "test_native_telemetry_gate:app",
        port=PORT_OFF,
        env={
            "PYTHONPATH": pythonpath,
            "HYPER_TELEMETRY_ENABLED": "0",
        },
    ) as runner:
        _run_off(runner.url())

    print("\n── telemetry on ──")
    with AppRunner(
        "test_native_telemetry_gate:app",
        port=PORT_ON,
        env={
            "PYTHONPATH": pythonpath,
            "HYPER_TELEMETRY_ENABLED": "1",
            "HYPER_TELEMETRY_SINKS": "prometheus",
        },
    ) as runner:
        _run_on(runner.url())

    return finish()


if __name__ == "__main__":
    run_main(main)
