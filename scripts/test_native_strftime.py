"""
Does the native `strftime_now` say the same thing Python does?

Chat templates put the date in the system prompt, so `strftime_now` runs on the
render path — and through Python it costs far more than it should: a call into
the interpreter, `datetime.now()`, `wcsftime_l`, and `tzset` on EVERY call,
which reads `TZ` under a process-wide lock and polls the timezone notification
service. Profiling one corpus template put 891 of 4841 samples there.

The native version answers the same question without that. Which is only worth
anything if it gives the SAME answer, so this compares the two on every
directive the native path claims, and asserts that anything it does not claim
comes back as None for the caller to hand to Python.

    uv run --no-sync python scripts/test_native_strftime.py

A wrong date in a system prompt is worse than a slow one, so the fallback is
the point: an unimplemented directive must be refused, never guessed at.
"""

# hyper-test: unit

import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from hyperdjango._hyperdjango_native import (  # noqa: E402
    _template_strftime_now,
)

from hyperdjango.testkit import check, finish, run_main  # noqa: E402

# Every directive the native path implements, alone and in the combinations the
# corpus actually uses.
SUPPORTED: tuple[str, ...] = (
    "%Y",
    "%y",
    "%m",
    "%d",
    "%H",
    "%M",
    "%S",
    "%I",
    "%p",
    "%b",
    "%B",
    "%a",
    "%A",
    "%j",
    "%%",
    "%Y-%m-%d",
    "%d %b %Y",
    "%B %d, %Y",
    "%d %B %Y",
    "%Y-%m-%d %H:%M:%S",
    "%A, %B %d, %Y",
    "%I:%M %p",
    "Today is %Y-%m-%d.",
    "100%% sure on %Y",
    "",
    "no directives at all",
)

# Directives the native path deliberately does not implement. Each must come
# back as None so the caller falls back rather than inventing an answer.
UNSUPPORTED: tuple[str, ...] = (
    "%Z",
    "%z",
    "%c",
    "%x",
    "%X",
    "%U",
    "%W",
    "%G",
    "%u",
    "%V",
    "%f",
    "%Y %Z",
    "trailing percent %",
)


@dataclass(frozen=True, slots=True)
class Case:
    fmt: str
    ours: str | None
    theirs: str

    @property
    def ok(self) -> bool:
        return self.ours == self.theirs


def main() -> bool:
    print("\n=== every supported directive agrees with Python ===")
    for fmt in SUPPORTED:
        # Read the clock ONCE for both, or a run that straddles a second
        # boundary fails on a difference that is not a defect.
        before = datetime.now()
        ours = _template_strftime_now(fmt)
        theirs = before.strftime(fmt)
        after = datetime.now()
        if before.second != after.second and ours != theirs:
            # Straddled a tick. Re-read rather than skip: a skipped case is an
            # assertion that silently stops running, which is what a per-file
            # tally exists to make visible.
            before = datetime.now()
            ours = _template_strftime_now(fmt)
            theirs = before.strftime(fmt)
        case = Case(fmt, ours, theirs)
        check(
            f"{fmt!r} matches Python",
            case.ok,
            "native returned None for a supported format"
            if ours is None
            else f"native {ours!r} != python {theirs!r}",
        )

    print("\n=== an unimplemented directive is refused, never guessed ===")
    for fmt in UNSUPPORTED:
        ours = _template_strftime_now(fmt)
        check(
            f"{fmt!r} falls back to Python",
            ours is None,
            f"native answered {ours!r} for a format it does not implement",
        )

    print("\n=== a non-string format is the caller's mistake, not a crash ===")
    for bad in (None, 42, b"%Y", ["%Y"]):
        check(
            f"{bad!r} returns None",
            _template_strftime_now(bad) is None,
        )

    return finish()


if __name__ == "__main__":
    run_main(main)
