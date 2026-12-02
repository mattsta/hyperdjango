"""
E2E: live-config mesh — HyperSecret × HyperManager × Storefront.

# hyper-test: e2e

Boots all three services and proves the central story end to end: a consumer
loads its config from HyperSecret, subscribes to HyperManager's change feed, and
converges on a rotated key LIVE — no restart — while the secret-classified key is
never exposed in plaintext on any endpoint.

  - the storefront's /config loads the provisioned keys at their initial versions
  - rotating a key in HyperSecret propagates through the feed: /config reflects
    the new version within a bounded wait, with no storefront restart
  - an open /events stream (a platform ChannelBridge fed by the feed watcher's
    thread) delivers the rotation notice for the rotated key
  - the secret-classified key is masked everywhere (never plaintext)
  - live_config's prestart step (``provision_keys``) publishes the keys as the
    operator, and a second run publishes nothing (it is idempotent: the runner
    runs it on every start, an installed unit on every boot)

Wires the three services with the values the registry's bindings carry under
``hyper service run live_config`` (out-of-band token + KEK distribution over
their HTTP/feed APIs; no fork of either upstream app), on isolated ports and
databases.
"""

import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from e2e_helper import TEST_PORTS, AppRunner, http_get, hyper_setup  # noqa: E402

from hyperdjango.testkit import scratch_dir  # noqa: E402
from hyperdjango.testkit.reads import JSONObject, field, nullable, obj  # noqa: E402

PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from hyperdjango.services_registry import (  # noqa: E402
    CompanionPath,
    CompanionToken,
    CompanionUrl,
    get_service,
)
from services.live_config.provision_keys import (  # noqa: E402
    DEMO_KEYS,
    operator_client,
)

SECRET_PORT = TEST_PORTS["live_config_secret"]
MANAGER_PORT = TEST_PORTS["live_config_manager"]
SF_PORT = TEST_PORTS["live_config"]
SECRET_BASE = f"http://127.0.0.1:{SECRET_PORT}"
MANAGER_BASE = f"http://127.0.0.1:{MANAGER_PORT}"
SF_BASE = f"http://127.0.0.1:{SF_PORT}"

SCRATCH = scratch_dir("live_config")
SECRET_DEMO = SCRATCH / "secret_demo"
MANAGER_DEMO = SCRATCH / "manager_demo"

#: This run's companions, by registry name.
COMPANION_URLS = {"hypersecret": SECRET_BASE, "hypermanager": MANAGER_BASE}
#: Where each seed writes its demo state in this run (the registry's
#: ``*_DEMO_DIR`` extra env, rooted at SCRATCH instead of ``.runtime/``).
DEMO_DIRS = {
    "hypersecret": {"HYPERSECRET_DEMO_DIR": str(SECRET_DEMO)},
    "hypermanager": {"HYPERMANAGER_DEMO_DIR": str(MANAGER_DEMO)},
}
#: live_config's prestart step: the operator's key publication.
(STEP,) = (s for s in get_service("live_config").prestart if s.name == "provision-keys")
NAMESPACE = "prod/api"

# Stable signing secrets across seed + server subprocesses (>=32 chars for the
# apps' require_setting gate). hyper-test injects some; pin the rest.
os.environ.setdefault(
    "HYPER_SESSION_SIGNING_KEY", "test-session-signing-key-for-tests-only"
)
os.environ.setdefault(
    "HYPER_SECRET_KEY", "test-secret-key-for-live-config-tests-only-0123456789"
)
if len(os.environ.get("HYPER_ADMIN_SECRET", "")) < 32:
    os.environ["HYPER_ADMIN_SECRET"] = (
        "test-admin-secret-for-live-config-tests-only-0123456789"
    )

# The storefront's keys are the prestart step's (provision_keys.DEMO_KEYS); the
# secret one must never surface in plaintext.
(SECRET_PLAINTEXT,) = (key.value for key in DEMO_KEYS if key.is_secret)
MAPS_KEY = next(key.value for key in DEMO_KEYS if key.name == "maps_api_key")

