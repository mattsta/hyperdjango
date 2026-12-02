"""Assertion harness shared by the standalone ``scripts/test_*.py`` programs.

Each test file is run as its OWN subprocess by the runner, so a module-level
default :class:`TestRun` is safe: there is no cross-test state sharing inside a
process. The top-level :func:`check` / :func:`finish` delegate to that default
instance, so a hand-rolled ``check()`` migrates to the harness by a pure import
swap — no call-site changes.

The output format is a contract: the runner parses the ``Results: N passed, M
failed`` line that :meth:`TestRun.finish` emits.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import NoReturn

_PASS_PREFIX = "  PASS  "
_FAIL_PREFIX = "  FAIL  "

#: This module's own path, so the site report can skip the harness frames and
#: name the test file that made the call.
_HARNESS_FILE = __file__


def _caller_site() -> str:
    """``file:line`` of the first frame outside this module."""
    # dynamic-attr: walking the interpreter's own frame chain is the only way
    # to name a caller's source position, and there is no attribute path from
    # this function to the frame that called it.
    frame = sys._getframe(1)
    while frame is not None and frame.f_code.co_filename == _HARNESS_FILE:
        frame = frame.f_back
    if frame is None:
        return "<unknown site>"
    return f"{frame.f_code.co_filename}:{frame.f_lineno}"


def _wrong_way_round(name: object) -> str:
    return (
        f"{_caller_site()}: check() takes the NAME first — "
        f"check(name, cond, detail). It was given a {type(name).__name__} "
        f"where the name belongs, which means the condition and the message "
        f"are swapped: the message would be the condition, a non-empty string "
        f"is truthy, and this assertion would pass whatever the code does."
    )


@dataclass(slots=True)
class TestRun:
    """A single test file's pass/fail tally.

    ``check`` records one assertion; ``finish`` prints the machine-parsed
    summary line and returns whether the run was clean.
    """

    passed: int = 0
    failed: int = 0
    failures: list[str] = field(default_factory=list)

    def check(self, name: str, cond: object, detail: str = "") -> bool:
        """Record one assertion. Prints ``  PASS  <name>`` or
        ``  FAIL  <name>  <detail>``, updates the counters, and returns the
        truthiness of ``cond`` so a call site can branch on it.

        The NAME comes first. Written the other way round — ``check(x == 1,
        "x is one")`` — the comparison would be recorded as the assertion's
        name and the message as the condition; a non-empty string is truthy,
        so the assertion would pass unconditionally for the rest of its life
        while printing a green line. A detector written that way stays green
        with the fix it exists to detect reverted, which is the one failure
        that invalidates every other verdict the suite produces. So a first
        argument that is not a string raises here, naming the call site,
        rather than being counted as a pass.
        """
        # Exact-type first: the overwhelmingly common argument is a plain str
        # literal, which settles in one pointer comparison; isinstance is only
        # reached for the subclass case.
        if type(name) is not str and not isinstance(name, str):
            raise TypeError(_wrong_way_round(name))
        if cond:
            self.passed += 1
            print(f"{_PASS_PREFIX}{name}")
            return True
        self.failed += 1
        self.failures.append(name)
        suffix = f"  {detail}" if detail else ""
        print(f"{_FAIL_PREFIX}{name}{suffix}")
        return False

    def finish(self) -> bool:
        """Print the runner-parsed ``Results: N passed, M failed`` line and
        return ``True`` when nothing failed."""
        print(f"Results: {self.passed} passed, {self.failed} failed")
        return self.failed == 0


_DEFAULT = TestRun()


def check(name: str, cond: object, detail: str = "") -> bool:
    """Record one assertion against the module-level default :class:`TestRun`."""
    return _DEFAULT.check(name, cond, detail)


def finish() -> bool:
    """Print the summary for the module-level default :class:`TestRun`."""
    return _DEFAULT.finish()


def run_main(fn: Callable[[], bool]) -> NoReturn:
    """Run ``fn`` and exit ``0`` when it returns truthy, ``1`` otherwise —
    the standalone-test process contract in one call."""
    sys.exit(0 if fn() else 1)
