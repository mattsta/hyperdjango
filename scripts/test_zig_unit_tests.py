"""The native extension's own Zig unit tests (`zig build test`) run with every test run.

What was wrong: ``zig/src/main.zig`` and the modules it imports carry a few
hundred Zig ``test`` blocks — the router trie, the template tokenizer and
parser, the JSON writer, the bounds helpers, the SIMD string operations — in
the artifact ``zig build test`` builds. Nothing ran that step: not
``hyper-test``, not CI, not the doctor. A native unit test that started
failing stayed failing for as long as nobody typed the command, which is the
same hole the pg driver's own tests fell through until they were gated.

Why it mattered: a failing test no run executes is not a test. These are the
only tests that reach the native code below the Python surface, at the
granularity of one function, and under Debug they are where Zig's safety
checks (overflow, out-of-bounds, invalid enum) get a chance to trap.

What this proves: ``zig build test`` builds and runs with the toolchain and
Python flags ``hyper-build`` itself uses, at the optimize mode of the native
build this run loads (``--build=debug`` runs them under Debug), exits 0, and
its build summary reports tests passed and none failed — so a run in which
nothing executed cannot pass either. The whole build transcript is written to
``logs/zig_unit_tests_<variant>.log``.

Setup: a Zig toolchain the build script can find. No database.

Peak RSS from the run JSON: 1236 MB release, 879 MB debug (the Zig compiler
building the test artifact).

Run: uv run hyper-test zig_unit_tests
"""

# hyper-test: unit
# hyper-test-timeout: 900
# hyper-test-concurrency: low
# hyper-test-max-rss-mb: 4096

from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _zig_build_test import (  # noqa: E402
    run_zig_test_step,
    transcript_path,
    zig_test_command,
    zig_toolchain,
)

from hyperdjango.testkit import check, finish, run_main  # noqa: E402


def main() -> bool:
    print("=" * 70)
    print("native unit tests: zig build test")
    print("=" * 70)

    zig = zig_toolchain()
    check("a Zig toolchain is available", zig is not None, "zig not found")
    if zig is None:
        return finish()

    cmd = zig_test_command(zig, "test")
    print(f"  command:  {' '.join(cmd)}")
    # env-boundary: the Zig build reads the process environment (cache dirs,
    # PATH for the C toolchain); nothing is added to it.
    run = run_zig_test_step(
        cmd, env=dict(os.environ), log_path=transcript_path("zig_unit_tests")
    )
    print(f"  transcript: {run.log_path}")
    print(f"  tests passed: {run.passed}")

    check("zig build test exits 0", run.returncode == 0, run.tail)
    check(
        "the unit tests ran and passed (a run that executed none cannot pass)",
        run.passed > 0,
        run.tail,
    )
    check(
        "no unit test failed",
        all(n == 0 for n in run.failed_counts),
        run.tail,
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
