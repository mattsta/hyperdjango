# hyper-test: unit
"""A secret site-config field refuses a value no deployment chose.

What was wrong. A service keeps the credentials it owns in its ``SiteConfig``
subclass — the token it publishes to a hub with, a key for an upstream — as a
plain ``str`` field with a value in source (empty, or a development stand-in
so a fresh checkout runs). ``load_site_config`` resolved env, TOML and default
without any idea of which fields were secrets, so a production process booted
on a committed stand-in that every reader of the repository holds, or on
``changeme``, and nothing said so. The platform refused its own dev secrets
(``SECRET_KEY`` and the signing families) but a service's were invisible to it.

What the fix is. ``SecretField(default, min_length=, required=)`` declares the
field a secret (and leaves it out of the ``repr``). With DEBUG off,
``load_site_config`` raises ``SiteConfigSecretError`` — a
``SettingNotConfigured`` — when the resolved value is the committed default, a
known placeholder, or shorter than ``min_length``, or empty for a required
field; the message names the field, where the value came from (the environment
variable, the TOML file, or the source default) and the variable that sets it.
DEBUG keeps the development path working.

What this proves: with DEBUG off a committed default, a placeholder from the
environment, a short value, an empty required value and a committed default in
a nested section are each refused by name with their source; an empty optional
secret and a strong value load, and the value is absent from the repr; with
DEBUG on the committed default loads.
"""

import os
from dataclasses import dataclass, field
from unittest.mock import patch

from hyperdjango.conf import SettingNotConfigured
from hyperdjango.site_config import (
    SecretField,
    SiteConfig,
    SiteConfigSecretError,
    load_site_config,
)
from hyperdjango.testkit import check, finish, override_setting, run_main

STRONG = "a-deployment-chosen-secret-0123456789abcdef"
COMMITTED = "hub-token-for-local-development-0123456789"


@dataclass(frozen=True, slots=True)
class HubSection:
    token: str = SecretField(COMMITTED)


@dataclass(frozen=True)
class DemoConfig(SiteConfig):
    hub_token: str = SecretField(COMMITTED)
    upstream_key: str = SecretField()
    signing_secret: str = SecretField(required=True)


@dataclass(frozen=True)
class NestedConfig(SiteConfig):
    hub: HubSection = field(default_factory=HubSection)


#: Every variable these configs read; each load sees exactly the ones it sets.
_VARIABLES = (
    "SECRETDEMO_HUB_TOKEN",
    "SECRETDEMO_UPSTREAM_KEY",
    "SECRETDEMO_SIGNING_SECRET",
    "NESTEDDEMO_HUB_TOKEN",
)


def _load(
    config_cls: type[DemoConfig] | type[NestedConfig],
    prefix: str,
    env: dict[str, str],
) -> DemoConfig | NestedConfig | SiteConfigSecretError:
    with patch.dict(os.environ, {}):
        for name in _VARIABLES:
            os.environ.pop(name, None)
        os.environ.update(env)
        try:
            return load_site_config(config_cls, prefix)
        except SiteConfigSecretError as exc:
            return exc


def _demo(env: dict[str, str]) -> DemoConfig | NestedConfig | SiteConfigSecretError:
    return _load(DemoConfig, "SECRETDEMO", env)


def _refused(name: str, outcome: object, *fragments: str) -> None:
    message = str(outcome)
    check(
        name,
        isinstance(outcome, SiteConfigSecretError)
        and isinstance(outcome, SettingNotConfigured)
        and all(fragment in message for fragment in fragments),
        message,
    )


def test_production_refusals() -> None:
    print("\n── DEBUG off: values nobody chose are refused by name ──")
    with override_setting("DEBUG", False):
        _refused(
            "a committed default is refused, naming the field, source and variable",
            _demo({"SECRETDEMO_SIGNING_SECRET": STRONG}),
            "DemoConfig.hub_token",
            "the default in the source",
            "development default",
            "SECRETDEMO_HUB_TOKEN",
        )
        _refused(
            "a placeholder from the environment is refused, naming the variable",
            _demo(
                {
                    "SECRETDEMO_HUB_TOKEN": "changeme",
                    "SECRETDEMO_SIGNING_SECRET": STRONG,
                }
            ),
            "from the environment variable SECRETDEMO_HUB_TOKEN",
            "placeholder",
        )
        _refused(
            "a short value is refused with its length",
            _demo(
                {
                    "SECRETDEMO_HUB_TOKEN": STRONG,
                    "SECRETDEMO_SIGNING_SECRET": "abc123xyz",
                }
            ),
            "DemoConfig.signing_secret",
            "only 9 characters",
        )
        _refused(
            "an empty required secret is refused",
            _demo({"SECRETDEMO_HUB_TOKEN": STRONG}),
            "DemoConfig.signing_secret",
            "required",
            "SECRETDEMO_SIGNING_SECRET",
        )
        _refused(
            "a committed default in a nested section is refused",
            _load(NestedConfig, "NESTEDDEMO", {}),
            "HubSection.token",
            "NESTEDDEMO_HUB_TOKEN",
        )


def test_accepted_values() -> None:
    print("\n── what loads ──")
    with override_setting("DEBUG", False):
        loaded = _demo(
            {"SECRETDEMO_HUB_TOKEN": STRONG, "SECRETDEMO_SIGNING_SECRET": STRONG}
        )
        check(
            "strong values load; an empty optional secret means the feature is off",
            isinstance(loaded, DemoConfig)
            and loaded.hub_token == STRONG
            and loaded.upstream_key == "",
            str(loaded),
        )
        check(
            "a secret is left out of the config's repr",
            isinstance(loaded, DemoConfig) and STRONG not in repr(loaded),
        )
        nested = _load(NestedConfig, "NESTEDDEMO", {"NESTEDDEMO_HUB_TOKEN": STRONG})
        check(
            "a nested secret set in the environment loads",
            isinstance(nested, NestedConfig) and nested.hub.token == STRONG,
            str(nested),
        )
    with override_setting("DEBUG", True):
        loaded = _demo({})
        check(
            "DEBUG loads the committed development default",
            isinstance(loaded, DemoConfig) and loaded.hub_token == COMMITTED,
            str(loaded),
        )


def main() -> int:
    test_production_refusals()
    test_accepted_values()
    return finish()


if __name__ == "__main__":
    run_main(main)
