"""The platform has one check framework, and a registered check runs under it.

There were two. `hyper doctor` had a registry keyed by category and name, an
ordering, plugin discovery through entry points, three output modes and a CI
mode — and it ran. `hyperdjango/checks.py` had a `@register(tag)` decorator, a
registry, six built-in checks, a documentation page and a CLI invocation, and it
ran nothing: `run_checks` had zero callers outside two test files, neither
`_startup` nor `run` called it, and the `hyper check --deploy` the docs opened
with was not a flag that existed. Every one of its six built-ins had a doctor
twin that DID run.

So an author told to "add a check" had two decorators and a doc page pointing at
the dead one, and a check added there would have been registered, listed, and
never executed — which is worse than no framework at all, because the author
believes the condition is now covered.

The second one is gone. This is the surviving one, held to the thing the dead
one failed at:

  1. a check registered with `@doctor_check` RUNS under `run_doctor`;
  2. its FAIL reaches the report, is counted, and appears under its category —
     a check whose failure is not reported is the dead framework again;
  3. a check that raises is reported as a failure rather than aborting the run;
  4. the six built-ins that were deleted still have their answers: the doctor
     reports on the secret key, the session cookies, the database locator,
     DEBUG, ALLOWED_HOSTS and the mail backend;
  5. `hyperdjango.checks` cannot be imported, and `hyper check` — the command
     whose documented flag never existed — is not a command.

# hyper-test: unit
"""

import importlib
import subprocess
import sys

from hyperdjango.doctor import (
    CheckResult,
    CheckStatus,
    DoctorContext,
    doctor_check,
    run_doctor,
)
from hyperdjango.testkit import check, finish, run_main

_CATEGORY = "config"
_FAILING = "one_check_framework_failing_probe"
_RAISING = "one_check_framework_raising_probe"

#: What the deleted framework's six built-ins answered. Each is a doctor check
#: name that must be present in a run, or the question lost its asker.
INHERITED = (
    "secret_key",
    "session_cookies",
    "database_url_format",
    "debug_mode",
    "allowed_hosts",
    "email_backend",
)


@doctor_check(_CATEGORY, _FAILING, order=998)
def _failing(ctx: DoctorContext) -> list[CheckResult]:
    return [
        CheckResult(
            name=_FAILING,
            category=_CATEGORY,
            status=CheckStatus.FAIL,
            message="the registered check ran and failed",
            hint="this check exists to prove a failure reaches the report",
        )
    ]


@doctor_check(_CATEGORY, _RAISING, order=999)
def _raising(ctx: DoctorContext) -> list[CheckResult]:
    raise RuntimeError("a check that cannot answer")


def _results(report) -> list[CheckResult]:
    return [r for cat in report.categories for r in cat.checks]


def _a_registered_check_runs_and_its_failure_is_reported() -> None:
    report = run_doctor(skip_db=True)
    results = _results(report)
    names = {r.name for r in results}

    failing = [r for r in results if r.name == _FAILING]
    check("a registered check runs", len(failing) == 1, sorted(names))
    check(
        "and its failure is reported as a failure",
        len(failing) == 1 and failing[0].status is CheckStatus.FAIL,
        str(failing),
    )
    check(
        "and counted in the run's totals",
        report.total_failed >= 1,
        f"total_failed={report.total_failed}",
    )
    check(
        "and filed under the category it registered with",
        any(
            cat.name == _CATEGORY and any(r.name == _FAILING for r in cat.checks)
            for cat in report.categories
        ),
        [cat.name for cat in report.categories],
    )

    raising = [r for r in results if r.name == _RAISING]
    check(
        "a check that raises is reported, not swallowed",
        len(raising) == 1 and raising[0].status is CheckStatus.FAIL,
        str(raising),
    )
    check(
        "and the rest of the run still happened",
        len(results) > 10,
        f"{len(results)} results",
    )


def _the_deleted_frameworks_questions_still_have_answers() -> None:
    names = {r.name for r in _results(run_doctor(skip_db=True))}
    missing = [name for name in INHERITED if name not in names]
    check(
        "every question the deleted framework asked is still asked",
        not missing,
        f"no doctor check answers: {missing}",
    )


def _the_second_framework_is_gone() -> None:
    raised: BaseException | None = None
    try:
        importlib.import_module("hyperdjango." + "checks")
    except BaseException as exc:  # noqa: BLE001 - the failure IS the subject
        raised = exc
    check(
        "hyperdjango.checks cannot be imported",
        isinstance(raised, ModuleNotFoundError),
        f"{type(raised).__name__}: {raised}",
    )

    completed = subprocess.run(
        [sys.executable, "-m", "hyperdjango.cli", "check"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    combined = completed.stdout + completed.stderr
    check(
        "`hyper check` is not a command",
        completed.returncode != 0 and "Unknown command: check" in combined,
        f"rc={completed.returncode}: {combined[:300]}",
    )


def main() -> bool:
    print("\n── the surviving framework runs what is registered ──")
    _a_registered_check_runs_and_its_failure_is_reported()

    print("\n── and inherited the deleted one's questions ──")
    _the_deleted_frameworks_questions_still_have_answers()

    print("\n── while the second framework is gone ──")
    _the_second_framework_is_gone()
    return finish()


if __name__ == "__main__":
    run_main(main)
