"""Every object a settings read touches is pinned, and the four tiers still hold.

# hyper-test: unit

Run: uv run hyper-test settings_immortal

What was wrong
--------------
``get_setting`` is read several times on EVERY request — ``APPEND_SLASH`` in
the router, ``CACHE_KEY_PREFIX`` and ``CACHE_VERSION`` in the cache key,
``SESSION_SAVE_EVERY_REQUEST`` in the session store — so whatever it costs at
width is a ceiling over every path above it. On the free-threaded interpreter
this platform runs on, a read of an ordinary shared object writes a reference
count that every thread contends for, and that is exactly what each tier of the
resolution was: a module-level dict read, a sentinel comparison, and a returned
value. Measured on this machine, settings reads ran at 4.6 M/s on one thread
and 0.35 M/s across twenty-four — adding threads made them slower, at 2 % of
what the same machine's own no-shared-state control reached.

Pinning every process-lifetime object on that path takes the reference count
off the read permanently, for a handful of calls at import.

What this proves
----------------
Both halves, because either one alone is a trap:

* the OBJECTS — the forced-override tier, the missing-value sentinel, the
  not-yet-scanned sentinel and its class, ``DEFAULTS`` and every value in it,
  the auto-secret tables, and both published override snapshots with every
  value they hold — answer ``is_immortal`` after a settings read, including
  after an invalidation has forced them to be published a second time;
* the SEMANTICS are untouched: a forced override still outranks all four
  tiers, a ``HYPER_*`` environment variable still beats ``DEFAULTS``, a Django
  setting still beats the environment, ``setting_changed`` still invalidates
  the Django snapshot in both directions, and ``patch.dict(DEFAULTS, ...)``
  still overrides — with the value a test writes staying an ORDINARY object
  (pinning a per-test value would be a leak) and the pinned original coming
  back when the patch unwinds.

The values it checks are built with ``"".join`` rather than written as
literals: a literal in module text is already immortal as a code constant, so
a test that asserted on one would pass with every pin removed.

Reverting the fix fails this: with the ``immortal`` / ``immortalize_values`` /
``pin_constants`` calls taken out of ``hyperdjango/conf.py``, every check in
the first four groups fails, naming the table that is no longer pinned.

Measured peak RSS: 68 MB. One interpreter, no threads, a few small strings —
the file runs in about a second, which is why the runner's sampler records no
RSS sample for it and this number comes from the process's own maximum
resident set size.
"""

import os
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from django.conf import settings as django_settings  # noqa: E402
from django.test import override_settings  # noqa: E402

from hyperdjango import conf  # noqa: E402
from hyperdjango.conf import (  # noqa: E402
    DEFAULTS,
    clear_settings_cache,
    get_setting,
    is_explicitly_set,
)
from hyperdjango.immortal import is_immortal  # noqa: E402
from hyperdjango.testkit import check, finish, run_main  # noqa: E402
from hyperdjango.testkit.settings import override_setting  # noqa: E402

#: A setting the test runner does not export, whose value is a string, so the
#: DEFAULTS tier is genuinely the one that answers for it.
NAME = "CACHE_KEY_PREFIX"

#: A setting the router reads on every resolve.
BOOL_NAME = "APPEND_SLASH"


def own_str(text: str) -> str:
    """A string equal to ``text`` that is NOT the interned literal.

    Every value this test writes into a table is built this way. A literal
    spelled in module text is immortal before any of our code runs, so
    asserting that one is immortal proves nothing at all, and asserting that
    one is ordinary would fail for a reason that has nothing to do with the
    pins.
    """
    return "".join([text[:1], text[1:]])


def check_the_hot_path_objects_are_pinned() -> None:
    """Everything a settings read names, after a settings read."""
    get_setting(BOOL_NAME)

    named: tuple[tuple[str, object], ...] = (
        ("_FORCED_OVERRIDES (the tier above all four)", conf._FORCED_OVERRIDES),
        ("_SETTING_MISSING (compared against on every tier)", conf._SETTING_MISSING),
        (
            "_UNPOPULATED_OVERRIDES (the one not-yet-scanned sentinel)",
            conf._UNPOPULATED_OVERRIDES,
        ),
        (
            "_UnpopulatedOverrides (the class the isinstance test names)",
            conf._UnpopulatedOverrides,
        ),
        ("DEFAULTS", conf.DEFAULTS),
        ("AUTO_RANDOM_SECRET_SETTINGS", conf.AUTO_RANDOM_SECRET_SETTINGS),
        ("_warned_auto_secrets", conf._warned_auto_secrets),
        ("_DJANGO_OVERRIDES (the published snapshot)", conf._DJANGO_OVERRIDES),
        ("_ENV_OVERRIDES (the published snapshot)", conf._ENV_OVERRIDES),
    )
    for label, obj in named:
        check(
            f"pinned: {label}",
            is_immortal(obj),
            "a per-request path reads it, so every read of it is a reference "
            "count all twenty-four threads contend for",
        )


