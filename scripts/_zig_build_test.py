"""One way to run a ``zig build <test step>`` from a test file and read its result.

Shared by the files that gate the native test artifacts (``zig build test``,
``zig build test-pg``): the toolchain and Python flags come from
``zig/build_hyperdjango.py`` — the same discovery ``hyper-build`` uses, so the
test artifact is compiled against the interpreter the suite runs — and the
optimize mode follows ``HYPER_NATIVE_BUILD``, so ``hyper-test --build=debug``
runs the Zig tests under Debug, where Zig's safety checks trap.

The verdict is read from the build summary, never from the exit code alone:
``--summary all`` ends with ``N/M tests passed``, and a run that executed no
test at all must not pass.
"""

from __future__ import annotations

import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ZIG_DIR = ROOT / "zig"
sys.path.insert(0, str(ZIG_DIR))

from build_hyperdjango import detect_python  # noqa: E402

from hyperdjango._native_variant import (  # noqa: E402
    VARIANT_ZIG_OPTIMIZE,
    requested_variant,
)
from hyperdjango._zig_toolchain import openssl_build_flags, resolve_zig  # noqa: E402

#: `zig build --summary all` ends with e.g.
#: "Build Summary: 3/3 steps succeeded; 180/189 tests passed; 9 skipped".
SUMMARY_RE = re.compile(r"(\d+)/(\d+) tests passed")
FAILED_RE = re.compile(r"(\d+) failed")


@dataclass(frozen=True, slots=True)
class ZigTestRun:
    """What one ``zig build <step>`` run reported."""

    returncode: int
    passed: int
    failed_counts: list[int]
    output: str
    log_path: Path

    @property
    def tail(self) -> str:
        return self.output[-4000:]


def zig_toolchain() -> str | None:
    """The Zig binary ``hyper-build`` would use, or None when there is none."""
    return resolve_zig(ROOT)


def zig_test_command(zig: str, step: str) -> list[str]:
    """``zig build <step>`` with the Python flags and optimize mode of this run."""
    info = detect_python()
    py_label = info["label"]
    optimize = VARIANT_ZIG_OPTIMIZE[requested_variant()]
    return [
        zig,
        "build",
        step,
        "--summary",
        "all",
        f"-Dpython={py_label}",
        f"-Dpy-include={info['include']}",
        f"-Dpy-libdir={info['libdir']}",
        *openssl_build_flags(),
        f"-Doptimize={optimize}",
    ]


def transcript_path(stem: str) -> Path:
    """``logs/<stem>_<variant>.log`` — one transcript per native build."""
    return ROOT / "logs" / f"{stem}_{requested_variant()}.log"


def run_zig_test_step(
    cmd: list[str], *, env: dict[str, str], log_path: Path
) -> ZigTestRun:
    """Run ``cmd`` in ``zig/`` with its whole output written to ``log_path``."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("w", encoding="utf-8") as log:
        proc = subprocess.run(
            cmd, cwd=ZIG_DIR, env=env, stdout=log, stderr=subprocess.STDOUT
        )
    output = log_path.read_text(encoding="utf-8", errors="replace")
    summary = SUMMARY_RE.search(output)
    return ZigTestRun(
        returncode=proc.returncode,
        passed=int(summary.group(1)) if summary else 0,
        failed_counts=[int(m.group(1)) for m in FAILED_RE.finditer(output)],
        output=output,
        log_path=log_path,
    )
