"""The parallel suite cannot fail a property for how busy the machine is.

What was wrong. ``scripts/test_orgs_resolver_fuzz.py`` failed under the
saturated parallel suite with a Hypothesis ``too_slow`` health check — the only
fuzz file in the tree whose flake was a health check rather than a connect
timeout, and only because it happened to be the one whose generation was
expensive enough to cross the threshold first. ``too_slow`` fires when example
GENERATION averages too long, which under many files running at once on one box
reports the runner's load and nothing about the code under test. The testkit
profile already set ``deadline=None`` for exactly that reason, on the execution
half of the same measurement, and stopped there.

Why it mattered. A test that fails on machine load teaches everyone reading the
run to discount its failures, and the next real failure in that file is
discounted with them. Fixing it per-file would also have re-made the same
decision in a different way in each fuzz file — several already carry their own
hand-rolled ``_SUPPRESS`` list keyed off the same environment variable.

The fix puts the policy on the two registered profiles, where every property
already gets its unspecified settings from: a file's own
``@settings(max_examples=N)`` inherits ``suppress_health_check`` from the loaded
profile without the file mentioning it.

What this proves: the policy is empty when nothing says a parallel suite is
running and carries ``too_slow`` when something does; both registered profiles
carry it, not just the one CI happens to load; and — the load-bearing claim — a
``@settings`` object built the way a fuzz file builds one inherits the
suppression while that profile is loaded.

Reverting the profile registration fails the inheritance check, which is the
one that stands for every fuzz file in the tree.
"""

# hyper-test: unit

import os
from contextlib import contextmanager

from hypothesis import HealthCheck, settings

from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.property import (
    CI_PROFILE,
    DEV_PROFILE,
    _register_profiles,
    suppressed_health_checks,
)

PARALLEL_ENV = "HYPER_TEST_PARALLEL"


@contextmanager
def parallel_env(value: str | None):
    """Run the body with the parallel-suite marker set, unset, or restored."""
    # env-boundary: this test's subject IS the environment read, so it must
    # drive it rather than read a setting.
    before = os.environ.get(PARALLEL_ENV)
    if value is None:
        os.environ.pop(PARALLEL_ENV, None)
    else:
        os.environ[PARALLEL_ENV] = value
    try:
        yield
    finally:
        if before is None:
            os.environ.pop(PARALLEL_ENV, None)
        else:
            os.environ[PARALLEL_ENV] = before
        _register_profiles()


def check_policy_follows_the_run() -> None:
    with parallel_env(None):
        check(
            "a run that is not the parallel suite suppresses nothing",
            suppressed_health_checks() == (),
            f"got {suppressed_health_checks()!r}",
        )
    with parallel_env("1"):
        check(
            "the parallel suite suppresses too_slow",
            HealthCheck.too_slow in suppressed_health_checks(),
            f"got {suppressed_health_checks()!r}",
        )
    with parallel_env("0"):
        check(
            "and only the parallel suite does",
            suppressed_health_checks() == (),
            f"got {suppressed_health_checks()!r}",
        )


def check_both_profiles_carry_it() -> None:
    with parallel_env("1"):
        _register_profiles()
        for name in (CI_PROFILE, DEV_PROFILE):
            suppressed = settings.get_profile(name).suppress_health_check
            check(
                f"profile {name} carries the policy",
                HealthCheck.too_slow in suppressed,
                f"got {list(suppressed)!r}",
            )


def check_a_fuzz_files_own_settings_inherit_it() -> None:
    """The claim the whole fix rests on: no fuzz file has to know about this."""
    with parallel_env("1"):
        _register_profiles()
        settings.load_profile(CI_PROFILE)
        # Exactly what scripts/test_orgs_resolver_fuzz.py writes.
        as_a_fuzz_file_writes_it = settings(max_examples=400)
        check(
            "a bare @settings(max_examples=...) inherits the suppression",
            HealthCheck.too_slow in as_a_fuzz_file_writes_it.suppress_health_check,
            f"got {list(as_a_fuzz_file_writes_it.suppress_health_check)!r}",
        )
        check(
            "without overriding what the file did say",
            as_a_fuzz_file_writes_it.max_examples == 400,
            f"got {as_a_fuzz_file_writes_it.max_examples}",
        )


def main() -> bool:
    check_policy_follows_the_run()
    check_both_profiles_carry_it()
    check_a_fuzz_files_own_settings_inherit_it()
    # Leave the process on the profile the run actually asked for.
    _register_profiles()
    return finish()


if __name__ == "__main__":
    run_main(main)