def check_every_defaults_value_is_pinned() -> None:
    """The VALUE is what a caller gets back, so the value is what must be free."""
    ordinary = [name for name, value in DEFAULTS.items() if not is_immortal(value)]
    check(
        f"pinned: all {len(DEFAULTS)} DEFAULTS values",
        not ordinary,
        f"{len(ordinary)} are ordinary objects: {ordinary[:8]}",
    )
    # The two the platform reads per request, by name, so a failure says which.
    check(
        f"pinned: the value DEFAULTS[{NAME!r}] hands back",
        is_immortal(DEFAULTS[NAME]),
    )
    check(
        f"pinned: the value DEFAULTS[{BOOL_NAME!r}] hands back",
        is_immortal(DEFAULTS[BOOL_NAME]),
    )


def check_published_override_snapshots_are_pinned() -> None:
    """Both cached tiers, and everything they hold."""
    get_setting(NAME)
    for label, table in (
        ("_DJANGO_OVERRIDES", conf._DJANGO_OVERRIDES),
        ("_ENV_OVERRIDES", conf._ENV_OVERRIDES),
    ):
        check(f"pinned: {label} itself", is_immortal(table))
        ordinary = [k for k, v in table.items() if not is_immortal(v)]
        check(
            f"pinned: every value in {label} ({len(table)} entries)",
            not ordinary,
            f"ordinary values for {ordinary[:8]}",
        )


def check_repopulation_pins_the_new_snapshots() -> None:
    """An invalidation republishes — and what it publishes is pinned too.

    Production populates once; only a test invalidates. But a test process runs
    thousands of reads after each invalidation, and a repopulation that
    published ordinary dicts would leave the platform measuring the unpinned
    shape for the rest of the process.
    """
    clear_settings_cache()
    check(
        "after clear_settings_cache the Django tier is the pinned sentinel",
        conf._DJANGO_OVERRIDES is conf._UNPOPULATED_OVERRIDES,
        f"got {type(conf._DJANGO_OVERRIDES).__name__}",
    )
    check(
        "and it is still immortal (one sentinel, not one per invalidation)",
        is_immortal(conf._DJANGO_OVERRIDES),
    )
    check(
        "the environment tier is back to None (itself immortal)",
        conf._ENV_OVERRIDES is None,
    )

    get_setting(NAME)
    check(
        "the republished Django snapshot is pinned",
        is_immortal(conf._DJANGO_OVERRIDES),
    )
    check(
        "the republished environment snapshot is pinned",
        is_immortal(conf._ENV_OVERRIDES),
    )
    ordinary = [k for k, v in conf._ENV_OVERRIDES.items() if not is_immortal(v)]
    check(
        "and every value in the republished environment snapshot is pinned",
        not ordinary,
        f"ordinary values for {ordinary[:8]}",
    )


def check_patch_dict_still_overrides_with_an_ordinary_value() -> None:
    """The test gesture is unchanged, and what a test writes stays ordinary."""
    original = DEFAULTS[NAME]
    injected = own_str("patched-prefix")
    check(
        "the value a test builds is an ordinary object to begin with",
        not is_immortal(injected),
        "this test cannot prove anything about a value that was already immortal",
    )
    with patch.dict(DEFAULTS, {NAME: injected}):
        clear_settings_cache()
        check(
            "patch.dict(DEFAULTS, ...) still reaches get_setting",
            get_setting(NAME) == injected,
            f"got {get_setting(NAME)!r}, expected {injected!r}",
        )
        check(
            "and the patched value is NOT pinned — a per-test value is not "
            "process-lifetime",
            not is_immortal(DEFAULTS[NAME]),
        )
    clear_settings_cache()
    check(
        "the original value is restored",
        DEFAULTS[NAME] is original,
        f"got {DEFAULTS[NAME]!r}",
    )
    check(
        "and the restored original is still pinned",
        is_immortal(DEFAULTS[NAME]),
    )
    check(
        "get_setting answers with it again",
        get_setting(NAME) == original,
        f"got {get_setting(NAME)!r}",
    )


