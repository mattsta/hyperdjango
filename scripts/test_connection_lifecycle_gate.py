#!/usr/bin/env python3
"""The connection-lifecycle gate runs, and cannot report "not applicable".

tests/test_standalone/test_connection_lifecycle.py covers the native server's
``Connection: close`` FIN, its idle sweep, and its WebSocket receive loop — in
both connection models. It asserted none of it for as long as it existed. Its
hand-rolled launcher did not set ``HYPER_DEBUG``, so the fixture app had no
``SECRET_KEY``, so ``_validate_settings`` refused to boot and the process exited
before binding the port; and the launcher's answer to that was ``pytest.skip``.
Twelve tests reported "skipped" on every run. A skip is not a failure, so
nothing ever went red, and "skipped" reads as "not applicable on this machine"
rather than "this gate has never run once".

That is the shape of the defect, and it is why a passing run of those twelve is
not by itself a detector for it: reverting the launcher does not make them fail,
it makes them disappear. This file is the detector. It asserts that the gate
declares no skip path at all, that its servers take reserved ports (the band it
used before was not in the registry, so nothing stopped another process from
holding them — which is how the one recorded run that did start a server saw
every request refused), and that the launcher refuses an impossible request
rather than quietly standing down.

Reintroducing the skip fails the first check by name.
"""

# hyper-test: unit

import re
from pathlib import Path

from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.lifecycle_server import SERVER_MODELS, LifecycleServer

ROOT = Path(__file__).resolve().parent.parent
GATE = ROOT / "tests" / "test_standalone" / "test_connection_lifecycle.py"

# Spelled in parts so this file can look for the call without containing one.
_SKIP_CALL = "pytest." + "skip("
_SKIP_MARKER = "@pytest.mark." + "skip"


def test_the_gate_declares_no_skip_path() -> None:
    print("\n=== The gate cannot report itself as not applicable ===")
    check("the gate file exists", GATE.exists(), f"missing: {GATE}")
    if not GATE.exists():
        return
    source = GATE.read_text()
    check(
        "it calls no skip",
        _SKIP_CALL not in source,
        "a lifecycle gate that cannot start its server has found something; "
        "reporting that as a skip is how it went its whole existence asserting "
        "nothing",
    )
    check("it carries no skip marker", _SKIP_MARKER not in source)
    check(
        "it still asserts the three lifecycle behaviours",
        all(
            name in source
            for name in (
                "test_close_request_gets_close_header_and_prompt_fin",
                "test_silent_connection_is_reaped",
                "test_active_keepalive_not_reaped",
                "test_batched_frames_drain",
            )
        ),
        "the skip was removed by removing the tests",
    )


def test_the_gate_takes_reserved_ports() -> None:
    print("\n=== Its servers take ports from the reserved registry ===")
    source = GATE.read_text() if GATE.exists() else ""
    check(
        "the ports come from TEST_PORTS",
        "TEST_PORTS[" in source,
        "a port outside the registry is one nothing else is keeping clear, and "
        "one the harness will not reclaim from a stale server",
    )
    literal_ports = re.findall(r"\b1[0-9]{4}\b", source)
    check(
        "and none are written as literals",
        not literal_ports,
        f"literal ports in the gate: {sorted(set(literal_ports))}",
    )


def test_the_launcher_refuses_an_impossible_request() -> None:
    print("\n=== The launcher raises rather than standing down ===")
    try:
        LifecycleServer(mode="sideways", port=1)
    except ValueError as exc:
        check(
            "an unknown connection model is refused, naming the models",
            all(model in str(exc) for model in SERVER_MODELS),
            f"got {exc}",
        )
    else:
        check("an unknown connection model is refused", False, "it was accepted")

    for mode in SERVER_MODELS:
        server = LifecycleServer(mode=mode, port=1)
        check(
            f"{mode} carries its idle timeout in seconds",
            server.idle_timeout_s == server.idle_timeout_ms / 1000,
            f"got {server.idle_timeout_s}",
        )


def main() -> int:
    test_the_gate_declares_no_skip_path()
    test_the_gate_takes_reserved_ports()
    test_the_launcher_refuses_an_impossible_request()
    return finish()


if __name__ == "__main__":
    run_main(main)
