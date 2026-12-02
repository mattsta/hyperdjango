"""A test can state the setting value it wants to measure, and get it.

``get_setting`` resolves four sources in order of permanence — a Django
setting, then ``HYPER_*`` in the environment (and ``.env``), then ``DEFAULTS``,
then the caller's fallback. The usual test gesture, ``patch.dict(DEFAULTS,
...)``, writes to the LOWEST of those. The test runner exports ``HYPER_DEBUG``
into every subprocess it starts, so a test that patched ``DEFAULTS["DEBUG"]``
changed nothing ``get_setting`` would ever read: it went green while measuring
the branch it meant to leave, and the branch it meant to measure was never
executed at all. The same hole is open for every key the runner exports —
``CPU_BUDGET``, the seed and admin secrets, the signing keys.

``override_setting`` closes it with one tier above all four, and restores what
it displaced on the way out: the forced entry, the environment variable
(including its absence), and the resolution caches.

These checks set ``HYPER_DEBUG`` in the environment first, so the situation
under test is the runner's situation. They then assert the difference directly:
``patch.dict(DEFAULTS, ...)`` does NOT change the answer, ``override_setting``
does, and after the block the environment is byte-for-byte what it was.

Run: uv run hyper-test override_setting
"""

# hyper-test: unit

import os
from unittest.mock import patch

from hyperdjango.conf import (
    DEFAULTS,
    clear_settings_cache,
    get_setting,
    is_explicitly_set,
)
from hyperdjango.testkit import check, finish, override_setting, run_main


def test_the_env_var_beats_a_patched_default() -> None:
    """The premise: this is why patching DEFAULTS measured nothing."""
    os.environ["HYPER_DEBUG"] = "1"
    clear_settings_cache()
    check(
        "with HYPER_DEBUG set, DEBUG resolves from the environment",
        get_setting("DEBUG") is True,
        f"DEBUG={get_setting('DEBUG')!r}",
    )
    with patch.dict(DEFAULTS, {"DEBUG": False}):
        check(
            "and patching DEFAULTS does not change the answer",
            get_setting("DEBUG") is True,
            f"DEBUG={get_setting('DEBUG')!r}",
        )


def test_the_override_wins_over_the_env_var() -> None:
    os.environ["HYPER_DEBUG"] = "1"
    clear_settings_cache()
    with override_setting("DEBUG", False):
        check(
            "override_setting turns DEBUG off despite HYPER_DEBUG=1",
            get_setting("DEBUG") is False,
            f"DEBUG={get_setting('DEBUG')!r}",
        )
        check(
            "and the environment variable agrees with it inside the block",
            os.environ.get("HYPER_DEBUG") == "0",
            f"HYPER_DEBUG={os.environ.get('HYPER_DEBUG')!r}",
        )
        check(
            "and the value still reads as explicitly configured",
            is_explicitly_set("DEBUG"),
            "is_explicitly_set('DEBUG')",
        )
    check(
        "and leaving the block restores the environment exactly",
        os.environ.get("HYPER_DEBUG") == "1",
        f"HYPER_DEBUG={os.environ.get('HYPER_DEBUG')!r}",
    )
    check(
        "and DEBUG resolves from the environment again",
        get_setting("DEBUG") is True,
        f"DEBUG={get_setting('DEBUG')!r}",
    )


def test_an_absent_env_var_stays_absent() -> None:
    os.environ.pop("HYPER_CACHE_KEY_PREFIX", None)
    clear_settings_cache()
    with override_setting("CACHE_KEY_PREFIX", "overridden"):
        check(
            "an override works for a key the environment does not set",
            get_setting("CACHE_KEY_PREFIX") == "overridden",
            f"prefix={get_setting('CACHE_KEY_PREFIX')!r}",
        )
    check(
        "and the variable it invented is gone afterwards",
        "HYPER_CACHE_KEY_PREFIX" not in os.environ,
        f"env={os.environ.get('HYPER_CACHE_KEY_PREFIX')!r}",
    )