PASS = 0
FAIL = 0
ERRORS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> bool:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok  {name}")
    else:
        FAIL += 1
        ERRORS.append(f"{name}: {detail}")
        print(f"  FAIL {name}: {detail}")
    return cond


def wait_for(predicate, timeout: float = 15.0, interval: float = 0.1):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def run_cli(cmd: list[str], env=None) -> subprocess.CompletedProcess:
    result = subprocess.run(
        cmd, cwd=PROJECT_ROOT, env=env, capture_output=True, text=True, timeout=180
    )
    if result.returncode != 0:
        print(result.stdout)
        print(result.stderr)
        raise RuntimeError(f"command failed: {' '.join(cmd[:6])}")
    return result


def setup() -> None:
    if SCRATCH.exists():
        shutil.rmtree(SCRATCH)
    for d in (SECRET_DEMO, MANAGER_DEMO):
        d.mkdir(parents=True)

    for name in ("hypermanager", "hypersecret"):
        env = dict(os.environ)
        env.update(DEMO_DIRS[name])
        hyper_setup(
            get_service(name).app_path, seed=get_service(name).seed_path, env=env
        )


def bound_values(
    urls: tuple[CompanionUrl, ...],
    tokens: tuple[CompanionToken, ...],
    paths: tuple[CompanionPath, ...],
) -> dict[str, str]:
    """What a set of registry bindings carries in this run.

    The registry's declarations, resolved against this file's isolated mesh:
    SCRATCH plays every companion's ``.runtime/`` (the seeds write into
    ``secret_demo/`` and ``manager_demo/`` under it, as the registry's
    ``tokens_file`` and exposed paths say), and the companions' URLs are this
    run's ports. A binding the registry renames, or a token key a seed stops
    minting, fails here as it would under ``hyper service run``.
    """
    values = {b.env_var: COMPANION_URLS[b.companion] for b in urls}
    for binding in tokens:
        tokens_path = SCRATCH / get_service(binding.companion).tokens_file
        values[binding.env_var] = json.loads(tokens_path.read_text())[binding.token_key]
    for path_binding in paths:
        exposed = {e.name: e.path for e in get_service(path_binding.companion).exposes}[
            path_binding.exposed
        ]
        values[path_binding.env_var] = str(SCRATCH / exposed)
    return values


def service_env(name: str) -> dict[str, str]:
    """A companion-backed service's own bindings, plus its demo directory."""
    service = get_service(name)
    env = bound_values(
        service.companion_urls, service.companion_tokens, service.companion_paths
    )
    env.update(DEMO_DIRS.get(name, {}))
    return env


def step_env() -> dict[str, str]:
    """The ``provision-keys`` prestart step's bindings, and nothing else."""
    return bound_values(
        STEP.companion_urls, STEP.companion_tokens, STEP.companion_paths
    )


def run_provision_step() -> str:
    """Run live_config's prestart step as the runner does: its declared
    command, the ambient environment plus ITS bindings only."""
    command = Path(sys.executable).parent / STEP.command
    env = dict(os.environ)
    env.update(step_env())
    return run_cli([str(command), *STEP.argv_args(str(SCRATCH))], env).stdout


def rotate(key: str, value: str) -> None:
    operator_client(NAMESPACE, step_env()).put_secret(key, value.encode())


def config_json() -> JSONObject:
    return http_get(f"{SF_BASE}/config").expect(200)


def key_view(cfg: JSONObject, name: str) -> JSONObject:
    """One configured key's view; every configured key is in ``keys``."""
    return obj(cfg, f"keys.{name}")


def feed_connected() -> bool:
    return field(config_json(), "feed_connected", bool)


def feed_drops() -> int:
    return field(config_json(), "feed_drops", int)


# ---------------------------------------------------------------------------