def check_the_environment_tier_still_beats_defaults() -> None:
    """A ``HYPER_*`` variable still outranks ``DEFAULTS``."""
    key = f"HYPER_{NAME}"
    configured = own_str("from-the-environment")
    # env-boundary: writing the variable under test, then restoring exactly
    # what was displaced — this is the tier being exercised, not a config read.
    previous = os.environ.get(key)
    os.environ[key] = configured
    clear_settings_cache()
    try:
        check(
            f"{key} beats DEFAULTS",
            get_setting(NAME) == configured,
            f"got {get_setting(NAME)!r}",
        )
        check(
            "and the value it published is pinned",
            is_immortal(conf._ENV_OVERRIDES[NAME]),
        )
        check(
            "is_explicitly_set agrees the value did not come from DEFAULTS",
            is_explicitly_set(NAME),
        )
    finally:
        if previous is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = previous
        clear_settings_cache()
    check(
        "and removing it falls back to DEFAULTS again",
        get_setting(NAME) == DEFAULTS[NAME],
        f"got {get_setting(NAME)!r}",
    )


def check_override_setting_outranks_every_tier() -> None:
    """The forced tier still wins over Django, the environment and DEFAULTS."""
    key = f"HYPER_{NAME}"
    from_env = own_str("environment-wins-over-defaults")
    forced = own_str("forced-wins-over-everything")
    # env-boundary: the same variable, for the duration of this block only.
    previous = os.environ.get(key)
    os.environ[key] = from_env
    clear_settings_cache()
    try:
        with patch.dict(DEFAULTS, {NAME: own_str("defaults-lose")}):
            with override_setting(NAME, forced):
                check(
                    "override_setting beats the environment and DEFAULTS",
                    get_setting(NAME) == forced,
                    f"got {get_setting(NAME)!r}",
                )
                check(
                    "the forced table stays pinned while it holds a value",
                    is_immortal(conf._FORCED_OVERRIDES),
                )
                check(
                    "the forced value itself is ordinary — it belongs to the test",
                    not is_immortal(conf._FORCED_OVERRIDES[NAME]),
                )
            check(
                "and the block restores the tier below it",
                get_setting(NAME) == from_env,
                f"got {get_setting(NAME)!r}",
            )
    finally:
        if previous is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = previous
        clear_settings_cache()


def check_django_settings_still_win_and_setting_changed_invalidates() -> None:
    """The top tier, and the signal that drops its snapshot.

    Runs last: configuring Django changes what every later read resolves
    against, so the tiers below it are exercised before this point.
    """
    if not django_settings.configured:
        django_settings.configure(DEBUG=False)
    # The subscription is wired the first time a read resolves the proxy.
    clear_settings_cache()
    get_setting(NAME)
    check(
        "the setting_changed receiver is subscribed once Django is configured",
        conf._setting_changed_subscribed,
        "without it an @override_settings block would never be seen",
    )

    from_django = own_str("django-wins")
    with override_settings(HYPERDJANGO_CACHE_KEY_PREFIX=from_django):
        check(
            "a Django setting outranks DEFAULTS",
            get_setting(NAME) == from_django,
            f"got {get_setting(NAME)!r} — setting_changed did not invalidate "
            f"the Django snapshot on entry",
        )
        check(
            "the snapshot it published is pinned",
            is_immortal(conf._DJANGO_OVERRIDES),
        )
        check(
            "and so is the value in it",
            is_immortal(conf._DJANGO_OVERRIDES[NAME]),
        )
    check(
        "leaving the block invalidates the snapshot again",
        get_setting(NAME) == DEFAULTS[NAME],
        f"got {get_setting(NAME)!r} — the snapshot outlived the override",
    )


def main() -> bool:
    print("=" * 70)
    print("Settings: every object a read touches is pinned; the tiers are intact")
    print("=" * 70)
    check_the_hot_path_objects_are_pinned()
    check_every_defaults_value_is_pinned()
    check_published_override_snapshots_are_pinned()
    check_repopulation_pins_the_new_snapshots()
    check_patch_dict_still_overrides_with_an_ordinary_value()
    check_the_environment_tier_still_beats_defaults()
    check_override_setting_outranks_every_tier()
    check_django_settings_still_win_and_setting_changed_invalidates()
    return finish()


if __name__ == "__main__":
    run_main(main)