def test_a_non_scalar_value_removes_the_env_var_for_the_block() -> None:
    """A list has no faithful one-line env spelling, so none is invented."""
    os.environ["HYPER_ALLOWED_HOSTS"] = "from-env.example"
    clear_settings_cache()
    with override_setting("ALLOWED_HOSTS", ["forced.example"]):
        check(
            "the override supplies the list",
            get_setting("ALLOWED_HOSTS") == ["forced.example"],
            f"hosts={get_setting('ALLOWED_HOSTS')!r}",
        )
        check(
            "and the contradicting environment variable is out of the way",
            "HYPER_ALLOWED_HOSTS" not in os.environ,
            f"env={os.environ.get('HYPER_ALLOWED_HOSTS')!r}",
        )
    check(
        "and it comes back when the block ends",
        os.environ.get("HYPER_ALLOWED_HOSTS") == "from-env.example",
        f"env={os.environ.get('HYPER_ALLOWED_HOSTS')!r}",
    )
    os.environ.pop("HYPER_ALLOWED_HOSTS", None)
    clear_settings_cache()


def test_it_beats_the_callers_own_fallback() -> None:
    """The fourth tier is the caller's ``default=`` argument, and it loses too.

    A name the settings catalogue does not know cannot be delivered by the
    environment tier at all — the loader only walks declared settings — so this
    is the case that can only be answered from above all four.
    """
    unknown = "K2_PROBE_ONLY_SETTING"
    check(
        "an unknown setting normally falls through to the caller's default",
        get_setting(unknown, "fallback") == "fallback",
        f"value={get_setting(unknown, 'fallback')!r}",
    )
    with override_setting(unknown, "forced"):
        check(
            "and an override outranks even that",
            get_setting(unknown, "fallback") == "forced",
            f"value={get_setting(unknown, 'fallback')!r}",
        )
        check(
            "and it reports as explicitly configured",
            is_explicitly_set(unknown),
            f"is_explicitly_set({unknown!r})",
        )
    check(
        "and the fallback is back afterwards",
        get_setting(unknown, "fallback") == "fallback",
        f"value={get_setting(unknown, 'fallback')!r}",
    )


def test_overrides_nest_and_unwind_in_order() -> None:
    os.environ.pop("HYPER_CACHE_TTL_SECONDS", None)
    clear_settings_cache()
    with override_setting("CACHE_TTL_SECONDS", 11):
        check(
            "the outer override applies", get_setting("CACHE_TTL_SECONDS") == 11, "11"
        )
        with override_setting("CACHE_TTL_SECONDS", 22):
            check(
                "the inner override applies",
                get_setting("CACHE_TTL_SECONDS") == 22,
                "22",
            )
        check(
            "and leaving the inner block restores the outer value",
            get_setting("CACHE_TTL_SECONDS") == 11,
            f"ttl={get_setting('CACHE_TTL_SECONDS')!r}",
        )
    check(
        "and leaving both restores the configured value",
        get_setting("CACHE_TTL_SECONDS") == DEFAULTS["CACHE_TTL_SECONDS"],
        f"ttl={get_setting('CACHE_TTL_SECONDS')!r}",
    )


def test_an_exception_still_restores_everything() -> None:
    os.environ["HYPER_DEBUG"] = "1"
    clear_settings_cache()
    raised = False
    try:
        with override_setting("DEBUG", False):
            raise RuntimeError("the block failed")
    except RuntimeError:
        raised = True
    check("the exception propagates", raised, "RuntimeError")
    check(
        "and the environment variable is restored anyway",
        os.environ.get("HYPER_DEBUG") == "1",
        f"HYPER_DEBUG={os.environ.get('HYPER_DEBUG')!r}",
    )
    check(
        "and so is the resolved value",
        get_setting("DEBUG") is True,
        f"DEBUG={get_setting('DEBUG')!r}",
    )


def main() -> bool:
    original = os.environ.get("HYPER_DEBUG")
    try:
        print("\n── why patching DEFAULTS measured the wrong branch ──")
        test_the_env_var_beats_a_patched_default()

        print("\n── what override_setting does instead ──")
        test_the_override_wins_over_the_env_var()
        test_an_absent_env_var_stays_absent()
        test_a_non_scalar_value_removes_the_env_var_for_the_block()
        test_it_beats_the_callers_own_fallback()

        print("\n── and it unwinds exactly ──")
        test_overrides_nest_and_unwind_in_order()
        test_an_exception_still_restores_everything()
    finally:
        if original is None:
            os.environ.pop("HYPER_DEBUG", None)
        else:
            os.environ["HYPER_DEBUG"] = original
        clear_settings_cache()
    return finish()


if __name__ == "__main__":
    run_main(main)
