# hyper-test: unit
"""HyperAdmin signs with the deployment's secret, the same in every process.

What was wrong. With no ``secret_key=`` HyperAdmin read ``ADMIN_SECRET``,
whose registered default is a per-process random value, and with DEBUG off
only warned. Every worker process — and every restart — signed admin session
cookies, form tokens and session auth hashes with a key no other process
shared, so a sign-in on one worker was refused by the next.

What the fix is. ``signing.admin_secret()``: the ``ADMIN_SECRETS`` family —
``ADMIN_SECRET`` when it is configured, else SECRET_KEY — derived for the
panel, refused by name outside DEBUG when neither is set (the platform's
one rule, ``deployment_secrets``). HyperAdmin uses it whenever it is not
handed a key.

What this proves: the key is a function of SECRET_KEY alone (two panels, and
two reads, agree) and is not the random ADMIN_SECRET default; a configured
ADMIN_SECRET is used instead and changes the key; DEBUG off with neither set
is refused naming the setting.

Peak RSS: about 80 MB.
"""

from hyperdjango import HyperApp
from hyperdjango.admin import HyperAdmin
from hyperdjango.conf import DEFAULTS, SettingNotConfigured
from hyperdjango.signing import admin_secret
from hyperdjango.testkit import check, finish, override_setting, run_main

_KEY = "admin-secret-derived-test-key-0123456789abcdef"


def test_derived_from_the_deployment_secret() -> None:
    print("\n── derived from SECRET_KEY ──")
    with override_setting("SECRET_KEY", _KEY), override_setting("DEBUG", False):
        first = admin_secret()
        second = admin_secret()
        panel_a = HyperAdmin(HyperApp(title="admin-a"))
        panel_b = HyperAdmin(HyperApp(title="admin-b"))
    check("the same on every read", first == second)
    check(
        "two panels sign with the same key",
        panel_a._secret_key == panel_b._secret_key == first,
    )
    check(
        "it is not the per-process random ADMIN_SECRET default",
        first != DEFAULTS["ADMIN_SECRET"],
    )


def test_a_configured_admin_secret_wins() -> None:
    print("\n── ADMIN_SECRET configured ──")
    with (
        override_setting("SECRET_KEY", _KEY),
        override_setting("DEBUG", False),
        override_setting("ADMIN_SECRET", "a-configured-admin-secret-0123456789xyz"),
    ):
        configured = admin_secret()
    with override_setting("SECRET_KEY", _KEY), override_setting("DEBUG", False):
        fallback = admin_secret()
    check("a configured ADMIN_SECRET changes the key", configured != fallback)


def test_refused_without_a_secret() -> None:
    print("\n── DEBUG off, no secret ──")
    with override_setting("SECRET_KEY", ""), override_setting("DEBUG", False):
        try:
            admin_secret()
        except SettingNotConfigured as exc:
            check("refused, naming SECRET_KEY", "SECRET_KEY" in str(exc), str(exc))
        else:
            check("refused, naming SECRET_KEY", False, "no refusal")


def main() -> int:
    test_derived_from_the_deployment_secret()
    test_a_configured_admin_secret_wins()
    test_refused_without_a_secret()
    return finish()


if __name__ == "__main__":
    run_main(main)
