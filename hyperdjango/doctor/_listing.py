"""``hyper doctor --list``: every registered check, from the registry.

What a check reads, and what its WARN/FAIL means, is written once -- in the
check function's docstring -- so the listing is read from the registry rather
than kept beside it: a check added later is listed with nothing else to edit.
Every check module is loaded first: the platform's (every category, including
those a run loads only when the subsystem is in use, such as ``jobs``) and
every ``hyperdjango.doctor`` plugin.
"""

from __future__ import annotations

import inspect
from collections.abc import Mapping
from dataclasses import dataclass

from hyperdjango.doctor._registry import (
    PLATFORM_CHECK_MODULES,
    CheckResult,
    RegisteredCheck,
    checks_for_run,
    discover_checks,
    get_all_categories,
    get_checks,
)


@dataclass(frozen=True, slots=True)
class CheckDescription:
    """One registered check as ``--list`` shows it."""

    category: str
    name: str
    #: The first paragraph of the check's docstring: the question it answers.
    summary: str
    #: The rest of the docstring: what it reads, what a WARN or FAIL means,
    #: and the remedy. Empty when the docstring is one paragraph.
    detail: str
    #: The module the check is defined in.
    module: str


@dataclass(frozen=True, slots=True)
class CheckListing:
    """Every registered check, and every check module that would not load."""

    checks: tuple[CheckDescription, ...]
    failures: tuple[CheckResult, ...]


def _paragraphs(doc: str) -> tuple[str, str]:
    cleaned = inspect.cleandoc(doc).strip()
    first, _, rest = cleaned.partition("\n\n")
    return " ".join(first.split()), rest.strip()


def list_checks(
    category: str = "",
    app_checks: Mapping[str, RegisteredCheck] | None = None,
) -> CheckListing:
    """Every registered check (of ``category`` when given), in run order.

    ``app_checks`` is an application's own checks (``app.doctor_checks.
    snapshot()``, which ``hyper doctor --list --app`` hands over): they are
    listed beside the platform's exactly as a run would execute them, under
    the run's duplicate policy (a clash with a plugin's check raises
    ``DoctorCheckConflict``)."""
    # Each discovery answers the plugins' failures again beside the platform
    # module it loads: one entry per failed module.
    failures: dict[str, CheckResult] = {}
    for platform_category in PLATFORM_CHECK_MODULES:
        for failure in discover_checks(platform_category):
            failures.setdefault(f"{failure.name}: {failure.message}", failure)
    table = checks_for_run(app_checks or {})
    described: list[CheckDescription] = []
    for name in get_all_categories(table):
        if category and name != category:
            continue
        for registered in get_checks(name, table):
            summary, detail = _paragraphs(registered.func.__doc__ or "")
            described.append(
                CheckDescription(
                    category=registered.category,
                    name=registered.name,
                    summary=summary,
                    detail=detail,
                    module=registered.func.__module__,
                )
            )
    return CheckListing(checks=tuple(described), failures=tuple(failures.values()))


__all__ = ["CheckDescription", "CheckListing", "list_checks"]
