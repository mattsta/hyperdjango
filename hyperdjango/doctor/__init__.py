"""
HyperDjango Doctor — platform health diagnostic tool.

Usage:
    uv run hyper doctor              # Full diagnostic
    uv run hyper doctor --no-db      # Skip database checks
    uv run hyper doctor --json       # JSON output
    uv run hyper doctor --ci         # CI-friendly (exit code 1 on failure)

Adding checks
-------------
Inside the platform, a check is a function decorated with
:func:`doctor_check`; ``hyperdjango.doctor`` imports the modules holding them
at the bottom of this file, which is what registers them.

Outside it, a distribution declares an entry point in the
``hyperdjango.doctor`` group whose value is a module::

    [project.entry-points."hyperdjango.doctor"]
    acme = "acme.doctor_checks"

:func:`run_doctor` imports every such module once per process before it runs
anything, so the ``@doctor_check`` decorators at the module's top level put its
checks in the same registry the platform's own are in — including under a
category of the plugin's own naming, which the report will show after the
platform's categories. An entry point that will not import is reported as one
FAIL check named after the entry, under "extensions", and the rest of the
report is still produced: a doctor that refuses to run because a plugin is
broken is useless in exactly the situation it exists for.

The duplicate policy on the registry applies across the boundary. A plugin
registering a check under a ``"<category>.<name>"`` the platform already uses
is refused, naming both; ``@doctor_check(..., replace=True)`` is how a
distribution says it means to substitute its own version.

An application that is not installed — a bundled service — cannot declare an
entry point. It registers its checks on itself with ``@app.doctor_check(
category, name)`` (see :mod:`hyperdjango.doctor_registration` for the bounded
category rule), and ``hyper doctor --app module:app`` passes the application
to :func:`run_doctor`, which runs them with the rest; ``ctx.app`` is the
application. A qualified name one of them shares with a plugin's check is
refused (``DoctorCheckConflict``) before anything runs.

A check that reads the run's database hands its read to
:func:`hyperdjango.doctor.database_read.read_database`, which runs it on a
connection of its own and SKIPs, naming why, when the run has no database or
it cannot be reached. It is imported from its own module, not from this
package: it needs the native database layer, and this package must import
without the extension so ``hyper doctor --category build`` can report that
the extension is not built.
"""

from hyperdjango.doctor._listing import CheckDescription, CheckListing, list_checks
from hyperdjango.doctor._native import NATIVE
from hyperdjango.doctor._options import (
    DoctorOption,
    DoctorOptionError,
    declared_options,
    doctor_option,
    parse_option_arguments,
)
from hyperdjango.doctor._registry import (
    CATEGORY_NAMES,
    DISCOVERY_CATEGORY,
    ENTRY_POINT_GROUP,
    PLATFORM_CHECK_MODULES,
    CheckResult,
    CheckStatus,
    DoctorCheckConflict,
    DoctorContext,
    DoctorReport,
    discover_checks,
    doctor_check,
    reset_check_discovery,
)
from hyperdjango.doctor._runner import run_doctor
from hyperdjango.doctor._scrape import (
    ensure_scrape,
    labelled_series_values,
    no_scrape_reason,
    series_value,
)

__all__ = [
    "NATIVE",
    "CheckDescription",
    "CheckListing",
    "list_checks",
    "DoctorOption",
    "DoctorOptionError",
    "declared_options",
    "doctor_option",
    "parse_option_arguments",
    "CATEGORY_NAMES",
    "DISCOVERY_CATEGORY",
    "ENTRY_POINT_GROUP",
    "PLATFORM_CHECK_MODULES",
    "CheckResult",
    "CheckStatus",
    "DoctorCheckConflict",
    "DoctorContext",
    "DoctorReport",
    "discover_checks",
    "doctor_check",
    "reset_check_discovery",
    "run_doctor",
    "ensure_scrape",
    "labelled_series_values",
    "no_scrape_reason",
    "series_value",
]

# Import check modules to trigger decorator registration.
#
# Every one of them reaches the compiled extension — directly, or through the
# app, the database driver or the telemetry registry. On a checkout where it is
# not built, importing them raised ImportError out of `import
# hyperdjango.doctor`, so the one command that diagnoses a missing build could
# not start. Without the extension the doctor registers instead the single
# check that can be answered without it, which names the build command.
if NATIVE.available:
    import hyperdjango.doctor._checks_billing  # noqa: F401
    import hyperdjango.doctor._checks_build  # noqa: F401
    import hyperdjango.doctor._checks_changefeed  # noqa: F401
    import hyperdjango.doctor._checks_config  # noqa: F401
    import hyperdjango.doctor._checks_database  # noqa: F401
    import hyperdjango.doctor._checks_deadlines  # noqa: F401
    import hyperdjango.doctor._checks_filesystem  # noqa: F401
    import hyperdjango.doctor._checks_jws  # noqa: F401
    import hyperdjango.doctor._checks_messaging  # noqa: F401
    import hyperdjango.doctor._checks_observability  # noqa: F401
    import hyperdjango.doctor._checks_orgs  # noqa: F401
    import hyperdjango.doctor._checks_outcalls  # noqa: F401
    import hyperdjango.doctor._checks_perf  # noqa: F401
    import hyperdjango.doctor._checks_python  # noqa: F401
    import hyperdjango.doctor._checks_security  # noqa: F401
    import hyperdjango.doctor._checks_webhooks  # noqa: F401
else:
    import hyperdjango.doctor._checks_native_absent  # noqa: F401
