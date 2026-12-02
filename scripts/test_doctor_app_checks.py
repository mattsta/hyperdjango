"""An application registers ``hyper doctor`` checks on itself, and ``--app`` runs them.

# hyper-test: unit

Run: uv run hyper-test doctor_app_checks

What was missing
----------------
``hyper doctor`` found checks two ways: the platform's own modules, and the
``hyperdjango.doctor`` entry points of installed distributions. A bundled
service is not installed — nothing puts a ``.dist-info`` for it on the path —
so a service had no route to a doctor check at all: its operational findings
(a stuck job, a backlog past due, unbalanced ledger rows) could not appear
where an operator looks before a deploy.

What was built
--------------
``@app.doctor_check(category, name, order=, replace=)`` registers a check on
the application (``HyperApp.doctor_checks``, the platform's duplicate policy
on ``"<category>.<name>"``). ``hyper doctor --app module:app`` loads the
application and hands it to ``run_doctor(app=...)``, which runs its checks
beside the platform's and the plugins' (``ctx.app`` is the application). The
categories stay bounded: an application names its own (a lowercase
identifier, at most 32 characters, never one of the platform's, at most four).

What this proves
----------------
* An application's check runs under ``run_doctor(app=...)``, sees the
  application as ``ctx.app``, and is scoped by ``--category`` like any other.
* Without the application the category does not exist (a scoped run is
  refused as unknown) and the check does not run.
* The same function under the same name is a no-op; a different one is
  refused naming both; ``replace=True`` takes the name over.
* A platform category, a malformed or over-long category, a fifth category,
  an empty name and an async function are refused at registration.
* A check whose qualified name a plugin already registered is refused
  (``DoctorCheckConflict``) before the run.
* ``hyper doctor --app probe:app --json`` reports the check in its JSON;
  ``--category`` naming it without ``--app`` exits 2; ``--app`` naming
  something that is not a HyperApp exits 2.

Peak RSS: 352 MB (measured; one application and three doctor subprocesses).
"""

import json
import os
import subprocess
import sys
from pathlib import Path

from hyperdjango.app import HyperApp
from hyperdjango.doctor import (
    CheckResult,
    CheckStatus,
    DoctorCheckConflict,
    DoctorContext,
    DoctorReport,
    doctor_check,
    run_doctor,
)
from hyperdjango.doctor._registry import UnknownCategoryError
from hyperdjango.testkit import check, finish, run_main, scratch_dir

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKDIR = scratch_dir("doctor_app_checks")
CATEGORY = "k_app_checks"
CLI_CATEGORY = "k_cli_probe"

_PROBE_APP = f'''"""An application with one doctor check of its own."""

from hyperdjango.app import HyperApp
from hyperdjango.doctor import CheckResult, CheckStatus, DoctorContext

app = HyperApp(title="Doctor probe")
not_an_app = object()


@app.doctor_check("{CLI_CATEGORY}", "backlog")
def backlog(ctx: DoctorContext) -> list[CheckResult]:
    return [
        CheckResult(
            name="backlog",
            category="{CLI_CATEGORY}",
            status=CheckStatus.WARN,
            message=f"{{ctx.app.title}}: 3 jobs past due",
        )
    ]
'''


def _passing(label: str):
    def check_fn(ctx: DoctorContext) -> list[CheckResult]:
        title = "" if ctx.app is None else ctx.app.title
        return [
            CheckResult(
                name=label,
                category=CATEGORY,
                status=CheckStatus.PASS,
                message=f"{title} answered",
            )
        ]

    return check_fn


def _refusal(action) -> str:
    try:
        action()
    except (ValueError, TypeError) as exc:
        return str(exc)
    return ""


def _results(report: DoctorReport, category: str) -> list[CheckResult]:
    return [c for cat in report.categories if cat.name == category for c in cat.checks]


def test_app_checks_run() -> None:
    app = HyperApp(title="Checked app")
    first = _passing("first")
    app.doctor_check(CATEGORY, "first", order=20)(first)
    app.doctor_check(CATEGORY, "second", order=10)(_passing("second"))
    report = run_doctor(
        skip_db=True, output_format="ci", category_filter=CATEGORY, app=app
    )
    results = _results(report, CATEGORY)
    check(
        "the application's checks run, in order, and see the application",
        [(r.name, r.message) for r in results]
        == [("second", "Checked app answered"), ("first", "Checked app answered")],
        repr(results),
    )
    check(
        "the scoped run holds only the application's category",
        [c.name for c in report.categories] == [CATEGORY],
        repr([c.name for c in report.categories]),
    )
    refused = ""
    try:
        run_doctor(skip_db=True, output_format="ci", category_filter=CATEGORY)
    except UnknownCategoryError as exc:
        refused = str(exc)
    check(
        "without the application its category does not exist",
        CATEGORY in refused,
        refused,
    )
    check(
        "the same function under the same name is a no-op",
        _refusal(lambda: app.doctor_check(CATEGORY, "first", order=20)(first)) == "",
    )
    other = _passing("first")
    refusal = _refusal(lambda: app.doctor_check(CATEGORY, "first")(other))
    check(
        "a different function under a bound name is refused naming it",
        f"{CATEGORY}.first" in refusal and "already bound" in refusal,
        refusal,
    )
    check(
        "replace=True takes the name over",
        _refusal(lambda: app.doctor_check(CATEGORY, "first", replace=True)(other)) == ""
        and app.doctor_checks.snapshot()[f"{CATEGORY}.first"].func is other,
    )


