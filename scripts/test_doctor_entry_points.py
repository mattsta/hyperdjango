# hyper-test: unit
"""A distribution outside the platform can ship `hyper doctor` checks.

`doctor/_registry.py` was described as "check registry + `@doctor_check`
decorator + entry point discovery". There was no entry point discovery: the
string `entry_points` appeared nowhere in the tree, and the only way a check
reached the registry was for `hyperdjango.doctor.__init__` to import the module
holding it — a list of nine platform modules that nothing outside the platform
can add to. So the documented third-party plugin mechanism did not exist, and
an operator who read the description and shipped a distribution declaring the
group would see their checks silently never run, with the doctor reporting a
clean bill of health it had no basis for.

`run_doctor` now imports every module named by a `hyperdjango.doctor` entry
point, once per process, before it reads the registry. This test installs a
real one: it writes a module and a `.dist-info` directory onto `sys.path` the
way an installed distribution looks, and asserts the check inside it ran and
appeared in the report. It installs a second, deliberately broken plugin
alongside it, and asserts that its import failure became one FAIL check named
after the entry rather than an exception out of `run_doctor` — and that the
working plugin's check still ran.

Run: uv run hyper-test doctor_entry_points
"""

import importlib
import shutil
import sys

from hyperdjango.doctor import (
    CheckStatus,
    DoctorReport,
    discover_checks,
    reset_check_discovery,
    run_doctor,
)
from hyperdjango.doctor._registry import _registry as _doctor_registry
from hyperdjango.testkit import check, finish, run_main, scratch_dir

SITE = scratch_dir("doctor_entry_points") / "site"

WORKING_MODULE = '''"""A plugin whose import registers one doctor check."""

from hyperdjango.doctor import CheckResult, CheckStatus, DoctorContext, doctor_check


@doctor_check("k3r_plugin", "installed", order=10)
def check_installed(ctx: DoctorContext) -> list[CheckResult]:
    return [
        CheckResult(
            name="installed",
            category="k3r_plugin",
            status=CheckStatus.PASS,
            message="the plugin's own check ran",
        )
    ]
'''

BROKEN_MODULE = '''"""A plugin that cannot be imported, which is the point of it."""

raise RuntimeError("this plugin is deliberately broken")
'''


def _install_distribution(dist: str, module: str, source: str, entry: str) -> None:
    """Write ``module`` and the .dist-info that declares its entry point.

    This is what an installed distribution looks like to
    ``importlib.metadata``: a module importable from a ``sys.path`` entry, and
    a sibling ``<name>-<version>.dist-info`` directory holding METADATA and
    entry_points.txt. Building it by hand is the only way to test discovery
    without installing something into the environment the suite runs in.

    ``dist`` must not contain a hyphen: ``importlib.metadata`` de-duplicates
    distributions by the part of the directory stem before its FIRST hyphen, so
    two hyphenated names sharing a first segment collapse into one and only the
    earlier of the two plugins is ever seen.
    """
    SITE.mkdir(parents=True, exist_ok=True)
    (SITE / f"{module}.py").write_text(source)
    info = SITE / f"{dist}-1.0.dist-info"
    info.mkdir(exist_ok=True)
    (info / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: {dist}\nVersion: 1.0\n"
    )
    (info / "entry_points.txt").write_text(
        f"[hyperdjango.doctor]\n{entry} = {module}\n"
    )


def _results(report: DoctorReport, category: str) -> list:
    """Every check result the report holds for one category."""
    return [
        r
        for summary in report.categories
        for r in summary.checks
        if r.category == category
    ]


def _setup() -> None:
    """Put both plugins on the path and make the metadata readers see them."""
    shutil.rmtree(SITE.parent, ignore_errors=True)
    _install_distribution(
        "k3rdoctorplugin", "k3r_doctor_plugin", WORKING_MODULE, "k3r_plugin"
    )
    _install_distribution(
        "k3rdoctorbroken", "k3r_doctor_broken", BROKEN_MODULE, "k3r_broken"
    )
    sys.path.insert(0, str(SITE))
    importlib.invalidate_caches()
    reset_check_discovery()


def _teardown() -> None:
    """Take the plugins back off the path and out of the registry."""
    if str(SITE) in sys.path:
        sys.path.remove(str(SITE))
    sys.modules.pop("k3r_doctor_plugin", None)
    _doctor_registry.unregister("k3r_plugin.installed")
    reset_check_discovery()
    importlib.invalidate_caches()
    shutil.rmtree(SITE.parent, ignore_errors=True)


def test_an_installed_plugins_check_runs() -> None:
    """`run_doctor` imports the module the entry point names, and runs it.

    Nothing here drives discovery itself: the assertion is that asking for a
    report is what finds the plugin, because that is the only entry an operator
    running ``hyper doctor`` goes through.
    """
    report = run_doctor(skip_db=True, category_filter="k3r_plugin")
    results = _results(report, "k3r_plugin")
    check(
        "the report holds exactly the plugin's one result",
        len(results) == 1,
        str(results),
    )
    check(
        "and running the doctor is what put its check in the registry",
        "k3r_plugin.installed" in _doctor_registry,
    )
    if len(results) != 1:
        return
    check("which passed", results[0].status is CheckStatus.PASS)
    check(
        "and says what the plugin wrote",
        results[0].message == "the plugin's own check ran",
    )
    check(
        "the plugin's own category is reported under its own name",
        [s.name for s in report.categories] == ["k3r_plugin"],
        str([s.name for s in report.categories]),
    )


def test_a_broken_plugin_is_a_failing_check_not_a_crash() -> None:
    """An entry point that will not import is reported and named."""
    report = run_doctor(skip_db=True, category_filter="extensions")
    results = [r for r in _results(report, "extensions") if r.name == "k3r_broken"]
    check("the broken entry point produced one result", len(results) == 1)
    if len(results) != 1:
        return
    failure = results[0]
    check("reported as a failure", failure.status is CheckStatus.FAIL)
    check(
        "whose message carries the import error",
        "this plugin is deliberately broken" in failure.message,
        failure.message,
    )
    check(
        "whose detail names the entry point and its group",
        "k3r_broken = k3r_doctor_broken" in failure.detail
        and "hyperdjango.doctor" in failure.detail,
        failure.detail,
    )
    check(
        "and whose hint says what is missing from the report",
        "missing from this report" in failure.hint,
        failure.hint,
    )


def test_discovery_happens_once_per_process() -> None:
    """A second run must not re-import plugins or re-report their failures.

    A failed import is cached as a failure by the import system, so a rescan
    would either find nothing wrong or say something different about the same
    broken plugin — and the report would change between two runs that saw the
    same machine.
    """
    first = discover_checks()
    second = discover_checks()
    check("the same scan result is handed back", first is second)
    report = run_doctor(skip_db=True, category_filter="extensions")
    again = run_doctor(skip_db=True, category_filter="extensions")
    check(
        "and both reports name the same failing plugin",
        [r.name for r in _results(report, "extensions")]
        == [r.name for r in _results(again, "extensions")]
        == ["k3r_broken"],
    )


def main() -> bool:
    _setup()
    try:
        print("\n── an installed plugin's checks run ──")
        test_an_installed_plugins_check_runs()
        print("\n── a broken plugin is reported, not raised ──")
        test_a_broken_plugin_is_a_failing_check_not_a_crash()
        print("\n── discovery happens once ──")
        test_discovery_happens_once_per_process()
    finally:
        _teardown()
    return finish()


if __name__ == "__main__":
    run_main(main)
