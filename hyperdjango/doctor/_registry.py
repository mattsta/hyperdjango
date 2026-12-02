"""Doctor check registry — dataclasses, the decorator, and plugin discovery.

Checks reach a run three ways. An application registers its own on itself
(``@app.doctor_check``, :mod:`hyperdjango.doctor_registration`), and ``hyper
doctor --app`` hands them to the run (:func:`checks_for_run`); the other two
put checks in this process registry. The platform's own are registered by the
``@doctor_check`` decorator when ``hyperdjango.doctor`` imports the modules that
hold them. A distribution outside the platform registers its own by declaring
an entry point in the ``hyperdjango.doctor`` group whose value is a module; the
doctor imports that module once per process, before it runs anything, and the
decorators at its top level do the rest::

    [project.entry-points."hyperdjango.doctor"]
    acme = "acme.doctor_checks"

An entry point that cannot be imported is REPORTED, never raised: the point of
the doctor is to run when something is wrong, so a broken plugin becomes one
FAIL check named after the entry and every other check still runs.
"""

import importlib
import sys
import threading
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from hyperdjango.doctor._options import OptionValue, declared_default
from hyperdjango.doctor_registration import (
    CATEGORY_NAMES,
    CATEGORY_ORDER,
    CheckFunc,
    RegisteredCheck,
    check_key,
)
from hyperdjango.entrypoints import discover_entry_points, import_failure_reason
from hyperdjango.enums import Enum
from hyperdjango.extensions import Registry, require_sync_callable

if TYPE_CHECKING:
    # Named only: the doctor must import where the native extension (which
    # hyperdjango.app loads) is not built.
    from hyperdjango.app import HyperApp

__all__ = [
    "CATEGORY_NAMES",
    "CATEGORY_ORDER",
    "DATABASE_CATEGORY",
    "DISCOVERY_CATEGORY",
    "ENTRY_POINT_GROUP",
    "PLATFORM_CHECK_MODULES",
    "CategorySummary",
    "CheckFunc",
    "CheckResult",
    "CheckStatus",
    "DoctorCheckConflict",
    "DoctorContext",
    "DoctorReport",
    "RegisteredCheck",
    "UnknownCategoryError",
    "checks_for_run",
    "discover_checks",
    "doctor_check",
    "get_all_categories",
    "get_checks",
    "known_categories",
    "order_categories",
    "reset_check_discovery",
]


class CheckStatus(Enum):
    PASS = "pass"
    WARN = "warn"
    FAIL = "fail"
    SKIP = "skip"


@dataclass(slots=True)
class CheckResult:
    """Result of a single doctor check."""

    name: str
    category: str
    status: CheckStatus
    message: str
    detail: str = ""
    hint: str = ""
    duration_ns: int = 0
    metric_value: str = ""


@dataclass(slots=True)
class CategorySummary:
    """Aggregated results for one category."""

    name: str
    display_name: str
    checks: list[CheckResult]
    passed: int = 0
    warned: int = 0
    failed: int = 0
    skipped: int = 0
    duration_ns: int = 0


@dataclass(slots=True)
class DoctorReport:
    """Complete doctor run output."""

    categories: list[CategorySummary]
    total_passed: int = 0
    total_warned: int = 0
    total_failed: int = 0
    total_skipped: int = 0
    total_duration_ns: int = 0
    hyperdjango_version: str = ""
    python_version: str = ""
    timestamp: str = ""


