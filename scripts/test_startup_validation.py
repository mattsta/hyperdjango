"""The boot-time checks run on every serving path, not just one.

``HyperApp._startup`` calls itself "the ONE startup sequence, every path" and
says the ASGI lifespan and the native server both call exactly it "so the two
serving paths cannot drift into different boot semantics". Two configuration
checks sat outside it.

The middleware-ordering rule — the one thing the platform hard-errors on — was
checked only in ``run()``. A ``TestClient`` and an ASGI deployment accepted a
stack the native server refuses, and the resulting failure is silent: the
version script is simply never injected, so it looks like it works.

The settings validator enforces the declared type, range and choices of every
setting, and had no production caller at all. A pool size below its minimum, a
thread count above its maximum and a misspelt cookie policy all resolved
without complaint — the last one silently weakening to ``Lax``.

Both now run inside the one sequence, so every path gets them.

Run: uv run hyper-test startup_validation
"""

# hyper-test: unit

import asyncio

from hyperdjango.app import HyperApp
from hyperdjango.conf import DEFAULTS, validate_settings
from hyperdjango.standalone_middleware import (
    CompressionMiddleware,
    VersionMiddleware,
)
from hyperdjango.testkit import check, finish, run_main


def _boot(app: HyperApp) -> str:
    """Run the one startup sequence; return the refusal, or "" if it booted."""
    try:
        asyncio.run(app.startup())
    except Exception as exc:  # noqa: BLE001 — the refusal IS the assertion
        return str(exc)
    return ""


def test_a_bad_middleware_order_is_refused_at_startup() -> None:
    """Not only in run(): the ASGI and test paths go through _startup too."""
    app = HyperApp()
    # Version injection must see uncompressed bytes, so compression has to be
    # the outer of the two. This is the inverted order.
    app.use(VersionMiddleware())
    app.use(CompressionMiddleware())

    refused = _boot(app)
    check(
        "the inverted order is refused by the one startup sequence",
        bool(refused),
        "TestClient and the ASGI lifespan accept a stack the native server "
        "refuses, and the resulting failure is silent",
    )
    check(
        "and the refusal explains the ordering, not just that it failed",
        "Compression" in refused and "Version" in refused,
        refused,
    )


def test_the_correct_order_boots() -> None:
    """The check must not refuse the arrangement it exists to require."""
    app = HyperApp()
    app.use(CompressionMiddleware())
    app.use(VersionMiddleware())
    check(
        "the documented order boots cleanly",
        _boot(app) == "",
        "the ordering check is refusing the correct stack",
    )


def test_a_setting_outside_its_declared_bounds_is_refused() -> None:
    """A declared bound that nothing enforces is not a bound."""
    app = HyperApp()
    original = DEFAULTS.get("POOL_SIZE")
    DEFAULTS["POOL_SIZE"] = -5
    try:
        refused = _boot(app)
    finally:
        if original is None:
            DEFAULTS.pop("POOL_SIZE", None)
        else:
            DEFAULTS["POOL_SIZE"] = original
    check(
        "a pool size below its declared minimum is refused at boot",
        bool(refused),
        "the value resolves fine and fails later, somewhere else",
    )
    check(
        "and the refusal names the setting and the bound",
        "POOL_SIZE" in refused and "minimum" in refused,
        refused,
    )


def test_a_value_outside_a_declared_choice_is_refused() -> None:
    """The silent-downgrade case: a typo becoming a weaker cookie policy."""
    app = HyperApp()
    key = "SESSION_COOKIE_SAMESITE"
    original = DEFAULTS.get(key)
    DEFAULTS[key] = "Bananas"
    try:
        refused = _boot(app)
    finally:
        if original is None:
            DEFAULTS.pop(key, None)
        else:
            DEFAULTS[key] = original
    check(
        "a cookie policy outside its declared choices is refused",
        bool(refused),
        "the typo resolves to a weaker policy than the operator asked for, silently",
    )
    check("and the refusal names the setting", key in refused, refused)


def test_a_clean_application_boots() -> None:
    """The whole point: valid configuration is not made harder."""
    check(
        "the shipped defaults validate",
        validate_settings() == [],
        str(validate_settings()),
    )
    check("a bare application boots", _boot(HyperApp()) == "")


def test_every_offending_setting_is_named_at_once() -> None:
    """One restart should be enough to fix them all."""
    app = HyperApp()
    saved = {k: DEFAULTS.get(k) for k in ("POOL_SIZE", "THREAD_POOL_SIZE")}
    DEFAULTS["POOL_SIZE"] = -5
    DEFAULTS["THREAD_POOL_SIZE"] = 999999
    try:
        refused = _boot(app)
    finally:
        for k, v in saved.items():
            if v is None:
                DEFAULTS.pop(k, None)
            else:
                DEFAULTS[k] = v
    check(
        "both offending settings appear in one message",
        "POOL_SIZE" in refused and "THREAD_POOL_SIZE" in refused,
        refused,
    )


def main() -> bool:
    print("\n── middleware ordering ──")
    test_a_bad_middleware_order_is_refused_at_startup()
    test_the_correct_order_boots()
    print("\n── settings bounds ──")
    test_a_setting_outside_its_declared_bounds_is_refused()
    test_a_value_outside_a_declared_choice_is_refused()
    test_every_offending_setting_is_named_at_once()
    print("\n── and valid configuration still boots ──")
    test_a_clean_application_boots()
    return finish()


if __name__ == "__main__":
    run_main(main)