def test_registration_bounds() -> None:
    app = HyperApp(title="Bounded app")
    fn = _passing("x")

    async def async_check(ctx: DoctorContext) -> list[CheckResult]:
        return []

    for label, action, expect in (
        (
            "a platform category",
            lambda: app.doctor_check("security", "x")(fn),
            "platform's",
        ),
        (
            "a malformed category",
            lambda: app.doctor_check("Bad-Category", "x")(fn),
            "lowercase identifier",
        ),
        (
            "an over-long category",
            lambda: app.doctor_check("c" * 33, "x")(fn),
            "longer than 32",
        ),
        ("an empty name", lambda: app.doctor_check("k_one", "")(fn), "non-empty"),
        (
            "an async check",
            lambda: app.doctor_check("k_one", "a")(async_check),  # type: ignore[arg-type]
            "async",
        ),
    ):
        refusal = _refusal(action)
        check(f"{label} is refused", expect in refusal, refusal)
    for index in range(4):
        app.doctor_check(f"k_cat_{index}", "x")(fn)
    refusal = _refusal(lambda: app.doctor_check("k_cat_4", "x")(fn))
    check("a fifth category is refused", "at most 4" in refusal, refusal)
    check(
        "a fourth category's further checks are still accepted",
        _refusal(lambda: app.doctor_check("k_cat_3", "y")(_passing("y"))) == "",
    )


def test_conflict_with_a_plugin() -> None:
    doctor_check("k_shared", "same")(_passing("same"))
    app = HyperApp(title="Conflicting app")
    app.doctor_check("k_shared", "same")(_passing("same"))
    refusal = ""
    try:
        run_doctor(skip_db=True, output_format="ci", app=app)
    except DoctorCheckConflict as exc:
        refusal = str(exc)
    check(
        "an application check sharing a plugin check's name is refused before the run",
        "k_shared.same" in refusal,
        refusal,
    )


def _cli(*args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["HYPER_DEBUG"] = "1"
    env["PYTHONPATH"] = f"{WORKDIR}{os.pathsep}{REPO_ROOT}"
    return subprocess.run(
        [sys.executable, "-m", "hyperdjango.cli", "doctor", "--no-db", *args],
        cwd=WORKDIR,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )


def test_cli() -> None:
    WORKDIR.mkdir(parents=True, exist_ok=True)
    (WORKDIR / "doctor_app_probe.py").write_text(_PROBE_APP, encoding="utf-8")
    proc = _cli("--app", "doctor_app_probe:app", "--json")
    start = proc.stdout.find("{")
    try:
        report = json.loads(proc.stdout[start:]) if start >= 0 else {}
    except json.JSONDecodeError:
        report = {}
    found = [
        chk
        for category in report.get("categories", [])
        if category["name"] == CLI_CATEGORY
        for chk in category["checks"]
    ]
    check(
        "hyper doctor --app --json reports the application's check",
        len(found) == 1
        and found[0]["status"] == "warn"
        and found[0]["message"] == "Doctor probe: 3 jobs past due",
        f"exit={proc.returncode}\n{proc.stdout[-2000:]}\n{proc.stderr[-2000:]}",
    )
    without = _cli("--category", CLI_CATEGORY)
    check(
        "without --app the category is unknown (exit 2)",
        without.returncode == 2 and CLI_CATEGORY in without.stderr + without.stdout,
        f"exit={without.returncode}\n{without.stderr[-2000:]}",
    )
    wrong = _cli("--app", "doctor_app_probe:not_an_app")
    check(
        "--app naming something that is not a HyperApp exits 2",
        wrong.returncode == 2 and "not a HyperApp" in wrong.stderr + wrong.stdout,
        f"exit={wrong.returncode}\n{wrong.stderr[-2000:]}",
    )


def main() -> bool:
    test_app_checks_run()
    test_registration_bounds()
    test_conflict_with_a_plugin()
    test_cli()
    return finish()


if __name__ == "__main__":
    run_main(main)
