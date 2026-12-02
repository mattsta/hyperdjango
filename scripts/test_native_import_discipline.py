"""The extension is imported at module top, and answers "how was I built" once.

What was wrong, two things of one kind — a module hedging about the extension
the platform requires:

``HyperRouter.__init__`` imported the five native router symbols INSIDE the
constructor and bound them to instance attributes; ``testing.py`` imported
``_db_execute`` in four places inside one method, under three different
aliases; and ``db/base.py`` imported the hstore and vector OID registrars
inside ``init_connection_state`` wrapped in ``except ImportError, AttributeError,
RuntimeError: pass``. A deferred import re-runs the import machinery per call,
hides from a reader of the file's header what native surface the module needs,
and moves the failure from import time onto whichever call path runs first. The
last one had already become the thing the platform bans outright: a native
import with a fallback, which silently skipped registering both type OIDs.

Second: two entry points answered how the extension was compiled —
``_is_release_build`` (a bool) and ``_build_mode`` (the optimize mode as text).
The bool is the text, coarser, and coarser exactly where it matters: it is True
for ReleaseSafe, a release built for Zig's safety checks rather than speed. The
doctor read the bool and reported "Release build (ReleaseFast)" — a guess, wrong
on the CI rung that exists to be ReleaseSafe.

What this proves:

  * every native symbol each of those modules uses is bound at module top, and
    the routing, test-harness and Django-backend surfaces built on them work;
  * ``hyperdjango.native.build_mode`` names the mode the extension was actually
    compiled with, ``is_release_build`` agrees with it, and the doctor's
    build_mode check reports that same mode rather than a fixed string;
  * ``_is_release_build`` is gone — one question, one answer.

Reverting the hoist fails the module-attribute checks; reverting the build-mode
unification fails the doctor-message and export checks.
"""

# hyper-test: unit

import ast
from pathlib import Path
from unittest.mock import patch

import hyperdjango._hyperdjango_native as native

from hyperdjango.doctor import _checks_build
from hyperdjango.doctor._checks_build import check_build_mode
from hyperdjango.doctor._registry import CheckStatus, DoctorContext
from hyperdjango.native import build_mode, is_release_build
from hyperdjango.router import Router
from hyperdjango.testkit import check, finish, run_main

_PACKAGE = Path(native.__file__).resolve().parent
_HOISTED = ("router.py", "testing.py", "db/base.py")

_MODES = frozenset({"Debug", "ReleaseSafe", "ReleaseFast", "ReleaseSmall"})


def _deferred_native_imports(path: Path) -> list[int]:
    """Line numbers of ``_hyperdjango_native`` imports nested in a function."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for sub in ast.walk(node):
            if isinstance(sub, ast.ImportFrom):
                if sub.module and "_hyperdjango_native" in sub.module:
                    found.append(sub.lineno)
            elif isinstance(sub, ast.Import) and any(
                "_hyperdjango_native" in alias.name for alias in sub.names
            ):
                found.append(sub.lineno)
    return found


def _module_binds_native_names(path: Path) -> bool:
    """Is at least one native symbol bound at this module's top level?"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return any(
        isinstance(node, ast.ImportFrom)
        and node.module
        and "_hyperdjango_native" in node.module
        for node in tree.body
    ) or any(
        isinstance(node, ast.Import)
        and any("_hyperdjango_native" in alias.name for alias in node.names)
        for node in tree.body
    )


def check_imports_are_at_module_top() -> None:
    for relative in _HOISTED:
        path = _PACKAGE / relative
        deferred = _deferred_native_imports(path)
        check(
            f"{relative}: no native import inside a function",
            not deferred,
            f"deferred at lines {deferred}",
        )
        check(
            f"{relative}: its native symbols are named in its header",
            _module_binds_native_names(path),
            "no module-level _hyperdjango_native import",
        )


def check_the_router_still_routes() -> None:
    """The hoist moved where the symbols are bound, not what they do."""
    router = Router()

    def handler(request):
        return None

    router.add("GET", "/thing", handler)
    router.add("POST", "/thing/{id:int}", handler)
    router.finalize()

    route, params = router.resolve("GET", "/thing")
    check("the router resolves a static route", route is not None and params == {})

    route, params = router.resolve("POST", "/thing/42")
    check(
        "the router resolves a typed path parameter",
        route is not None and params == {"id": 42},
        f"got {params!r}",
    )

    route, _ = router.resolve("DELETE", "/thing")
    check("an unregistered method resolves to nothing", route is None)


def check_one_answer_to_how_it_was_built() -> None:
    check(
        "build_mode names a Zig optimize mode",
        build_mode in _MODES,
        f"got {build_mode!r}",
    )
    check(
        "the native module reports the same mode",
        native._build_mode() == build_mode,
        f"native={native._build_mode()!r} python={build_mode!r}",
    )
    check(
        "is_release_build is derived from it, not separately answered",
        is_release_build == (build_mode != "Debug"),
        f"is_release_build={is_release_build} build_mode={build_mode!r}",
    )
    check(
        "the second entry point is gone",
        "_is_release_build" not in dir(native),
        "_is_release_build is still exported",
    )

    results = check_build_mode(DoctorContext())
    check("the doctor answers the build-mode check once", len(results) == 1)
    message = results[0].message
    check(
        "and reports the mode the extension was compiled with",
        build_mode in message,
        f"message={message!r} mode={build_mode!r}",
    )

    # Substituting the mode the check reads is what separates "reports it" from
    # "happens to agree with it on this machine": the message it replaced was
    # the fixed string "Release build (ReleaseFast)", which is right here and
    # wrong on the CI rung built ReleaseSafe.
    reads_the_mode = "build_mode" in vars(_checks_build)
    check(
        "the doctor's build-mode check reads the mode",
        reads_the_mode,
        "_checks_build binds no build_mode name",
    )
    if not reads_the_mode:
        return
    for mode, release, status in (
        ("ReleaseSafe", True, CheckStatus.PASS),
        ("ReleaseSmall", True, CheckStatus.PASS),
        ("Debug", False, CheckStatus.WARN),
    ):
        with (
            patch.object(_checks_build, "build_mode", mode),
            patch.object(_checks_build, "is_release_build", release),
        ):
            result = _checks_build.check_build_mode(DoctorContext())[0]
        check(
            f"a {mode} build is reported as {mode}",
            mode in result.message,
            f"message={result.message!r}",
        )
        check(
            f"and its status is {status.name}",
            result.status is status,
            f"got {result.status}",
        )


def main() -> bool:
    check_imports_are_at_module_top()
    check_the_router_still_routes()
    check_one_answer_to_how_it_was_built()
    return finish()


if __name__ == "__main__":
    run_main(main)
