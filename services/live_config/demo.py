"""
Live-config walkthrough — the money shot: a rotation propagates with no restart.

Run it against the mesh ``hyper service run`` keeps up in another terminal:

    uv run hyper service run live_config
    uv run python -m services.live_config.demo

It reads the storefront's current config (noting the publishable Stripe key's
version), rotates that key in HyperSecret as the operator, then polls the
storefront until the version increments — proving the change propagated
through the HyperManager feed into the running consumer, live. It prints a
before/after and confirms the secret-classified key is never exposed.

It acts as the principal of live_config's ``provision-keys`` prestart step:
the registry declares what that step is handed (the operator token, the
namespace KEK, the store's URL) and the runner resolves the same bindings
against the run in progress, so nothing here names a port, a path or a token.
"""

import http.client
import json
import sys
import time
from urllib.parse import urlparse

from hyperdjango.clock import unix_time
from hyperdjango.services_registry import get_service
from hyperdjango.services_runner import (
    ServiceError,
    local_base_url,
    read_run_state,
    recorded_prestart_bindings,
)
from hyperdjango.types import JSONObject, JSONValue

from .config import load_storefront_config
from .provision_keys import operator_client

#: The prestart step whose principal this walkthrough acts as.
OPERATOR_STEP = "provision-keys"


def _get_json(url: str) -> JSONObject:
    parsed = urlparse(url)
    conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=5)
    try:
        conn.request("GET", parsed.path or "/")
        resp = conn.getresponse()
        return json.loads(resp.read().decode())
    finally:
        conn.close()


def _key(config: JSONObject, name: str) -> JSONValue:
    return config.get("keys", {}).get(name, {})


def main() -> int:
    service = get_service("live_config")
    (step,) = (s for s in service.prestart if s.name == OPERATOR_STEP)
    try:
        bindings = recorded_prestart_bindings(service, step)
    except ServiceError as exc:
        print(exc)
        return 1
    storefront = local_base_url(read_run_state(service)[service.name])
    namespace = load_storefront_config().namespace

    key = "stripe_pk_live"
    before = _get_json(f"{storefront}/config")
    before_key = _key(before, key)
    print("BEFORE")
    print(
        f"  {key}: version {before_key.get('version')}  value {before_key.get('value')!r}"
    )
    print(f"  feed_connected: {before.get('feed_connected')}")

    secret_view = _key(before, "webhook_secret")
    assert secret_view.get("value") is None, "secret plaintext must never appear!"
    print(
        f"  webhook_secret (secret): masked as {secret_view.get('masked')!r} "
        f"— plaintext never exposed"
    )

    new_value = f"pk_live_ROTATED_{int(unix_time())}"
    print(f"\nROTATING {key} → {new_value!r} in HyperSecret as the operator…")
    operator_client(namespace, bindings).put_secret(key, new_value.encode())

    target = (before_key.get("version") or 0) + 1
    deadline = time.monotonic() + 20.0
    after_key: JSONValue = {}
    while time.monotonic() < deadline:
        after_key = _key(_get_json(f"{storefront}/config"), key)
        if (after_key.get("version") or 0) >= target and after_key.get(
            "value"
        ) == new_value:
            break
        time.sleep(0.25)

    print("\nAFTER (storefront converged live — no restart)")
    print(
        f"  {key}: version {after_key.get('version')}  value {after_key.get('value')!r}"
    )

    ok = after_key.get("version") == target and after_key.get("value") == new_value
    if ok:
        print(
            f"\n✓ Live propagation confirmed: v{before_key.get('version')} → "
            f"v{after_key.get('version')} with no restart."
        )
        return 0
    print("\n✗ Storefront did not converge within the deadline.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