@dataclass(slots=True)
class DoctorContext:
    """Shared state across doctor checks within a single run."""

    database_url: str = ""
    #: Whether ``database_url`` was NAMED for this run (``hyper doctor
    #: --database``, a caller passing one) rather than resolved from the
    #: platform's settings. A category whose tables may live on a database of
    #: their own (``jobs``: ``JOB_ENGINE_DATABASE_URL``) reads that database
    #: unless the run named one.
    database_url_explicit: bool = True
    db_handle: int = -1
    verbose: bool = False
    skip_db: bool = False
    category_filter: str = ""
    #: Prometheus exposition fetched from a running server by whichever check
    #: asks first (:func:`hyperdjango.doctor._scrape.ensure_scrape`), so every
    #: later check in the same run reads facts about that process without
    #: probing it again. Empty when no server was reachable.
    metrics_text: str = ""
    #: The status that scrape answered with, and the probed-already marker: 0
    #: means no response has been read — nothing was listening, or nothing has
    #: asked yet.
    metrics_status: int = 0
    #: The first line of a response that was NOT an exposition (a 404 page, a
    #: 503 staleness notice), bounded, for a check that wants to quote what
    #: answered. Never the body of a 200: that is ``metrics_text``.
    metrics_status_line: str = ""
    #: Set when a server accepted the scrape's connection and did not answer
    #: within the probe's response bound: a server that is there and too slow,
    #: never reported as "nothing listening". Empty otherwise.
    metrics_unanswered: str = ""
    #: The application ``hyper doctor --app`` loaded, for the checks it
    #: registered on itself (and any other check) to ask about; None when the
    #: run names no application.
    app: HyperApp | None = None
    #: The package that application was loaded from (``services.notes_api`` for
    #: ``--app services.notes_api.app:app``): which registered models are the
    #: application's own, as opposed to the platform's it imported. Empty
    #: when the run names no application.
    app_package: str = ""
    #: Every declared doctor option's value for this run (``doctor_option``),
    #: by ``category.name``: what the run set, else the declared default.
    options: dict[str, OptionValue] = field(default_factory=dict)

    def option(self, key: str) -> OptionValue:
        """The run's value of the declared option ``key``
        (``"jobs.max_depth"``): what the run set, else its declared default
        (a context built outside ``run_doctor`` sets nothing). An undeclared
        key is a programming error and raises ``KeyError`` naming it."""
        if key in self.options:
            return self.options[key]
        return declared_default(key)

    def _wrong_type(self, key: str, value: OptionValue, kind: type) -> TypeError:
        return TypeError(
            f"doctor option {key!r} is declared {type(value).__name__}, "
            f"not {kind.__name__}"
        )

    def option_int(self, key: str) -> int:
        """:meth:`option` for an option declared ``type=int``."""
        value = self.option(key)
        if type(value) is int:
            return value
        raise self._wrong_type(key, value, int)

    def option_float(self, key: str) -> float:
        """:meth:`option` for an option declared ``type=float``."""
        value = self.option(key)
        if type(value) is float:
            return value
        raise self._wrong_type(key, value, float)

    def option_str(self, key: str) -> str:
        """:meth:`option` for an option declared ``type=str``."""
        value = self.option(key)
        if type(value) is str:
            return value
        raise self._wrong_type(key, value, str)

    def option_bool(self, key: str) -> bool:
        """:meth:`option` for an option declared ``type=bool``."""
        value = self.option(key)
        if type(value) is bool:
            return value
        raise self._wrong_type(key, value, bool)


#: The entry-point group a distribution declares its checks in.
ENTRY_POINT_GROUP = "hyperdjango.doctor"


@dataclass(frozen=True, slots=True)
class PlatformChecks:
    """One of the platform's own check modules outside this package.

    Imported by discovery -- never through distribution metadata, so the
    category does not depend on how the package was installed -- when the
    run names its category, or when ``in_use`` is already loaded: the
    process uses that subsystem (the job engine's checks apply to an
    application that loaded the engine's models, and to nobody else, so a
    ``hyper doctor`` of an application without jobs neither runs them nor
    judges the engine's schema)."""

    module: str
    in_use: str


#: The platform's own check categories, by name.
PLATFORM_CHECK_MODULES: frozendict[str, PlatformChecks] = frozendict(
    {
        "jobs": PlatformChecks(
            module="hyperdjango.jobs.doctor", in_use="hyperdjango.jobs.models"
        )
    }
)

#: The category a discovery failure is reported under. It appears in a report
#: only when a plugin is declared — either because one failed to import, or
#: because one registered checks under it.
DISCOVERY_CATEGORY = "extensions"

#: The category ``--no-db`` turns off. Membership is the whole rule: a check
#: registered here answers a question about the database, so a run told to skip
#: the database skips it, without each check having to remember to ask.
DATABASE_CATEGORY = "database"

