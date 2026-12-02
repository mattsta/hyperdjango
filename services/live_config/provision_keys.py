"""
Publish the storefront's keys into HyperSecret — live_config's prestart step.

The demo stand-in for a platform team publishing a service's configuration:
it acts as the operator (``operator:admin``) holding the namespace KEK, seals
each value locally (plaintext never leaves this process) and appends it
through HyperSecret's admin API. It never modifies HyperSecret, and it never
runs in the storefront's process — the registry declares it as a
``PrestartStep`` of ``live_config``, so ``hyper service run live_config`` (and
the installed oneshot unit) hand IT the operator credential, and the
storefront only its own READ and SUBSCRIBE identities.

Idempotent: a key already at its value is left alone, so a re-run publishes
nothing and the storefront's versions do not move.

Configured with the variables every HyperSecret client reads (the step's
bindings in the registry):

    HYPERSECRET_URL        the store
    HYPERSECRET_TOKEN      an identity with write on the namespace
    HYPERSECRET_KEK_FILE   the namespace's KEK file

    uv run python -m services.live_config.provision_keys
"""

import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass

from services.hypersecret.client import SecretNotFound, SecretsClient, SecretsError
from services.hypersecret.envelope import load_kek_file

from .config import load_storefront_config

URL_VAR = "HYPERSECRET_URL"
TOKEN_VAR = "HYPERSECRET_TOKEN"
KEK_FILE_VAR = "HYPERSECRET_KEK_FILE"


@dataclass(frozen=True, slots=True)
class DemoKey:
    """One value the storefront loads, as the platform team publishes it."""

    name: str
    value: str
    is_secret: bool


#: The storefront's keys: a publishable Stripe key and two public service keys
#: beside one genuine secret, which the storefront uses but never displays.
#: Their classification is the storefront's (``StorefrontConfig.keys``);
#: ``is_secret`` here says which value a test may never see on an endpoint.
DEMO_KEYS: tuple[DemoKey, ...] = (
    DemoKey("stripe_pk_live", "pk_live_demo_51StorefrontPUBLISHABLEkey00", False),
    DemoKey("maps_api_key", "AIzaDemo_MapsBrowserKey_public_0000", False),
    DemoKey("analytics_key", "UA-DEMO-ANALYTICS-000-public", False),
    DemoKey("webhook_secret", "whsec_demo_signing_secret_never_displayed", True),
)


def operator_client(namespace: str, env: Mapping[str, str]) -> SecretsClient:
    """A write client for ``namespace`` from the operator's bindings
    (:data:`URL_VAR`, :data:`TOKEN_VAR`, :data:`KEK_FILE_VAR`), caching
    nothing: every read must see the store as it is now. A binding that is
    not set is refused by name."""
    missing = [var for var in (URL_VAR, TOKEN_VAR, KEK_FILE_VAR) if not env.get(var)]
    if missing:
        raise SecretsError(
            f"set {', '.join(missing)} -- `hyper service run live_config` hands "
            "them to this step"
        )
    kek_id, kek = load_kek_file(env[KEK_FILE_VAR])
    return SecretsClient(
        env[URL_VAR],
        token=env[TOKEN_VAR],
        namespace=namespace,
        kek=kek,
        kek_id=kek_id,
        cache_ttl_seconds=0,
    )


def publish(client: SecretsClient, name: str, value: str) -> int | None:
    """Put ``value`` under ``name`` unless it is already the current value.

    The version written, or None when nothing was written."""
    try:
        if client.get_secret(name) == value:
            return None
    except SecretNotFound:
        pass
    return client.put_secret(name, value.encode())


def main() -> int:
    namespace = load_storefront_config().namespace
    # env-boundary: the step is configured by the bindings its runner hands it.
    client = operator_client(namespace, os.environ)
    for key in DEMO_KEYS:
        version = publish(client, key.name, key.value)
        if version is None:
            print(f"{namespace}/{key.name}: already current")
        else:
            print(f"{namespace}/{key.name} -> version {version}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
