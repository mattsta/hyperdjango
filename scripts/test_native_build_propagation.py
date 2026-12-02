"""
A test child loads the native build the run asked for.

# hyper-test: unit

Run: uv run hyper-test native_build_propagation

`hyper-test --build=<mode>` is only worth anything if the CHILDREN load that
mode; the runner process itself imported the extension before any flag was
parsed and is the harness, not the subject. Nothing else in the suite would
notice the difference — a child quietly running ReleaseFast under
`--build=debug` passes every other file exactly as it did before, and the whole
Debug run becomes evidence for checks it never executed.

So this file, which runs in an ordinary test child like every other, asserts
that the extension actually loaded here is the one the run's environment names.
It is cheap and it runs on every full suite, which is the point: the claim
recorded in the run's `.json` is checked from inside a child rather than
asserted by the process that wrote it.

Peak RSS from the run JSON: 0.0 MB over 0 samples — the file imports the
package and compares two strings.
"""

import sys
from pathlib import Path

from hyperdjango._native_variant import (
    BUILD_ENV_VAR,
    VARIANT_OPTIMIZE_MODES,
    extension_suffix,
    requested_variant,
    variant_filename,
)
from hyperdjango.native import build_mode, is_release_build
from hyperdjango.testkit import check, finish, run_main

#: Printed on one line so a caller outside this process can read which build
#: reached the child. The checks below only prove the child is self-consistent
#: — they cannot tell a run that propagated nothing from one that propagated
#: production, because both leave the child asking for and loading production.
#: Whoever set the mode has to read this line back to know it arrived.
LOADED_LINE_PREFIX = "NATIVE_BUILD_LOADED="


def main() -> int:
    variant = requested_variant()
    expected = VARIANT_OPTIMIZE_MODES[variant]
    print(f"{LOADED_LINE_PREFIX}{variant} {build_mode}")
    check(
        f"the child loaded the {variant} build the run asked for",
        build_mode == expected,
        f"{BUILD_ENV_VAR}={variant} wanted {expected}, loaded {build_mode}",
    )
    check(
        "the loaded build reports release-ness consistently with its mode",
        is_release_build == (build_mode != "Debug"),
        f"build_mode={build_mode}, is_release_build={is_release_build}",
    )

    native_file = Path(sys.modules["hyperdjango._hyperdjango_native"].__file__).name
    check(
        "the module behind the import is that variant's file",
        native_file == variant_filename(variant, extension_suffix()),
        f"loaded {native_file}",
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