# The process's checks, keyed by "<category>.<name>" — the name an operator
# reads in the report, qualified so two categories may each have a check called
# "debug_mode" without one of them disappearing.
#
# It is the platform's shared registration primitive, so registering a name
# already in use raises rather than quietly adding a second check under it. A
# doctor report is read by an operator deciding whether to ship, and two checks
# answering to one name make the report say two contradictory things about the
# same subject with nothing saying which is which. `replace=True` is how a
# distribution that means to substitute its own version of a check says so.
_registry: Registry[str, RegisteredCheck] = Registry(
    subject="doctor check", call="doctor_check"
)


def doctor_check(category: str, name: str, *, order: int = 100, replace: bool = False):
    """Register a doctor check function.

    Duplicate policy is the platform's one policy, applied to the qualified
    name ``"<category>.<name>"``: the same function under the same name is a
    no-op, a different function raises naming both, and ``replace=True`` takes
    the name over deliberately.

    ``order`` sequences a category's checks; checks sharing an order run in
    registration order.

    Usage:
        @doctor_check("build", "native_extension")
        def check_native(ctx: DoctorContext) -> list[CheckResult]:
            ...
    """

    def decorator(func: CheckFunc) -> CheckFunc:
        require_sync_callable(func, owner="doctor_check", param="func")
        _registry.register(
            check_key(category, name),
            RegisteredCheck(func=func, name=name, category=category, order=order),
            replace=replace,
        )
        return func

    return decorator


def checks_for_run(
    app_checks: Mapping[str, RegisteredCheck],
) -> Mapping[str, RegisteredCheck]:
    """The checks one run executes: the process's, then an application's.

    An application's checks (``@app.doctor_check``, handed over by ``hyper
    doctor --app``) join the table under the same duplicate policy: a key the
    process already holds — a plugin's check of the same qualified name — is
    refused naming both, rather than one of them silently not running. With no
    application the table is the process registry itself.
    """
    if not app_checks:
        return _registry.snapshot()
    merged: Registry[str, RegisteredCheck] = Registry(
        subject="doctor check", call="HyperApp.doctor_check"
    )
    merged.seed(_registry.snapshot())
    for key, registered in app_checks.items():
        try:
            merged.register(key, registered)
        except ValueError as exc:
            raise DoctorCheckConflict(str(exc)) from exc
    return merged.snapshot()


class DoctorCheckConflict(ValueError):
    """An application's check shares its qualified name with a registered one.

    Refused before the run starts: two checks answering to one name make the
    report say two things about one subject with nothing saying which is which.
    """


def get_checks(
    category: str, table: Mapping[str, RegisteredCheck] | None = None
) -> list[RegisteredCheck]:
    """Get all registered checks for a category, sorted by order.

    ``table`` is a run's table (:func:`checks_for_run`); the process registry
    when omitted. ``sorted`` is stable, so checks sharing an ``order`` keep the
    order they were registered in — which is import order, and is what an
    author relies on when several checks in one file are all left at the
    default.
    """
    source = _registry.snapshot() if table is None else table
    checks = [c for c in source.values() if c.category == category]
    return sorted(checks, key=lambda c: c.order)


def order_categories(names: Iterable[str]) -> list[str]:
    """``names`` in display order: the listed ones first, then the rest sorted.

    The tail matters: a `@doctor_check` decorator naming a category nobody
    added to the list used to register successfully and then never run, so a
    whole file of checks could ship, pass its own import, and report nothing.
    An unlisted category is a presentation gap, not a reason to discard its
    findings — and a category named by a plugin is unlisted by definition.
    """
    present = set(names)
    known = [c for c in CATEGORY_ORDER if c in present]
    extra = sorted(c for c in present if c not in CATEGORY_ORDER)
    return known + extra


def get_all_categories(
    table: Mapping[str, RegisteredCheck] | None = None,
) -> list[str]:
    """Every category that has registered checks, in display order."""
    source = _registry.snapshot() if table is None else table
    return order_categories(c.category for c in source.values())


def known_categories(table: Mapping[str, RegisteredCheck] | None = None) -> list[str]:
    """Every category name a run may be scoped to, in display order.

    Wider than :func:`get_all_categories` on purpose: a category the platform
    names but whose checks did not register in this process — a checkout with
    no native extension, a plugin that is not installed — is still a name an
    operator may legitimately ask for, and answering "no such category" to it
    would send them hunting a typo they did not make.
    """
    return order_categories({*CATEGORY_NAMES, *get_all_categories(table)})