def test_provision_step(first_run: str) -> None:
    """The prestart step published every key, and running it again (the
    runner runs it on every start) publishes nothing."""
    print("\n== the prestart step publishes the keys, once ==")
    for key in DEMO_KEYS:
        check(
            f"{key.name} published at version 1",
            f"{NAMESPACE}/{key.name} -> version 1" in first_run,
            first_run,
        )
    again = run_provision_step()
    check(
        "a second run publishes nothing",
        all(f"{NAMESPACE}/{k.name}: already current" in again for k in DEMO_KEYS)
        and "-> version" not in again,
        again,
    )
    step_tokens = {step_env()[b.env_var] for b in STEP.companion_tokens}
    check(
        "the storefront's own bindings carry none of the step's credentials",
        not step_tokens & set(service_env("live_config").values()),
        repr(sorted(service_env("live_config"))),
    )


def test_initial_load() -> None:
    print("\n== storefront loads provisioned config ==")
    cfg = config_json()
    check("feed reported connected", field(cfg, "feed_connected", bool), str(cfg))
    for key in DEMO_KEYS:
        view = key_view(cfg, key.name)
        check(
            f"{key.name} loaded at version 1",
            nullable(view, "version", int) == 1,
            str(view),
        )
        check(f"{key.name} available", field(view, "available", bool), str(view))
        if key.is_secret:
            check(
                f"{key.name} value masked (no plaintext)",
                nullable(view, "value", str) is None
                and field(view, "masked", str).startswith("sha256:"),
                str(view),
            )
        else:
            check(
                f"{key.name} public value shown in full",
                nullable(view, "value", str) == key.value,
                str(view),
            )


def test_secret_never_exposed():
    print("\n== secret-classified key is never exposed in plaintext ==")
    cfg_body = http_get(f"{SF_BASE}/config").body
    page_body = http_get(f"{SF_BASE}/").body
    events_body = _sse_snapshot()
    check("secret plaintext absent from /config", SECRET_PLAINTEXT not in cfg_body)
    check(
        "secret plaintext absent from / (status page)",
        SECRET_PLAINTEXT not in page_body,
    )
    check(
        "secret plaintext absent from /events snapshot",
        SECRET_PLAINTEXT not in events_body,
    )


def _sse_snapshot() -> str:
    """Read the initial SSE snapshot frame from /events over a raw socket."""
    with socket.create_connection(("127.0.0.1", SF_PORT), timeout=5) as sock:
        sock.sendall(
            f"GET /events HTTP/1.1\r\nHost: 127.0.0.1:{SF_PORT}\r\n"
            f"Accept: text/event-stream\r\nConnection: close\r\n\r\n".encode()
        )
        sock.settimeout(3)
        buf = b""
        try:
            while b"snapshot" not in buf or b"\n\n" not in buf.split(b"snapshot", 1)[1]:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                buf += chunk
                if len(buf) > 65536:
                    break
        except TimeoutError:
            pass
    return buf.decode("utf-8", errors="replace")


def _open_event_stream() -> tuple[socket.socket, list[bytes], threading.Thread]:
    """Hold /events open and collect what it streams on a reader thread.

    The reader ends when the socket is closed (the caller's cleanup) or the
    server ends the stream; its bytes accumulate in the returned list."""
    sock = socket.create_connection(("127.0.0.1", SF_PORT), timeout=5)
    sock.sendall(
        f"GET /events HTTP/1.1\r\nHost: 127.0.0.1:{SF_PORT}\r\n"
        f"Accept: text/event-stream\r\n\r\n".encode()
    )
    sock.settimeout(1)
    received: list[bytes] = []

    def read() -> None:
        while True:
            try:
                chunk = sock.recv(4096)
            except TimeoutError:
                continue
            except OSError:
                return
            if not chunk:
                return
            received.append(chunk)

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    return sock, received, reader


