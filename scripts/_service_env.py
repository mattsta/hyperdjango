"""The environment a bundled service is loaded with by the gates that load every service.

What a deployment configures: the run's secrets (as every test subprocess gets
them), every secret the service itself refuses to load without (the service
runner's own list — minted in memory, no file written; a value shorter than the
requirement is replaced, by the service runner's rule), DEBUG on, the
database the caller names, and the companion bindings the runner would hand
it: each companion URL at the address the registry gives that companion
(nothing listens there in these gates -- a service that reads a companion at
boot, like live_config's storefront, is built to keep serving through a store
it cannot reach) and a placeholder for each companion token. A companion file
path is left unset: the file exists only once the companion's seed ran.
"""

import os
import secrets

from hyperdjango.services_registry import SERVICES, Service
from hyperdjango.services_runner import local_base_url, persisted_secret_vars
from hyperdjango.test_runner import apply_run_secrets


def service_env(service: Service, database_url: str = "") -> dict[str, str]:
    """The environment to load ``service`` with (see the module docstring)."""
    env = {**os.environ, "HYPER_DEBUG": "1"}
    apply_run_secrets(env)
    for secret in persisted_secret_vars(service):
        if secret.minted and len(env.get(secret.env_var, "")) < secret.min_length:
            env[secret.env_var] = secrets.token_urlsafe(max(48, secret.min_length))
    if database_url:
        env["HYPER_DATABASE_URL"] = database_url
        env["DATABASE_URL"] = database_url
    for url in service.companion_urls:
        env[url.env_var] = local_base_url(SERVICES[url.companion].port)
    for token in service.companion_tokens:
        env[token.env_var] = f"gate-placeholder-{secrets.token_urlsafe(24)}"
    return env