class UnknownCategoryError(ValueError):
    """A run was scoped to a category name that does not exist.

    Raised rather than filtered away: a ``--category`` typo used to remove
    every category from the run, and the empty result was reported as a clean
    pass, so a CI step scoped to a misspelt category went green having executed
    nothing at all.
    """

    def __init__(
        self, requested: str, table: Mapping[str, RegisteredCheck] | None = None
    ) -> None:
        self.requested = requested
        self.known = known_categories(table)
        super().__init__(
            f"unknown doctor category {requested!r}; "
            f"known categories are: {', '.join(self.known)}"
        )


# ── Plugin discovery ────────────────────────────────────────────────────────


@dataclass(slots=True)
class _Discovery:
    """What one process's entry-point scan found, so it runs exactly once.

    ``failures`` is kept rather than recomputed because a second ``run_doctor``
    in the same process must report the same broken plugin: the import that
    failed is cached as a failure by the import system, and re-running the scan
    would either say nothing or say something different.
    """

    done: bool = False
    failures: tuple[CheckResult, ...] = ()


_discovery = _Discovery()
_discovery_lock = threading.Lock()


def _discovery_failure(name: str, value: str, error: str) -> CheckResult:
    """A broken plugin, as the one check result that reports it."""
    return CheckResult(
        name=name,
        category=DISCOVERY_CATEGORY,
        status=CheckStatus.FAIL,
        message=f"plugin {name!r} failed to load: {error}",
        detail=f"entry point {name} = {value} in group {ENTRY_POINT_GROUP}",
        hint=(
            "Every check this plugin would have registered is missing from "
            "this report. Fix the import, or uninstall the distribution that "
            "declares the entry point."
        ),
    )


def _platform_failures(category_filter: str | None) -> list[CheckResult]:
    """Import each platform check module this run applies to (see
    :class:`PlatformChecks`); one FAIL per module that would not import."""
    failures: list[CheckResult] = []
    for category, platform in PLATFORM_CHECK_MODULES.items():
        if category_filter != category and platform.in_use not in sys.modules:
            continue
        try:
            importlib.import_module(platform.module)
        # blind-except: a platform check module that fails to import is reported as the discovery failure it is, like a plugin's, never a doctor that refuses to run.
        except Exception as exc:
            failures.append(
                _discovery_failure(
                    platform.module,
                    platform.module,
                    import_failure_reason(platform.module, exc),
                )
            )
    return failures


def discover_checks(category_filter: str | None = None) -> tuple[CheckResult, ...]:
    """Import every ``hyperdjango.doctor`` entry point, once per process.

    Each entry point's value names a module; importing it is what registers its
    checks, through the same ``@doctor_check`` decorator the platform uses, so
    a plugin has exactly the platform's own capabilities — including declaring
    a category of its own, which the report will show.

    Returns:
        One FAIL result per entry point that could not be imported, for the
        caller to put in the report. Importing a plugin is not allowed to
        raise out of here: a doctor that refuses to run because a plugin is
        broken is useless in precisely the situation it exists for.
    """
    # The platform's categories are decided per run (one may name one, or the
    # process may have started using a subsystem since); importing twice is
    # a no-op.
    platform_failures = tuple(_platform_failures(category_filter))
    with _discovery_lock:
        if _discovery.done:
            return _discovery.failures + platform_failures
        started = time.perf_counter_ns()
        failures: list[CheckResult] = [
            _discovery_failure(failure.entry_point, failure.module, failure.error)
            for failure in discover_entry_points(ENTRY_POINT_GROUP)
        ]
        elapsed = time.perf_counter_ns() - started
        for result in failures:
            result.duration_ns = elapsed
        _discovery.done = True
        _discovery.failures = tuple(failures)
        return _discovery.failures + platform_failures


def reset_check_discovery() -> None:
    """Forget that discovery ran, so the next call scans again.

    For a process whose installed distributions changed after the first scan —
    a test that puts a plugin on ``sys.path``, or a long-lived process told to
    pick up something just installed. It does not unregister anything already
    discovered; the duplicate policy on ``doctor_check`` decides what a second
    import of the same module does, which for an unchanged module is nothing.
    """
    with _discovery_lock:
        _discovery.done = False
        _discovery.failures = ()