def test_live_rotation() -> None:
    print("\n== live rotation converges without restart ==")
    key = "stripe_pk_live"
    before = key_view(config_json(), key)
    before_version = field(before, "version", int)
    new_value = "pk_live_ROTATED_v2_9999"
    stream, streamed, reader = _open_event_stream()
    check(
        "an /events stream opens with its snapshot",
        wait_for(lambda: b"event: snapshot" in b"".join(streamed), timeout=10),
        repr(b"".join(streamed)[:200]),
    )
    rotate(key, new_value)

    converged = wait_for(
        lambda: (
            nullable(key_view(config_json(), key), "version", int) == before_version + 1
            and nullable(key_view(config_json(), key), "value", str) == new_value
        ),
        timeout=20,
    )
    after = key_view(config_json(), key)
    check(
        "storefront converged to the rotated value live (no restart)",
        converged,
        f"before v{before_version}, after {after}",
    )
    check(
        "version incremented by exactly one",
        nullable(after, "version", int) == before_version + 1,
        str(after),
    )

    def rotation_notice() -> bool:
        body = b"".join(streamed)
        notice = body.split(b"event: rotation", 1)
        return len(notice) == 2 and key.encode() in notice[1]

    try:
        check(
            "the open /events stream delivers the rotation notice for the key",
            wait_for(rotation_notice, timeout=20),
            repr(b"".join(streamed)[-400:]),
        )
    finally:
        stream.close()
        reader.join(timeout=5)


def test_feed_state_is_honest(manager_runner):
    """The storefront reports the change feed's REAL state.

    ``feed_connected`` is read from the watcher's socket state, so a hub that
    goes away is reported as disconnected — the window where config keeps being
    served but stops being invalidated, and can age up to ``cache_ttl_seconds``. A
    locally-tracked flag (set optimistically when ``watch()`` returned) would
    keep claiming "connected" straight through the outage, which is precisely
    the state an operator must not be lied to about. Every step waits on the
    observed transition, never on elapsed time."""
    print("\n== feed state is honest: hub down → disconnected, back → connected ==")
    check(
        "feed reported connected before the hub bounce",
        feed_connected(),
        str(config_json()),
    )
    drops_before = feed_drops()

    manager_runner.stop()
    check(
        "hub loss is reported as disconnected",
        wait_for(lambda: not feed_connected(), timeout=30),
        str(config_json()),
    )
    check(
        "the lost feed session is counted",
        feed_drops() > drops_before,
        f"before={drops_before} now={feed_drops()}",
    )
    view = key_view(config_json(), "maps_api_key")
    check(
        "config is still served from cache while the feed is down",
        field(view, "available", bool) and nullable(view, "value", str) == MAPS_KEY,
        str(view),
    )

    manager_runner.start()
    check(
        "the reconnect is reported as connected again",
        wait_for(feed_connected, timeout=30),
        str(config_json()),
    )


# ---------------------------------------------------------------------------


def main() -> bool:
    print(
        f"Live-config E2E — secret {SECRET_PORT} / manager {MANAGER_PORT} "
        f"/ storefront {SF_PORT}"
    )
    setup()

    manager_runner = AppRunner(
        get_service("hypermanager").app_path,
        host="127.0.0.1",
        port=MANAGER_PORT,
        readiness_path="/ready",
        env=service_env("hypermanager"),
    )
    with (
        manager_runner,
        AppRunner(
            get_service("hypersecret").app_path,
            host="127.0.0.1",
            port=SECRET_PORT,
            readiness_path="/ready",
            env=service_env("hypersecret"),
        ),
    ):
        # The prestart step runs BEFORE the storefront starts, as the runner
        # orders it, so the storefront's startup warm fetch finds the keys.
        first_run = run_provision_step()
        with AppRunner(
            get_service("live_config").app_path,
            host="127.0.0.1",
            port=SF_PORT,
            readiness_path="/ready",
            env=service_env("live_config"),
        ):
            test_provision_step(first_run)
            test_initial_load()
            test_secret_never_exposed()
            test_live_rotation()
            test_feed_state_is_honest(manager_runner)

    print(f"\nResults: {PASS}/{PASS + FAIL} passed")
    if ERRORS:
        print("Failures:")
        for err in ERRORS:
            print(f"  - {err}")
    return FAIL == 0


if __name__ == "__main__":
    sys.exit(0 if main() else 1)
