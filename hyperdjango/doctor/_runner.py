"""Doctor runner — executes all checks and builds the report."""

import contextlib
import sys
import time
from collections.abc import Mapping
from typing import TYPE_CHECKING

import hyperdjango
from hyperdjango.doctor._native import close_pool
from hyperdjango.doctor._options import resolve_options
from hyperdjango.doctor._output import render_ci, render_json, render_terminal
from hyperdjango.doctor._registry import (
    CATEGORY_NAMES,
    DATABASE_CATEGORY,
    CategorySummary,
    CheckResult,
    CheckStatus,
    DoctorContext,
    DoctorReport,
    UnknownCategoryError,
    checks_for_run,
    discover_checks,
    get_all_categories,
    get_checks,
    known_categories,
    order_categories,
)

# The bootstrap-safe route to the platform clock: the doctor runs (and reports
# the build) where the native extension is not built yet, so it reads the clock
# through logging's boundary, which IS the native clock once it exists.
from hyperdjango.logging._native_compat import utc_now

if TYPE_CHECKING:
    # The application is only named here: the doctor must import where the
    # native extension (which hyperdjango.app loads) is not built.
    from hyperdjango.app import HyperApp


def run_doctor(
    database_url: str = "",
    database_url_explicit: bool = True,
    verbose: bool = False,
    skip_db: bool = False,
    output_format: str = "terminal",
    category_filter: str = "",
    app: HyperApp | None = None,
    app_package: str = "",
    options: Mapping[str, str] | None = None,
) -> DoctorReport:
    """Execute all registered doctor checks and return a report.

    ``database_url_explicit`` says whether ``database_url`` was named for
    this run or resolved from the platform's settings (``hyper doctor``
    without ``--database``): ``ctx.database_url_explicit``.

    ``app`` is the application ``hyper doctor --app`` loaded: the checks it
    registered on itself (``@app.doctor_check``) run beside the platform's and
    the plugins', and every check sees it as ``ctx.app``. ``app_package`` is the
    package it was loaded from (``ctx.app_package``). A key an application
    check shares with a registered one raises ``DoctorCheckConflict`` naming
    both, before anything runs.
    """
    ctx = DoctorContext(
        database_url=database_url,
        database_url_explicit=database_url_explicit,
        verbose=verbose,
        skip_db=skip_db,
        category_filter=category_filter,
        app=app,
        app_package=app_package,
    )

    categories: list[CategorySummary] = []
    total_start = time.perf_counter_ns()

    # Plugins first, and once per process: an installed distribution's checks
    # are registered by importing the module its entry point names, so they
    # have to be in the registry before the loop below reads it. An entry point
    # that will not import becomes a FAIL result here instead of an exception,
    # so the rest of the report is still produced.
    discovery_failures: dict[str, list[CheckResult]] = {}
    for failure in discover_checks(category_filter):
        discovery_failures.setdefault(failure.category, []).append(failure)

    # Options are declared by the plugins just imported, so they are resolved
    # now: an option nobody declared, or a value of the wrong type, is
    # refused (DoctorOptionError) before any check runs.
    ctx.options = resolve_options(options or {})

    # The application's own checks join after discovery, so a key it shares
    # with a plugin's is refused naming both instead of one of them not running.
    table = checks_for_run({} if app is None else app.doctor_checks.snapshot())

    # A scoped run has to name a category that exists, and the question can
    # only be asked after discovery, because a plugin's category is not in the
    # registry until its module has been imported. An unknown name used to be
    # filtered out like any other non-match, leaving a report with nothing in
    # it — and "0 checks: (3ms)" with no failures is what a passing run looks
    # like, so a CI step scoped to a misspelt category reported success having
    # verified nothing.
    if category_filter and category_filter not in {
        *known_categories(table),
        *discovery_failures,
    }:
        raise UnknownCategoryError(category_filter, table)

    # Driven by what is REGISTERED, not by the display-order list. A check
    # registered under a category the list did not name used to be accepted by
    # the decorator and then never run, so an entire file of checks could ship
    # and report nothing at all. A category that only holds a discovery failure
    # is registered nowhere and still has to be reported.
    for cat_name in order_categories([*get_all_categories(table), *discovery_failures]):
        if category_filter and cat_name != category_filter:
            continue

        checks = get_checks(cat_name, table)
        failed_plugins = discovery_failures.get(cat_name, [])
        if not checks and not failed_plugins:
            continue

        cat_results: list[CheckResult] = list(failed_plugins)
        cat_start = time.perf_counter_ns()

        # --no-db is answered here, once, for the whole category. Each database
        # check used to decide for itself, and one of them — the pgvector
        # control-file check — never did: under --no-db it went on to read
        # `pg_config` and /usr/share/postgresql on the machine running the
        # doctor and reported a verdict about pgvector, which is a statement
        # about a local install presented as one about a remote database.
        skip_database = ctx.skip_db and cat_name == DATABASE_CATEGORY

        for registered in checks:
            if skip_database:
                cat_results.append(
                    CheckResult(
                        name=registered.name,
                        category=cat_name,
                        status=CheckStatus.SKIP,
                        message="database checks skipped (--no-db)",
                    )
                )
                continue
            check_start = time.perf_counter_ns()
            try:
                results = registered.func(ctx)
                for r in results:
                    r.duration_ns = time.perf_counter_ns() - check_start
                cat_results.extend(results)
            # blind-except: a diagnostic check that crashes is reported as a FAIL result so the doctor keeps running the remaining checks.
            except Exception as e:
                cat_results.append(
                    CheckResult(
                        name=registered.name,
                        category=cat_name,
                        status=CheckStatus.FAIL,
                        message=f"Check crashed: {type(e).__name__}: {e}",
                        duration_ns=time.perf_counter_ns() - check_start,
                    )
                )

        cat_duration = time.perf_counter_ns() - cat_start

        summary = CategorySummary(
            name=cat_name,
            display_name=CATEGORY_NAMES.get(cat_name, cat_name),
            checks=cat_results,
            passed=sum(1 for r in cat_results if r.status == CheckStatus.PASS),
            warned=sum(1 for r in cat_results if r.status == CheckStatus.WARN),
            failed=sum(1 for r in cat_results if r.status == CheckStatus.FAIL),
            skipped=sum(1 for r in cat_results if r.status == CheckStatus.SKIP),
            duration_ns=cat_duration,
        )
        categories.append(summary)

    # Cleanup DB connection if we opened one
    if ctx.db_handle >= 0:
        # blind-except: best-effort cleanup of the diagnostic DB pool; a close failure must not abort generation of the doctor report.
        with contextlib.suppress(Exception):
            close_pool(ctx.db_handle)

    total_duration = time.perf_counter_ns() - total_start
    v = sys.version_info

    report = DoctorReport(
        categories=categories,
        total_passed=sum(c.passed for c in categories),
        total_warned=sum(c.warned for c in categories),
        total_failed=sum(c.failed for c in categories),
        total_skipped=sum(c.skipped for c in categories),
        total_duration_ns=total_duration,
        hyperdjango_version=hyperdjango.__version__,
        python_version=f"{v.major}.{v.minor}.{v.micro}",
        timestamp=utc_now().isoformat(),
    )

    # Render output
    if output_format == "json":
        render_json(report)
    elif output_format == "ci":
        render_ci(report)
    else:
        render_terminal(report)

    return report
