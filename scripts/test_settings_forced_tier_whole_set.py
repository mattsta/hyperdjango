"""A forced setting is visible to every reader of the settings, not only get_setting.

``testkit.override_setting`` installs a value in the forced tier, the one that
"wins over all four tiers". ``get_setting`` honoured it; ``get_all_settings``
did not — it layered DEFAULTS, the environment and Django and stopped there —
and ``validate_settings`` reads the whole set through ``get_all_settings``. So
the check that decides whether a server may boot answered from the tiers
beneath the override. For an out-of-range value it was worse than invisible:
the override also writes ``HYPER_<NAME>``, the environment loader drops an
out-of-range value by the range rule, and validation therefore checked the
default and passed while every ``get_setting`` reader ran on the bad value.
``resolve_database_url`` — which the CLI commands and the doctor call
directly — ignored the forced tier the same way.

What this proves: under ``override_setting`` the whole-set view carries the
forced value (including one with no environment spelling), ``validate_settings``
refuses an out-of-range forced value by name, ``resolve_database_url`` returns a
forced URL, and all of it is gone once the block exits.

# hyper-test: unit
"""

from __future__ import annotations

from hyperdjango.conf import (
    get_all_settings,
    get_setting,
    resolve_database_url,
    validate_settings,
)
from hyperdjango.testkit import check, finish, override_setting, run_main

# JSON_MAX_DEPTH is declared with an upper bound far below this.
OUT_OF_RANGE_DEPTH = 10_000_000
FORCED_URL = "postgres://forced-tier@127.0.0.1:1/forced_tier_db"
FORCED_HOSTS = ["forced-tier.example", "second.example"]


def test_validate_settings_sees_a_forced_out_of_range_value() -> None:
    with override_setting("JSON_MAX_DEPTH", OUT_OF_RANGE_DEPTH):
        check(
            "get_setting answers the forced value",
            get_setting("JSON_MAX_DEPTH") == OUT_OF_RANGE_DEPTH,
            f"got {get_setting('JSON_MAX_DEPTH')!r}",
        )
        check(
            "get_all_settings carries the same forced value",
            get_all_settings()["JSON_MAX_DEPTH"] == OUT_OF_RANGE_DEPTH,
            f"got {get_all_settings()['JSON_MAX_DEPTH']!r}",
        )
        errors = validate_settings()
        check(
            "validate_settings refuses the forced value by name",
            any(e.startswith("JSON_MAX_DEPTH:") for e in errors),
            f"errors={errors}",
        )
    after = validate_settings()
    check(
        "the refusal is gone once the override is",
        not any(e.startswith("JSON_MAX_DEPTH:") for e in after),
        f"errors={after}",
    )


def test_a_value_with_no_environment_spelling_is_seen() -> None:
    """A list has no environment form, so only the forced tier can carry it."""
    with override_setting("ALLOWED_HOSTS", FORCED_HOSTS):
        check(
            "get_all_settings carries a forced list",
            get_all_settings()["ALLOWED_HOSTS"] == FORCED_HOSTS,
            f"got {get_all_settings()['ALLOWED_HOSTS']!r}",
        )
    check(
        "and drops it after the block",
        get_all_settings()["ALLOWED_HOSTS"] != FORCED_HOSTS,
        f"got {get_all_settings()['ALLOWED_HOSTS']!r}",
    )


def test_database_url_authority_honours_the_forced_tier() -> None:
    with override_setting("DATABASE_URL", FORCED_URL):
        check(
            "resolve_database_url returns the forced URL",
            resolve_database_url() == FORCED_URL,
            f"got {resolve_database_url()!r}",
        )
        check(
            "get_all_settings reports the same URL",
            get_all_settings()["DATABASE_URL"] == FORCED_URL,
            f"got {get_all_settings()['DATABASE_URL']!r}",
        )
    check(
        "the forced URL is gone after the block",
        resolve_database_url() != FORCED_URL,
        f"got {resolve_database_url()!r}",
    )


def main() -> bool:
    test_validate_settings_sees_a_forced_out_of_range_value()
    test_a_value_with_no_environment_spelling_is_seen()
    test_database_url_authority_honours_the_forced_tier()
    return finish()


if __name__ == "__main__":
    run_main(main)
