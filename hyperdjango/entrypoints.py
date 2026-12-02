"""Plugin discovery through package entry points -- the platform's one scanner.

Three registries take plugins from installed distributions: the command
groups (``hyperdjango.commands``), the doctor's checks
(``hyperdjango.doctor``) and the messaging channels
(``hyperdjango.messaging``). Each entry point names a module;
importing it is what registers the plugin's commands, checks or channels
through the same decorators and registries the platform uses.

:func:`discover_entry_points` is that scan once: it imports the module of
every entry point in a group and answers the ones that would not import, each
named with why (a module that is not there, a dependency of it that is not,
or whatever its own import raised) -- never raised, because one broken plugin
must not keep every other one, or the command that reports it, from loading.
A metadata reader that fails on a malformed distribution is reported the same
way. Each caller keeps its own record (when it scanned, what failed) and
reports it its own way: the doctor as a FAIL check, an unknown command as the
failed module beside the name, ``hyper doctor``'s messaging category for a
channel. Gate: tests/test_entry_points_through_one_scanner.py -- nothing
else calls ``importlib.metadata.entry_points``.
"""

import importlib
from dataclasses import dataclass
from importlib.metadata import entry_points

#: The entry-point name a failed metadata scan is reported under.
SCAN_FAILED = "<entry point scan>"


@dataclass(frozen=True, slots=True)
class EntryPointFailure:
    """An entry point whose module would not import, and why."""

    group: str
    #: The entry point's name (:data:`SCAN_FAILED` when the scan itself failed).
    entry_point: str
    #: The module it names ("" when the scan failed).
    module: str
    error: str


def import_failure_reason(module: str, exc: BaseException) -> str:
    """Why importing ``module`` raised ``exc``, as one line: the exception,
    and -- for a missing module -- whether it is the module itself or one of
    its imports that is not there (the operator fixes a different thing)."""
    reason = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
    if isinstance(exc, ModuleNotFoundError):
        if module_is_absent(module, exc):
            return f"{reason} (the module does not exist)"
        return f"{reason} (a dependency is missing: no module named {exc.name!r})"
    return reason


def module_is_absent(module: str, exc: ModuleNotFoundError) -> bool:
    """Whether ``exc`` says ``module`` itself (or a package above it) is not
    there, rather than one of its own imports."""
    missing = exc.name
    return missing is None or missing == module or module.startswith(missing + ".")


def discover_entry_points(group: str) -> tuple[EntryPointFailure, ...]:
    """Import the module every entry point in ``group`` names; the ones that
    would not import (and a failed metadata scan), in scan order."""
    try:
        points = list(entry_points(group=group))
    # blind-except: a malformed distribution on sys.path can raise anything from the metadata reader; it is reported as the scan's failure, and nothing is imported.
    except Exception as exc:
        return (
            EntryPointFailure(group, SCAN_FAILED, "", f"{type(exc).__name__}: {exc}"),
        )
    failures: list[EntryPointFailure] = []
    for point in points:
        try:
            importlib.import_module(point.module)
        # blind-except: an arbitrary installed package's module is imported; whatever it raises is that plugin's failure, recorded by name, and every other plugin still loads.
        except Exception as exc:
            failures.append(
                EntryPointFailure(
                    group,
                    point.name,
                    point.module,
                    import_failure_reason(point.module, exc),
                )
            )
    return tuple(failures)


__all__ = [
    "SCAN_FAILED",
    "EntryPointFailure",
    "discover_entry_points",
    "import_failure_reason",
    "module_is_absent",
]
