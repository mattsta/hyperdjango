"""``hyper-build`` in an install that has no source to build from.

What was wrong: an install from a wheel has no ``zig/`` directory -- it
carries the compiled extension instead -- and ``hyper-build`` answered "Build
script not found" and exit 1, which reads as a broken install.

What this proves, on a package directory of its own (no build runs):

- a directory carrying the extension is answered with exit 0 and a sentence
  saying the install already carries it, naming each variant present, its
  optimize mode and the target its binary records (or that it records none);
- a directory carrying none is exit 1, naming both facts.

Peak RSS: ~60 MB (a few kilobytes of files).

Run: uv run hyper-test hyper_build_without_source
"""

# hyper-test: unit

from __future__ import annotations

import shutil

from hyperdjango._native_variant import variant_filename
from hyperdjango.build import no_source_answer
from hyperdjango.testkit import check, finish, run_main, scratch_dir

SUFFIX = ".cpython-315t-darwin.so"
RECORD = (
    b"\x7fELF...\0hyperdjango-build-target/1 arch=aarch64 os=macos abi=none "
    b"cpu=apple_m1 cpu_extra=\0..."
)


def main() -> bool:
    root = scratch_dir("hyper_build_without_source")
    shutil.rmtree(root, ignore_errors=True)
    pkg = root / "hyperdjango"
    pkg.mkdir(parents=True)
    build_script = root / "zig" / "build_hyperdjango.py"
    try:
        code, said = no_source_answer(pkg, build_script, SUFFIX)
        check(
            "no extension and no source: exit 1, naming both",
            code == 1 and "No native extension" in said and str(build_script) in said,
            said,
        )

        (pkg / variant_filename("release", SUFFIX)).write_bytes(RECORD)
        (pkg / variant_filename("debug", SUFFIX)).write_bytes(b"no record here")
        code, said = no_source_answer(pkg, build_script, SUFFIX)
        check(
            "an install carrying the extension: exit 0, it says so",
            code == 0
            and "already carries the native extension" in said
            and "Build script not found" not in said,
            said,
        )
        check(
            "each variant is named with its optimize mode and recorded target",
            f"_hyperdjango_native{SUFFIX}: build mode ReleaseFast, target "
            "aarch64-macos-none cpu=apple_m1 cpu_extra="
            in said
            and f"_hyperdjango_native.debug{SUFFIX}: build mode Debug, target "
            "not recorded"
            in said,
            said,
        )
    finally:
        shutil.rmtree(root, ignore_errors=True)
    return finish()


if __name__ == "__main__":
    run_main(main)
